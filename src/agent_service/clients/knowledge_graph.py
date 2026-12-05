from functools import lru_cache

import httpx

from agent_service.config import settings


@lru_cache
def get_knowledge_graph_client() -> httpx.Client:
    return httpx.Client(base_url=settings.knowledge_graph_base_url, timeout=10.0)
