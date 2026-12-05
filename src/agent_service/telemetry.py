from fastapi import FastAPI
from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.exporter.prometheus import PrometheusMetricReader
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import start_http_server

from agent_service.config import settings


def setup_telemetry(app: FastAPI | None = None) -> None:
    """Wire up traces (OTLP -> Jaeger) and metrics (OTel SDK -> Prometheus
    scrape endpoint), same pattern as every other service in this project.

    No `BotocoreInstrumentor` here — unlike every other service, this one
    touches no AWS/LocalStack at all. `HTTPXClientInstrumentor` matters more
    here than anywhere else so far: it covers not just this service's own
    calls to Prometheus/Loki/Jaeger's query APIs (clients/*.py) but also the
    `anthropic` SDK's own outbound calls, since it's built on httpx under the
    hood — so a call out to Anthropic shows up as its own span too, not a black
    box inside this service's request span.
    """
    resource = Resource.create(
        {
            "service.name": settings.service_name,
            "deployment.environment": settings.environment,
        }
    )

    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(endpoint=settings.otel_exporter_otlp_endpoint, insecure=True)
        )
    )
    trace.set_tracer_provider(tracer_provider)

    reader = PrometheusMetricReader()
    meter_provider = MeterProvider(resource=resource, metric_readers=[reader])
    metrics.set_meter_provider(meter_provider)
    start_http_server(port=settings.otel_metrics_port)

    if app is not None:
        FastAPIInstrumentor.instrument_app(app)
    HTTPXClientInstrumentor().instrument()
