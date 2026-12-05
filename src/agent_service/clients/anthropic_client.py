from functools import lru_cache

from anthropic import Anthropic

from agent_service.config import settings


@lru_cache
def get_anthropic_client() -> Anthropic:
    # The SDK retries rate limits/5xx twice by default; keep that, but bound
    # each attempt so a hung connection can't stall an investigation.
    return Anthropic(api_key=settings.anthropic_api_key, timeout=60.0)
