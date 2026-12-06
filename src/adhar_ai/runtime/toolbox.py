"""MCP client: mounts the eight domain servers as one tool namespace.

Uses the official `mcp` Python SDK's streamable-HTTP client against each
server's `/mcp` endpoint — the same transport an external agent (Claude Code, an
IDE assistant) uses through the Gateway, so the runtime is not a privileged
special case.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from ..gateway.types import FunctionSpec, ToolSpec
from ..mcp.common.tools import ACCESS_META_KEY

log = logging.getLogger("adhar_ai.toolbox")

#: Tools whose MCP annotation marks them `write`. Kept as a fallback for servers
#: that predate the annotation; the annotation is authoritative when present.
KNOWN_WRITE_TOOLS = frozenset(
    {"propose_change", "propose_xr", "propose_exception", "scaffold"}
)


@dataclass(slots=True)
class RemoteTool:
    name: str
    domain: str
    description: str
    schema: dict[str, Any]
    access: str

    @property
    def is_write(self) -> bool:
        return self.access == "write"

    def to_spec(self) -> ToolSpec:
        return ToolSpec(
            function=FunctionSpec(
                name=self.name,
                description=f"[{self.domain}/{self.access}] {self.description}".strip(),
                parameters=self.schema or {"type": "object", "properties": {}},
            )
        )


def _access_of(tool: Any) -> str:
    """The `adhar/access` tag rides in the tool's `_meta`; `readOnlyHint` is the
    standard-MCP fallback, and the known-write name list is the last resort."""
    meta = getattr(tool, "meta", None) or {}
    if value := meta.get(ACCESS_META_KEY):
        return str(value)
    annotations = getattr(tool, "annotations", None)
    if annotations is not None and getattr(annotations, "read_only_hint", None) is True:
        return "read"
    return "write" if tool.name in KNOWN_WRITE_TOOLS else "read"


class _ConnectFailed(Exception):
    """A domain's handshake failed; the message is already operator-readable."""


@dataclass(eq=False)
class _Owner:
    """The task that holds one domain's session, and how to stop it."""

    stop: asyncio.Event = field(default_factory=asyncio.Event)
    ready: asyncio.Future[Any] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    task: asyncio.Task[None] | None = None

    def __post_init__(self) -> None:
        # A handshake can fail after `connect` stopped waiting (timeout); mark
        # the outcome retrieved so asyncio does not log it as lost.
        self.ready.add_done_callback(lambda f: f.cancelled() or f.exception())


