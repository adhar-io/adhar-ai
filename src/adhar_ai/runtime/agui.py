"""AG-UI over SSE: the runtime's streaming surface.

`POST /chat` answers with one JSON document once the run is over, which is
fine for Slack and the CLI and wrong for a person watching a chat panel: a
multi-step investigation is a minute of silence and then a wall of text. This
module is the other shape of the same run — the Agent-User Interaction
Protocol (https://docs.ag-ui.com), the event vocabulary the console already
speaks to the browser.

The events are written by hand rather than with the `ag-ui-protocol` SDK. The
wire format is a handful of camelCase JSON objects; the SDK would add a
dependency (and a pydantic model per event) to every runtime image for no
behaviour this needs. The console validates every event against the
protocol's own zod schemas before it reaches a browser, so a drift here fails
loudly there.

Two pieces:

* `AguiEmitter` owns one run's event queue and builds well-formed events.
* `AguiRunObserver` is what the agent loop notifies as it works — a step
  began, the model produced a token, a tool was called — and turns those
  notifications into events. The loop knows nothing about AG-UI; it calls an
  optional observer, and a run with no observer behaves exactly as before.

What a streamed run reveals is deliberately NO MORE than `/chat` returns: the
tools called, their arguments and their decision — never the raw tool output,
which `/chat` does not return either. The answer text, grounding and audit id
arrive on `RUN_FINISHED.result` in the `/chat` payload's own shape.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("adhar_ai.agui")

#: Characters per TEXT_MESSAGE_CONTENT when a completion was NOT streamed by the
#: gateway and is revealed after the fact. Roughly a sentence: reads as prose
#: arriving, and lets the browser paint incrementally.
CHUNK_CHARS = 160
#: How long an idle stream waits before writing an SSE comment. Proxies (nginx,
#: agentgateway, the console's own BFF) drop a connection that is silent for a
#: minute, and a tool call against a slow backend can be that long.
KEEPALIVE_SECONDS = 15.0
#: How much of a first line is held back to recognise a `HANDOFF:` directive.
#: A handoff is routing, not an answer; streaming it would show the person a
#: line meant for the orchestrator.
_HANDOFF = "HANDOFF:"


def now_ms() -> int:
    return int(time.time() * 1000)


def chunks(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Split `text` on paragraph or sentence boundaries where one is near."""
    out: list[str] = []
    i = 0
    while i < len(text):
        end = min(i + size, len(text))
        if end < len(text):
            at = max(text.rfind("\n", i, end), text.rfind(". ", i, end))
            if at > i + size // 3:
                end = at + 1
        out.append(text[i:end])
        i = end
    return out


def encode(event: dict[str, Any]) -> bytes:
    """One SSE frame — the AG-UI standard HTTP transport."""
    return f"data: {json.dumps(event, ensure_ascii=False, default=str)}\n\n".encode()


# ------------------------------------------------------------------ input --


@dataclass(slots=True)
class RunInput:
    """The parts of an AG-UI `RunAgentInput` the runtime acts on."""

    thread_id: str
    run_id: str
    prompt: str
    autonomy: str | None = None
    agent: str = ""
    model: str = ""
    user: str | None = None


def parse_run_input(body: Any) -> RunInput:
    """Read a `RunAgentInput`. Raises `ValueError` with a reason a caller can fix.

    The prompt is the LAST user message; `context` items are prepended to it,
    because the runtime has no view of whatever page the caller is on. Earlier
    turns are the runtime's own session memory (keyed by `threadId`), exactly
    as `/chat` keys it by `session` — a client that wants to supply them
    inlines them in the message, as the console does.
    """
    if not isinstance(body, dict):
        raise ValueError("the body must be an AG-UI RunAgentInput object")
    thread_id = body.get("threadId")
    run_id = body.get("runId")
    if not isinstance(thread_id, str) or not thread_id.strip():
        raise ValueError("threadId is required")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("runId is required")
    messages = body.get("messages") or []
    if not isinstance(messages, list):
        raise ValueError("messages must be a list")
    prompt = ""
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str):
                prompt = content.strip()
            elif isinstance(content, list):
                # Multimodal input: the text parts are all this runtime reads.
                prompt = "\n".join(
                    str(part.get("text", ""))
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ).strip()
            break
    if not prompt:
        raise ValueError("no user message to answer")
    context = body.get("context") or []
    lines = [
        f"{c.get('description', '')}: {c.get('value', '')}"
        for c in context
        if isinstance(c, dict) and (c.get("description") or c.get("value"))
    ]
    if lines:
        prompt = "\n".join(lines) + "\n\n" + prompt

    props = body.get("forwardedProps") or {}
    if not isinstance(props, dict):
        props = {}

    def text(key: str) -> str:
        value = props.get(key)
        return value.strip() if isinstance(value, str) else ""

    return RunInput(
        thread_id=thread_id.strip(),
        run_id=run_id.strip(),
        prompt=prompt,
        autonomy=text("autonomy") or None,
        agent=text("agent"),
        model=text("model"),
        user=text("user") or None,
    )


