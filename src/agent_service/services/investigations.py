import json
import logging
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

from opentelemetry import metrics

from agent_service.config import settings
from agent_service.schemas import (
    Alert,
    AlertmanagerWebhook,
    AlertSummary,
    Investigation,
    InvestigationStatus,
    TokenUsage,
    ToolCallRecord,
)
from agent_service.services import detection_mode
from agent_service.services.agent import parse_root_cause, run_investigation
from agent_service.tools.window import evidence_window

logger = logging.getLogger(__name__)

_meter = metrics.get_meter(__name__)
_alert_notifications_total = _meter.create_counter(
    "agent_alert_notifications_total",
    unit="1",
    description="Alertmanager notifications received, by outcome",
)

# Variants of one alert run in parallel; a small fixed pool is enough (one
# thread per variant, and a fault produces one notification at a time).
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="investigation")
_lock = threading.Lock()  # guards the JSONL file
_trigger_lock = threading.Lock()  # makes "cooldown check + start" atomic


def _now() -> datetime:
    return datetime.now(UTC)


def _append(event: str, investigation_id: str, **fields) -> None:
    record = {"event": event, "investigation_id": investigation_id, "timestamp": _now().isoformat(), **fields}
    path = Path(settings.investigations_path)
    with _lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(record, default=str) + "\n")


def _read_events() -> list[dict]:
    path = Path(settings.investigations_path)
    if not path.exists():
        return []
    with _lock:
        lines = path.read_text().splitlines()
    return [json.loads(line) for line in lines]


def list_investigations(since: datetime | None = None) -> list[Investigation]:
    found: dict[str, Investigation] = {}
    for record in _read_events():
        if record["event"] == "incident_closed":
            continue
        iid = record["investigation_id"]
        if record["event"] == "started":
            alerts = [AlertSummary(**a) for a in record["alerts"]]
            starts = [a.starts_at for a in alerts if a.starts_at]
            found[iid] = Investigation(
                investigation_id=iid,
                kg_enabled=record["kg_enabled"],
                trigger=record.get("trigger"),
                alerts=alerts,
                alert_started_at=min(starts) if starts else None,
                started_at=record["timestamp"],
                status=InvestigationStatus.RUNNING,
            )
        elif record["event"] == "finished" and iid in found:
            inv = found[iid]
            inv.finished_at = datetime.fromisoformat(record["timestamp"])
            inv.status = InvestigationStatus(record["status"])
            inv.answer = record["answer"]
            inv.root_cause = record["root_cause"]
            inv.tool_calls = [ToolCallRecord(**t) for t in record["tool_calls"]]
            inv.usage = TokenUsage(**record.get("usage", {}))
            inv.forced_conclusion = record.get("forced_conclusion", False)
    result = list(found.values())
    if since is not None:
        result = [i for i in result if i.started_at >= since]
    return result


def get_investigation(investigation_id: str) -> Investigation | None:
    return next((i for i in list_investigations() if i.investigation_id == investigation_id), None)


def _summarize(alert: Alert) -> AlertSummary:
    return AlertSummary(
        alertname=alert.labels.get("alertname", "unknown"),
        job=alert.labels.get("job"),
        severity=alert.labels.get("severity"),
        summary=alert.annotations.get("summary"),
        starts_at=alert.startsAt,
    )


def build_question(alerts: list[AlertSummary]) -> str:
    """The investigation prompt: the alerts as observed — symptoms only. No
    scenario, ground truth or root-cause hint ever goes in here."""
    lines = ["Monitoring alerts have fired for this platform:"]
    for a in alerts:
        since = f" (firing since {a.starts_at.isoformat()})" if a.starts_at else ""
        lines.append(f"- [{a.severity or 'unknown'}] {a.alertname} on {a.job or 'unknown'}: {a.summary or ''}{since}")
    lines.append("\nInvestigate: determine what is wrong and identify the root cause.")
    return "\n".join(lines)


def _variants() -> list[bool]:
    mapping = {"kg_off": False, "kg_on": True}
    names = [v.strip() for v in settings.alert_investigation_variants.split(",") if v.strip()]
    unknown = [n for n in names if n not in mapping]
    if unknown:
        raise ValueError(f"unknown alert_investigation_variants {unknown}; use kg_off and/or kg_on")
    return [mapping[n] for n in names]


