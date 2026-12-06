"""No MCP tool reply may be too large to cross the wire.

The streamable-HTTP transport carries a reply in ONE server-sent event, twice
over (structuredContent + the JSON text block), and the client's SSE parser
refuses an event over 1 MiB. Past that the reply is not cut — it is lost, as
"SSE stream ended without a response". On GCP (2026-12-06) `list_pods` for
`adhar-system` (482 pods) did exactly that, and the reconnect it triggered took
the runtime down (test_toolbox_ownership.py). These tests send a reply of that
size through a real server and the real client.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket

import uvicorn

from adhar_ai.clients.kube import set_kube_client
from adhar_ai.config import MCPConfig
from adhar_ai.mcp.common.bound import MAX_REPLY_BYTES, _size, bound_reply
from adhar_ai.mcp.server import build_app
from adhar_ai.runtime.toolbox import MCPToolbox


def _pod(i: int, phase: str = "Running") -> dict:
    return {
        "name": f"pod-{i}",
        "namespace": "adhar-system",
        "phase": phase,
        "ready": "1/1" if phase == "Running" else "0/1",
        "restarts": 0,
        "node": "worker-1",
        "containers": [{"name": "c", "image": "x" * 200}],
        # A real platform pod carries a dozen labels and annotations' worth of
        # text; 3 KiB each puts 500 pods well past the 1 MiB event limit.
        "labels": {f"label-{k}": "v" * 100 for k in range(30)},
    }


class _Kube:
    def __init__(self, pods: list[dict]) -> None:
        self.pods = pods

    def list_pods(self, namespace=None, label_selector=None):
        return [dict(p) for p in self.pods]

    def list_events(self, namespace=None, field_selector=None):
        return [{"reason": f"r{i}", "message": "m" * 2000} for i in range(1500)]


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.asynccontextmanager
async def _cluster_server():
    """The real cluster MCP app on a real port (started in the test's own task:
    as a pytest-asyncio fixture its requests ended without a response)."""
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(build_app(MCPConfig(domain="cluster")), port=port, log_level="warning")
    )
    task = asyncio.create_task(server.serve())
    for _ in range(100):
        if server.started:
            break
        await asyncio.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    await task


# --------------------------------------------------------------------------- #
# Through the wire
# --------------------------------------------------------------------------- #


async def test_a_namespace_of_500_fat_pods_arrives() -> None:
    pods = [_pod(i) for i in range(500)] + [_pod(999, phase="Pending")]
    set_kube_client(_Kube(pods))  # type: ignore[arg-type]
    async with _cluster_server() as url:
        toolbox = MCPToolbox({"cluster": url})
        await _five_hundred_pods(toolbox)


async def _five_hundred_pods(toolbox: MCPToolbox) -> None:
    try:
        await toolbox.connect()
        out = await toolbox.call("list_pods", {"namespace": "adhar-system", "limit": 1000})
        assert "error" not in out, out.get("error")
        assert out["total"] == 501
        assert out["truncated"] is True
        assert out["reply_truncated"]["pods"]["total"] == 501
        assert out["pods"][0]["name"] == "pod-999", "a cut must keep the unhealthy pod"
        assert toolbox.unhealthy == [], "a large answer must not cost the session"

        compact = await toolbox.call(
            "list_pods", {"namespace": "adhar-system", "compact": True, "limit": 1000}
        )
        assert "containers" not in compact["pods"][0]

        events = await toolbox.call("get_events", {"namespace": "adhar-system"})
        assert "error" not in events, events.get("error")
        assert events["total"] == 1500
        assert events["events"][0]["reason"] == "r1499", "the NEWEST events are kept"
    finally:
        await toolbox.aclose()
        set_kube_client(None)


async def test_the_default_limit_applies_without_asking() -> None:
    set_kube_client(_Kube([{**_pod(i), "labels": {}} for i in range(450)]))  # type: ignore[arg-type]
    async with _cluster_server() as url:
        toolbox = MCPToolbox({"cluster": url})
        try:
            await toolbox.connect()
            out = await toolbox.call("list_pods", {"namespace": "adhar-system"})
            assert out["count"] == 200 and out["total"] == 450 and out["truncated"] is True
        finally:
            await toolbox.aclose()
            set_kube_client(None)


# --------------------------------------------------------------------------- #
# The bound itself
# --------------------------------------------------------------------------- #


def test_a_small_reply_is_returned_untouched() -> None:
    reply = {"count": 1, "pods": [{"name": "a"}]}
    assert bound_reply(reply) is reply


def test_a_large_reply_is_cut_to_fit_and_says_so() -> None:
    reply = {"kind": "x", "data": {"result": [{"v": "y" * 1000} for _ in range(2000)]}}
    out = bound_reply(reply)
    assert _size(out) <= MAX_REPLY_BYTES
    assert out["reply_truncated"]["data.result"]["total"] == 2000
    assert 0 < out["reply_truncated"]["data.result"]["returned"] < 2000
    assert "Narrow the question" in out["hint"]
    assert len(reply["data"]["result"]) == 2000, "the caller's object is not mutated"


def test_a_reply_with_nothing_to_cut_becomes_an_error() -> None:
    out = bound_reply({"text": "z" * (MAX_REPLY_BYTES * 2)})
    assert "error" in out and _size(out) <= MAX_REPLY_BYTES
