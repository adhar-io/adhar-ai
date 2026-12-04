"""mcp-observability — PromQL / LogQL / TraceQL, SLO burn rate, correlation.

Read-only: these are query APIs, and no write tool exists on this server.

Every query runs as the CALLER's observability tenant (adhar design 0030: one
Loki/Mimir tenant per organisation) when ``ADHAR_AI_TELEMETRY_TENANT=caller``,
which the platform sets: the tenant comes from the bearer agentgateway validated
and passed through to this target, never from a tool argument.
"""

from __future__ import annotations

from typing import Any

from ..clients.errors import NoObservabilityTenant
from ..clients.telemetry import TelemetryClient
from ..clients.tenancy import NamespaceOrganisations, bearer_claims, is_slug, tenant_for
from ..config import MCPConfig, TelemetryConfig
from ..platform_models import SERVING_QUERIES, selector
from .common.tools import access_tools

try:  # MCP SDK >= 2: MCPServer; older: FastMCP (server.py does the same).
    from mcp.server.mcpserver import Context
except ImportError:  # pragma: no cover
    from mcp.server.fastmcp import Context  # type: ignore[no-redef,attr-defined]

DOMAIN = "observability"

#: The tenant each backend kept every organisation's history in before the
#: split (design 0030 D6); staff keep reading it through federation.
LEGACY_TENANTS = {"Prometheus": "anonymous", "Loki": "fake", "Tempo": "single-tenant"}


def _authorization(ctx: Any) -> str | None:
    """The Authorization header of the HTTP request behind this tool call."""
    try:
        request = ctx.request_context.request
    except Exception:  # noqa: BLE001 — no request: an in-process call
        return None
    headers = getattr(request, "headers", None)
    return headers.get("authorization") if headers is not None else None


def tenants_for(cfg: TelemetryConfig, ctx: Any, every_organisation: Any) -> dict[str, str] | None:
    """Backend -> X-Scope-OrgID for this call (None: send no header).

    Raises NoObservabilityTenant when the platform runs per-caller tenancy and
    this caller has none: an empty answer would read as "nothing is wrong".
    """
    mode = cfg.tenant
    if not mode:
        return None
    if mode != "caller":
        if not is_slug(mode):
            raise ValueError(
                f"ADHAR_AI_TELEMETRY_TENANT {mode!r} is neither 'caller' nor a tenant id"
            )
        return dict.fromkeys(LEGACY_TENANTS, mode)
    claims = bearer_claims(_authorization(ctx))
    out: dict[str, str] = {}
    for backend, legacy in LEGACY_TENANTS.items():
        tenant = tenant_for(claims, every_organisation, legacy, cfg.platform_clients)
        if tenant is None:
            raise NoObservabilityTenant(backend)
        out[backend] = tenant
    return out


def _series(payload: dict[str, Any]) -> list[dict[str, Any]]:
    result = (payload.get("data") or {}).get("result") or []
    out = []
    for item in result:
        out.append(
            {
                "metric": item.get("metric"),
                "value": item.get("value"),
                "values": item.get("values"),
            }
        )
    return out


