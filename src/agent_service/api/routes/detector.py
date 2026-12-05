from typing import Literal

from fastapi import APIRouter
from pydantic import BaseModel

from agent_service.services import detection_mode
from agent_service.services.detector import detector

router = APIRouter(prefix="/detector", tags=["detector"])


class DetectorModeRequest(BaseModel):
    mode: Literal["rules", "polling", "both"]


@router.get("")
def get_detector() -> dict:
    """Current detection mode plus what the polling detector is tracking and
    its recent detections (readable without spending LLM calls)."""
    return detector.snapshot()


@router.put("")
def set_detector(request: DetectorModeRequest) -> dict:
    """Switch what may start investigations: Prometheus alert rules (`rules`),
    the polling detector (`polling`) or `both`. Used by the evaluation runner
    to compare detectors; the polling detector starts from a clean slate on
    every change."""
    detection_mode.set_mode(request.mode)
    return detector.snapshot()
