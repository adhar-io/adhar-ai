"""A failing MCP session must never take the runtime's lifespan with it.

Live on GCP (2026-12-06): a cluster `list_pods` reply passed the SSE event
limit, the toolbox marked `cluster` unhealthy, and `_reconnect_loop` — its own
task — rebuilt the domain by closing the old session's exit stack. That stack
had been entered in the LIFESPAN task, so anyio delivered the cancellation
there: Starlette's lifespan `receive()` raised CancelledError, the lifespan's
`finally` drained intake, closed the task queue and every MCP session, and the
process went on answering `/healthz` while refusing every run.

These tests reproduce it with a stand-in "lifespan" task that connects the
toolbox and then waits, exactly as Starlette's does, while another task
reconnects. They drive a real MCP server process, because an in-process fake
does not run the SDK's transport task group whose scope is the whole problem.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time

import httpx
import pytest

from adhar_ai.runtime.toolbox import MCPToolbox

PORT = 18493
BASE = f"http://127.0.0.1:{PORT}"


def _start() -> subprocess.Popen:
    env = {**os.environ, "KUBECONFIG": os.devnull}
    env.pop("KUBERNETES_SERVICE_HOST", None)
    return subprocess.Popen(
        ["uv", "run", "adhar-ai", "mcp", "--domain", "provision", f"--listen=:{PORT}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )


def _wait_up(tries: int = 60) -> bool:
    for _ in range(tries):
        try:
            if httpx.get(f"{BASE}/healthz", timeout=1).status_code == 200:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    return False


class _Lifespan:
    """Connects the toolbox in its own task and then blocks, like Starlette's."""

    def __init__(self, toolbox: MCPToolbox) -> None:
        self.toolbox = toolbox
        self.connected = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = False
        self.task = asyncio.create_task(self._run(), name="lifespan")

    async def _run(self) -> None:
        await self.toolbox.connect()
        self.connected.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def finish(self) -> None:
        self.release.set()
        await asyncio.wait({self.task}, timeout=5)

    def intact(self) -> bool:
        return not self.cancelled and not self.task.done()


@pytest.mark.slow
async def test_reconnecting_a_live_session_from_another_task_spares_the_lifespan() -> None:
    """The exact live sequence: the server is fine, one call failed (a reply too
    large to frame), and the reconnect loop rebuilds the domain from its task."""
    server = _start()
    assert _wait_up(), "the MCP server under test never started"
    toolbox = MCPToolbox({"provision": BASE})
    lifespan = _Lifespan(toolbox)
    try:
        await asyncio.wait_for(lifespan.connected.wait(), 30)
        assert toolbox.unhealthy == []

        toolbox._sessions.pop("provision")  # what a failed call does (`call`)
        assert toolbox.unhealthy == ["provision"]
        assert await toolbox.reconnect("provision") is True
        await asyncio.sleep(0.5)  # let any stray cancellation land

        assert lifespan.intact(), "a reconnect from another task cancelled the lifespan"
        assert toolbox.unhealthy == []
        assert "list_xrs" in toolbox.tools
    finally:
        await toolbox.aclose()
        await lifespan.finish()
        server.terminate()
        server.wait()


@pytest.mark.slow
async def test_a_server_that_dies_and_returns_costs_only_its_own_session() -> None:
    server = _start()
    assert _wait_up(), "the MCP server under test never started"
    toolbox = MCPToolbox({"provision": BASE})
    lifespan = _Lifespan(toolbox)
    try:
        await asyncio.wait_for(lifespan.connected.wait(), 30)

        server.terminate()
        server.wait()
        time.sleep(1)
        out = await toolbox.call("list_xrs", {"kind": "X"})
        assert "error" in out
        assert toolbox.unhealthy == ["provision"]
        assert lifespan.intact(), "a dead transport cancelled the lifespan"

        server = _start()
        assert _wait_up(), "the MCP server under test never restarted"
        assert await toolbox.reconnect("provision") is True
        await asyncio.sleep(0.5)
        assert lifespan.intact(), "the reconnect after a restart cancelled the lifespan"
        assert toolbox.unhealthy == []
    finally:
        await toolbox.aclose()
        await lifespan.finish()
        server.terminate()
        server.wait()


@pytest.mark.slow
async def test_closing_the_toolbox_from_another_task_spares_the_lifespan() -> None:
    server = _start()
    assert _wait_up()
    toolbox = MCPToolbox({"provision": BASE})
    lifespan = _Lifespan(toolbox)
    try:
        await asyncio.wait_for(lifespan.connected.wait(), 30)
        await toolbox.aclose()
        await asyncio.sleep(0.5)
        assert lifespan.intact()
        assert toolbox.unhealthy == ["provision"]
    finally:
        await lifespan.finish()
        server.terminate()
        server.wait()


async def test_an_unreachable_domain_is_reported_not_raised() -> None:
    toolbox = MCPToolbox({"dead": "http://127.0.0.1:18492"})
    toolbox.CONNECT_TIMEOUT = 10
    await toolbox.connect()
    assert toolbox.unhealthy == ["dead"]
    assert "dead" in toolbox.errors
    await toolbox.aclose()