def register(mcp: Any, cfg: MCPConfig) -> None:
    read, write = access_tools(mcp, DOMAIN)

    telemetry = TelemetryClient(cfg.telemetry)
    organisations = NamespaceOrganisations()

    def tenants(ctx: Any) -> dict[str, str] | None:
        return tenants_for(cfg.telemetry, ctx, organisations)

    @read
    async def promql(
        query: str, ctx: Context, range_minutes: int = 0, step: str = "60s"
    ) -> dict[str, Any]:
        """Run a PromQL query against the platform Prometheus.

        range_minutes: 0 for an instant query, >0 for a range query.
        """
        scope = tenants(ctx)
        payload = (
            await telemetry.promql_range(query, range_minutes, step, tenants=scope)
            if range_minutes > 0
            else await telemetry.promql(query, tenants=scope)
        )
        return {"query": query, "status": payload.get("status"), "series": _series(payload)}

    @read
    async def logql(
        query: str, ctx: Context, minutes: int = 60, limit: int = 100
    ) -> dict[str, Any]:
        """Run a LogQL query against Loki, e.g. '{namespace="adhar-system"} |= "error"'."""
        payload = await telemetry.logql(query, minutes, limit, tenants=tenants(ctx))
        streams = (payload.get("data") or {}).get("result") or []
        return {
            "query": query,
            "stream_count": len(streams),
            "streams": [
                {"labels": s.get("stream"), "entries": (s.get("values") or [])[:limit]}
                for s in streams
            ],
        }

    @read
    async def traceql(query: str, ctx: Context, limit: int = 20) -> dict[str, Any]:
        """Search Tempo with TraceQL, e.g. '{ duration > 2s }'."""
        payload = await telemetry.traceql(query, limit, tenants=tenants(ctx))
        return {"query": query, "traces": payload.get("traces") or payload.get("metrics") or []}

    @read
    async def slo_burn(
        slo_metric: str, ctx: Context, objective: float = 0.99, windows: str = "5m,1h,6h"
    ) -> dict[str, Any]:
        """Multi-window error-budget burn rate for an SLI ratio metric.

        slo_metric: a PromQL *ratio* expression yielding the GOOD-event rate
          in [0,1], e.g. 'sum(rate(http_requests_total{code!~"5.."}[WINDOW]))
          / sum(rate(http_requests_total[WINDOW]))'. The literal token WINDOW
          is substituted per window.
        objective: the SLO target, e.g. 0.99.
        """
        budget = 1.0 - objective
        scope = tenants(ctx)
        results = []
        for window in [w.strip() for w in windows.split(",") if w.strip()]:
            expr = slo_metric.replace("WINDOW", window)
            payload = await telemetry.promql(expr, tenants=scope)
            series = _series(payload)
            good = None
            if series and series[0].get("value"):
                try:
                    good = float(series[0]["value"][1])
                except (TypeError, ValueError, IndexError):
                    good = None
            burn = None if good is None or budget <= 0 else round((1.0 - good) / budget, 3)
            results.append({"window": window, "good_ratio": good, "burn_rate": burn, "query": expr})
        return {"objective": objective, "error_budget": budget, "windows": results}

    @read
    async def correlate(
        namespace: str, workload: str, ctx: Context, minutes: int = 30
    ) -> dict[str, Any]:
        """Pull metrics, logs and firing alerts for one workload into a single
        view — the first call an alert triage usually makes.

        Backends that are not configured are reported as such; nothing is
        invented to fill the gap.
        """
        out: dict[str, Any] = {"namespace": namespace, "workload": workload, "minutes": minutes}
        scope = tenants(ctx)

        async def attempt(key: str, coro: Any) -> None:
            try:
                out[key] = await coro
            except Exception as exc:
                out[key] = {"unavailable": f"{type(exc).__name__}: {exc}"}

        restart_expr = (
            f"sum by (pod) (increase(kube_pod_container_status_restarts_total"
            f'{{namespace="{namespace}",pod=~"{workload}.*"}}[{minutes}m]))'
        )
        await attempt("restarts", telemetry.promql(restart_expr, tenants=scope))
        await attempt(
            "logs",
            telemetry.logql(
                f'{{namespace="{namespace}"}} |= "{workload}"',
                minutes=minutes,
                limit=50,
                tenants=scope,
            ),
        )
        await attempt("alerts", telemetry.alerts(tenants=scope))
        if isinstance(out.get("alerts"), dict) and "data" in out["alerts"]:
            firing = (out["alerts"].get("data") or {}).get("alerts") or []
            out["alerts"] = [
                a
                for a in firing
                if (a.get("labels") or {}).get("namespace") == namespace
                or workload in str(a.get("labels"))
            ]
        return out

    @read
    async def model_metrics(ctx: Context, model: str = "") -> dict[str, Any]:
        """Live serving numbers for the platform's own models (ai/adhar-models),
        per Model: generated tokens per second, requests running, queue depth,
        time-to-first-token p95 and KV-cache usage, over the last 5 minutes.

        model: one Model's name (as `models` lists it); omit for every model.

        Engines differ in what they export: vLLM has all five; llama.cpp (the
        CPU engine) has no time-to-first-token histogram and no KV-cache gauge,
        so those read `not exported` for a llama.cpp model — never zero.
        Read-only.
        """
        sel = selector(model or None)
        scope = tenants(ctx)
        per_model: dict[str, dict[str, Any]] = {}
        errors: dict[str, str] = {}
        for name, (vllm_expr, llamacpp_expr) in SERVING_QUERIES.items():
            for engine, expr in (("vllm", vllm_expr), ("llamacpp", llamacpp_expr)):
                if expr is None:
                    continue
                query = expr.replace("{sel}", sel)
                try:
                    payload = await telemetry.promql(query, tenants=scope)
                except Exception as exc:  # noqa: BLE001 - one series must not hide the rest
                    errors[f"{engine}:{name}"] = f"{type(exc).__name__}: {exc}"
                    continue
                for series in _series(payload):
                    label = str((series.get("metric") or {}).get("model") or "")
                    if not label:
                        continue
                    row = per_model.setdefault(label, {"model": label, "engine": engine})
                    row["engine"] = engine
                    try:
                        row[name] = round(float((series.get("value") or [0, "nan"])[1]), 4)
                    except (TypeError, ValueError, IndexError):
                        row[name] = None
        for row in per_model.values():
            for name, (_v, llamacpp_expr) in SERVING_QUERIES.items():
                if name not in row and row["engine"] == "llamacpp" and llamacpp_expr is None:
                    row[name] = "not exported by llama.cpp"
        out: dict[str, Any] = {
            "window": "5m",
            "models": sorted(per_model.values(), key=lambda r: r["model"]),
        }
        if not per_model:
            out["note"] = (
                "no model-serving series: no Model is serving, or its ServiceMonitor "
                "is not scraped yet"
            )
        if errors:
            out["errors"] = errors
        return out
