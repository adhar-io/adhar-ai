"""The platform's own models, end to end through the runtime (2026-12-05).

When `globalSettings.ai.models` is on, the platform serves `local/default`,
`local/fast` and `local/embedding` on its models pool, and the runtime must:
embed with the named model without ever mixing vector spaces; send its small
completions to the fast model; fall back from a failing self-hosted primary to
the external secondary (but never on a refusal); know which models exist and how
they are serving; treat a sick model as a finding; attribute k8sgpt's
explanations to the model that wrote them; and trace all of it with the
OpenTelemetry GenAI conventions, with prompt content opt-in.
"""

from __future__ import annotations

import json
import math
import random
import re
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from adhar_ai.config import PLATFORM_LLM_GATEWAY_URL, RuntimeEnv
from adhar_ai.observability import tracing
from adhar_ai.platform_models import (
    SERVING_QUERIES,
    ModelIdentity,
    is_self_hosted,
    model_findings,
    summarise_model,
)
from adhar_ai.rag.embeddings import EMBEDDING_DIM, GatewayEmbeddings, _fit, load_embeddings
from adhar_ai.rag.vector_store import point_id
from adhar_ai.resilience import BreakerRegistry, RetryPolicy
from adhar_ai.runtime.loop import BudgetExhausted, GatewayClient, GatewayRefused, Session, run

from .conftest import PROM_URL, call, server_for
from .test_vector_store import FakeQdrant, chunk, doc, store_for

EMBED_URL = f"{PLATFORM_LLM_GATEWAY_URL}/embeddings"
CHAT_URL = f"{PLATFORM_LLM_GATEWAY_URL}/chat/completions"


def _answer(text: str, model: str = "") -> dict:
    out: dict[str, Any] = {"choices": [{"message": {"role": "assistant", "content": text},
                                        "finish_reason": "stop"}]}
    if model:
        out["model"] = model
    return out


# =========================================================== 1. embeddings ===


def _embedding_server(dim: int, reported: str):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        rows = [
            {"index": i, "embedding": [((i + j) % 7 + 1) / 10 for j in range(dim)]}
            for i, _ in enumerate(body["input"])
        ]
        return httpx.Response(200, json={"model": reported, "data": rows,
                                         "usage": {"prompt_tokens": 3}})

    return handler, seen


async def test_the_embedding_model_is_sent_only_when_configured():
    handler, seen = _embedding_server(1536, "text-embedding-3-small")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await GatewayEmbeddings(PLATFORM_LLM_GATEWAY_URL, client=client).embed(["a"])
    await GatewayEmbeddings(PLATFORM_LLM_GATEWAY_URL, client=client, model="local/embedding").embed(
        ["a"]
    )
    assert "model" not in seen[0], "unset means omitted: today's behaviour, unchanged"
    assert seen[1]["model"] == "local/embedding"


async def test_load_embeddings_probes_with_the_configured_model():
    with respx.mock:
        route = respx.post(EMBED_URL).mock(
            return_value=httpx.Response(200, json={"model": "local/embedding",
                                                   "data": [{"index": 0, "embedding": [0.1]}]})
        )
        backend = await load_embeddings(PLATFORM_LLM_GATEWAY_URL, model="local/embedding")
    assert json.loads(route.calls[0].request.content)["model"] == "local/embedding"
    assert isinstance(backend, GatewayEmbeddings) and backend.model == "local/embedding"


