import logging
import re
import time

import httpx

from agent_service.clients.loki import get_loki_client
from agent_service.tools.window import window_seconds

logger = logging.getLogger(__name__)

# Test-harness components the agent must not see: their logs and metrics state
# which fault is active. They are also dropped at collection time, but data
# collected before that change is still in Loki/Prometheus.
_HIDDEN = re.compile(r"chaos|toxiproxy", re.IGNORECASE)

SEARCH_LOGS_TOOL = {
    "name": "search_logs",
    "description": (
        'Search recent container logs via Loki using a LogQL query, e.g. '
        '\'{container=~"vod-infra-transcoding.*"} |= "error"\' or '
        '\'{container="vod-infra-catalog-service-1"}\'. Container names follow '
        "the pattern vod-infra-<service-name>-1 (workers are separate "
        "containers too, e.g. vod-infra-transcoding-service-worker-1). "
        'To match several words use one regex filter, e.g. |~ "error|502|timeout"; '
        "LogQL has no `or` between line filters."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "logql": {"type": "string", "description": "A LogQL query."},
            "lookback_minutes": {
                "type": "integer",
                "description": "How far back to search, in minutes. Defaults to 15.",
            },
        },
        "required": ["logql"],
    },
}


def search_logs(logql: str, lookback_minutes: int = 15) -> str:
    if _HIDDEN.search(logql):
        return f"No log lines matched this query in the last {lookback_minutes} minutes."
    end_ns = time.time_ns()
    lookback_seconds = window_seconds(lookback_minutes * 60)
    start_ns = end_ns - int(lookback_seconds * 1_000_000_000)
    lookback_minutes = round(lookback_seconds / 60, 1)  # what is actually searched, for the messages below

    try:
        response = get_loki_client().get(
            "/loki/api/v1/query_range",
            params={
                "query": logql,
                "start": start_ns,
                "end": end_ns,
                "limit": 50,
                "direction": "backward",
            },
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        logger.exception("search_logs failed")
        return f"search_logs error: {exc}"

    data = response.json()
    if data.get("status") != "success":
        return f"search_logs error: Loki returned {data}"

    streams = data["data"]["result"]
    if not streams:
        return f"No log lines matched this query in the last {lookback_minutes} minutes."

    lines = []
    for stream in streams:
        container = stream["stream"].get("container", "?")
        if _HIDDEN.search(container):
            continue
        for _ts_ns, line in stream["values"]:
            lines.append(f"[{container}] {line}")
    if not lines:
        return f"No log lines matched this query in the last {lookback_minutes} minutes."
    return "\n".join(lines[:50])
