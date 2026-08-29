"""OpenTelemetry tracing and logs.

Spans are created unconditionally throughout the app. Without an exporter
configured the global provider stays a no-op, so the instrumentation costs
nothing and nothing has to be guarded by an `if enabled` check.
"""

import logging

from opentelemetry import trace
from opentelemetry._logs import set_logger_provider
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter

from app.config import OTEL_CONSOLE as CONSOLE
from app.config import OTEL_ENDPOINT as ENDPOINT
from app.config import OTEL_SERVICE_NAME as SERVICE_NAME

ENABLED = bool(ENDPOINT or CONSOLE)

tracer = trace.get_tracer(SERVICE_NAME)

def setup(app=None) -> None:
    app_log = logging.getLogger("talkit")
    app_log.setLevel(logging.INFO)
    if not any(isinstance(h, logging.StreamHandler) for h in app_log.handlers):
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter("%(levelname)s:     %(name)s %(message)s"))
        app_log.addHandler(console)

    if not ENABLED:
        return

    resource = Resource.create({"service.name": SERVICE_NAME})

    provider = TracerProvider(resource=resource)
    if ENDPOINT:
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    if CONSOLE:
        provider.add_span_processor(BatchSpanProcessor(ConsoleSpanExporter()))
    trace.set_tracer_provider(provider)

    if ENDPOINT:
        logs = LoggerProvider(resource=resource)
        logs.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
        set_logger_provider(logs)
        logging.getLogger().addHandler(LoggingHandler(logger_provider=logs))

    if app is not None:
        FastAPIInstrumentor.instrument_app(app, excluded_urls="/api/health,/static/.*",
                                           exclude_spans=["send", "receive"])
    HTTPXClientInstrumentor().instrument()
