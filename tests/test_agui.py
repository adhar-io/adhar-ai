"""`POST /agui`: the same governed run as `/chat`, streamed as AG-UI events.

Three things matter and each has tests here:

* the event SEQUENCE is a well-formed AG-UI run a client can reduce — lifecycle
  first and last, steps bracketing work, every tool call opened and closed;
* GOVERNANCE is `/chat`'s, exactly: authentication, the autonomy ceiling, the
  caller's bearer to the gateway, the rate limit, the audit id — and a stream
  discloses no more than `/chat` returns (tool decisions, never tool output);
* at a plan-first stage the run PAUSES with an AG-UI interrupt naming the task,
  and `/tasks/{id}/approve` is what releases it.
"""

from __future__ import annotations

import json
import time

import httpx
import pytest
import respx
import yaml
from fastapi.testclient import TestClient

from adhar_ai.config import RuntimeEnv
from adhar_ai.resilience import RetryPolicy
from adhar_ai.runtime.agui import AguiEmitter, AguiRunObserver, chunks, parse_run_input
from adhar_ai.runtime.app import create_app
from adhar_ai.runtime.auth import AuthPolicy, Principal
from adhar_ai.runtime.autonomy import RuntimeConfig
from adhar_ai.runtime.intake import RateLimiter
from adhar_ai.runtime.loop import GatewayClient, Session, run

from .test_runtime import CONFIGMAP_YAML, FakeGateway, FakeToolbox, _answer, _tool_turn

APPROVAL_YAML = CONFIGMAP_YAML.replace("default: suggest", "default: approve-to-apply")
SECRET_OUTPUT = {"health": "Degraded", "detail": "only-in-the-tool-output"}


def build(policy: AuthPolicy | None = None, turns=None, config_yaml=CONFIGMAP_YAML, gateway=None):
    toolbox = FakeToolbox({"app_status": SECRET_OUTPUT})
    gateway = gateway or FakeGateway(turns or [_answer("all healthy")] * 10)
    cfg = RuntimeConfig.from_mapping(yaml.safe_load(config_yaml))
    app = create_app(
        cfg=cfg, envcfg=RuntimeEnv(), toolbox=toolbox, gateway=gateway, auth=policy or AuthPolicy()
    )
    return app, toolbox, gateway


def run_input(prompt="why is checkout degraded?", **props) -> dict:
    return {
        "threadId": "thread-1",
        "runId": "run-1",
        "state": {},
        "messages": [{"id": "m1", "role": "user", "content": prompt}],
        "tools": [],
        "context": [],
        "forwardedProps": props,
    }


def events(response: httpx.Response | object) -> list[dict]:
    text = response.text  # type: ignore[attr-defined]
    return [json.loads(line[5:].strip()) for line in text.splitlines() if line.startswith("data:")]


def types(evts: list[dict]) -> list[str]:
    return [e["type"] for e in evts]


class Writer(AuthPolicy):
    """An authenticated, write-capable caller whose token is `user-token`."""

    def principal(self, request, *, allow_webhook_token: bool = False) -> Principal:
        return Principal(
            subject="ada", authenticated=True, method="oidc", token="user-token", write_allowed=True
        )


# --------------------------------------------------------------- sequence --