# ---------------------------------------------------------------- emitter --


class AguiEmitter:
    """One run's events, queued for the SSE response to drain."""

    def __init__(self, thread_id: str, run_id: str) -> None:
        self.thread_id = thread_id
        self.run_id = run_id
        self.queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.closed = False
        self._seq = 0
        #: Every event emitted, in order. Tests read it; it is bounded by the
        #: run's own size, which `/chat` already holds in memory as a transcript.
        self.sent: list[dict[str, Any]] = []

    def id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self.run_id}_{self._seq}"

    def emit(self, type_: str, **fields: Any) -> None:
        if self.closed:
            return
        event = {"type": type_, **{k: v for k, v in fields.items() if v is not None}}
        event["timestamp"] = now_ms()
        self.sent.append(event)
        self.queue.put_nowait(event)

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(None)

    # lifecycle
    def run_started(self) -> None:
        self.emit("RUN_STARTED", threadId=self.thread_id, runId=self.run_id)

    def run_finished(self, result: Any = None, outcome: dict[str, Any] | None = None) -> None:
        self.emit(
            "RUN_FINISHED",
            threadId=self.thread_id,
            runId=self.run_id,
            result=result,
            outcome=outcome,
        )

    def run_error(self, message: str, code: str | None = None) -> None:
        self.emit("RUN_ERROR", message=message, code=code)

    def step_started(self, name: str) -> None:
        self.emit("STEP_STARTED", stepName=name)

    def step_finished(self, name: str) -> None:
        self.emit("STEP_FINISHED", stepName=name)

    def state_snapshot(self, snapshot: dict[str, Any]) -> None:
        self.emit("STATE_SNAPSHOT", snapshot=snapshot)

    def state_delta(self, ops: list[dict[str, Any]]) -> None:
        if ops:
            self.emit("STATE_DELTA", delta=ops)

    def custom(self, name: str, value: Any) -> None:
        self.emit("CUSTOM", name=name, value=value)


# --------------------------------------------------------------- observer --


@dataclass(slots=True)
class _Open:
    """A message currently streaming."""

    message_id: str
    kind: str  # "text" | "reasoning"


