"""Telemetry queries run as the caller's organisation (adhar design 0030).

Loki and Mimir keep one tenant per organisation; the `X-Scope-OrgID` a query
carries IS the organisation boundary. These pin who gets which tenant, and that
the header on the wire comes from the caller's (agentgateway-validated) bearer
and nothing the caller can pass as a tool argument.
"""

from __future__ import annotations

import base64
import json

import httpx
import pytest
import respx
from mcp.server.mcpserver.exceptions import ToolError

from adhar_ai.clients.tenancy import (
    PLATFORM_TENANT,
    NamespaceOrganisations,
    bearer_claims,
    organisations_from_namespaces,
    organisations_of,
    tenant_for,
)
from adhar_ai.config import MCPConfig, TelemetryConfig
from adhar_ai.mcp.server import build_app

from .conftest import LOKI_URL, PROM_URL, server_for
from .test_transport_and_toolbox import INITIALIZE, MCP_HEADERS, _lifespan


def bearer(claims: dict) -> str:
    def seg(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"Bearer {seg({'alg': 'none'})}.{seg(claims)}.sig"


EVERY = lambda: {"acme", "globex", "adhar", "anonymous", "bad|org"}  # noqa: E731


def test_members_read_their_own_organisations_and_nothing_else() -> None:
    assert organisations_of(
        ["org-acme", "/ws-team-globex.web", "org-initech-admin", "base-user"]
    ) == {
        "acme",
        "globex",
        "initech",
    }
    assert tenant_for({"groups": ["ws-team-acme.web"]}, EVERY, "fake") == "acme"
    assert tenant_for({"groups": ["org-globex", "org-acme-admin"]}, EVERY, "fake") == "acme|globex"
    # A group that would smuggle a federated id names no organisation.
    assert organisations_of(["org-acme|globex", "ws-team-Acme.web"]) == set()


def test_staff_read_every_tenant_and_the_legacy_one() -> None:
    assert (
        tenant_for({"groups": ["/platform-admin"]}, EVERY, "fake")
        == f"{PLATFORM_TENANT}|fake|acme|anonymous|globex"
    )
    assert tenant_for({"groups": ["platform-viewer"]}, lambda: [], "anonymous") == "adhar|anonymous"


def test_the_runtime_reads_the_platform_tenant_and_strangers_none() -> None:
    assert tenant_for({"azp": "adhar-ai"}, EVERY, "fake") == PLATFORM_TENANT
    # A client with groups is judged by them, not by its azp.
    assert tenant_for({"azp": "adhar-ai", "groups": ["org-acme"]}, EVERY, "fake") == "acme"
    assert tenant_for({"azp": "k8sgpt"}, EVERY, "fake") is None
    assert tenant_for({}, EVERY, "fake") is None


def test_a_bearer_that_is_not_a_jwt_carries_no_claims() -> None:
    assert bearer_claims(None) == {}
    assert bearer_claims("Basic abc") == {}
    assert bearer_claims("Bearer not-a-jwt") == {}
    assert bearer_claims(bearer({"groups": ["org-acme"]})) == {"groups": ["org-acme"]}


def test_namespace_organisations_follow_the_consoles_label_order() -> None:
    ns = [
        {"metadata": {"labels": {"adhar.io/org": "initech", "adhar.io/organisation": "acme"}}},
        {"metadata": {"labels": {"adhar.io/organisation": "globex"}}},
        {"metadata": {"labels": {"adhar.io/organisation": "Not A Slug"}}},
        {"metadata": {}},
    ]
    assert organisations_from_namespaces(ns) == {"initech", "globex"}
    failing = NamespaceOrganisations(lister=lambda: (_ for _ in ()).throw(RuntimeError("no rbac")))
    assert failing() == set()


async def test_without_tenancy_configured_no_header_is_sent(mcp_cfg) -> None:
    with respx.mock:
        route = respx.get(f"{LOKI_URL}/loki/api/v1/query_range").mock(
            return_value=httpx.Response(200, json={"data": {"result": []}})
        )
        await server_for("observability", mcp_cfg).call_tool("logql", {"query": '{namespace="x"}'})
        assert "x-scope-orgid" not in route.calls[0].request.headers


async def test_per_caller_tenancy_refuses_a_call_with_no_caller() -> None:
    cfg = MCPConfig(
        domain="observability", telemetry=TelemetryConfig(loki_url=LOKI_URL, tenant="caller")
    )
    with pytest.raises(ToolError, match="per organisation"):
        await server_for("observability", cfg).call_tool("logql", {"query": '{namespace="x"}'})


async def _call_over_http(app, authorization: str, tool: str, args: dict) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    host = "adhar-ai-mcp-observability:8080"
    async with httpx.AsyncClient(transport=transport, base_url=f"http://{host}") as client:
        auth = {"Authorization": authorization}
        init = await client.post("/mcp", json=INITIALIZE, headers={**MCP_HEADERS, **auth})
        session = init.headers.get("mcp-session-id")
        headers = {**MCP_HEADERS, **auth, **({"mcp-session-id": session} if session else {})}
        await client.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers
        )
        return await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": tool, "arguments": args},
            },
            headers=headers,
        )


async def test_the_header_on_the_wire_is_the_callers_organisation() -> None:
    cfg = MCPConfig(
        domain="observability",
        telemetry=TelemetryConfig(loki_url=LOKI_URL, prometheus_url=PROM_URL, tenant="caller"),
    )
    app = build_app(cfg)
    with respx.mock(assert_all_mocked=False) as mock:
        loki = mock.get(f"{LOKI_URL}/loki/api/v1/query_range").mock(
            return_value=httpx.Response(200, json={"data": {"result": []}})
        )
        prom = mock.get(f"{PROM_URL}/api/v1/query").mock(
            return_value=httpx.Response(200, json={"status": "success", "data": {"result": []}})
        )
        async with _lifespan(app):
            member = bearer({"sub": "jane", "groups": ["ws-team-acme.web"]})
            res = await _call_over_http(app, member, "logql", {"query": '{namespace="acme-dev"}'})
            assert res.status_code == 200, res.text
            await _call_over_http(app, member, "promql", {"query": 'up{namespace="acme-dev"}'})
    assert [c.request.headers.get("x-scope-orgid") for c in loki.calls] == ["acme"]
    assert [c.request.headers.get("x-scope-orgid") for c in prom.calls] == ["acme"]
