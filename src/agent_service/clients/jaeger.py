from functools import lru_cache

import httpx

from agent_service.config import settings


@lru_cache
def get_jaeger_client() -> httpx.Client:
    """Talks to jaeger-query's `/api/traces` — an internal, intentionally
    undocumented API (Jaeger's own docs say so explicitly), not a stable
    public contract. It's what Jaeger's own UI and Grafana's Jaeger
    datasource both use under the hood, and its shape has been stable for
    a long time, but if a Jaeger upgrade ever changes it, this is the
    first place to check."""
    return httpx.Client(base_url=settings.jaeger_base_url, timeout=10.0)