class MCPToolbox:
    """One MCP session per domain server, rebuilt when a server goes away.

    EVERY SESSION IS OWNED BY A TASK OF ITS OWN (`_own`). That task enters the
    transport and the `ClientSession`, initializes, lists the tools, then waits
    for a stop signal — and exits those contexts itself. anyio ties a cancel
    scope to the task that entered it, and `streamable_http_client` runs a task
    group: whatever task opens a session HOSTS that scope, and a failure or a
    close of the session from anywhere else cancels the host.

    Before this, sessions were opened in the runtime's LIFESPAN task and held in
    per-domain `AsyncExitStack`s. On a live GCP platform (2026-12-06) a cluster
    `list_pods` reply passed the 1 MiB SSE event limit, the call failed, the
    reconnect loop closed the domain's stack from its own task, and anyio
    cancelled the lifespan task's pending `receive()`. The lifespan's `finally`
    then ran while the process kept serving: intake draining, task queue closed,
    every MCP session gone — a runtime that answered `/healthz` and refused every
    run, permanently, about two minutes after each start. Guard:
    `tests/test_toolbox_ownership.py`.

    With an owner per session the blast radius of anything that happens to a
    session — its transport dying, a reconnect, a close — is that one task.
    """

    #: How long `connect` waits for a domain's handshake. Safe to bound now: the
    #: wait happens in the CALLER, the contexts live in the owner task.
    CONNECT_TIMEOUT = 30.0
    #: How long a close waits for an owner to exit its contexts before cancelling it.
    CLOSE_TIMEOUT = 5.0

    def __init__(self, servers: dict[str, str]) -> None:
        self.servers = servers
        self._owners: dict[str, _Owner] = {}
        self._sessions: dict[str, ClientSession] = {}
        self._tools: dict[str, RemoteTool] = {}
        self.errors: dict[str, str] = {}

    async def __aenter__(self) -> MCPToolbox:
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.aclose()

    @staticmethod
    def _mcp_url(base_url: str) -> str:
        url = base_url.rstrip("/")
        return url if url.endswith("/mcp") else f"{url}/mcp"

    async def _own(self, domain: str, url: str, owner: _Owner) -> None:
        """Hold one domain's session for its whole life, in THIS task.

        Never raises: whatever ends the session is recorded as the domain's
        error, and the domain drops out of `_sessions` so the reconnect loop
        rebuilds it.
        """
        try:
            async with streamable_http_client(url) as streams:
                read, write = streams[0], streams[1]
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    listing = await session.list_tools()
                    if not owner.ready.done():
                        owner.ready.set_result((session, listing))
                    await owner.stop.wait()
        except BaseException as exc:  # noqa: BLE001
            # BaseException, not Exception: a dying transport surfaces as a
            # BaseExceptionGroup or a scope CancelledError. It ends THIS task
            # and nothing else.
            reason = _describe(exc)
            if not owner.ready.done():
                owner.ready.set_exception(_ConnectFailed(reason))
            elif not owner.stop.is_set():
                log.warning("mcp session for %s ended: %s", domain, reason)
                self.errors[domain] = reason
            if isinstance(exc, KeyboardInterrupt | SystemExit):
                raise
        finally:
            if not owner.ready.done():
                owner.ready.set_exception(_ConnectFailed(_HANDSHAKE_FAILED))
            # Only the CURRENT owner may unpublish its session; an owner being
            # replaced by a reconnect must not take the new session with it.
            if self._owners.get(domain) is owner:
                self._sessions.pop(domain, None)

    async def connect(self, domains: Iterable[str] | None = None) -> None:
        """Open a session per domain. Pass `domains` to (re)connect only some."""
        for domain in domains if domains is not None else list(self.servers):
            base_url = self.servers.get(domain)
            if base_url is None:
                continue
            url = self._mcp_url(base_url)
            owner = _Owner()
            owner.task = asyncio.create_task(
                self._own(domain, url, owner), name=f"mcp-session:{domain}"
            )
            try:
                session, listing = await asyncio.wait_for(
                    asyncio.shield(owner.ready), timeout=self.CONNECT_TIMEOUT
                )
            except BaseException as exc:  # noqa: BLE001
                await self._stop(owner)
                if isinstance(exc, _ConnectFailed):
                    self.errors[domain] = str(exc)
                elif isinstance(exc, TimeoutError):
                    self.errors[domain] = (
                        f"no MCP handshake within {self.CONNECT_TIMEOUT:.0f}s"
                    )
                else:
                    # The CALLER was cancelled (shutdown): not this domain's fault.
                    raise
                self._sessions.pop(domain, None)
                log.warning("mcp server %s unreachable at %s: %s", domain, url, self.errors[domain])
                continue

            # Replace cleanly: drop any previous session's tools first, so a
            # server that came back with a smaller tool list does not leave
            # phantom entries pointing at tools it no longer serves.
            previous = self._owners.get(domain)
            self._forget(domain)
            self._owners[domain] = owner
            if previous is not None and previous is not owner:
                await self._stop(previous)
            if owner.task.done():
                # Died between handshake and publication; leave it unhealthy.
                continue
            self._sessions[domain] = session
            self.errors.pop(domain, None)
            for tool in listing.tools:
                self._tools[tool.name] = RemoteTool(
                    name=tool.name,
                    domain=domain,
                    description=(tool.description or "").strip(),
                    schema=dict(getattr(tool, "input_schema", None) or {}),
                    access=_access_of(tool),
                )

    def _forget(self, domain: str) -> None:
        """Drop a domain's session and tools (its owner is stopped separately)."""
        self._sessions.pop(domain, None)
        for name in [n for n, t in self._tools.items() if t.domain == domain]:
            del self._tools[name]

    async def _stop(self, owner: _Owner) -> None:
        """Ask an owner to exit its contexts; cancel it if it will not.

        Cancelling the OWNER is safe: its scopes are its own. Awaiting it here
        does not propagate its outcome, because `_own` never raises.
        """
        owner.stop.set()
        task = owner.task
        if task is None or task.done():
            return
        done, _ = await asyncio.wait({task}, timeout=self.CLOSE_TIMEOUT)
        if not done:
            task.cancel()
            await asyncio.wait({task}, timeout=self.CLOSE_TIMEOUT)

    async def reconnect(self, domain: str) -> bool:
        """Rebuild one domain's session. Returns whether it is usable after.

        Safe from ANY task — a request, the reconnect loop — because the old
        session is closed by its own owner and the new one gets a new owner.
        It still only runs for a domain with no live session (see `unhealthy`):
        there is no reason to churn a session that works.
        """
        owner = self._owners.pop(domain, None)
        self._forget(domain)
        if owner is not None:
            await self._stop(owner)
        await self.connect([domain])
        return domain in self._sessions

    @property
    def unhealthy(self) -> list[str]:
        """Configured domains with no live session."""
        return sorted(d for d in self.servers if d not in self._sessions)

    async def aclose(self) -> None:
        owners = list(self._owners.values())
        self._owners.clear()
        self._sessions.clear()
        self._tools.clear()
        await asyncio.gather(*(self._stop(o) for o in owners))

    # ----------------------------------------------------------------------- #

    @property
    def tools(self) -> dict[str, RemoteTool]:
        return self._tools

    def specs(
        self, allowed: tuple[str, ...] = (), include_writes: bool = True
    ) -> list[ToolSpec]:
        """Tool specs for the LLM, filtered by the operator's allow-list and by
        whether autonomy permits offering write tools at all."""
        out = []
        for tool in self._tools.values():
            if allowed and tool.name not in allowed:
                continue
            if tool.is_write and not include_writes:
                continue
            out.append(tool.to_spec())
        return out

    async def refresh(self) -> list[str]:
        """Re-list tools on every reachable domain. Returns domains refreshed.

        Discovery used to happen exactly once, in :meth:`connect`. The
        consequence on the platform: when an MCP Deployment rolled (a config
        change, an image bump), the runtime kept its start-up tool list and
        answered *"please enable the observability promql tool"* for a tool that
        was being served the whole time — until the runtime itself was
        restarted. Tool inventories are cheap to re-read and servers change
        underneath a long-lived runtime, so re-discovery has to be a normal
        operation, not a restart.

        Only domains WITHOUT a live session are rebuilt (see :meth:`reconnect`
        for why a healthy session must not be probed from another task); live
        ones are re-listed over their existing session.
        """
        refreshed: list[str] = []
        for domain in list(self.servers):
            session = self._sessions.get(domain)
            if session is None:
                if await self.reconnect(domain):
                    refreshed.append(domain)
                continue
            try:
                listing = await session.list_tools()
            except BaseException as exc:  # noqa: BLE001
                if isinstance(exc, KeyboardInterrupt | SystemExit):
                    raise
                # The session is dead; rebuild it like a failed start-up.
                self.errors[domain] = _describe(exc)
                if await self.reconnect(domain):
                    refreshed.append(domain)
                continue
            for n in [n for n, t in self._tools.items() if t.domain == domain]:
                del self._tools[n]
            for tool in listing.tools:
                self._tools[tool.name] = RemoteTool(
                    name=tool.name,
                    domain=domain,
                    description=(tool.description or "").strip(),
                    schema=dict(getattr(tool, "input_schema", None) or {}),
                    access=_access_of(tool),
                )
            refreshed.append(domain)
        return refreshed

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tool = self._tools.get(name)
        if tool is None:
            # Unknown to THIS process's inventory is not the same as unknown to
            # the platform: a server may have rolled since start-up. Refresh
            # once before declaring the tool absent.
            await self.refresh()
            tool = self._tools.get(name)
        if tool is None:
            return {"error": f"unknown tool {name!r}", "available": sorted(self._tools)}
        session = self._sessions.get(tool.domain)
        if session is None:
            return {
                "error": (
                    f"the {tool.domain} MCP server is not currently connected, so "
                    f"{name!r} cannot be called; it will be retried automatically"
                ),
                "domain": tool.domain,
            }
        try:
            result = await session.call_tool(name, arguments)
        except (KeyboardInterrupt, SystemExit):
            raise
        except BaseException as exc:  # noqa: BLE001
            # BaseException, not Exception: when the server goes away mid-call
            # the SDK's task group cancels the pending request, which surfaces
            # as `CancelledError` — a BaseException that `except Exception`
            # lets straight through, taking the whole agent run with it.
            #
            # A transport failure means the SESSION is gone, not that the tool
            # failed. Mark the domain unhealthy so `/healthz` stops claiming it
            # works and the reconnect loop rebuilds it, and tell the model
            # plainly rather than handing it an opaque error to reason around.
            reason = _describe(exc)
            self.errors[tool.domain] = reason
            self._sessions.pop(tool.domain, None)
            log.warning("mcp session for %s failed mid-call: %s", tool.domain, reason)
            return {
                "error": (
                    f"the {tool.domain} MCP server connection failed during "
                    f"{name!r} ({reason}); it will be reconnected automatically"
                ),
                "domain": tool.domain,
            }
        return _unwrap(result)


