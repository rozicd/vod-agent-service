from datetime import datetime

from fastapi import APIRouter, HTTPException, status

from agent_service.schemas import Investigation
from agent_service.services import investigations

router = APIRouter(prefix="/investigations", tags=["investigations"])


@router.get("", response_model=list[Investigation])
def list_investigations(since: datetime | None = None) -> list[Investigation]:
    """Alert-triggered investigations, optionally only those started at or
    after `since` (ISO 8601, with timezone) — how the evaluation runner
    finds the investigations that belong to one injected fault."""
    return investigations.list_investigations(since=since)


@router.get("/{investigation_id}", response_model=Investigation)
def get_investigation(investigation_id: str) -> Investigation:
    investigation = investigations.get_investigation(investigation_id)
    if investigation is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "investigation not found")
    return investigation
