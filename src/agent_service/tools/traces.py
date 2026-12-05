import logging
import time

import httpx

from agent_service.clients.jaeger import get_jaeger_client
from agent_service.tools.window import window_seconds

logger = logging.getLogger(__name__)

GET_TRACES_TOOL = {
    "name": "get_traces",
    "description": (
        "Fetch recent traces for a service from Jaeger. Service names "
        "match this platform's OTel service.name values, e.g. "
        "'upload-service', 'catalog-service', 'catalog-service-worker', "
        "'catalog-service-transcoding-worker', 'transcoding-service', "
        "'transcoding-service-worker', 'delivery-service', "
        "'notification-service', 'notification-service-worker'. Returns "
        "each trace's total duration and a per-span breakdown (which "
        "service handled each span, and how long it took) — the "
        "delivery-service -> catalog-service hop is the one synchronous "
        "cross-service call in this system and shows up as two spans in "
        "one trace."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "service": {"type": "string", "description": "The service.name to fetch traces for."},
            "operation": {
                "type": "string",
                "description": "Optional: filter to one operation/span name.",
            },
            "lookback_minutes": {
                "type": "integer",
                "description": "How far back to search. Defaults to 15.",
            },
            "limit": {"type": "integer", "description": "Max traces to return. Defaults to 20."},
        },
        "required": ["service"],
    },
}


def get_traces(
    service: str,
    operation: str | None = None,
    lookback_minutes: int = 15,
    limit: int = 20,
) -> str:
    end_us = int(time.time() * 1_000_000)
    lookback_seconds = window_seconds(lookback_minutes * 60)
    start_us = end_us - int(lookback_seconds * 1_000_000)
    lookback_minutes = round(lookback_seconds / 60, 1)  # what is actually searched, for the messages below

    params: dict[str, str | int] = {
        "service": service,
        "start": start_us,
        "end": end_us,
        "limit": limit,
    }
    if operation:
        params["operation"] = operation

    try:
        response = get_jaeger_client().get("/api/traces", params=params)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.exception("get_traces failed")
        return f"get_traces error: {exc}"

    data = response.json()
    traces = data.get("data") or []
    if not traces:
        return f"No traces found for service={service!r} in the last {lookback_minutes} minutes."

    lines = []
    for trace in traces[:limit]:
        spans = trace.get("spans", [])
        if not spans:
            continue
        processes = trace.get("processes", {})
        trace_start = min(s["startTime"] for s in spans)
        trace_end = max(s["startTime"] + s["duration"] for s in spans)
        lines.append(
            f"trace {trace['traceID']} — {(trace_end - trace_start) / 1000:.1f}ms, {len(spans)} spans"
        )
        for span in sorted(spans, key=lambda s: s["startTime"])[:10]:
            op = span.get("operationName", "?")
            svc = processes.get(span.get("processID"), {}).get("serviceName", "?")
            duration_ms = span["duration"] / 1000
            lines.append(f"  - [{svc}] {op}: {duration_ms:.1f}ms")
    return "\n".join(lines)