def _describe(exc: BaseException) -> str:
    """A one-line reason an operator can act on.

    anyio reports a failed connection as a `CancelledError` from the scope that
    was torn down, with the real cause — `ConnectError: All connection attempts
    failed` — buried in a group or in `__cause__`. Reporting the outer wrapper
    puts "Cancelled via cancel scope 0x..." in `/healthz`, which tells an
    operator nothing about why a domain is missing.
    """
    candidates = [
        c for c in _causes(exc) if type(c).__name__ not in _UNINFORMATIVE
    ]
    # Prefer something that names a network cause; anyio's internal stream
    # signals (WouldBlock, EndOfStream) are true but say nothing useful.
    for candidate in candidates:
        text = str(candidate).strip()
        if text:
            return f"{type(candidate).__name__}: {text}"
    return _HANDSHAKE_FAILED


_HANDSHAKE_FAILED = "connection failed (the server did not complete the MCP handshake)"


#: Exception types that are true but tell an operator nothing. anyio raises
#: these while unwinding a failed connection, and they otherwise end up in
#: `/healthz` in place of "All connection attempts failed".
_UNINFORMATIVE = frozenset(
    {"CancelledError", "WouldBlock", "EndOfStream", "ClosedResourceError",
     "BrokenResourceError", "GeneratorExit"}
)


