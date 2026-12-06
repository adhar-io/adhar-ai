"""Environment + secret loading.

Every name here is read from the platform package manifests in
`platform/stack/packages/ai/adhar-ai/manifests/`. Where this repo prefers a
namespaced `ADHAR_AI_*` name, the manifest's plain name is accepted as a
fallback so the code runs unmodified against the shipped manifests.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

DOMAINS = (
    "cluster",
    "gitops",
    "provision",
    "observability",
    "security",
    "cost",
    "catalog",
    # The commit-to-revision path: Tekton PipelineRuns, kpack builds, Kargo
    # promotions, preview environments. Read-only — fixing a build means
    # changing a repository, and that path exists exactly once, in
    # `gitops.propose_change`.
    "delivery",
)

#: Where LLM completions go IN THE PLATFORM: the ai/agentgateway data plane
#: (ADR-0025), not this repo's bundled gateway. It is an OpenAI-compatible base
#: URL that already includes `/v1`; a caller picks its provider by naming a model
#: (`claude-*` -> Anthropic, `gpt-*`/`o[1-9]-*` -> OpenAI, `local/*` -> vLLM).
#:
#: This is a DEFAULT, not a hardcoding: `LLM_GATEWAY_URL` (which the platform
#: manifests set to exactly this value) and `ADHAR_AI_LLM_GATEWAY_URL` both win,
#: which is how `docker compose` and `adhar-ai gateway` point the runtime and the
#: MCP servers at the bundled local-dev gateway instead.
PLATFORM_LLM_GATEWAY_URL = "http://adhar-ai-gateway.adhar-system.svc.cluster.local:8080/v1"

#: Domains whose manifest sets GITEA_WRITE_ENABLED=true (they carry a PR tool).
WRITE_DOMAINS = ("gitops", "provision", "security", "catalog")


def env(*names: str, default: str = "") -> str:
    """First non-empty value among ``names``."""
    for name in names:
        value = os.environ.get(name)
        if value:
            return value.strip()
    return default


def env_bool(*names: str, default: bool = False) -> bool:
    raw = env(*names)
    if not raw:
        return default
    return raw.lower() in {"1", "true", "yes", "on", "enabled"}


def env_list(*names: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    """Comma-separated env value as a tuple, with blanks dropped."""
    raw = env(*names)
    if not raw:
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def env_int(*names: str, default: int) -> int:
    raw = env(*names)
    try:
        return int(raw) if raw else default
    except ValueError:
        return default


def openai_v1_base(url: str) -> str:
    """Normalize an OpenAI-compatible base URL so it ends in exactly one `/v1`.

    Two callers hand us two shapes and both must work:

    * the platform manifests set ``LLM_GATEWAY_URL`` to the agentgateway data
      plane *with* the prefix already on it —
      ``http://adhar-ai-gateway.adhar-system.svc.cluster.local:8080/v1`` — because
      that is the path agentgateway's LLM HTTPRoute matches;
    * ``docker compose`` and ``adhar-ai gateway`` hand us a bare origin
      (``http://gateway:8080``), since the bundled dev gateway mounts its routes
      at the root.

    Blindly appending ``/v1`` to the first would POST to ``/v1/v1/chat/completions``
    and 404 against the real gateway, so the suffix is added only when absent.
    """
    base = (url or "").strip().rstrip("/")
    if not base:
        return ""
    return base if base.endswith("/v1") else f"{base}/v1"


def gitea_api_base(url: str) -> str:
    """Normalize a Gitea base URL so it ends in exactly one `/api/v1`.

    The same trap `openai_v1_base` exists for, one URL over. The platform
    manifests and `docker compose` both set a BARE origin
    (`http://gitea-http.adhar-system.svc.cluster.local:3000`) and the client
    appends the API prefix — but the prose in this repo told operators to set it
    *with* `/api/v1` already on, which produced

        http://gitea:3000/api/v1/api/v1/repos/adhar/packages/branches  ->  404

    on the first write the agent ever attempted. Accepting both shapes costs one
    branch and removes a class of setup failure that only surfaces at the moment
    the agent tries to open its first pull request.
    """
    base = (url or "").strip().rstrip("/")
    if not base:
        return ""
    return base if base.endswith("/api/v1") else f"{base}/api/v1"


def parse_listen(listen: str, default_port: int = 8080) -> tuple[str, int]:
    """Parse a Go-style listen address (`:8080`, `0.0.0.0:8080`, `8080`)."""
    listen = (listen or "").strip()
    if not listen:
        return "0.0.0.0", default_port
    if listen.startswith(":"):
        return "0.0.0.0", int(listen[1:])
    if ":" in listen:
        host, _, port = listen.rpartition(":")
        return host or "0.0.0.0", int(port)
    return "0.0.0.0", int(listen)


@dataclass(slots=True)
class GiteaConfig:
    """Gitea REST. `api_url` is the *base* service URL; `/api/v1` is appended."""

    api_url: str = ""
    org: str = "adhar"
    bot_user: str = ""
    bot_token: str = ""
    write_enabled: bool = False
    write_repos: tuple[str, ...] = ()

    @classmethod
    def from_env(cls) -> GiteaConfig:
        repos = env("GITEA_WRITE_REPOS", "ADHAR_AI_GITEA_WRITE_REPOS", default="")
        return cls(
            api_url=env("GITEA_API_URL", "ADHAR_AI_GITEA_API_URL").rstrip("/"),
            org=env("GITEA_ORG", "ADHAR_AI_GITEA_ORG", default="adhar"),
            bot_user=env("GITEA_BOT_USER", default="adhar-ai-bot"),
            bot_token=env("GITEA_BOT_TOKEN"),
            write_enabled=env_bool("GITEA_WRITE_ENABLED"),
            write_repos=tuple(r.strip() for r in repos.split(",") if r.strip()),
        )


@dataclass(slots=True)
class ArgoCDConfig:
    """ArgoCD REST. Credentials follow the platform's `argocd-credentials`
    ExternalSecret convention (see adhar-console's manifests)."""

    url: str = ""
    username: str = "admin"
    password: str = ""
    token: str = ""
    verify_tls: bool = True

    @classmethod
    def from_env(cls) -> ArgoCDConfig:
        return cls(
            url=env("ARGOCD_URL", "ADHAR_AI_ARGOCD_URL").rstrip("/"),
            username=env("ARGOCD_USERNAME", default="admin"),
            # ARGOCD_ADMIN_PASSWORD is the raw key name in `argocd-credentials`,
            # accepted here so a bare `envFrom` of that secret also works.
            password=env("ARGOCD_PASSWORD", "ARGOCD_ADMIN_PASSWORD"),
            token=env("ARGOCD_AUTH_TOKEN", "ARGOCD_TOKEN"),
            verify_tls=env_bool("ARGOCD_VERIFY_TLS", default=False),
        )

    @property
    def configured(self) -> bool:
        return bool(self.url and (self.token or self.password))


@dataclass(slots=True)
class TelemetryConfig:
    prometheus_url: str = ""
    loki_url: str = ""
    tempo_url: str = ""
    opencost_url: str = ""
    #: The `X-Scope-OrgID` Prometheus/Mimir, Loki and Tempo queries carry
    #: (adhar design 0030: one tenant per organisation).
    #:   ""        no header: single-tenant backends (local development);
    #:   "caller"  the caller's organisation(s), from the bearer agentgateway
    #:             validated and passed through (clients/tenancy.py) — what the
    #:             platform runs;
    #:   <slug>    that tenant, always.
    tenant: str = ""
    #: Clients whose own token (no groups) reads the platform's tenant.
    platform_clients: tuple[str, ...] = ("adhar-ai",)

    @classmethod
    def from_env(cls) -> TelemetryConfig:
        return cls(
            prometheus_url=env("PROMETHEUS_URL", "ADHAR_AI_PROMETHEUS_URL").rstrip("/"),
            loki_url=env("LOKI_URL", "ADHAR_AI_LOKI_URL").rstrip("/"),
            tempo_url=env("TEMPO_URL", "ADHAR_AI_TEMPO_URL").rstrip("/"),
            opencost_url=env("OPENCOST_URL", "ADHAR_AI_OPENCOST_URL").rstrip("/"),
            tenant=env("ADHAR_AI_TELEMETRY_TENANT").strip(),
            platform_clients=tuple(env_list("ADHAR_AI_TELEMETRY_PLATFORM_CLIENTS") or ["adhar-ai"]),
        )


@dataclass(slots=True)
class MCPConfig:
    domain: str = "cluster"
    gitea: GiteaConfig = field(default_factory=GiteaConfig)
    argocd: ArgoCDConfig = field(default_factory=ArgoCDConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    llm_gateway_url: str = PLATFORM_LLM_GATEWAY_URL
    #: Empty in the platform: ai/agentgateway validates the Keycloak JWT in front
    #: of all eight servers (ADR-0025). Retained for the token-exchange path and
    #: for running a server standalone in development.
    oidc_issuer_url: str = ""
    oidc_client_id: str = ""
    #: Host header allow-list for the MCP transport's DNS-rebinding guard.
    #:
    #: The MCP SDK defaults this to localhost only, which is right for a laptop
    #: and WRONG in a Pod: agentgateway federates these servers by Service
    #: `backendRef`, so requests arrive with a Host of
    #: `adhar-ai-mcp-<domain>.adhar-system.svc.cluster.local:8080`, the Pod IP,
    #: or whatever the proxy chose — a set that cannot be enumerated ahead of
    #: time. Under the SDK default every one of those is answered `421 Invalid
    #: Host header`, which takes out the entire federated tool surface.
    #:
    #: `("*",)` — the default — turns the guard off. That is a deliberate,
    #: narrow trade: DNS rebinding is a *browser* attack against a loopback-bound
    #: dev server, and there is no browser on a Pod's loopback. In the platform
    #: the real boundary is the one ADR-0025 put in front of all eight servers:
    #: agentgateway validates the Keycloak JWT and authorizes per tool. Set
    #: `ADHAR_AI_MCP_ALLOWED_HOSTS` to a comma-separated list to switch the
    #: guard back on when a server is exposed some other way.
    allowed_hosts: tuple[str, ...] = ("*",)

    @property
    def dns_rebinding_protection(self) -> bool:
        """True when `allowed_hosts` is a real allow-list rather than `*`."""
        return "*" not in self.allowed_hosts

    @classmethod
    def from_env(cls, domain: str | None = None) -> MCPConfig:
        resolved = (domain or env("ADHAR_AI_MCP_DOMAIN", "MCP_DOMAIN", default="cluster")).lower()
        if resolved not in DOMAINS:
            raise ValueError(f"unknown MCP domain {resolved!r}; expected one of {DOMAINS}")
        return cls(
            domain=resolved,
            gitea=GiteaConfig.from_env(),
            argocd=ArgoCDConfig.from_env(),
            telemetry=TelemetryConfig.from_env(),
            llm_gateway_url=env(
                "LLM_GATEWAY_URL",
                "ADHAR_AI_LLM_GATEWAY_URL",
                default=PLATFORM_LLM_GATEWAY_URL,
            ).rstrip("/"),
            # Kept for the token EXCHANGE path (a caller's token -> a short-lived
            # RBAC-scoped Kubernetes token) and for local development. Per-server
            # token VALIDATION is gone: in the platform every request arrives
            # through ai/agentgateway, which validates the Keycloak JWT once for
            # all eight servers and authorizes per tool (ADR-0025), so the
            # manifests no longer set these at all and they are normally empty.
            oidc_issuer_url=env("OIDC_ISSUER_URL"),
            oidc_client_id=env("OIDC_CLIENT_ID", default="adhar-ai"),
            allowed_hosts=env_list(
                "ADHAR_AI_MCP_ALLOWED_HOSTS",
                "MCP_ALLOWED_HOSTS",
                default=("*",),
            ),
        )


# --------------------------------------------------------------------------- #
# LLM gateway
# --------------------------------------------------------------------------- #

#: Default model per provider. Anthropic is the platform default (ADR-0024 §4).
DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-5",
    "openai": "gpt-4o",
    "azure": "",  # Azure addresses a *deployment*, so there is no safe default.
    "openai-compatible": "",
    "ollama": "llama3.1",
    # Self-hosted inference on the platform. agentgateway routes any model name
    # with the `local/` prefix to the in-cluster serving stack — vLLM behind the
    # llm-d router — so the runtime can be pointed at a private model with a
    # single env var (ADHAR_AI_LLM_PROVIDER=local) and no key at all. The name
    # after the prefix must match what the model server was started with:
    # `local/default` is the alias BOTH llm-d profiles serve (ai/llm-d —
    # Qwen2.5-0.5B on CPU, Qwen3.6-27B-FP8 on one GPU), so the runtime does
    # not have to know which one the cluster installed. Name the real model
    # (`local/Qwen/Qwen3.6-27B-FP8`) when it matters.
    "local": "local/default",
}

#: The model the runtime falls back to when the primary fails — the
#: self-hosted one. This is the DEFAULT for the platform manifests to set
#: explicitly (ADHAR_AI_LLM_SECONDARY_MODEL); the code's own default is EMPTY,
#: because a laptop running the bundled gateway has no llm-d to fall back to
#: and a fallback that always fails is noise, not resilience.
SECONDARY_MODEL_PLATFORM = DEFAULT_MODELS["local"]

#: `claude` is the alias the platform manifests use for the Anthropic provider.
PROVIDER_ALIASES = {
    "claude": "anthropic",
    "anthropic": "anthropic",
    "openai": "openai",
    "azure": "azure",
    "azure-openai": "azure",
    "openai-compatible": "openai-compatible",
    "compatible": "openai-compatible",
    "ollama": "ollama",
    # Self-hosted inference through the platform gateway (ai/llm-d).
    "local": "local",
    "llm-d": "local",
    "vllm": "local",
}


@dataclass(slots=True)
class Budgets:
    per_user_daily_tokens: int = 2_000_000
    per_op_max_tool_calls: int = 40
    per_op_max_tokens: int = 400_000
    max_concurrent_sessions: int = 8
    rate_limit_requests_per_minute: int = 60

    @classmethod
    def from_env(cls) -> Budgets:
        return cls(
            per_user_daily_tokens=env_int("BUDGET_PER_USER_DAILY_TOKENS", default=2_000_000),
            per_op_max_tool_calls=env_int("BUDGET_PER_OP_MAX_TOOL_CALLS", default=40),
            per_op_max_tokens=env_int("BUDGET_PER_OP_MAX_TOKENS", default=400_000),
            max_concurrent_sessions=env_int("BUDGET_MAX_CONCURRENT_SESSIONS", default=8),
            rate_limit_requests_per_minute=env_int("RATE_LIMIT_REQUESTS_PER_MINUTE", default=60),
        )


@dataclass(slots=True)
class LLMConfig:
    provider: str = "anthropic"
    api_key: str = ""
    model: str = ""
    endpoint: str = ""
    budgets: Budgets = field(default_factory=Budgets)
    response_cache: bool = True

    @classmethod
    def from_env(cls) -> LLMConfig:
        raw = env(
            "ADHAR_AI_LLM_PROVIDER",  # this repo's canonical name
            "PROVIDER",  # key projected from the `adhar-ai-llm` secret
            "ADHAR_AI_DEFAULT_PROVIDER",  # static default in llm-gateway.yaml
            default="anthropic",
        ).lower()
        provider = PROVIDER_ALIASES.get(raw, raw)
        if provider not in DEFAULT_MODELS:
            raise ValueError(
                f"unknown LLM provider {raw!r}; expected one of {sorted(PROVIDER_ALIASES)}"
            )
        return cls(
            provider=provider,
            api_key=env("ADHAR_AI_LLM_API_KEY", "API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"),
            model=env("ADHAR_AI_LLM_MODEL", "MODEL", default=DEFAULT_MODELS[provider]),
            endpoint=env("ADHAR_AI_LLM_ENDPOINT", "ENDPOINT").rstrip("/"),
            budgets=Budgets.from_env(),
            response_cache=env("ADHAR_AI_RESPONSE_CACHE", default="enabled").lower() != "disabled",
        )

    @property
    def keyed(self) -> bool:
        """Ollama needs no key; everything else does. Unkeyed => read-only
        posture, reported by /healthz rather than crash-looping (ADR-0024 §9)."""
        return self.provider == "ollama" or bool(self.api_key)


# --------------------------------------------------------------------------- #
# Agent runtime
# --------------------------------------------------------------------------- #


@dataclass(slots=True)
class RuntimeEnv:
    llm_gateway_url: str = PLATFORM_LLM_GATEWAY_URL
    #: The model the loop NAMES when a request does not choose one. Under
    #: agentgateway the model name is the routing key, so a request without one
    #: falls through to the gateway's fallback rule rather than being routed.
    llm_model: str = ""
    #: The SECONDARY model: named instead when a completion on the primary
    #: fails after its retries (transport error, 5xx, an unkeyed gateway) —
    #: never on a budget refusal or a policy refusal, which are decisions.
    #: The platform sets `local/default`, the alias the self-hosted llm-d
    #: profiles serve, so every agentic feature keeps answering while the
    #: hosted provider is out. Empty disables the fallback.
    llm_secondary_model: str = ""
    #: The model the SMALL completions name: query rewrite and rerank (the
    #: runtime has no summary or title completions of its own; those are part
    #: of a run). The platform sets `local/fast` when it serves its own models.
    #: Empty means the primary, which is how the runtime behaved before.
    llm_fast_model: str = ""
    #: Sent as `model` on `/v1/embeddings`. The platform sets `local/embedding`
    #: when it serves its own models; empty omits the field, so the gateway's
    #: own embeddings route chooses — exactly the behaviour before.
    embedding_model: str = ""
    #: Whether the platform serves its own models (ai/adhar-models). Only
    #: informs what the runtime SAYS about its models; routing is by name.
    models_enabled: bool = False
    oidc_issuer_url: str = ""
    oidc_client_id: str = "adhar-ai"
    rag_dsn: str = ""
    #: The vector store (Qdrant), which holds the embeddings since 2026-10-11.
    #: Empty means no vector retrieval — the knowledge base then answers from
    #: its in-process lexical index, which is a real degradation and not an
    #: error: a platform without a vector store must still ground its answers.
    vector_url: str = ""
    vector_collection: str = "adhar_knowledge"
    vector_api_key: str = ""
    #: The knowledge graph (Neo4j). Empty keeps the graph on Postgres, which is
    #: where it still lives until the Cypher backend lands — the env is wired by
    #: the platform ahead of the code deliberately, so enabling it is a
    #: deployment decision rather than a release.
    graph_uri: str = ""
    graph_database: str = "neo4j"
    graph_username: str = ""
    graph_password: str = ""
    docs_path: str = ""
    #: A checkout of the `adhar` repository. When set, the package, environment
    #: and CLI paths below default to its subdirectories, which is how a
    #: workstation runs. In the cluster it is empty and the same content is
    #: read from Gitea (see `rag/trees.py`).
    repo_path: str = ""
    packages_path: str = ""
    environments_path: str = ""
    cli_path: str = ""
    #: The platform knowledge bundle the controller publishes (docs, examples,
    #: changelog, CLI reference of the running release); see `rag/bundle.py`.
    knowledge_path: str = ""

    @classmethod
    def from_env(cls) -> RuntimeEnv:
        repo = env("ADHAR_AI_REPO_PATH", default="").rstrip("/")

        def under(var: str, sub: str) -> str:
            explicit = env(var, default="")
            if explicit:
                return explicit
            return f"{repo}/{sub}" if repo else ""

        gateway_url = env(
            "LLM_GATEWAY_URL",
            "ADHAR_AI_LLM_GATEWAY_URL",
            default=PLATFORM_LLM_GATEWAY_URL,
        ).rstrip("/")
        return cls(
            llm_gateway_url=gateway_url,
            llm_model=env(
                "ADHAR_AI_LLM_MODEL", "MODEL", default=default_chat_model(gateway_url)
            ),
            llm_secondary_model=env("ADHAR_AI_LLM_SECONDARY_MODEL", "SECONDARY_MODEL", default=""),
            llm_fast_model=env("ADHAR_AI_FAST_MODEL", "FAST_MODEL", default=""),
            embedding_model=env("ADHAR_AI_EMBEDDING_MODEL", "EMBEDDING_MODEL", default=""),
            models_enabled=env_bool("ADHAR_AI_MODELS_ENABLED", "MODELS_ENABLED"),
            oidc_issuer_url=env("OIDC_ISSUER_URL"),
            oidc_client_id=env("OIDC_CLIENT_ID", default="adhar-ai"),
            rag_dsn=rag_dsn_from_env(),
            vector_url=env("ADHAR_AI_VECTOR_URL", default="").rstrip("/"),
            vector_collection=env("ADHAR_AI_VECTOR_COLLECTION", default="adhar_knowledge"),
            vector_api_key=env("ADHAR_AI_VECTOR_API_KEY", default=""),
            graph_uri=env("ADHAR_AI_GRAPH_URI", default=""),
            graph_database=env("ADHAR_AI_GRAPH_DATABASE", default="neo4j"),
            graph_username=env("ADHAR_AI_GRAPH_USERNAME", default=""),
            graph_password=env("ADHAR_AI_GRAPH_PASSWORD", default=""),
            docs_path=env(
                "ADHAR_AI_DOCS_PATH", default=f"{repo}/docs" if repo else "/etc/adhar-ai/docs"
            ),
            repo_path=repo,
            packages_path=under("ADHAR_AI_PACKAGES_PATH", "platform/stack/packages"),
            environments_path=under("ADHAR_AI_ENVIRONMENTS_PATH", "platform/stack/environments"),
            cli_path=under("ADHAR_AI_CLI_PATH", ""),
            knowledge_path=env("ADHAR_AI_KNOWLEDGE_PATH", default=""),
        )


def default_chat_model(gateway_url: str) -> str:
    """The chat model to name when none is configured.

    EMPTY on an Adhar platform — in a Pod, or pointed at the platform's
    agentgateway — so the runtime says it is not configured instead of sending
    a name the platform may not serve. agentgateway routes on the model name,
    and a vendor default it is not keyed for (`claude-sonnet-5` on a platform
    keyed for OpenRouter) fails at the provider with an error about the wrong
    thing; the console's literal `default` did exactly that on GCP (2026-12-06):
    "default is not a valid model ID". On a laptop with the bundled gateway the
    Anthropic default (ADR-0024 §4) still applies.
    """
    on_platform = bool(env("KUBERNETES_SERVICE_HOST")) or (
        gateway_url.rstrip("/") == PLATFORM_LLM_GATEWAY_URL.rstrip("/")
    )
    return "" if on_platform else DEFAULT_MODELS["anthropic"]


def rag_dsn_from_env() -> str:
    """`ADHAR_AI_RAG_DSN` wins; otherwise compose one from the manifest's
    RAG_DB_* env plus the CNPG-issued `adhar-ai-rag-app` secret (whose keys
    arrive lowercase via `envFrom`)."""
    dsn = env("ADHAR_AI_RAG_DSN", "RAG_DSN", "DATABASE_URL")
    if dsn:
        return dsn
    host = env("RAG_DB_HOST", "host")
    if not host:
        return ""
    name = env("RAG_DB_NAME", "dbname", default="adhar_ai_rag")
    port = env("RAG_DB_PORT", "port", default="5432")
    user = env("RAG_DB_USER", "username", "user", "PGUSER", default="adhar_ai")
    password = env("RAG_DB_PASSWORD", "password", "PGPASSWORD")
    auth = f"{user}:{password}@" if password else f"{user}@"
    return f"postgresql://{auth}{host}:{port}/{name}"
