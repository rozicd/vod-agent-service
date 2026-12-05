import httpx
from fastapi import APIRouter
from fastapi.responses import JSONResponse

from agent_service.clients.jaeger import get_jaeger_client
from agent_service.clients.loki import get_loki_client
from agent_service.clients.prometheus import get_prometheus_client

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live")
def liveness() -> dict:
    """Process is up. No dependency checks — used for restart decisions."""
    return {"status": "ok"}


@router.get("/ready")
def readiness() -> JSONResponse:
    """Process can serve traffic — checks that the three observability
    backends are reachable. Deliberately does **not** check Anthropic: unlike
    the other three, a call to it costs real money, and a health probe
    firing every few seconds is not a cost this should incur. If Anthropic is
    actually down/unauthorized, that surfaces on the next real
    POST /investigate call instead (see services/agent.py's error handling).

    Also deliberately does **not** check knowledge-graph-service, for a
    different reason: unlike Prometheus/Loki/Jaeger, it's only used when
    a given request has `kg_enabled=True` — most investigations don't
    touch it at all. Marking this whole service "degraded" because the
    optional, per-request KG dependency is down would be wrong; that
    failure surfaces on the specific investigation that actually needed
    it instead (see tools/knowledge_graph.py's own error handling)."""
    checks = {
        "prometheus": _check(get_prometheus_client(), "/-/ready"),
        "loki": _check(get_loki_client(), "/ready"),
        "jaeger": _check(get_jaeger_client(), "/"),
    }
    healthy = all(checks.values())
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={"status": "ok" if healthy else "degraded", "checks": checks},
    )


def _check(client: httpx.Client, path: str) -> bool:
    try:
        response = client.get(path, timeout=2.0)
        return response.status_code < 500
    except httpx.HTTPError:
        return False