@dataclass
class AguiRunObserver:
    """Turns the loop's notifications into AG-UI events.

    Every method is called from the loop through `notify()`, which swallows
    exceptions: a broken observer must never fail a run that has already spent
    its tokens.
    """

    emitter: AguiEmitter
    #: The run's shared state, mirrored so a STATE_DELTA always applies.
    state: dict[str, Any] = field(default_factory=dict)
    _text: _Open | None = None
    _reasoning: _Open | None = None
    #: Text held back at the start of a turn until it is clear it is not a
    #: `HANDOFF:` line. `None` once decided.
    _held: str | None = ""
    _suppressed: bool = False
    _streamed_this_turn: bool = False
    #: Every assistant message's full text, in order — so the endpoint can
    #: tell whether the final answer has already been shown.
    texts: list[str] = field(default_factory=list)
    _current: list[str] = field(default_factory=list)
    _tools_called: int = 0
    _tools_failed: int = 0

    def start(self, autonomy: str) -> None:
        self.state = {
            "phase": "thinking",
            "step": 0,
            "autonomy": autonomy,
            "tools": {"called": 0, "failed": 0},
        }
        self.emitter.state_snapshot(dict(self.state))

    def _patch(self, ops: list[dict[str, Any]]) -> None:
        for op in ops:
            parts = op["path"].split("/")[1:]
            node: Any = self.state
            for key in parts[:-1]:
                node = node.setdefault(key, {})
            if op["op"] == "remove":
                node.pop(parts[-1], None)
            else:
                node[parts[-1]] = op.get("value")
        self.emitter.state_delta(ops)

    def _phase(self, phase: str) -> None:
        if self.state.get("phase") != phase:
            self._patch([{"op": "replace", "path": "/phase", "value": phase}])

    # -- agents and steps -------------------------------------------------

    def agent_selected(self, agent: str, autonomy: str) -> None:
        ops = []
        if self.state.get("agent") != agent:
            ops.append({"op": "add", "path": "/agent", "value": agent})
        if self.state.get("autonomy") != autonomy:
            ops.append({"op": "replace", "path": "/autonomy", "value": autonomy})
        self._patch(ops)

    def step_started(self, step: int) -> None:
        self._held = ""
        self._suppressed = False
        self._streamed_this_turn = False
        self.emitter.step_started(f"step-{step}")
        self._patch([{"op": "replace", "path": "/step", "value": step}])

    def step_finished(self, step: int) -> None:
        self._close_all()
        self.emitter.step_finished(f"step-{step}")

    # -- model output -----------------------------------------------------

    def model_delta(self, kind: str, text: str) -> None:
        """A fragment the gateway streamed: `kind` is `text` or `reasoning`."""
        if not text:
            return
        self._streamed_this_turn = True
        if kind == "reasoning":
            self._reason(text)
            return
        self._say(text)

    def model_turn(self, text: str, reasoning: str = "") -> None:
        """A completion finished. Reveals it if it was not streamed."""
        if not self._streamed_this_turn:
            if reasoning:
                self._reason(reasoning)
            for piece in chunks(text or ""):
                self._say(piece)
        self._flush_held()
        self._close_all()

    def _reason(self, text: str) -> None:
        if self._reasoning is None:
            self._phase("thinking")
            message_id = self.emitter.id("reasoning")
            self._reasoning = _Open(message_id, "reasoning")
            self.emitter.emit("REASONING_START", messageId=message_id)
            self.emitter.emit("REASONING_MESSAGE_START", messageId=message_id, role="reasoning")
        self.emitter.emit(
            "REASONING_MESSAGE_CONTENT", messageId=self._reasoning.message_id, delta=text
        )

    def _say(self, text: str) -> None:
        if self._suppressed:
            return
        if self._held is not None:
            self._held += text
            probe = self._held.lstrip()
            if len(probe) < len(_HANDOFF) and "\n" not in probe:
                return  # not enough to tell yet
            if probe.upper().startswith(_HANDOFF):
                # Routing, not an answer: the next agent will speak.
                self._suppressed = True
                self._held = None
                return
            text, self._held = self._held, None
        self._end_reasoning()
        if self._text is None:
            self._phase("answering")
            message_id = self.emitter.id("msg")
            self._text = _Open(message_id, "text")
            self._current = []
            self.emitter.emit("TEXT_MESSAGE_START", messageId=message_id, role="assistant")
        self._current.append(text)
        self.emitter.emit("TEXT_MESSAGE_CONTENT", messageId=self._text.message_id, delta=text)

    def _flush_held(self) -> None:
        held, self._held = self._held, None
        if held and held.strip() and not self._suppressed:
            if held.lstrip().upper().startswith(_HANDOFF):
                self._suppressed = True
                return
            self._say(held)

    def _end_reasoning(self) -> None:
        if self._reasoning is not None:
            message_id = self._reasoning.message_id
            self.emitter.emit("REASONING_MESSAGE_END", messageId=message_id)
            self.emitter.emit("REASONING_END", messageId=message_id)
            self._reasoning = None

    def _close_all(self) -> None:
        self._end_reasoning()
        if self._text is not None:
            self.emitter.emit("TEXT_MESSAGE_END", messageId=self._text.message_id)
            self.texts.append("".join(self._current))
            self._current = []
            self._text = None

    # -- tools --------------------------------------------------------------

    def tool_started(self, call_id: str, name: str, arguments: str) -> None:
        self._flush_held()
        self._close_all()
        self._phase("working")
        self.emitter.emit("TOOL_CALL_START", toolCallId=call_id, toolCallName=name)
        self.emitter.emit("TOOL_CALL_ARGS", toolCallId=call_id, delta=arguments or "{}")
        self.emitter.emit("TOOL_CALL_END", toolCallId=call_id)

    def tool_finished(self, call_id: str, name: str, decision: str, error: str = "") -> None:
        """The DECISION, never the output — the same disclosure as `/chat`."""
        self._tools_called += 1
        failed = decision in ("error", "denied")
        if failed:
            self._tools_failed += 1
        body: dict[str, Any] = {"tool": name, "decision": decision}
        if error:
            body["error"] = error[:300]
        self.emitter.emit(
            "TOOL_CALL_RESULT",
            messageId=self.emitter.id("tool"),
            toolCallId=call_id,
            content=json.dumps(body),
            role="tool",
        )
        self._patch(
            [
                {"op": "replace", "path": "/tools/called", "value": self._tools_called},
                {"op": "replace", "path": "/tools/failed", "value": self._tools_failed},
                {"op": "add", "path": "/tools/last", "value": name},
            ]
        )

    # -- the end ------------------------------------------------------------

    def finish(self, final_text: str, phase: str = "done") -> None:
        """Close anything open, and show the final answer if it never streamed.

        A run that ended in an error or a budget stop has a sentence written by
        the runtime (`explain_outcome`), not by the model; it was never a
        completion, so it is revealed here.
        """
        self._flush_held()
        self._close_all()
        final = (final_text or "").strip()
        if final and not any(t.strip() == final for t in self.texts):
            self._held = None
            self._suppressed = False
            for piece in chunks(final):
                self._say(piece)
            self._close_all()
        self._phase(phase)


def notify(observer: Any, method: str, *args: Any) -> None:
    """Call `observer.method(*args)` if there is one, and never raise."""
    if observer is None:
        return
    hook = getattr(observer, method, None)
    if hook is None:
        return
    try:
        hook(*args)
    except Exception as exc:  # noqa: BLE001 - observation must not fail a run
        log.debug("agui observer %s failed: %s", method, exc)
