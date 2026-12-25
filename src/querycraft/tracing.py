"""Distributed tracing with OpenTelemetry, exported to Langfuse.

Every question becomes one trace:

    ask                       (root: question in, answer out, status)
      llm.sql                 (generation: model, messages, tokens, cost)
      sql.execute             (the SQL, rows returned, or why it was rejected)
      llm.sql                 (repair, if the SQL failed)
      sql.execute
      llm.answer              (generation: rows -> plain-language answer)

The code only speaks OpenTelemetry, the vendor-neutral standard. Langfuse is
just the OTLP endpoint it is sent to; switching to Grafana Tempo, Honeycomb or
Datadog means changing the exporter, not the instrumentation.

A tracer provider is always installed, even with no exporter, so every question
gets a real trace id. That id is stored in the audit table and in log lines,
which ties the database row, the logs and the Langfuse trace together.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SpanExporter,
)
from opentelemetry.trace import Status, StatusCode

from querycraft import __version__
from querycraft.config import Settings

log = logging.getLogger(__name__)

TRACER_NAME = "querycraft"
_provider: TracerProvider | None = None
_global_set = False

# Attributes copied onto EVERY span of the current trace (Langfuse can only
# filter by user/session/tags/release when each span carries them).
_trace_attrs: ContextVar[Mapping[str, Any] | None] = ContextVar(
    "querycraft_trace_attrs", default=None
)


class _TraceAttributesProcessor(SpanProcessor):
    def on_start(self, span: Span, parent_context: otel_context.Context | None = None) -> None:
        attrs = _trace_attrs.get()
        if attrs:
            span.set_attributes(attrs)

    def on_end(self, span: ReadableSpan) -> None:
        return None

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return True


def langfuse_headers(settings: Settings) -> dict[str, str] | None:
    """OTLP headers for Langfuse (None if no secret key is configured).

    With a public key: HTTP Basic (public:secret), the long-standing scheme.
    Without one: Bearer secret key plus project id, the newer scheme.
    """
    secret = settings.langfuse_secret_key
    if secret is None:
        return None
    headers = {"x-langfuse-ingestion-version": "4"}
    public = settings.langfuse_public_key
    if public is not None:
        token = f"{public.get_secret_value()}:{secret.get_secret_value()}"
        headers["Authorization"] = "Basic " + base64.b64encode(token.encode()).decode()
    else:
        headers["Authorization"] = f"Bearer {secret.get_secret_value()}"
    if settings.langfuse_project_id:
        headers["langfuse-project-id"] = settings.langfuse_project_id
    return headers


def langfuse_endpoint(settings: Settings) -> str:
    return settings.langfuse_host.rstrip("/") + "/api/public/otel/v1/traces"


def langfuse_exporter(settings: Settings) -> SpanExporter | None:
    """OTLP/HTTP exporter for Langfuse, or None if keys are missing."""
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    headers = langfuse_headers(settings)
    if headers is None:
        return None
    return OTLPSpanExporter(endpoint=langfuse_endpoint(settings), headers=headers, timeout=10)


def init_tracing(settings: Settings, exporter: SpanExporter | None = None) -> TracerProvider:
    """Install the global tracer provider (once). Pass `exporter` in tests."""
    global _provider
    if _provider is not None:
        return _provider
    resource = Resource.create(
        {
            "service.name": "querycraft",
            "service.version": __version__,
            "deployment.environment.name": settings.environment,
        }
    )
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(_TraceAttributesProcessor())
    if exporter is None:
        if settings.tracing_exporter == "langfuse":
            exporter = langfuse_exporter(settings)
            if exporter is None:
                log.info("tracing: LANGFUSE_SECRET_KEY not set; traces stay local")
        elif settings.tracing_exporter == "console":
            exporter = ConsoleSpanExporter()
    if exporter is not None:
        provider.add_span_processor(BatchSpanProcessor(exporter))
    global _global_set
    if not _global_set:  # OpenTelemetry allows setting the global provider only once
        trace.set_tracer_provider(provider)
        _global_set = True
    _provider = provider
    return provider


def shutdown_tracing() -> None:
    """Flush queued spans (the CLI exits right after a question)."""
    global _provider
    if _provider is not None:
        _provider.shutdown()
        _provider = None


def tracer() -> trace.Tracer:
    if _provider is not None:
        return _provider.get_tracer(TRACER_NAME, __version__)
    return trace.get_tracer(TRACER_NAME, __version__)


@contextmanager
def trace_attributes(attrs: Mapping[str, Any]) -> Iterator[None]:
    """Attach attributes to every span started inside this block."""
    token = _trace_attrs.set({**(_trace_attrs.get() or {}), **attrs})
    try:
        yield
    finally:
        _trace_attrs.reset(token)


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None


def trace_url(settings: Settings, trace_id: str | None) -> str | None:
    """Link to the trace in Langfuse, when the project id is known."""
    if not trace_id or not settings.langfuse_project_id or settings.langfuse_secret_key is None:
        return None
    host = settings.langfuse_host.rstrip("/")
    return f"{host}/project/{settings.langfuse_project_id}/traces/{trace_id}"


def as_json(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def mark_error(span: trace.Span, message: str) -> None:
    span.set_status(Status(StatusCode.ERROR, message))
    span.set_attribute("langfuse.observation.level", "ERROR")
    span.set_attribute("langfuse.observation.status_message", message)
