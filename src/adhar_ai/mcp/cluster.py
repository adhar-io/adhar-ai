"""mcp-cluster — read-only Kubernetes investigation tools.

RBAC ceiling is the `adhar-ai-readonly` ClusterRole (get/list/watch). No write
tool exists on this server.
"""

from __future__ import annotations

from typing import Any

from ..clients.kube import get_kube_client
from ..config import MCPConfig
from ..platform_models import (
    CHANGE_HOW,
    MODEL_GROUP,
    MODEL_LABEL,
    MODEL_PLURAL,
    MODEL_VERSION,
    is_self_hosted,
    model_findings,
    summarise_model,
)
from .common.tools import access_tools

DOMAIN = "cluster"

#: Default `limit` of the list tools. Every reply is also bounded in bytes by
#: the audit layer (common/bound.py); this keeps the common case well under it.
DEFAULT_LIST_LIMIT = 200

_COMPACT_POD_FIELDS = ("name", "namespace", "phase", "ready", "restarts", "node", "labels")


def _pod_is_fine(pod: dict[str, Any]) -> bool:
    """Sort key: False (a problem) before True (running, all ready, no restarts)."""
    if pod.get("phase") == "Succeeded":
        return True  # a finished Job pod: 0/1 ready is how success looks
    ready = str(pod.get("ready") or "0/0").split("/")
    return (
        pod.get("phase") == "Running"
        and len(ready) == 2
        and ready[0] == ready[1]
        and not pod.get("restarts")
    )


def _listed(key: str, shown: list[Any], total: int) -> dict[str, Any]:
    """A list reply that says when it is not the whole list."""
    return {"count": len(shown), "total": total, "truncated": len(shown) < total, key: shown}


