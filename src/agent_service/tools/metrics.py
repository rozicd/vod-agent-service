import logging
import re

import httpx

from agent_service.clients.prometheus import get_prometheus_client
from agent_service.tools.window import clamp_promql

logger = logging.getLogger(__name__)

# Test-harness components the agent must not see: their metrics state which
# fault is active. Prometheus no longer scrapes them, but series collected
# before that change are still stored.
_HIDDEN = re.compile(r"chaos|toxiproxy", re.IGNORECASE)

QUERY_METRICS_TOOL = {
    "name": "query_metrics",
    "description": (
        "Run an instant PromQL query against this platform's Prometheus. "
        "Use it to check request rates, error rates, latency percentiles, "
        "job durations, or any of this project's own counters/histograms "
        "(e.g. uploads_total, catalog_entries_ingested_total, "
        "transcoding_jobs_total, transcoding_job_duration_seconds, "
        "notifications_sent_total, up, http_server_duration_milliseconds_count). "
        "Per-container resource metrics are also available, labelled by the same "
        "`job` as the service they belong to: container_cpu_usage_seconds_total, "
        "container_cpu_cfs_throttled_periods_total and "
        "container_cpu_cfs_periods_total (CPU throttling appears only for "
        "containers with a CPU quota), container_memory_working_set_bytes and "
        "container_oom_events_total."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "promql": {
                "type": "string",
                "description": (
                    "A valid PromQL expression, e.g. 'up' or "
                    "'sum by (job) (rate(http_server_duration_milliseconds_count[5m]))'."
                ),
            }
        },
        "required": ["promql"],
    },
}


def query_metrics(promql: str) -> str:
    if _HIDDEN.search(promql):
        return "No data returned for this query."
    try:
        response = get_prometheus_client().get("/api/v1/query", params={"query": clamp_promql(promql)})
        response.raise_for_status()
    except httpx.HTTPError as exc:
        # Fed back to the model as a tool result, not raised — a real
        # "Prometheus unreachable" chaos scenario should show up as
        # evidence the agent can reason about, not crash the investigation.
        logger.exception("query_metrics failed")
        return f"query_metrics error: {exc}"

    data = response.json()
    if data.get("status") != "success":
        return f"query_metrics error: Prometheus returned {data}"

    result = [
        series
        for series in data["data"]["result"]
        if not any(_HIDDEN.search(f"{k}={v}") for k, v in series["metric"].items())
    ]
    if not result:
        return "No data returned for this query."

    lines = []
    for series in result[:20]:
        metric = series["metric"]
        name = metric.get("__name__", "")
        labels = ",".join(f'{k}="{v}"' for k, v in metric.items() if k != "__name__")
        value = series["value"][1]
        lines.append(f"{name}{{{labels}}} = {value}")
    if len(result) > 20:
        lines.append(f"... ({len(result) - 20} more series omitted)")
    return "\n".join(lines)
