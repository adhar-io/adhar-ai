"""The platform's own models (ai/adhar-models), as the runtime sees them.

Three questions an operator asks the assistant, and one it must answer about
itself:

* **Which models does this platform serve, and are they up?** A `Model` XR
  (`models.platform.adhar.io`, Crossplane v2, namespaced) per model, served on
  the models node pool by vLLM (GPU) or llama.cpp (CPU) behind the AI gateway
  under `local/*` names. `summarise_model` turns one XR plus its pods into the
  facts that matter; `model_findings` turns an unhealthy one into a finding.
* **How are they serving?** `SERVING_QUERIES` — PromQL over the metric names the
  engines ACTUALLY export at the pinned versions (vLLM v0.34.0 `vllm:*`,
  llama.cpp `llamacpp:*`, scraped with the target labels `model` = the XR name
  and `node`). llama.cpp exports no time-to-first-token histogram and no KV
  cache gauge, so those are vLLM-only and the answer says "not exported" for a
  llama.cpp model rather than querying a series that does not exist.
* **Which model am I talking to, and is it self-hosted?** `ModelIdentity`, from
  the runtime's own configuration. A `local/*` (or `vllm/*`) name is served
  inside the cluster; anything else leaves it through the gateway to a hosted
  provider.

Deploying or removing a model is a GitOps change and never an action of this
runtime: platform models come from `globalSettings.ai.models.catalog` in the
platform configuration (rendered into ai/adhar-models at `adhar up`/`adhar
upgrade`), so a pull request editing the rendered `models.yaml` would be
overwritten by the next upgrade. `CHANGE_HOW` says that, so the assistant
proposes the configuration change instead of inventing an apply path.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

MODEL_GROUP = "platform.adhar.io"
MODEL_VERSION = "v1alpha1"
MODEL_PLURAL = "models"
#: The pod label every composed object of a Model carries (contract).
MODEL_LABEL = "adhar.io/model"
#: Prefixes the AI gateway routes to self-hosted serving.
SELF_HOSTED_PREFIXES = ("local/", "vllm/")

CHANGE_HOW = (
    "Models are changed through GitOps, never applied by the assistant. Platform "
    "models come from `globalSettings.ai.models.catalog` in the platform configuration "
    "(`adhar ai models add|remove`, then `adhar upgrade`); the rendered "
    "`ai/adhar-models/manifests/models.yaml` is regenerated on every upgrade, so a pull "
    "request editing it would be overwritten. A team's own model is a `Model` XR in its "
    "overlay, proposed as a pull request with `propose_xr` (kind `Model`)."
)

#: Container reasons that make a model pod a finding.
_BAD_REASONS = {
    "OOMKilled": "critical",
    "CrashLoopBackOff": "critical",
    "Error": "warning",
    "ImagePullBackOff": "warning",
    "ErrImagePull": "warning",
    "CreateContainerConfigError": "warning",
}
#: Scheduler phrases that mean "the pool has no room", not "misconfigured".
_CAPACITY_HINTS = (
    "insufficient",
    "didn't match",
    "untolerated taint",
    "exceed max volume count",
    "too many pods",
)


def is_self_hosted(model: str | None) -> bool:
    """Whether a model name is served inside this cluster."""
    return bool(model) and str(model).startswith(SELF_HOSTED_PREFIXES)


def provider_for(model: str | None) -> str:
    """The GenAI `provider.name` for a model the gateway routes by name.

    Mirrors agentgateway's routing (ai/agentgateway llm-routes.yaml): `local/*`
    and `vllm/*` are the platform's own serving, `claude-*` Anthropic,
    `gpt-*`/`o<digit>*`/`text-embedding-*` OpenAI. Anything else (an
    OpenRouter `vendor/model` name, say) is reported as the gateway.
    """
    name = str(model or "")
    if is_self_hosted(name):
        return "adhar.self_hosted"
    if name.startswith("claude"):
        return "anthropic"
    if name.startswith(("gpt-", "text-embedding-")) or (
        len(name) > 1 and name[0] == "o" and name[1].isdigit()
    ):
        return "openai"
    return "adhar.gateway"


@dataclass(frozen=True, slots=True)
class ModelIdentity:
    """Which models THIS runtime names, from its own configuration."""

    primary: str = ""
    secondary: str = ""
    fast: str = ""
    embedding: str = ""
    models_enabled: bool = False

    @classmethod
    def from_env(cls, environment: Any) -> ModelIdentity:
        return cls(
            primary=str(getattr(environment, "llm_model", "") or ""),
            secondary=str(getattr(environment, "llm_secondary_model", "") or ""),
            fast=str(getattr(environment, "llm_fast_model", "") or ""),
            embedding=str(getattr(environment, "embedding_model", "") or ""),
            models_enabled=bool(getattr(environment, "models_enabled", False)),
        )

    def as_dict(self) -> dict[str, Any]:
        def one(name: str, empty: str) -> dict[str, Any]:
            if not name:
                return {"model": None, "note": empty}
            return {"model": name, "self_hosted": is_self_hosted(name)}

        return {
            "models_enabled": self.models_enabled,
            "primary": one(self.primary, "unset"),
            "secondary": one(self.secondary, "no fallback configured"),
            "fast": one(self.fast, "the primary answers rewrite and rerank"),
            "embedding": one(self.embedding, "the gateway's default embeddings route"),
        }

    def sentence(self) -> str:
        """One plain paragraph the model can repeat when asked what it runs on."""
        if not self.primary:
            return "No primary model is configured for this runtime."

        def where(name: str) -> str:
            return (
                "self-hosted on this platform's models pool"
                if is_self_hosted(name)
                else "an external provider reached through the platform's AI gateway"
            )

        parts = [f"Your answers come from `{self.primary}`, {where(self.primary)}."]
        if self.secondary:
            parts.append(
                f"If it fails, `{self.secondary}` ({where(self.secondary)}) answers instead."
            )
        if self.fast and self.fast != self.primary:
            parts.append(f"Search query rewriting and reranking use `{self.fast}`.")
        if self.embedding:
            parts.append(f"Knowledge-base embeddings come from `{self.embedding}`.")
        return " ".join(parts)


# --------------------------------------------------------------------------- #
# Model XRs
# --------------------------------------------------------------------------- #


def _conditions(obj: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for c in (obj.get("status") or {}).get("conditions") or []:
        if isinstance(c, dict) and c.get("type"):
            out.append(
                {
                    k: c.get(k)
                    for k in ("type", "status", "reason", "message", "lastTransitionTime")
                    if c.get(k) not in (None, "")
                }
            )
    return out


def _pod_problem(pod: dict[str, Any]) -> tuple[str, str] | None:
    """`(severity, what)` for a model pod in trouble, or None."""
    for c in pod.get("containers") or []:
        now, last = c.get("reason"), c.get("last_termination")
        if now in _BAD_REASONS or last in _BAD_REASONS:
            # The PREVIOUS exit is the cause a crash loop hides: a model that
            # does not fit its memory limit reads `CrashLoopBackOff` now and
            # `OOMKilled` only in lastState.
            what = now if now in _BAD_REASONS else last
            notes = [f"last exit {last}"] if last and last != what else []
            if c.get("restarts"):
                notes.append(f"{c.get('restarts')} restarts")
            tail = f" ({', '.join(notes)})" if notes else ""
            severity = "critical" if "OOMKilled" in (now, last) else _BAD_REASONS[str(what)]
            return severity, f"container `{c.get('name')}` {what}{tail}"
    if pod.get("phase") == "Pending":
        scheduling = pod.get("scheduling") or {}
        message = str(scheduling.get("message") or "")
        if scheduling.get("reason") == "Unschedulable" or any(
            h in message.lower() for h in _CAPACITY_HINTS
        ):
            return "critical", f"Pending for capacity: {message or 'unschedulable'}"
        return "warning", "Pending" + (f": {message}" if message else "")
    return None


def summarise_model(obj: dict[str, Any], pods: list[dict[str, Any]]) -> dict[str, Any]:
    """One Model XR and its serving pods, as the facts a person asks about."""
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    params: dict[str, Any] = (
        spec["parameters"] if isinstance(spec.get("parameters"), dict) else spec
    )
    status = obj.get("status") or {}
    conditions = _conditions(obj)
    by_type = {c["type"]: c for c in conditions}
    ready = by_type.get("Ready", {}).get("status")
    nodes = sorted({str(p.get("node")) for p in pods if p.get("node")})
    problems = []
    for p in pods:
        found = _pod_problem(p)
        if found is not None:
            problems.append({"pod": p.get("name"), "severity": found[0], "problem": found[1]})
    return {
        "name": meta.get("name"),
        "namespace": meta.get("namespace"),
        "task": params.get("task"),
        "servedNames": list(params.get("servedNames") or []),
        "engine": status.get("engine") or params.get("engine"),
        "license": params.get("license")
        or (meta.get("annotations") or {}).get("adhar.io/license"),
        "node": status.get("node") or status.get("nodeName") or (nodes[0] if nodes else None),
        "nodes": nodes,
        "ready": ready == "True" if ready is not None else None,
        "synced": (by_type.get("Synced", {}).get("status") == "True")
        if "Synced" in by_type
        else None,
        "conditions": conditions,
        "pods": [
            {
                "name": p.get("name"),
                "phase": p.get("phase"),
                "ready": p.get("ready"),
                "node": p.get("node"),
                "restarts": p.get("restarts"),
            }
            for p in pods
        ],
        "problems": problems,
    }


def model_findings(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The models that are a FINDING: not Ready, or a pod OOMKilled, crash
    looping or Pending for capacity. One row per model, worst problem first."""
    out = []
    for m in models:
        problems = list(m.get("problems") or [])
        reasons = [p["problem"] for p in problems]
        severity = "critical" if any(p["severity"] == "critical" for p in problems) else ""
        if m.get("ready") is False:
            ready: dict[str, Any] = next(
                (c for c in m.get("conditions") or [] if c.get("type") == "Ready"), {}
            )
            why = ready.get("message") or ready.get("reason") or "Ready=False"
            reasons.insert(0, f"not Ready: {why}")
            severity = severity or "warning"
        if not reasons:
            continue
        out.append(
            {
                "model": m.get("name"),
                "namespace": m.get("namespace"),
                "servedNames": m.get("servedNames") or [],
                "engine": m.get("engine"),
                "severity": severity or "warning",
                "reasons": reasons,
            }
        )
    out.sort(key=lambda f: (f["severity"] != "critical", str(f["model"])))
    return out