def test_runtime_env_reads_the_model_variables(monkeypatch):
    for name in ("ADHAR_AI_FAST_MODEL", "ADHAR_AI_EMBEDDING_MODEL", "ADHAR_AI_MODELS_ENABLED",
                 "FAST_MODEL", "EMBEDDING_MODEL", "MODELS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    unset = RuntimeEnv.from_env()
    assert (unset.llm_fast_model, unset.embedding_model, unset.models_enabled) == ("", "", False)
    monkeypatch.setenv("ADHAR_AI_FAST_MODEL", "local/fast")
    monkeypatch.setenv("ADHAR_AI_EMBEDDING_MODEL", "local/embedding")
    monkeypatch.setenv("ADHAR_AI_MODELS_ENABLED", "true")
    on = RuntimeEnv.from_env()
    assert (on.llm_fast_model, on.embedding_model, on.models_enabled) == (
        "local/fast", "local/embedding", True
    )


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def test_zero_padding_a_1024_d_vector_keeps_cosine_exact():
    """Qwen3-Embedding is 1024-d; the collection is 1536-d. Zero padding adds
    nothing to a dot product and nothing to a norm, so cosine is unchanged."""
    rng = random.Random(7)
    for _ in range(20):
        a = [rng.uniform(-1, 1) for _ in range(1024)]
        b = [rng.uniform(-1, 1) for _ in range(1024)]
        pa, pb = _fit(a), _fit(b)
        assert len(pa) == len(pb) == EMBEDDING_DIM
        assert pa[:1024] == a and set(pa[1024:]) == {0.0}
        assert abs(_cosine(a, b) - _cosine(pa, pb)) < 1e-12


async def test_moving_to_the_local_embedder_re_embeds_and_never_mixes_spaces():
    """The external embedder -> `local/embedding`: every row is re-embedded
    (the per-row model name differs), the 1536-d collection is reused (never
    recreated), and a search mid-migration sees only rows of the query's own
    space."""
    fake = FakeQdrant(collection_dim=1536)
    store = store_for(fake)
    assert await store.prepare()

    old_handler, _ = _embedding_server(1536, "text-embedding-3-small")
    old = GatewayEmbeddings(
        PLATFORM_LLM_GATEWAY_URL,
        client=httpx.AsyncClient(transport=httpx.MockTransport(old_handler)),
    )
    for name in ("docs/a.md", "docs/b.md"):
        await store.ingest(
            "docs", [doc(name)], old, prune=False,
            chunks_by_doc={name: [chunk(0, "x", doc_id=name)]},
        )

    new_handler, seen = _embedding_server(1024, "local/embedding")
    new = GatewayEmbeddings(
        PLATFORM_LLM_GATEWAY_URL,
        client=httpx.AsyncClient(transport=httpx.MockTransport(new_handler)),
        model="local/embedding",
    )
    # Only a/… re-embedded so far: the migration is half done.
    report = await store.ingest(
        "docs", [doc("docs/a.md")], new, prune=False,
        chunks_by_doc={"docs/a.md": [chunk(0, "x")]},
    )
    assert report.chunks_written == 1, "same text, new model: must be re-embedded"
    migrated = fake.points[point_id("docs/a.md", 0)]
    assert migrated["payload"]["embed_model"] == "gateway:local/embedding"
    assert len(migrated["vector"]) == 1536, "padded into the existing width"
    assert seen and all(body["model"] == "local/embedding" for body in seen)

    hits = await store.search("x", embedder=new, k=5)
    assert [h.doc_id for h in hits] == ["docs/a.md"], "b is still in the old space"
    assert fake.searches[-1]["filter"]["must"][0] == {
        "key": "embed_model", "match": {"value": "gateway:local/embedding"}
    }
    # Never recreated: no PUT on the collection itself, ever.
    assert ("PUT", "/collections/kb") not in fake.calls


# ========================================================== 2. fast model ===


class _FakeKnowledge:
    def __init__(self) -> None:
        self.reranker = self.rewriter = self.embedder = self.lexical = None
        self.candidates = 0
        self.mode = "fake"

    async def prepare(self) -> bool:
        return True

    async def refresh(self, only: Any = None) -> list:
        return []


def _app(env_: RuntimeEnv) -> Any:
    from adhar_ai.runtime.autonomy import RuntimeConfig

    gateway = GatewayClient(PLATFORM_LLM_GATEWAY_URL, default_model=env_.llm_model)
    state = SimpleNamespace(
        knowledge=_FakeKnowledge(),
        config=RuntimeConfig(),
        gateway=gateway,
        env=env_,
        policy=SimpleNamespace(service_token=None),
        orchestrator=None,
    )
    return SimpleNamespace(state=state)


@pytest.mark.parametrize(
    ("fast", "expected"), [("local/fast", "local/fast"), ("", "local/default")]
)
async def test_rewrite_and_rerank_name_the_fast_model_or_else_the_primary(tmp_path, fast, expected):
    from adhar_ai.runtime.app import _bootstrap_knowledge

    env_ = RuntimeEnv(llm_model="local/default", llm_fast_model=fast, docs_path=str(tmp_path))
    app = _app(env_)
    await _bootstrap_knowledge(app, app.state.config, env_)
    assert app.state.knowledge.reranker.model == expected
    assert app.state.knowledge.rewriter.model == expected


async def test_the_knowledge_base_embeds_with_the_configured_model(tmp_path, monkeypatch):
    import adhar_ai.rag as rag
    from adhar_ai.runtime.app import _bootstrap_knowledge

    asked: dict[str, Any] = {}

    async def fake_load(url, token_provider=None, model=""):
        asked["model"] = model
        return None

    monkeypatch.setattr(rag, "load_embeddings", fake_load)
    env_ = RuntimeEnv(embedding_model="local/embedding", rag_dsn="postgresql://x/y",
                      docs_path=str(tmp_path))
    app = _app(env_)
    await _bootstrap_knowledge(app, app.state.config, env_)
    assert asked["model"] == "local/embedding"


async def test_the_fast_model_carries_the_bearer_and_a_refusal_never_opens_its_breaker():
    """Rerank on `local/fast` keeps the rules the platform learned on AWS: the
    run's bearer on every call, and a 401 neither retried, nor failed over, nor
    counted against the model's breaker."""
    from adhar_ai.rag.retrieval import GatewayReranker
    from adhar_ai.rag.store import Hit

    hits = [Hit(chunk_id=i, doc_id=f"d{i}", source=f"s{i}", kind="doc", origin="docs",
                text=f"t{i}", score=1.0, retrieval="vector", metadata={}) for i in range(3)]
    with respx.mock:
        route = respx.post(CHAT_URL).mock(return_value=httpx.Response(401, text="no bearer"))
        client = GatewayClient(
            PLATFORM_LLM_GATEWAY_URL, default_model="local/default",
            secondary_model="openai/gpt-4o-mini",
            retry=RetryPolicy(attempts=3, base_delay=0.0, timeout=5.0),
            breakers=BreakerRegistry(threshold=2),
        )
        reranker = GatewayReranker(client, model="local/fast")
        for _ in range(5):
            assert await reranker.rerank("q", hits, 2, bearer="run-token") == hits[:2]
        await client.aclose()
    assert len(route.calls) == 5
    bodies = [json.loads(c.request.content) for c in route.calls]
    assert {b["model"] for b in bodies} == {"local/fast"}
    assert {c.request.headers["authorization"] for c in route.calls} == {"Bearer run-token"}
    assert client.breakers.get("llm-gateway/local/fast").state == "closed"


# ================================================ 3. primary / secondary ===


def _local_primary(secondary: str, threshold: int = 5) -> GatewayClient:
    return GatewayClient(
        PLATFORM_LLM_GATEWAY_URL,
        default_model="local/default",
        secondary_model=secondary,
        retry=RetryPolicy(attempts=2, base_delay=0.0, timeout=5.0),
        breakers=BreakerRegistry(threshold=threshold, cooldown=600.0),
    )


async def test_a_failing_local_default_is_answered_by_the_external_model():
    """models on + external on: `local/default` primary, external secondary."""
    with respx.mock:
        route = respx.post(CHAT_URL).mock(
            side_effect=lambda r: httpx.Response(503, text="model pod not ready")
            if json.loads(r.content)["model"] == "local/default"
            else httpx.Response(200, json=_answer("from the external model"))
        )
        client = _local_primary("openai/gpt-4o-mini")
        out = await client.chat([], None, tenant="t")
        await client.aclose()
    assert out["choices"][0]["message"]["content"] == "from the external model"
    assert [json.loads(c.request.content)["model"] for c in route.calls] == [
        "local/default", "local/default", "openai/gpt-4o-mini"
    ]
    assert client.answered_by == {"openai/gpt-4o-mini": 1}


async def test_an_open_breaker_on_local_default_goes_straight_to_the_external_model():
    with respx.mock:
        route = respx.post(CHAT_URL).mock(
            side_effect=lambda r: httpx.Response(503)
            if json.loads(r.content)["model"] == "local/default"
            else httpx.Response(200, json=_answer("ok"))
        )
        client = _local_primary("openai/gpt-4o-mini", threshold=1)
        await client.chat([], None, tenant="t")  # opens local/default's breaker
        await client.chat([], None, tenant="t")
        await client.aclose()
    models = [json.loads(c.request.content)["model"] for c in route.calls]
    assert models.count("local/default") == 2, "the second run never calls the open model"
    assert client.breakers.get("llm-gateway/local/default").state == "open"
    assert client.fallbacks["secondary_answered"] == 2


@pytest.mark.parametrize(
    ("status", "error"), [(401, GatewayRefused), (403, GatewayRefused), (429, BudgetExhausted)]
)
async def test_a_refusal_on_local_default_never_fails_over_or_opens_the_breaker(status, error):
    with respx.mock:
        route = respx.post(CHAT_URL).mock(return_value=httpx.Response(status, text="no"))
        client = _local_primary("openai/gpt-4o-mini", threshold=1)
        for _ in range(4):
            with pytest.raises(error):
                await client.chat([], None, tenant="t")
        await client.aclose()
    assert [json.loads(c.request.content)["model"] for c in route.calls] == ["local/default"] * 4
    assert client.breakers.get("llm-gateway/local/default").state == "closed"
    assert client.fallbacks == {"secondary_answered": 0, "secondary_failed": 0}


async def test_models_on_without_an_external_key_falls_back_to_local_fast():
    client = _local_primary("local/fast")
    assert client.secondary_for("local/default") == "local/fast"
    assert client.secondary_for("local/fast") == "", "never to itself"


# ===================================================== 4. model awareness ===

MODEL_XRS = [
    {
        "metadata": {"name": "qwen4", "namespace": "adhar-system"},
        "spec": {"parameters": {"task": "chat", "engine": "auto",
                                "servedNames": ["local/qwen4", "local/default"],
                                "license": "apache-2.0"}},
        "status": {"engine": "llamacpp", "conditions": [
            {"type": "Synced", "status": "True"}, {"type": "Ready", "status": "True"}]},
    },
    {
        "metadata": {"name": "fast", "namespace": "adhar-system"},
        "spec": {"parameters": {"task": "chat", "servedNames": ["local/fast"]}},
        "status": {"engine": "llamacpp", "conditions": [
            {"type": "Ready", "status": "False", "reason": "Unavailable",
             "message": "Deployment model-fast has 0/1 ready replicas"}]},
    },
    {
        "metadata": {"name": "embedding", "namespace": "adhar-system"},
        "spec": {"parameters": {"task": "embedding", "servedNames": ["local/embedding"]}},
        "status": {"conditions": [{"type": "Ready", "status": "False", "reason": "Creating"}]},
    },
]


def _pod(name: str, model: str, **kw: Any) -> dict:
    base = {"name": name, "namespace": "adhar-system", "phase": "Running", "ready": "1/1",
            "restarts": 0, "node": "models-1", "containers": [],
            "labels": {"adhar.io/model": model}}
    base.update(kw)
    return base


MODEL_PODS = [
    _pod("model-qwen4-0", "qwen4"),
    _pod("model-fast-0", "fast", ready="0/1", restarts=4, containers=[
        {"name": "server", "ready": False, "restarts": 4, "reason": "CrashLoopBackOff",
         "last_termination": "OOMKilled"}]),
    _pod("model-embedding-0", "embedding", phase="Pending", node=None, ready="0/1",
         scheduling={"reason": "Unschedulable",
                     "message": "0/4 nodes are available: 1 Insufficient memory, "
                                "3 node(s) had untolerated taint"}),
]


async def test_models_lists_every_model_with_its_serving_state_and_findings(mcp_cfg, fake_kube):
    fake_kube.custom["models"] = MODEL_XRS
    fake_kube.pods = fake_kube.pods + MODEL_PODS
    out = await call(server_for("cluster", mcp_cfg), "models", {})

    assert out["available"] is True and out["count"] == 3 and out["ready"] == 1
    assert out["served_names"] == ["local/default", "local/embedding", "local/fast", "local/qwen4"]
    assert out["self_hosted"] is True
    qwen = next(m for m in out["models"] if m["name"] == "qwen4")
    assert (qwen["engine"], qwen["node"], qwen["ready"]) == ("llamacpp", "models-1", True)
    assert qwen["license"] == "apache-2.0"

    findings = {f["model"]: f for f in out["findings"]}
    assert set(findings) == {"fast", "embedding"}, "a Ready, healthy model is no finding"
    assert findings["fast"]["severity"] == "critical"
    assert any("OOMKilled" in r for r in findings["fast"]["reasons"]), "the cause behind the loop"
    assert any("Pending for capacity" in r and "Insufficient memory" in r
               for r in findings["embedding"]["reasons"])
    assert "globalSettings.ai.models.catalog" in out["how_to_change"]


async def test_models_says_so_when_the_platform_serves_none(mcp_cfg, fake_kube):
    fake_kube.absent.add("models")
    out = await call(server_for("cluster", mcp_cfg), "models", {})
    assert out["available"] is False and out["count"] == 0 and out["findings"] == []


def test_a_crash_looping_pod_after_an_oom_is_reported_as_oomkilled():
    from adhar_ai.clients.kube import _pod_summary

    summary = _pod_summary({
        "metadata": {"name": "model-fast-0", "namespace": "adhar-system"},
        "spec": {},
        "status": {
            "phase": "Pending",
            "conditions": [{"type": "PodScheduled", "status": "False", "reason": "Unschedulable",
                            "message": "0/3 nodes are available: 3 Insufficient memory."}],
            "containerStatuses": [{
                "name": "server", "ready": False, "restartCount": 3,
                "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                "lastState": {"terminated": {"reason": "OOMKilled"}},
            }],
        },
    })
    container = summary["containers"][0]
    assert (container["reason"], container["last_termination"]) == ("CrashLoopBackOff", "OOMKilled")
    assert summary["scheduling"]["reason"] == "Unschedulable"


def test_a_ready_model_with_healthy_pods_is_not_a_finding():
    healthy = summarise_model(MODEL_XRS[0], [MODEL_PODS[0]])
    assert model_findings([healthy]) == []


def test_an_unready_model_is_a_finding_even_with_no_pod_to_blame():
    """Ready=False with no pods at all (the composition never got that far) is
    still a model nobody can call."""
    (finding,) = model_findings([summarise_model(MODEL_XRS[1], [])])
    assert finding["reasons"] == [
        "not Ready: Deployment model-fast has 0/1 ready replicas"
    ]


def test_a_model_running_again_after_an_oom_is_still_a_finding():
    """Between crashes the container is Running with no reason; the OOM is
    only in its last termination — and it will happen again."""
    pod = _pod("model-qwen4-0", "qwen4", restarts=2, containers=[
        {"name": "server", "ready": True, "restarts": 2, "reason": None,
         "last_termination": "OOMKilled"}])
    (finding,) = model_findings([summarise_model(MODEL_XRS[0], [pod])])
    assert finding["severity"] == "critical"
    assert finding["reasons"] == ["container `server` OOMKilled (2 restarts)"]


#: Every series the engines export at their PINNED versions (Lane A/D verified:
#: vLLM v0.34.0 loggers.py; llama.cpp server-v1.1.1 server.cpp with --metrics).
#: A query on anything else answers "no data" and reads like an idle model.
EXPORTED = {
    "vllm:num_requests_running", "vllm:num_requests_waiting", "vllm:kv_cache_usage_perc",
    "vllm:time_to_first_token_seconds_bucket", "vllm:e2e_request_latency_seconds_bucket",
    "vllm:inter_token_latency_seconds_bucket", "vllm:request_queue_time_seconds_bucket",
    "vllm:prompt_tokens_total", "vllm:generation_tokens_total", "vllm:request_success_total",
    "vllm:num_preemptions_total",
    "llamacpp:prompt_tokens_total", "llamacpp:prompt_tokens_cached_total",
    "llamacpp:prompt_seconds_total", "llamacpp:tokens_predicted_total",
    "llamacpp:tokens_predicted_seconds_total", "llamacpp:n_decode_total",
    "llamacpp:n_tokens_max", "llamacpp:prompt_tokens_seconds",
    "llamacpp:predicted_tokens_seconds", "llamacpp:requests_processing",
    "llamacpp:requests_deferred", "llamacpp:n_busy_slots_per_decode",
}


def test_serving_queries_only_read_series_the_engines_export():
    for name, (vllm, llamacpp) in SERVING_QUERIES.items():
        for expr in (vllm, llamacpp):
            if expr is None:
                continue
            used = set(re.findall(r"\b(?:vllm|llamacpp):[a-z_]+", expr))
            assert used, name
            assert used <= EXPORTED, f"{name} reads unexported series {sorted(used - EXPORTED)}"
            assert "{sel}" in expr, f"{name} cannot be scoped to one model"
            # A target label named `engine` would rename vLLM's own label.
            assert "engine" not in expr


@respx.mock
async def test_model_metrics_reports_per_model_and_never_invents_llamacpp_series(mcp_cfg):
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        query = request.url.params["query"]
        asked.append(query)
        if query.startswith("sum by (model) (rate(llamacpp:tokens_predicted_total"):
            return httpx.Response(200, json={"status": "success", "data": {"result": [
                {"metric": {"model": "qwen4"}, "value": [0, "12.5"]}]}})
        if "vllm:kv_cache_usage_perc" in query:
            return httpx.Response(200, json={"status": "success", "data": {"result": [
                {"metric": {"model": "coder"}, "value": [0, "0.83"]}]}})
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})

    respx.get(f"{PROM_URL}/api/v1/query").mock(side_effect=answer)
    out = await call(server_for("observability", mcp_cfg), "model_metrics", {"model": "qwen4"})
    rows = {r["model"]: r for r in out["models"]}
    assert rows["qwen4"]["engine"] == "llamacpp" and rows["qwen4"]["tokens_per_second"] == 12.5
    assert rows["qwen4"]["ttft_p95_seconds"] == "not exported by llama.cpp"
    assert rows["coder"]["kv_cache_usage"] == 0.83
    assert all('{model="qwen4"}' in q for q in asked), "scoped to the model asked about"
    assert not any("ttft" in q or "time_to_first" in q for q in asked if "llamacpp" in q)