def incident_open() -> bool:
    """True from the first firing notification that started investigations
    until Alertmanager reports the alerts resolved (an `incident_closed`
    event) — or until `alert_cooldown_seconds` have passed, as a safety cap
    for an alert that never resolves.

    One fault is one incident: follow-up notifications while it is open are
    suppressed, and the next fault investigates again as soon as this one
    resolves — without waiting out a fixed timer, which is what lets the
    evaluation runner start the next trial the moment alerts clear.
    """
    last_started = last_closed = None
    for record in _read_events():
        ts = datetime.fromisoformat(record["timestamp"])
        if record["event"] == "started":
            last_started = ts
        elif record["event"] == "incident_closed":
            last_closed = ts
    if last_started is None:
        return False
    if last_closed is not None and last_closed >= last_started:
        return False
    return _now() - last_started < timedelta(seconds=settings.alert_cooldown_seconds)


def try_start_incident(firing: list[Alert], group_key: str, trigger: str) -> str:
    """Start investigations for `firing` unless an incident is already open.
    Shared by both detectors, so one fault is one incident whichever of them
    sees it first. Returns `started`, `suppressed` or `disabled`."""
    if not settings.alert_investigations_enabled:
        return "disabled"
    with _trigger_lock:
        if incident_open():
            return "suppressed"
        _start(firing, group_key, trigger)
        return "started"


def close_incident() -> bool:
    """Mark the open incident (if any) as resolved. Returns whether one was open."""
    with _trigger_lock:
        if incident_open():
            _append("incident_closed", "-")
            return True
    return False


def handle_alert_webhook(payload: AlertmanagerWebhook) -> str:
    """Decide what an Alertmanager notification means. Returns the outcome
    (`started`/`resolved`/`disabled`/`suppressed`/`ignored`) — also the metric
    label. `ignored`: the rule-based detector is switched off (detector mode
    "polling"), so Alertmanager's notifications must not start or close anything."""
    if not detection_mode.rules_enabled():
        outcome = "ignored"
    elif not settings.alert_investigations_enabled:
        outcome = "disabled"
    else:
        firing = [a for a in payload.alerts if a.status == "firing"]
        if not firing:
            outcome = "resolved"
            close_incident()
        else:
            outcome = try_start_incident(firing, payload.groupKey, trigger="alertmanager")
    _alert_notifications_total.add(1, {"outcome": outcome})
    logger.info("alert notification group=%s outcome=%s", payload.groupKey, outcome)
    return outcome


def _start(firing: list[Alert], group_key: str, trigger: str) -> None:
    summaries = [_summarize(a) for a in firing]
    question = build_question(summaries)
    starts = [a.startsAt for a in firing if a.startsAt]
    not_before = min(starts) - timedelta(seconds=settings.evidence_lead_seconds) if starts else None
    for kg_enabled in _variants():
        investigation_id = uuid.uuid4().hex[:12]
        _append(
            "started",
            investigation_id,
            kg_enabled=kg_enabled,
            trigger=trigger,
            group_key=group_key,
            alerts=[s.model_dump(mode="json") for s in summaries],
        )
        _executor.submit(_run, investigation_id, question, kg_enabled, not_before)


def _run(investigation_id: str, question: str, kg_enabled: bool, not_before: datetime | None = None) -> None:
    try:
        with evidence_window(not_before):
            result = run_investigation(question, kg_enabled=kg_enabled, structured_conclusion=True)
        if result.inconclusive:
            # run_investigation folds both "ran out of iterations" and
            # "the LLM API failed" into inconclusive; the latter starts with this.
            status = (
                InvestigationStatus.ERROR
                if result.answer.startswith("Investigation failed:")
                else InvestigationStatus.INCONCLUSIVE
            )
        else:
            status = InvestigationStatus.CONCLUDED
        _append(
            "finished",
            investigation_id,
            status=status.value,
            answer=result.answer,
            root_cause=parse_root_cause(result.answer),
            forced_conclusion=result.forced_conclusion,
            tool_calls=[t.model_dump() for t in result.tool_calls],
            usage=result.usage.model_dump(),
        )
    except Exception as exc:
        logger.exception("investigation %s crashed", investigation_id)
        _append(
            "finished",
            investigation_id,
            status=InvestigationStatus.ERROR.value,
            answer=f"Investigation crashed: {exc}",
            root_cause=None,
            tool_calls=[],
        )
