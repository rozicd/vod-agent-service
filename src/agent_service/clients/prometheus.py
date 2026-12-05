from functools import lru_cache

import httpx

from agent_service.config import settings


@lru_cache
def get_prometheus_client() -> httpx.Client:
    return httpx.Client(base_url=settings.prometheus_base_url, timeout=10.0)