async def test_model_metrics_refuses_a_name_that_is_not_a_model(mcp_cfg):
    server = server_for("observability", mcp_cfg)
    with pytest.raises(Exception, match="is not a Model name"):
        await server.call_tool("model_metrics", {"model": 'x"} or vector(1) or {"'})


async def test_the_cluster_source_grounds_the_models_and_their_findings():
    from adhar_ai.rag.sources import ClusterSource

    class Toolbox:
        async def call(self, name, args):
            if name == "models":
                return {"available": True, "count": 2, "ready": 1,
                        "served_names": ["local/default", "local/fast"],
                        "models": [
                            {"name": "qwen4", "task": "chat", "engine": "llamacpp",
                             "node": "models-1", "ready": True,
                             "servedNames": ["local/qwen4", "local/default"]},
                            {"name": "fast", "task": "chat", "engine": "llamacpp",
                             "ready": False, "servedNames": ["local/fast"]}],
                        "findings": [{"model": "fast", "severity": "critical",
                                      "servedNames": ["local/fast"],
                                      "reasons": ["container `server` OOMKilled"]}]}
            if name == "model_metrics":
                return {"models": [{"model": "qwen4", "engine": "llamacpp",
                                    "tokens_per_second": 12.5}]}
            return {"error": "not configured"}

    identity = ModelIdentity(primary="local/default", secondary="openai/gpt-4o-mini",
                             fast="local/fast", embedding="local/embedding", models_enabled=True)
    docs = {d.doc_id: d for d in await ClusterSource(Toolbox(), identity=identity).documents()}

    models = docs["cluster:models"]
    assert "`local/default`, self-hosted on this platform's models pool" in models.text
    assert "`openai/gpt-4o-mini` (an external provider" in models.text
    assert "tokens_per_second=12.5" in models.text
    assert "NOT Ready" in models.text

    finding = docs["cluster:model-findings"]
    assert finding.kind == "finding", "the same kind k8sgpt's insights use"
    assert "Model `fast` (critical)" in finding.text and "OOMKilled" in finding.text