def _causes(exc: BaseException, depth: int = 0) -> list[BaseException]:
    """The exception and everything nested inside it, most specific first."""
    if depth > 6:
        return []
    found: list[BaseException] = []
    if isinstance(exc, BaseExceptionGroup):
        for sub in exc.exceptions:
            found.extend(_causes(sub, depth + 1))
    else:
        found.append(exc)
    for nested in (exc.__cause__, exc.__context__):
        if nested is not None and nested is not exc:
            found.extend(_causes(nested, depth + 1))
    return found


def _is_error(result: Any) -> bool:
    """Did the server flag this call as failed?

    Both spellings are checked on purpose. The wire field is `isError`, and the
    Python SDK models it as `is_error`; which one an object carries depends on
    whether it arrived as a parsed model or as a raw dict. Reading only the
    camelCase name — as this did — means `getattr` misses on every SDK model and
    a FAILED TOOL CALL IS HANDED TO THE MODEL AS A SUCCESSFUL TEXT RESULT, and
    is audited `decision="ok"`. That is the worst possible failure mode for an
    agent: it reasons on, and cites, an error string as if it were data.
    """
    for attribute in ("is_error", "isError"):
        value = getattr(result, attribute, None)
        if value is not None:
            return bool(value)
    if isinstance(result, dict):
        return bool(result.get("is_error") or result.get("isError"))
    return False


def _structured_of(result: Any) -> Any:
    """The structured payload, under either spelling (see `_is_error`)."""
    for attribute in ("structured_content", "structuredContent"):
        value = getattr(result, attribute, None)
        if value is not None:
            return value
    if isinstance(result, dict):
        return result.get("structured_content") or result.get("structuredContent")
    return None


def _unwrap(result: Any) -> dict[str, Any]:
    """Normalize an MCP CallToolResult into a plain dict for the model."""
    if _is_error(result):
        return {"error": _text_of(result)}
    structured = _structured_of(result)
    if isinstance(structured, dict):
        # FastMCP wraps a non-dict return value under "result". Unwrapping it can
        # yield a list, so it goes back through `_as_dict` — the declared return
        # type is a dict and `loop._invoke` does `"error" in output` on it.
        if len(structured) == 1 and "result" in structured:
            return _as_dict(structured["result"])
        return structured
    text = _text_of(result)
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {"text": text}
    return _as_dict(parsed)


def _as_dict(value: Any) -> dict[str, Any]:
    """A tool result is always handed to the model as a JSON object."""
    return value if isinstance(value, dict) else {"result": value}


def _text_of(result: Any) -> str:
    parts = []
    for block in getattr(result, "content", None) or []:
        if getattr(block, "type", None) == "text":
            parts.append(block.text)
    return "\n".join(parts)