def register(mcp: Any, cfg: MCPConfig) -> None:
    read, write = access_tools(mcp, DOMAIN)

    @read
    async def list_pods(
        namespace: str | None = None,
        label_selector: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
        compact: bool = False,
    ) -> dict[str, Any]:
        """List pods with phase, readiness, restart counts and container states.

        namespace: restrict to one namespace (omit for cluster-wide).
        label_selector: standard Kubernetes selector, e.g. "app.kubernetes.io/part-of=adhar-ai".
        limit: most pods to return (unhealthy ones first); `total` always counts all.
        compact: only name, namespace, phase, ready, restarts, node and labels.

        `adhar-system` alone holds ~500 pods on a full platform; their summaries
        are larger than one MCP reply can carry, so ask narrowly.
        """
        pods = get_kube_client().list_pods(namespace, label_selector)
        # Problems first, so a cut never hides the pod the question is about.
        pods.sort(key=_pod_is_fine)
        shown = pods[: max(0, limit)]
        if compact:
            shown = [{k: p.get(k) for k in _COMPACT_POD_FIELDS} for p in shown]
        return _listed("pods", shown, len(pods))

    @read
    async def describe(namespace: str, name: str) -> dict[str, Any]:
        """Return the full (noise-stripped) spec and status of one pod."""
        return get_kube_client().get_pod(namespace, name)

    @read
    async def get_events(
        namespace: str | None = None,
        involved_object: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> dict[str, Any]:
        """Recent Kubernetes events, NEWEST FIRST.

        involved_object: filter to one object name (field selector involvedObject.name).
        limit: most events to return — the newest ones; `total` counts all.

        Newest first so that any cut (this `limit`, or the reply-size bound
        every tool is under) drops the oldest events, never the latest.
        """
        selector = f"involvedObject.name={involved_object}" if involved_object else None
        events = get_kube_client().list_events(namespace, selector)
        shown = list(reversed(events[-limit:])) if limit > 0 else []
        return _listed("events", shown, len(events))

    @read
    async def logs(
        namespace: str, name: str, container: str | None = None, tail_lines: int = 200
    ) -> dict[str, Any]:
        """Tail container logs for one pod (read-only, RBAC-scoped to pods/log)."""
        text = get_kube_client().pod_logs(namespace, name, container, tail_lines)
        return {"pod": f"{namespace}/{name}", "container": container, "lines": text.splitlines()}

    @read
    async def list_resources(
        group: str,
        version: str,
        plural: str,
        namespace: str | None = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> dict[str, Any]:
        """List custom resources of one kind, summarised: name, namespace, readiness,
        and the facts that matter for that kind.

        group/version/plural name the API, e.g.
          gateway.networking.k8s.io / v1 / httproutes      -> hostnames and backends
          postgresql.cnpg.io / v1 / clusters               -> instances, ready, primary
          cert-manager.io / v1 / certificates              -> dnsNames, notAfter, ready
          external-secrets.io / v1 / externalsecrets       -> target secret, synced
          argoproj.io / v1alpha1 / applications            -> sync and health
        namespace: restrict to one namespace (omit for cluster-wide).
        limit: most objects to return; `total` counts all.

        Read-only. Full objects are not returned: a CRD list is kilobytes of
        status per item, and this is for inventory rather than debugging —
        `describe` is for one object in detail.
        """
        items = get_kube_client().list_custom(group, version, plural, namespace)
        shown = [_resource_summary(plural, item) for item in items[: max(0, limit)]]
        return {"kind": plural, **_listed("items", shown, len(items))}

    @read
    async def insights(
        namespace: str | None = None, kind: str | None = None, limit: int = 100
    ) -> dict[str, Any]:
        """What k8sgpt found wrong in the cluster, grouped by the kind of object.

        k8sgpt runs 22 analyzers every ten minutes and writes one `Result` per
        problem: a Service selecting no pods, a PVC stuck Pending, an unattached
        HTTPRoute, a pod in CrashLoopBackOff, a webhook pointing at nothing.
        This lists those Results — the raw evidence (`errors`) and, where
        k8sgpt's own explanation ran, its `details` — so the agent starts from
        a cluster-wide picture rather than one object at a time.

        namespace: restrict to problems in one namespace (omit for all).
        kind: restrict to one object kind, e.g. "Service" or "Pod".
        limit: most Results to return; the summary counts always cover them all.

        Read-only. If the k8sgpt package is not installed there are no Results
        and this says so rather than failing.
        """
        kube = get_kube_client()
        try:
            items = kube.list_custom("core.k8sgpt.ai", "v1alpha1", "results", namespace)
        except Exception as exc:  # noqa: BLE001 - absent CRD, not an error in the question
            text = str(exc)
            if "404" in text or "NotFound" in text or "not found" in text.lower():
                return {
                    "available": False,
                    "count": 0,
                    "results": [],
                    "note": "no k8sgpt Results in this cluster; is the ai/k8sgpt package enabled?",
                }
            raise
        rows = [_insight_summary(i) for i in items]
        _attribute_models(kube, rows)
        if namespace:
            # The API call is already scoped; this keeps the promise if a
            # client lists cluster-wide, as a fake or a cached lister might.
            rows = [r for r in rows if r.get("namespace") == namespace]
        if kind:
            rows = [r for r in rows if (r.get("kind") or "").lower() == kind.lower()]
        by_kind: dict[str, int] = {}
        by_namespace: dict[str, int] = {}
        for r in rows:
            by_kind[r.get("kind") or "?"] = by_kind.get(r.get("kind") or "?", 0) + 1
            ns = r.get("namespace") or "(cluster)"
            by_namespace[ns] = by_namespace.get(ns, 0) + 1
        rows.sort(
            key=lambda r: (r.get("kind") or "", r.get("namespace") or "", r.get("name") or "")
        )
        return {
            "available": True,
            "count": len(rows),
            "by_kind": dict(sorted(by_kind.items())),
            "by_namespace": dict(sorted(by_namespace.items())),
            "results": rows[: max(0, limit)],
        }

    @read
    async def models(namespace: str | None = None) -> dict[str, Any]:
        """The platform's own AI models: every `Model` (models.platform.adhar.io)
        with its served names, task, engine, node, readiness and conditions,
        the state of its serving pods, and the models that are a FINDING —
        not Ready, or a pod OOMKilled, crash looping or Pending for capacity.

        namespace: restrict to one namespace (platform models live in
          `adhar-system`; omit for every namespace, teams' models included).

        Read-only. Serving numbers (tokens/s, time to first token, queue depth,
        KV cache) are `model_metrics` on the observability server. Deploying or
        removing a model is a GitOps change; `how_to_change` says which.
        """
        kube = get_kube_client()
        try:
            items = kube.list_custom(MODEL_GROUP, MODEL_VERSION, MODEL_PLURAL, namespace)
        except Exception as exc:  # noqa: BLE001 - absent XRD, not an error in the question
            text = str(exc)
            if "404" in text or "NotFound" in text or "not found" in text.lower():
                return {
                    "available": False,
                    "count": 0,
                    "models": [],
                    "findings": [],
                    "note": "this platform serves no models of its own "
                    "(no Model XRD; ai/adhar-models is not installed)",
                    "how_to_change": CHANGE_HOW,
                }
            raise
        pods = kube.list_pods(namespace, None) if items else []
        by_model: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for pod in pods:
            name = (pod.get("labels") or {}).get(MODEL_LABEL)
            if name:
                by_model.setdefault((str(pod.get("namespace")), name), []).append(pod)
        summaries = []
        for item in items:
            meta = item.get("metadata") or {}
            key = (str(meta.get("namespace")), str(meta.get("name")))
            summaries.append(summarise_model(item, by_model.get(key, [])))
        summaries.sort(key=lambda m: (str(m.get("namespace")), str(m.get("name"))))
        served = sorted({n for m in summaries for n in m.get("servedNames") or []})
        return {
            "available": True,
            "count": len(summaries),
            "ready": sum(1 for m in summaries if m.get("ready")),
            "served_names": served,
            "self_hosted": all(is_self_hosted(n) for n in served),
            "models": summaries,
            "findings": model_findings(summaries),
            "how_to_change": CHANGE_HOW,
        }

    @read
    async def resource_health(namespace: str | None = None) -> dict[str, Any]:
        """Deployment rollout health — desired vs ready replicas, plus the
        unhealthy pods behind any shortfall."""
        kube = get_kube_client()
        workloads = kube.list_workloads(namespace)
        degraded = [
            w
            for w in workloads
            if (w.get("replicas_desired") or 0) > (w.get("replicas_ready") or 0)
        ]
        pods = kube.list_pods(namespace, None)
        unhealthy = [
            p
            for p in pods
            if p.get("phase") not in {"Running", "Succeeded"} or int(p.get("restarts") or 0) > 0
        ]
        return {
            "workloads_total": len(workloads),
            "workloads_degraded": degraded,
            "pods_unhealthy": unhealthy,
            "healthy": not degraded and not unhealthy,
        }


def _conditions(obj: dict[str, Any]) -> dict[str, str]:
    """`{type: status}` for the conditions a human reads first."""
    out: dict[str, str] = {}
    for c in (obj.get("status") or {}).get("conditions") or []:
        if isinstance(c, dict) and c.get("type"):
            out[str(c["type"])] = str(c.get("status", ""))
    return out


def _resource_summary(plural: str, obj: dict[str, Any]) -> dict[str, Any]:
    """The facts that matter for a kind, and nothing else.

    Each branch is a few fields chosen because they answer the question
    somebody listing that kind is asking: a route for its hostnames, a
    certificate for its expiry, a database for whether it has a primary.
    """
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    status = obj.get("status") or {}
    conditions = _conditions(obj)
    summary: dict[str, Any] = {
        "name": meta.get("name"),
        "namespace": meta.get("namespace"),
        "created": meta.get("creationTimestamp"),
    }
    ready = conditions.get("Ready")
    if ready is not None:
        summary["ready"] = ready == "True"

    if plural in ("httproutes", "grpcroutes", "tlsroutes"):
        summary["hostnames"] = list(spec.get("hostnames") or [])
        summary["backends"] = [
            f"{b.get('name')}:{b.get('port')}" if b.get("port") else str(b.get("name"))
            for rule in spec.get("rules") or []
            for b in (rule or {}).get("backendRefs") or []
            if isinstance(b, dict)
        ]
        accepted = [
            c.get("status")
            for parent in status.get("parents") or []
            for c in (parent or {}).get("conditions") or []
            if isinstance(c, dict) and c.get("type") == "Accepted"
        ]
        if accepted:
            summary["accepted"] = all(a == "True" for a in accepted)
    elif plural == "clusters":  # CNPG
        summary["instances"] = spec.get("instances")
        summary["readyInstances"] = status.get("readyInstances")
        summary["primary"] = status.get("currentPrimary")
        summary["phase"] = status.get("phase")
        summary["image"] = spec.get("imageName")
    elif plural == "certificates":
        summary["dnsNames"] = list(spec.get("dnsNames") or [])
        summary["issuer"] = (spec.get("issuerRef") or {}).get("name")
        summary["secret"] = spec.get("secretName")
        summary["notAfter"] = status.get("notAfter")
        summary["renewalTime"] = status.get("renewalTime")
    elif plural == "externalsecrets":
        summary["target"] = (spec.get("target") or {}).get("name") or meta.get("name")
        summary["store"] = (spec.get("secretStoreRef") or {}).get("name")
        summary["synced"] = conditions.get("Ready") == "True"
        summary["refreshInterval"] = spec.get("refreshInterval")
    elif plural == "results":  # k8sgpt
        summary["objectKind"] = spec.get("kind")
        summary["object"] = spec.get("name")
        summary["errors"] = [
            str(e.get("text") or "")[:200] for e in spec.get("error") or [] if isinstance(e, dict)
        ][:4]
        summary["phase"] = status.get("lifecycle")
    elif plural == "applications":
        summary["sync"] = (status.get("sync") or {}).get("status")
        summary["health"] = (status.get("health") or {}).get("status")
        summary["revision"] = (status.get("sync") or {}).get("revision", "")[:12]
    else:
        # Unknown kind: the conditions and the scalar status fields, which is
        # what a generic `kubectl get` would show.
        summary["conditions"] = conditions
        summary["status"] = {
            k: v for k, v in status.items() if not isinstance(v, (dict, list))
        }
    return summary


def _attribute_models(kube: Any, rows: list[dict[str, Any]]) -> None:
    """Name the model that wrote each explanation.

    A Result carries only its `backend` (`openai`); the model is on the
    K8sGPT CR that configured the scan (`spec.ai.model` — `local/fast` when the
    platform serves its own models). Only a row whose explanation actually ran
    gets one, and an unreadable K8sGPT CR costs the attribution, never the
    insights.
    """
    if not any(r.get("details") for r in rows):
        return
    try:
        # Cluster-wide: `namespace` scopes the PROBLEMS asked about, and the CR
        # that explained them lives in adhar-system whatever that is.
        configs = kube.list_custom("core.k8sgpt.ai", "v1alpha1", "k8sgpts", None)
    except Exception:  # noqa: BLE001
        return
    by_backend: dict[tuple[str, str], str] = {}
    for cfg in configs:
        ai = ((cfg.get("spec") or {}).get("ai") or {}) if isinstance(cfg, dict) else {}
        model = str(ai.get("model") or "")
        if not model or not ai.get("enabled", True):
            continue
        ns = str((cfg.get("metadata") or {}).get("namespace") or "")
        by_backend[(ns, str(ai.get("backend") or ""))] = model
    only = set(by_backend.values())
    for row in rows:
        if not row.get("details"):
            continue
        # The CR that wrote a Result lives beside it (adhar-system here); with
        # one K8sGPT CR in the cluster, as the platform ships, that one.
        key = (str(row.get("crNamespace") or ""), str(row.get("backend") or ""))
        model = by_backend.get(key) or (next(iter(only)) if len(only) == 1 else "")
        if model:
            row["model"] = model
            row["selfHosted"] = is_self_hosted(model)


def _insight_summary(obj: dict[str, Any]) -> dict[str, Any]:
    """One k8sgpt Result, as the facts it carries.

    `spec.kind`/`spec.name` are the OBJECT the problem is about (the Result's
    own name is a hash). `error[].text` is the analyzer's evidence; `details`
    is k8sgpt's explanation when its AI ran, and empty when it did not.
    """
    meta = obj.get("metadata") or {}
    spec = obj.get("spec") or {}
    status = obj.get("status") or {}
    errors = [
        str(e.get("text") or "").strip()
        for e in spec.get("error") or []
        if isinstance(e, dict) and e.get("text")
    ]
    parent = spec.get("parentObject") or ""
    return {
        "result": meta.get("name"),
        "kind": spec.get("kind"),
        "name": spec.get("name"),
        "namespace": spec.get("namespace") or meta.get("namespace"),
        "parent": parent or None,
        "errors": errors[:8],
        "details": str(spec.get("details") or "")[:1200] or None,
        "phase": status.get("lifecycle"),
        "backend": spec.get("backend") or None,
        "firstSeen": meta.get("creationTimestamp"),
        # Where the Result itself lives (its K8sGPT CR's namespace), which is
        # not the namespace of the object the problem is about.
        "crNamespace": meta.get("namespace"),
    }
