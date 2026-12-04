"""The observability tenant a caller's Loki / Mimir / Tempo query runs as.

The platform keeps one Mimir and Loki tenant per ORGANISATION, named by its
slug (adhar design 0030, ``docs/design/0030-observability-tenancy.md`` in the
adhar repo). The backends answer for the tenant in ``X-Scope-OrgID`` and nothing
else, so the header IS the organisation boundary. That is why this module
decides it from the caller's identity and never from anything the caller asks
for:

* platform staff — the ``platform-*`` groups Kubernetes already gives
  cluster-wide read, and ``super-admin`` — read every tenant through federation:
  the platform's (``adhar``), the legacy one that holds every organisation's
  history from before the split, and each organisation's;
* a member reads the organisations their groups name: ``org-<org>``,
  ``org-<org>-admin`` and ``ws-team-<org>.<team>``;
* the runtime's own client identity (``azp`` in ``platform_clients``, by
  default ``adhar-ai``) reads the platform's tenant only;
* anyone else gets no tenant, and the tool says so rather than guessing.

The token is the one agentgateway already validated (``jwtAuthentication``,
Strict) and handed through to this server for the observability target only
(``policies.auth.passthrough``). The MCP servers are reachable from agentgateway
alone (``mcp-networkpolicy.yaml``), so its claims are read here without a
second signature check, which is the trust split ADR-0025 made.
"""

from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Callable, Iterable
from typing import Any

PLATFORM_TENANT = "adhar"
#: Groups that read every organisation: the platform team, cluster-wide by
#: design (security/keycloak k8s-rbac.yaml), and the console's super-admin.
STAFF_GROUPS = frozenset(
    {"platform-admin", "platform-engineer", "platform-developer", "platform-viewer", "super-admin"}
)
#: Namespace labels naming an organisation, in the console's own order.
ORG_LABELS = ("adhar.io/org", "adhar.io/organisation")

_SLUG = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_ORG_ADMIN = re.compile(r"^org-(.+)-admin$")
_ORG_MEMBER = re.compile(r"^org-(.+)$")
_TEAM = re.compile(r"^ws-team-([^.]+)\.(.+)$")


def is_slug(value: str) -> bool:
    return bool(_SLUG.match(value or ""))


def bearer_claims(authorization: str | None) -> dict[str, Any]:
    """The payload of a ``Bearer <jwt>`` header, or ``{}`` when there is none."""
    if not authorization or not authorization.lower().startswith("bearer "):
        return {}
    parts = authorization[7:].strip().split(".")
    if len(parts) != 3:
        return {}
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (ValueError, TypeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def groups_of(claims: dict[str, Any]) -> list[str]:
    raw = claims.get("groups") or []
    if not isinstance(raw, list):
        return []
    return [g.lstrip("/") for g in raw if isinstance(g, str)]


def organisations_of(groups: Iterable[str]) -> set[str]:
    """The organisations a set of Keycloak groups makes someone a member of."""
    orgs: set[str] = set()
    for g in groups:
        g = g.lstrip("/")  # Keycloak renders group paths with a leading slash
        m = _TEAM.match(g) or _ORG_ADMIN.match(g) or _ORG_MEMBER.match(g)
        if m and is_slug(m.group(1)):
            orgs.add(m.group(1))
    return orgs


def organisations_from_namespaces(namespaces: Iterable[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for ns in namespaces:
        labels = ((ns or {}).get("metadata") or {}).get("labels") or {}
        for key in ORG_LABELS:
            value = labels.get(key)
            if value:
                if is_slug(value):
                    out.add(value)
                break
    return out


def tenant_for(
    claims: dict[str, Any],
    every_organisation: Callable[[], Iterable[str]],
    legacy: str,
    platform_clients: Iterable[str] = ("adhar-ai",),
) -> str | None:
    """The ``X-Scope-OrgID`` for this caller, or None when they have none."""
    groups = groups_of(claims)
    if STAFF_GROUPS.intersection(groups):
        head = [PLATFORM_TENANT] + ([legacy] if is_slug(legacy) else [])
        rest = sorted({o for o in every_organisation() if is_slug(o)} - set(head))
        return "|".join(head + rest)
    orgs = organisations_of(groups)
    if orgs:
        return "|".join(sorted(orgs))
    if claims.get("azp") in set(platform_clients) and not groups:
        return PLATFORM_TENANT
    return None


class NamespaceOrganisations:
    """Every organisation that owns a namespace, cached; empty when unreadable."""

    def __init__(
        self, ttl_seconds: float = 60.0, lister: Callable[[], list[dict[str, Any]]] | None = None
    ) -> None:
        self._ttl = ttl_seconds
        self._lister = lister
        self._at = 0.0
        self._value: set[str] = set()

    def _list(self) -> list[dict[str, Any]]:
        if self._lister is not None:
            return self._lister()
        from kubernetes import client, config  # lazily: dev boxes may lack a cluster

        try:
            config.load_incluster_config()
        except Exception:
            config.load_kube_config()
        items = client.CoreV1Api().list_namespace().items
        return [{"metadata": {"labels": (n.metadata.labels or {})}} for n in items]

    def __call__(self) -> set[str]:
        if time.monotonic() - self._at > self._ttl:
            try:
                self._value = organisations_from_namespaces(self._list())
            except Exception:  # noqa: BLE001 — staff still read the platform's tenant
                pass
            self._at = time.monotonic()
        return self._value
