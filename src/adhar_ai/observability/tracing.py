"""OpenTelemetry spans, using the GenAI semantic conventions.

Metrics say the agent is slow. Traces say *why*: which tool it called four times,
which backend took ninety seconds, where in a plan-act-observe loop the time
went. For an agent that is the difference between a number and a diagnosis.

The attribute names follow the OTel **GenAI semantic conventions**
(`gen_ai.request.model`, `gen_ai.usage.input_tokens`, …) on purpose. ADR-0025
has agentgateway emitting exactly those for the LLM and MCP hops, and the
platform's Grafana dashboard queries them. Inventing a private naming scheme
here would produce two vocabularies for one request path and a dashboard that
only ever shows half of it.

**Entirely optional, and deliberately so.** The SDK is not a dependency. With it
absent, or with no endpoint configured, every function here is a no-op that
costs a branch. Telemetry must never be on the critical path of an agent that is
trying to tell somebody why production is down.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from ..config import env, env_bool
from ..platform_models import is_self_hosted, provider_for

log = logging.getLogger("adhar_ai.tracing")

#: Set once by `setup_tracing`. `None` means tracing is off and `span()` is a
#: no-op; it is never re-checked on the hot path.
_TRACER: Any = None

SERVICE_NAME = "adhar-ai"


def _redact(url: str) -> str:
    """An endpoint as it may appear in a log line: no userinfo, no query."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, parts.path, "", ""))
    except ValueError:
        return "<unparseable endpoint>"


def _otlp_targets() -> list[tuple[str, str, dict[str, str]]]:
    """Where spans go: `(protocol, traces endpoint, headers)` per exporter.

    Two independent targets, both optional, so the platform can send the same
    GenAI spans to its collector (Alloy -> Tempo/OpenLIT) AND to Langfuse:

    * the standard OTLP variables — `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` (used
      as given) or `OTEL_EXPORTER_OTLP_ENDPOINT` / `ADHAR_AI_OTLP_ENDPOINT`
      (gRPC as given; HTTP gains `/v1/traces`), `OTEL_EXPORTER_OTLP_PROTOCOL`
      (`grpc`, the default and what this module always spoke, or
      `http/protobuf`), and `OTEL_EXPORTER_OTLP_HEADERS` (`k=v,k=v`), which the
      exporter reads itself so a credential never passes through this module;
    * Langfuse's own OTLP endpoint — `LANGFUSE_HOST` (or `LANGFUSE_BASE_URL`)
      with `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`, sent as HTTP/protobuf
      to `<host>/api/public/otel/v1/traces` with Basic auth, which is the only
      protocol and auth Langfuse's OTLP endpoint accepts.
    """
    targets: list[tuple[str, str, dict[str, str]]] = []
    protocol = env(
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL", "OTEL_EXPORTER_OTLP_PROTOCOL", default="grpc"
    ).lower()
    explicit = env("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    base = env("ADHAR_AI_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT")
    if explicit:
        targets.append((protocol, explicit, {}))
    elif base:
        if protocol.startswith("http"):
            targets.append((protocol, f"{base.rstrip('/')}/v1/traces", {}))
        else:
            targets.append((protocol, base, {}))

    host = env("LANGFUSE_HOST", "LANGFUSE_BASE_URL").rstrip("/")
    public, secret = env("LANGFUSE_PUBLIC_KEY"), env("LANGFUSE_SECRET_KEY")
    if host and public and secret:
        token = base64.b64encode(f"{public}:{secret}".encode()).decode()
        targets.append(
            (
                "http/protobuf",
                f"{host}/api/public/otel/v1/traces",
                {"Authorization": f"Basic {token}"},
            )
        )
    elif host:
        log.warning("LANGFUSE_HOST is set without LANGFUSE_PUBLIC_KEY/SECRET_KEY; not exporting")
    return targets


def _exporter(protocol: str, endpoint: str, headers: dict[str, str]) -> Any:
    if protocol.startswith("http"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
            OTLPSpanExporter as HTTPSpanExporter,
        )

        return HTTPSpanExporter(endpoint=endpoint, headers=headers or None)
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter

    return OTLPSpanExporter(endpoint=endpoint, insecure=not endpoint.startswith("https"))


def setup_tracing(component: str) -> bool:
    """Install the OTLP exporters that are configured, if the SDK is present.

    Returns whether tracing is live, so `/healthz` can say so rather than
    leaving an operator guessing why their Tempo (or Langfuse) is empty.
    """
    global _TRACER

    if env_bool("ADHAR_AI_TRACING_DISABLED"):
        return False
    targets = _otlp_targets()
    if not targets:
        return False

    try:
        from opentelemetry import trace
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor
    except ModuleNotFoundError as exc:
        # The API ships with other dependencies; the SDK and exporters are the
        # optional `tracing` extra. Absent means off, not broken.
        log.info("tracing not installed (%s); set the `tracing` extra to enable it", exc)
        return False

    try:
        provider = TracerProvider(
            resource=Resource.create(
                {
                    "service.name": SERVICE_NAME,
                    "service.namespace": "adhar-system",
                    "adhar.io/component": component,
                    "adhar.io/origin": "adhar-ai",
                }
            )
        )
        live = []
        for protocol, endpoint, headers in targets:
            try:
                provider.add_span_processor(
                    BatchSpanProcessor(_exporter(protocol, endpoint, headers))
                )
                live.append(f"{_redact(endpoint)} ({protocol})")
            except Exception as exc:  # noqa: BLE001 - one bad target must not stop the other
                log.warning("tracing target %s unavailable: %s", _redact(endpoint), exc)
        if not live:
            return False
        trace.set_tracer_provider(provider)
        _TRACER = trace.get_tracer(SERVICE_NAME)
    except Exception as exc:  # noqa: BLE001
        log.warning("could not start tracing (%s); continuing without it", exc)
        return False

    # Endpoints only — never a header, which is where the credentials are.
    log.info("tracing to %s as %s/%s", ", ".join(live), SERVICE_NAME, component)
    return True


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Any]:
    """Open a span, or do nothing if tracing is off.

    Records an exception on the span and re-raises it, so a failed run is
    visible as a failed trace rather than a trace that simply stops.
    """
    if _TRACER is None:
        yield None
        return
    with _TRACER.start_as_current_span(name) as current:
        try:
            for key, value in attributes.items():
                if value is not None:
                    current.set_attribute(key, value)
        except Exception:  # noqa: BLE001
            pass
        try:
            yield current
        except Exception as exc:
            try:
                current.record_exception(exc)
                from opentelemetry.trace import Status, StatusCode

                current.set_status(Status(StatusCode.ERROR, str(exc)))
            except Exception:  # noqa: BLE001
                pass
            raise