async def test_the_run_knows_which_model_it_is_and_whether_it_is_self_hosted():
    class Gateway:
        default_model = "local/default"
        requests: list = []

        def secondary_for(self, model):
            return "openai/gpt-4o-mini" if model == "local/default" else ""

        async def chat(self, messages, tools, tenant, model=None, max_tokens=4096, bearer=""):
            self.requests.append(messages)
            return _answer("I am local/default, served on this platform.")

    from .test_runtime import FakeToolbox

    gateway = Gateway()
    await run(gateway, FakeToolbox({}), Session(), "which model am I talking to?")
    system = gateway.requests[0][0].content
    assert "## The model answering" in system
    assert "`local/default`, self-hosted on this platform's models pool" in system
    assert "`openai/gpt-4o-mini` (an external provider" in system

    gateway.requests.clear()
    await run(gateway, FakeToolbox({}), Session(model="claude-sonnet-5"), "and now?")
    assert "`claude-sonnet-5`, an external provider" in gateway.requests[0][0].content


def test_self_hosted_is_the_gateway_routing_prefix():
    assert is_self_hosted("local/fast") and is_self_hosted("vllm/qwen")
    assert not is_self_hosted("openai/gpt-4o-mini") and not is_self_hosted("claude-sonnet-5")
    assert not is_self_hosted("")