# --------------------------------------------------------------------------- #
# Serving metrics
# --------------------------------------------------------------------------- #

#: name -> (vLLM PromQL, llama.cpp PromQL or None when the engine does not
#: export it). `{sel}` is the label matcher on the scrape target label `model`.
#: Every name was read from the engine at its pinned version (see the module
#: docstring); a series that is not exported would answer "no data" and read
#: like an idle model.
SERVING_QUERIES: dict[str, tuple[str, str | None]] = {
    "tokens_per_second": (
        "sum by (model) (rate(vllm:generation_tokens_total{sel}[5m]))",
        "sum by (model) (rate(llamacpp:tokens_predicted_total{sel}[5m]))",
    ),
    "requests_running": (
        "sum by (model) (vllm:num_requests_running{sel})",
        "sum by (model) (llamacpp:requests_processing{sel})",
    ),
    "queue_depth": (
        "sum by (model) (vllm:num_requests_waiting{sel})",
        "sum by (model) (llamacpp:requests_deferred{sel})",
    ),
    "ttft_p95_seconds": (
        "histogram_quantile(0.95, sum by (model, le) "
        "(rate(vllm:time_to_first_token_seconds_bucket{sel}[5m])))",
        None,
    ),
    "kv_cache_usage": (
        "max by (model) (vllm:kv_cache_usage_perc{sel})",
        None,
    ),
}


def selector(model: str | None) -> str:
    """`{model="<xr>"}`, or empty for every model. The name is a Kubernetes
    object name, so anything else is refused rather than interpolated."""
    if not model:
        return ""
    if not re.fullmatch(r"[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?", model):
        raise ValueError(f"{model!r} is not a Model name")
    return f'{{model="{model}"}}'