def set_usage(current: Any, usage: dict | None) -> None:
    """Attach GenAI usage attributes, matching what agentgateway emits."""
    if current is None or not usage:
        return
    try:
        for key, attribute in (
            ("prompt_tokens", "gen_ai.usage.input_tokens"),
            ("input_tokens", "gen_ai.usage.input_tokens"),
            ("completion_tokens", "gen_ai.usage.output_tokens"),
            ("output_tokens", "gen_ai.usage.output_tokens"),
            ("cost_usd", "gen_ai.usage.cost_usd"),
        ):
            if (value := usage.get(key)) is not None:
                current.set_attribute(attribute, value)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------------------- #
# GenAI semantic conventions
# --------------------------------------------------------------------------- #

#: Opt-in for prompt and completion CONTENT on spans. Off by default: a prompt
#: carries tool output from the cluster — log lines, object fields — and a
#: trace store is read by more people than the runtime is. The standard
#: OpenTelemetry instrumentation variable is honoured too.
CAPTURE_CONTENT_ENV = (
    "ADHAR_AI_GENAI_CAPTURE_CONTENT",
    "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT",
)
#: Ceiling on one captured content attribute. A system prompt with grounding is
#: tens of kilobytes; collectors drop oversized attributes silently.
CONTENT_CHARS = 16_000


def capture_content() -> bool:
    return env_bool(*CAPTURE_CONTENT_ENV)


def genai_request_attributes(
    operation: str, model: str, *, server: str = "", max_tokens: int | None = None
) -> dict[str, Any]:
    """The request half of an OTel GenAI client span (`chat`, `embeddings`).

    `gen_ai.provider.name` is where the gateway routes the model name, and
    `adhar.model.self_hosted` says whether that is inside this cluster — the
    one fact a Langfuse or OpenLIT view of this runtime is most often asked.
    `gen_ai.system` is kept alongside for consumers of the older convention.
    """
    provider = provider_for(model)
    attributes: dict[str, Any] = {
        "gen_ai.operation.name": operation,
        "gen_ai.provider.name": provider,
        "gen_ai.system": provider,
        "gen_ai.request.model": model or None,
        "gen_ai.request.max_tokens": max_tokens,
        "adhar.model.self_hosted": is_self_hosted(model),
    }
    if server:
        try:
            parts = urlsplit(server)
            attributes["server.address"] = parts.hostname
            attributes["server.port"] = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            pass
    return attributes


def _truncate(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str, ensure_ascii=False)
    if len(text) > CONTENT_CHARS:
        return text[:CONTENT_CHARS] + f"…[{len(text) - CONTENT_CHARS} more characters]"
    return text


def record_input(current: Any, messages: Any) -> None:
    """`gen_ai.input.messages`, only when content capture is on."""
    if current is None or not messages or not capture_content():
        return
    try:
        current.set_attribute("gen_ai.input.messages", _truncate(messages))
    except Exception:  # noqa: BLE001
        pass


def set_response(current: Any, payload: Any, *, embeddings: bool = False) -> None:
    """The response half: model, id, finish reasons, usage — and the output
    messages when content capture is on. Never raises."""
    if current is None or not isinstance(payload, dict):
        return
    try:
        if model := payload.get("model"):
            current.set_attribute("gen_ai.response.model", str(model))
        if response_id := payload.get("id"):
            current.set_attribute("gen_ai.response.id", str(response_id))
        choices = payload.get("choices") or []
        reasons = [str(c.get("finish_reason")) for c in choices if c.get("finish_reason")]
        if reasons:
            current.set_attribute("gen_ai.response.finish_reasons", reasons)
        if embeddings and (rows := payload.get("data")):
            first = (rows[0] or {}).get("embedding") or []
            current.set_attribute("gen_ai.embeddings.dimension.count", len(first))
        if not embeddings and choices and capture_content():
            current.set_attribute(
                "gen_ai.output.messages",
                _truncate([c.get("message") for c in choices if c.get("message")]),
            )
    except Exception:  # noqa: BLE001
        pass
    set_usage(current, payload.get("usage"))