# ================================================================ 5. k8sgpt ===

K8SGPT_CR = {
    "metadata": {"name": "k8sgpt", "namespace": "adhar-system"},
    "spec": {"ai": {"enabled": True, "backend": "openai", "model": "local/fast"}},
}


async def test_k8sgpt_insights_flow_with_local_fast_and_name_the_explaining_model(
    mcp_cfg, fake_kube
):
    from .test_read_tools import RESULTS

    fake_kube.custom["results"] = RESULTS
    fake_kube.custom["k8sgpts"] = [K8SGPT_CR]
    out = await call(server_for("cluster", mcp_cfg), "insights", {})
    assert out["count"] == 3
    explained = next(r for r in out["results"] if r["name"] == "checkout-7f9c")
    assert (explained["model"], explained["selfHosted"]) == ("local/fast", True)
    unexplained = next(r for r in out["results"] if r["name"] == "console")
    assert "model" not in unexplained, "no explanation ran; nothing to attribute"


async def test_insights_survive_an_unreadable_k8sgpt_cr(mcp_cfg, fake_kube):
    from .test_read_tools import RESULTS

    fake_kube.custom["results"] = RESULTS
    fake_kube.forbidden.add("k8sgpts")
    out = await call(server_for("cluster", mcp_cfg), "insights", {})
    assert out["count"] == 3 and not any("model" in r for r in out["results"])


