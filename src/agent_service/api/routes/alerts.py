from fastapi import APIRouter

from agent_service.schemas import AlertmanagerWebhook
from agent_service.services import investigations

router = APIRouter(prefix="/alerts", tags=["alerts"])


@router.post("")
def receive_alerts(payload: AlertmanagerWebhook) -> dict:
    """Alertmanager webhook receiver. Returns immediately — the
    investigations themselves run in a background thread pool (Alertmanager
    gives up on a webhook after ~10s, and one investigation can take tens of
    seconds). Always 200: a non-2xx would make Alertmanager retry and
    re-trigger investigations."""
    return {"outcome": investigations.handle_alert_webhook(payload)}


@router.get("/state")
def alert_state() -> dict:
    """Whether an alert-triggered incident is currently open (investigations
    started, alerts not yet resolved). The evaluation runner waits for this to
    go false before starting the next trial."""
    return {"incident_open": investigations.incident_open()}
