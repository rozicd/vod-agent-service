import os

# Settings has required, no-default fields (see config.py) — give them
# throwaway values so importing the app in tests doesn't need real credentials.
os.environ.setdefault("ANTHROPIC_API_KEY", "test")
os.environ.setdefault("ANTHROPIC_MODEL", "test-model")

import time

import pytest

from agent_service.config import settings


@pytest.fixture(autouse=True)
def isolated_state(tmp_path):
    original = (settings.investigations_path, settings.alert_investigations_enabled,
                settings.alert_investigation_variants, settings.alert_cooldown_seconds)
    settings.investigations_path = str(tmp_path / "investigations.jsonl")
    settings.alert_investigations_enabled = True
    settings.alert_investigation_variants = "kg_off,kg_on"
    settings.alert_cooldown_seconds = 900
    from agent_service.services import detection_mode
    from agent_service.services.detector import detector

    detection_mode._mode = "rules"
    detector.reset()
    detector.detections.clear()
    yield
    # Investigations run on a background thread pool: let any still in flight
    # finish before settings (and the temp path) are reset under them.
    from agent_service.services import investigations

    deadline = time.time() + 5
    while time.time() < deadline and any(
        i.finished_at is None for i in investigations.list_investigations()
    ):
        time.sleep(0.02)
    (settings.investigations_path, settings.alert_investigations_enabled,
     settings.alert_investigation_variants, settings.alert_cooldown_seconds) = original