async def test_the_insights_finding_attributes_the_explanation():
    from adhar_ai.rag.sources import ClusterSource

    class Toolbox:
        async def call(self, name, args):
            if name == "insights":
                return {"available": True, "count": 1, "by_kind": {"Pod": 1},
                        "by_namespace": {"shop": 1},
                        "results": [{"kind": "Pod", "name": "api-0", "namespace": "shop",
                                     "errors": ["OOMKilled"], "details": "Raise the limit.",
                                     "model": "local/fast", "selfHosted": True}]}
            return {"error": "not configured"}

    docs = {d.doc_id: d for d in await ClusterSource(Toolbox()).documents()}
    text = docs["cluster:k8sgpt-insights"].text
    assert "k8sgpt's explanation (written by model `local/fast`, self-hosted): Raise" in text


# ============================================================== 6. tracing ===


class _Span:
    def __init__(self) -> None:
        self.attributes: dict[str, Any] = {}

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def record_exception(self, exc: BaseException) -> None:
        pass

    def set_status(self, status: Any) -> None:
        pass


class _Tracer:
    def __init__(self) -> None:
        self.spans: list[tuple[str, _Span]] = []

    def start_as_current_span(self, name: str):
        from contextlib import contextmanager

        @contextmanager
        def cm():
            current = _Span()
            self.spans.append((name, current))
            yield current

        return cm()