def test_a_run_streams_as_a_well_formed_agui_sequence():
    app, _, _ = build(
        turns=[_tool_turn("app_status", {"app": "checkout"}), _answer("checkout is Degraded.")]
    )
    with TestClient(app) as client:
        response = client.post("/agui", json=run_input())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    evts = events(response)
    seq = types(evts)

    assert seq[0] == "RUN_STARTED" and seq[-1] == "RUN_FINISHED"
    assert evts[0]["threadId"] == "thread-1" and evts[0]["runId"] == "run-1"
    assert "STATE_SNAPSHOT" in seq
    # Steps bracket the work: the tool in step one, the answer in step two.
    assert seq.count("STEP_STARTED") == seq.count("STEP_FINISHED") == 2
    tool = seq.index("TOOL_CALL_START")
    assert seq[tool : tool + 4] == [
        "TOOL_CALL_START",
        "TOOL_CALL_ARGS",
        "TOOL_CALL_END",
        "TOOL_CALL_RESULT",
    ]
    start = evts[tool]
    assert start["toolCallName"] == "app_status"
    assert json.loads(evts[tool + 1]["delta"]) == {"app": "checkout"}
    assert seq.index("TOOL_CALL_RESULT") < seq.index("TEXT_MESSAGE_START")
    text = "".join(e["delta"] for e in evts if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert text == "checkout is Degraded."
    assert seq.index("TEXT_MESSAGE_END") < seq.index("RUN_FINISHED")
    # Progress travels as JSON Patch on the run's state.
    deltas = [op for e in evts if e["type"] == "STATE_DELTA" for op in e["delta"]]
    assert {"op": "replace", "path": "/tools/called", "value": 1} in deltas
    assert any(op["path"] == "/phase" and op["value"] == "done" for op in deltas)
    # Every event carries a timestamp, as AG-UI's BaseEvent allows.
    assert all(isinstance(e["timestamp"], int) for e in evts)


def test_run_finished_carries_the_chat_payload():
    app, _, _ = build(
        turns=[_tool_turn("app_status", {"app": "checkout"}), _answer("checkout is Degraded.")]
    )
    with TestClient(app) as client:
        result = events(client.post("/agui", json=run_input()))[-1]["result"]
        chat = client.post(
            "/chat", json={"prompt": "why is checkout degraded?", "session": "s2"}
        ).json()
    assert result["kind"] == "answer"
    assert result["text"] == "checkout is Degraded."
    assert result["audit_id"].startswith("aud-") or result["audit_id"]
    assert result["tool_calls"][0]["tool"] == "app_status"
    # Same keys as /chat, so a client reads either the same way.
    assert set(chat) <= set(result) | {"session"}


def test_a_stream_discloses_tool_decisions_never_tool_output():
    """`/chat` returns what was called and how it went, not what came back."""
    app, _, _ = build(turns=[_tool_turn("app_status", {"app": "x"}), _answer("done")])
    with TestClient(app) as client:
        body = client.post("/agui", json=run_input()).text
    assert "only-in-the-tool-output" not in body
    result = next(e for e in events_from(body) if e["type"] == "TOOL_CALL_RESULT")
    assert json.loads(result["content"]) == {"tool": "app_status", "decision": "ok"}


def events_from(text: str) -> list[dict]:
    return [json.loads(line[5:]) for line in text.splitlines() if line.startswith("data:")]


def test_a_run_that_fails_ends_with_the_runtime_explanation_not_silence():
    class Broken(FakeGateway):
        async def chat(self, *args, **kwargs):
            raise RuntimeError("gateway is down")

    app, _, _ = build(gateway=Broken([]))
    with TestClient(app) as client:
        evts = events(client.post("/agui", json=run_input()))
    final = evts[-1]
    assert final["type"] == "RUN_FINISHED"
    assert final["result"]["kind"] == "error"
    text = "".join(e["delta"] for e in evts if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "gateway is down" in text


def test_a_malformed_input_is_refused_before_any_event():
    app, _, _ = build()
    with TestClient(app) as client:
        assert client.post("/agui", json={"threadId": "t", "runId": "r"}).status_code == 422
        assert client.post("/agui", json={"messages": []}).status_code == 422


def test_healthz_advertises_the_streaming_endpoint():
    app, _, _ = build()
    with TestClient(app) as client:
        assert client.get("/healthz").json()["protocols"]["agui"] == "/agui"


# ------------------------------------------------------------- governance --


def test_an_anonymous_stream_is_pinned_to_read_only_like_chat():
    app, _, gateway = build()
    with TestClient(app) as client:
        result = events(client.post("/agui", json=run_input("fix it", autonomy="scoped")))[-1]
    assert result["result"]["autonomy"] == "read-only"
    assert result["result"]["principal"]["authenticated"] is False
    offered = {t.function.name for t in gateway.requests[0]["tools"]}
    assert "propose_change" not in offered


def test_the_same_tools_are_offered_as_chat():
    app, _, gateway = build()
    with TestClient(app) as client:
        client.post("/chat", json={"prompt": "is checkout healthy?"})
        client.post("/agui", json=run_input("is checkout healthy?"))
    first, second = gateway.requests[0]["tools"], gateway.requests[1]["tools"]
    assert {t.function.name for t in first} == {t.function.name for t in second}


def test_require_auth_refuses_an_anonymous_stream():
    app, _, _ = build(AuthPolicy(require_auth=True))
    with TestClient(app) as client:
        response = client.post("/agui", json=run_input())
    assert response.status_code == 401


def test_an_unknown_autonomy_is_a_422_not_a_widened_run():
    app, _, _ = build()
    with TestClient(app) as client:
        response = client.post("/agui", json=run_input(autonomy="yolo"))
    assert response.status_code == 422


def test_the_rate_limit_applies_before_the_stream_opens():
    app, _, _ = build()
    with TestClient(app) as client:
        app.state.limiter = RateLimiter(limit=1, window=60)
        assert client.post("/agui", json=run_input()).status_code == 200
        refused = client.post("/agui", json=run_input())
    assert refused.status_code == 429
    assert refused.headers["retry-after"]


def test_the_callers_bearer_and_model_reach_the_gateway():
    app, _, gateway = build(Writer())
    with TestClient(app) as client:
        result = events(client.post("/agui", json=run_input(model="claude-haiku-4-5")))[-1]
    assert gateway.requests[0]["bearer"] == "user-token"
    assert gateway.requests[0]["model"] == "claude-haiku-4-5"
    assert result["result"]["principal"]["subject"] == "ada"
    # The token itself never travels back.
    assert "user-token" not in json.dumps(result)


def test_a_stream_is_one_audited_run(monkeypatch):
    emitted: list[dict] = []
    monkeypatch.setattr("adhar_ai.runtime.loop.emit", lambda **record: emitted.append(record))
    app, _, _ = build()
    with TestClient(app) as client:
        result = events(client.post("/agui", json=run_input()))[-1]["result"]
    runs = [r for r in emitted if r.get("component") == "runtime"]
    assert len(runs) == 1
    assert runs[0]["audit_id"] == result["audit_id"]


# --------------------------------------------------------------- approval --


def _settle(client: TestClient, task_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = client.get(f"/tasks/{task_id}").json()
        if task["state"] in {"done", "failed", "cancelled"}:
            return task
        time.sleep(0.02)
    raise AssertionError("task never settled")


def test_a_plan_first_stage_pauses_with_an_interrupt_and_approval_releases_it():
    app, toolbox, _ = build(
        Writer(),
        turns=[_answer("1. read the chart\n2. open a PR")] + [_answer("rolled back")] * 5,
        config_yaml=APPROVAL_YAML,
    )
    with TestClient(app) as client:
        evts = events(client.post("/agui", json=run_input("roll back payments")))
        final = evts[-1]
        assert final["type"] == "RUN_FINISHED"
        assert final["result"]["status"] == "awaiting_approval"
        outcome = final["outcome"]
        assert outcome["type"] == "interrupt"
        interrupt = outcome["interrupts"][0]
        assert interrupt["reason"] == "approval"
        task_id = interrupt["id"]
        assert interrupt["metadata"]["plan"] == ["1. read the chart", "2. open a PR"]
        # Nothing ran: the plan is all that happened.
        assert toolbox.invoked == []
        assert client.get(f"/tasks/{task_id}").json()["state"] == "awaiting_approval"

        approved = client.post(f"/tasks/{task_id}/approve", json={"approve": True})
        assert approved.status_code == 200
        assert _settle(client, task_id)["state"] == "done"


def test_planning_reaches_the_gateway_as_the_caller():
    app, _, gateway = build(
        Writer(), turns=[_answer("1. look")] + [_answer("ok")] * 3, config_yaml=APPROVAL_YAML
    )
    with TestClient(app) as client:
        client.post("/agui", json=run_input("roll back payments"))
    assert gateway.requests[0]["bearer"] == "user-token"


def test_read_only_callers_never_pause_for_approval():
    """An anonymous caller is pinned to read-only, which never plans first."""
    app, _, _ = build(turns=[_answer("all healthy")] * 3, config_yaml=APPROVAL_YAML)
    with TestClient(app) as client:
        final = events(client.post("/agui", json=run_input()))[-1]
    assert "outcome" not in final
    assert final["result"]["kind"] == "answer"


# --------------------------------------------------------------- observer --


def test_a_handoff_line_is_never_shown():
    emitter = AguiEmitter("t", "r")
    observer = AguiRunObserver(emitter)
    observer.step_started(1)
    for piece in ["HAND", "OFF: security — needs ", "the policy tools"]:
        observer.model_delta("text", piece)
    observer.model_turn("HANDOFF: security — needs the policy tools")
    observer.step_finished(1)
    assert not [e for e in emitter.sent if e["type"].startswith("TEXT_MESSAGE")]


def test_short_answers_are_not_swallowed_by_the_handoff_check():
    emitter = AguiEmitter("t", "r")
    observer = AguiRunObserver(emitter)
    observer.step_started(1)
    observer.model_delta("text", "Yes.")
    observer.model_turn("Yes.")
    text = "".join(e["delta"] for e in emitter.sent if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert text == "Yes."


def test_reasoning_is_streamed_as_reasoning_events():
    emitter = AguiEmitter("t", "r")
    observer = AguiRunObserver(emitter)
    observer.step_started(1)
    observer.model_turn("The answer.", "First I checked the pods.")
    seq = types(emitter.sent)
    assert seq[seq.index("REASONING_START") : seq.index("REASONING_START") + 4] == [
        "REASONING_START",
        "REASONING_MESSAGE_START",
        "REASONING_MESSAGE_CONTENT",
        "REASONING_MESSAGE_END",
    ]
    assert seq.index("REASONING_END") < seq.index("TEXT_MESSAGE_START")
    start = next(e for e in emitter.sent if e["type"] == "REASONING_MESSAGE_START")
    assert start["role"] == "reasoning"


def test_chunks_reassemble_to_the_original():
    text = "One sentence. " * 40 + "\n\nAnother paragraph that ends here."
    assert "".join(chunks(text)) == text


def test_run_input_reads_the_last_user_message_and_context():
    parsed = parse_run_input(
        {
            "threadId": "t",
            "runId": "r",
            "messages": [
                {"id": "1", "role": "user", "content": "first"},
                {"id": "2", "role": "assistant", "content": "ok"},
                {"id": "3", "role": "user", "content": "second"},
            ],
            "context": [{"description": "Page", "value": "/platform"}],
            "forwardedProps": {"autonomy": "suggest", "agent": "cost", "model": "m"},
        }
    )
    assert parsed.prompt == "Page: /platform\n\nsecond"
    assert (parsed.autonomy, parsed.agent, parsed.model) == ("suggest", "cost", "m")


# ---------------------------------------------------- a streaming gateway --

GATEWAY = "http://gateway.test"


def _sse(*chunks_: dict) -> bytes:
    return b"".join(f"data: {json.dumps(c)}\n\n".encode() for c in chunks_) + b"data: [DONE]\n\n"


def _delta(**delta) -> dict:
    return {"choices": [{"index": 0, "delta": delta}]}


@respx.mock
async def test_the_gateway_client_streams_tokens_and_assembles_tool_calls():
    respx.post(f"{GATEWAY}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(
                _delta(reasoning_content="checking "),
                _delta(content="Let me "),
                _delta(content="look."),
                _delta(
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "c1",
                            "function": {"name": "app_status", "arguments": ""},
                        }
                    ]
                ),
                _delta(tool_calls=[{"index": 0, "function": {"arguments": '{"app":'}}]),
                _delta(tool_calls=[{"index": 0, "function": {"arguments": '"x"}'}}]),
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
            ),
        )
    )
    client = GatewayClient(GATEWAY, default_model="local/default", stream=True)
    heard: list[tuple[str, str]] = []
    payload = await client.chat([], None, tenant="t", on_delta=lambda k, t: heard.append((k, t)))
    await client.aclose()
    assert heard == [("reasoning", "checking "), ("text", "Let me "), ("text", "look.")]
    message = payload["choices"][0]["message"]
    assert message["content"] == "Let me look."
    assert message["tool_calls"][0]["function"] == {
        "name": "app_status",
        "arguments": '{"app":"x"}',
    }
    assert payload["choices"][0]["finish_reason"] == "tool_calls"