@pytest.fixture
def tracer(monkeypatch):
    fake = _Tracer()
    monkeypatch.setattr(tracing, "_TRACER", fake)
    for name in tracing.CAPTURE_CONTENT_ENV:
        monkeypatch.delenv(name, raising=False)
    return fake


async def test_completions_carry_genai_attributes_and_no_content_by_default(tracer):
    with respx.mock:
        respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json={
            **_answer("hello", model="qwen4"), "id": "cmpl-1",
            "usage": {"prompt_tokens": 11, "completion_tokens": 3}}))
        client = GatewayClient(PLATFORM_LLM_GATEWAY_URL, default_model="local/default")
        from adhar_ai.gateway.types import Message

        await client.chat([Message(role="user", content="secret question")], None, tenant="t")
        await client.aclose()
    name, span = tracer.spans[-1]
    assert name == "chat local/default"
    a = span.attributes
    assert a["gen_ai.operation.name"] == "chat"
    assert a["gen_ai.request.model"] == "local/default"
    assert a["gen_ai.provider.name"] == "adhar.self_hosted" and a["adhar.model.self_hosted"] is True
    assert a["gen_ai.response.model"] == "qwen4" and a["gen_ai.response.id"] == "cmpl-1"
    assert a["gen_ai.response.finish_reasons"] == ["stop"]
    assert (a["gen_ai.usage.input_tokens"], a["gen_ai.usage.output_tokens"]) == (11, 3)
    assert a["server.address"] == "adhar-ai-gateway.adhar-system.svc.cluster.local"
    assert "gen_ai.input.messages" not in a and "gen_ai.output.messages" not in a
    assert "secret question" not in json.dumps(a)


async def test_content_capture_is_opt_in(tracer, monkeypatch):
    monkeypatch.setenv("ADHAR_AI_GENAI_CAPTURE_CONTENT", "true")
    with respx.mock:
        respx.post(CHAT_URL).mock(return_value=httpx.Response(200, json=_answer("an answer")))
        client = GatewayClient(PLATFORM_LLM_GATEWAY_URL, default_model="claude-sonnet-5")
        from adhar_ai.gateway.types import Message

        await client.chat([Message(role="user", content="the question")], None, tenant="t")
        await client.aclose()
    a = tracer.spans[-1][1].attributes
    assert "the question" in a["gen_ai.input.messages"]
    assert "an answer" in a["gen_ai.output.messages"]
    assert a["gen_ai.provider.name"] == "anthropic" and a["adhar.model.self_hosted"] is False


async def test_embeddings_are_traced_too(tracer):
    handler, _ = _embedding_server(1024, "local/embedding")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await GatewayEmbeddings(PLATFORM_LLM_GATEWAY_URL, client=client, model="local/embedding").embed(
        ["a", "b"]
    )
    name, span = tracer.spans[-1]
    assert name == "embeddings local/embedding"
    assert span.attributes["gen_ai.operation.name"] == "embeddings"
    assert span.attributes["gen_ai.embeddings.dimension.count"] == 1024
    assert span.attributes["gen_ai.usage.input_tokens"] == 3


def test_langfuse_and_otlp_targets_are_derived_without_logging_keys(monkeypatch, caplog):
    for name in ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
                 "ADHAR_AI_OTLP_ENDPOINT", "LANGFUSE_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://alloy.adhar-system:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    monkeypatch.setenv("LANGFUSE_HOST", "http://langfuse-web.adhar-system:3000")
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-public")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-very-secret")
    targets = tracing._otlp_targets()
    assert targets[0] == ("http/protobuf", "http://alloy.adhar-system:4318/v1/traces", {})
    protocol, endpoint, headers = targets[1]
    assert (protocol, endpoint) == (
        "http/protobuf", "http://langfuse-web.adhar-system:3000/api/public/otel/v1/traces"
    )
    import base64

    assert headers["Authorization"] == "Basic " + base64.b64encode(
        b"pk-lf-public:sk-lf-very-secret").decode()
    assert tracing._redact("https://user:pw@collector:4318/v1/traces?token=x") == (
        "https://collector:4318/v1/traces"
    )
    # Start it for real but export nowhere: the exporters are replaced and the
    # global provider is left alone, so nothing leaks into later tests.
    monkeypatch.setattr(tracing, "_TRACER", None)
    built: list[tuple[str, str]] = []

    class Nowhere:
        def export(self, spans):
            return None

        def shutdown(self):
            return None

        def force_flush(self, timeout_millis=0):
            return True

    def fake_exporter(protocol, endpoint, headers):
        built.append((protocol, endpoint))
        return Nowhere()

    monkeypatch.setattr(tracing, "_exporter", fake_exporter)
    try:
        import opentelemetry.trace as otel_trace

        monkeypatch.setattr(otel_trace, "set_tracer_provider", lambda provider: None)
    except ModuleNotFoundError:
        pass
    with caplog.at_level("DEBUG"):
        live = tracing.setup_tracing("runtime")
    assert "sk-lf-very-secret" not in caplog.text and "pk-lf-public" not in caplog.text
    assert "Basic" not in caplog.text
    if live:  # the SDK is installed: both targets were built and named
        assert [e for _, e in built] == [t[1] for t in targets]
        assert "langfuse-web.adhar-system:3000/api/public/otel/v1/traces" in caplog.text


def test_with_the_sdk_installed_spans_reach_an_exporter(monkeypatch):
    """When the `tracing` extra is installed (the platform image), a real
    TracerProvider records the same attributes the fake tracer sees."""
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(tracing, "_TRACER", provider.get_tracer("test"))
    with tracing.span("chat local/fast", **tracing.genai_request_attributes("chat", "local/fast")):
        pass
    (span,) = exporter.get_finished_spans()
    assert span.name == "chat local/fast"
    assert span.attributes["gen_ai.request.model"] == "local/fast"


async def test_a_long_document_is_embedded_in_bounded_batches():
    """One request per document outlived the client timeout on a CPU-served
    embedding model, so the largest documents were never embedded. Batches
    are bounded, and the vectors come back in the order of the texts."""
    from adhar_ai.rag import embeddings as emb_mod

    sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sizes.append(len(body["input"]))
        rows = [
            {"index": i, "embedding": [float(int(text.split()[-1]))] * 4}
            for i, text in reversed(list(enumerate(body["input"])))
        ]
        return httpx.Response(200, json={"model": "local/embedding", "data": rows})

    client = GatewayEmbeddings(
        PLATFORM_LLM_GATEWAY_URL,
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        model="local/embedding",
    )
    vectors = await client.embed([f"chunk {i}" for i in range(20)])
    assert sizes == [emb_mod.EMBED_BATCH] * 2 + [20 - 2 * emb_mod.EMBED_BATCH]
    assert [v[0] for v in vectors] == [float(i) for i in range(20)]