@respx.mock
async def test_a_gateway_that_ignores_stream_true_is_read_as_json():
    respx.post(f"{GATEWAY}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_answer("plain"))
    )
    client = GatewayClient(GATEWAY, default_model="local/default", stream=True)
    payload = await client.chat([], None, tenant="t", on_delta=lambda k, t: None)
    await client.aclose()
    assert payload["choices"][0]["message"]["content"] == "plain"


@respx.mock
async def test_a_stream_that_fails_before_any_token_is_asked_again_without_streaming():
    route = respx.post(f"{GATEWAY}/v1/chat/completions")
    route.side_effect = [
        httpx.Response(400, text="stream unsupported"),
        httpx.Response(200, json=_answer("ok")),
    ]
    client = GatewayClient(
        GATEWAY, default_model="local/default", stream=True, retry=RetryPolicy(attempts=1)
    )
    payload = await client.chat([], None, tenant="t", on_delta=lambda k, t: None)
    await client.aclose()
    assert payload["choices"][0]["message"]["content"] == "ok"
    sent = [json.loads(call.request.content) for call in route.calls]
    assert sent[0].get("stream") is True and "stream" not in sent[1]


@respx.mock
async def test_the_loop_streams_model_tokens_to_the_observer():
    respx.post(f"{GATEWAY}/v1/chat/completions").mock(
        return_value=httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=_sse(_delta(content="Checkout "), _delta(content="is fine.")),
        )
    )
    gateway = GatewayClient(GATEWAY, default_model="local/default", stream=True)
    emitter = AguiEmitter("t", "r")
    observer = AguiRunObserver(emitter)
    result = await run(gateway, FakeToolbox(), Session(observer=observer), "is checkout ok?")
    await gateway.aclose()
    deltas = [e["delta"] for e in emitter.sent if e["type"] == "TEXT_MESSAGE_CONTENT"]
    assert deltas == ["Checkout is fine."] or deltas == ["Checkout ", "is fine."]
    assert result.text == "Checkout is fine."


@pytest.mark.parametrize("streams", [True, False])
@respx.mock
async def test_a_run_without_an_observer_never_asks_the_gateway_to_stream(streams):
    route = respx.post(f"{GATEWAY}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_answer("fine"))
    )
    gateway = GatewayClient(GATEWAY, default_model="local/default", stream=streams)
    await run(gateway, FakeToolbox(), Session(), "ok?")
    await gateway.aclose()
    assert "stream" not in json.loads(route.calls[0].request.content)
