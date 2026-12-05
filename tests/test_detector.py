"""The polling detector, driven by a fake Prometheus whose series we control."""

import time
from datetime import UTC, datetime

import pytest

from agent_service.config import settings
from agent_service.schemas import AlertmanagerWebhook, TokenUsage, ToolCallRecord
from agent_service.services import detection_mode, investigations
from agent_service.services.agent import InvestigationResult
from agent_service.services.detector import (
    SIGNALS,
    Baseline,
    Detector,
    baseline_of,
    judge,
)

LATENCY, ERRORS, DOWN, THROTTLE, OOM = SIGNALS
STEP = 15.0
T0 = 1_800_000_000.0  # the instant the fault begins in the scenarios below


class FakeProm:
    """Serves `values[signal_key][job](t) -> float | None` as range-query series."""

    def __init__(self, values: dict[str, dict[str, callable]]):
        self.values = values
        self.by_promql = {s.promql: s.key for s in SIGNALS}

    def fetch(self, promql, start, end, step):
        key = self.by_promql[promql]
        out = {}
        for job, fn in self.values.get(key, {}).items():
            points, t = [], start
            while t <= end + 1e-6:
                v = fn(t)
                if v is not None:
                    points.append((t, v))
                t += step
            out[job] = points
        return out


def fault_at(normal, faulty, start=T0, end=None):
    return lambda t: faulty if t >= start and (end is None or t < end) else normal


def make(values, **kw) -> tuple[Detector, FakeProm]:
    prom = FakeProm(values)
    return Detector(fetch=prom.fetch, rules_firing=lambda: kw.get("rules_firing", False)), prom


def run_ticks(detector, first, count):
    return [detector.tick(first + i * STEP) for i in range(count)]


@pytest.fixture(autouse=True)
def fast_group_wait(monkeypatch):
    monkeypatch.setattr(settings, "detector_group_wait_seconds", 0)
    detection_mode.set_mode("polling")


def fake_run(calls):
    def run(question, kg_enabled=False, structured_conclusion=False):
        calls.append((question, kg_enabled))
        return InvestigationResult(
            answer="Slow.\nROOT_CAUSE: delivery-service",
            tool_calls=[ToolCallRecord(name="query_metrics", arguments={})],
            usage=TokenUsage(),
        )

    return run


def wait_finished(n, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        done = [i for i in investigations.list_investigations() if i.finished_at]
        if len(done) >= n:
            return done
        time.sleep(0.05)
    raise AssertionError("investigations did not finish")


# ---- judge: the statistics ----


def test_flat_baseline_flags_a_large_latency_jump():
    v = judge(LATENCY, Baseline(40, 0), 600, 4.0)
    assert v.anomalous and v.z > 4


def test_jump_below_the_absolute_floor_is_not_anomalous():
    # 40 -> 90 ms is more than 2x but under the 100 ms minimum
    assert not judge(LATENCY, Baseline(40, 0), 90, 4.0).anomalous


def test_noisy_baseline_needs_a_bigger_deviation():
    noisy = baseline_of([40, 300, 60, 280, 50, 310, 45, 290, 55, 305])
    assert not judge(LATENCY, noisy, 400, 4.0).anomalous  # inside this baseline's normal range
    assert judge(LATENCY, noisy, 5000, 4.0).anomalous


def test_ratio_floor_blocks_small_relative_change_on_a_high_baseline():
    assert not judge(LATENCY, Baseline(2000, 0), 2150, 4.0).anomalous  # +150 ms but only 1.07x


def test_lower_than_baseline_is_never_anomalous():
    assert not judge(LATENCY, Baseline(500, 10), 10, 4.0).anomalous


# ---- detector: detection ----


def test_detects_sustained_latency_and_starts_one_polling_investigation(monkeypatch):
    calls = []
    monkeypatch.setattr(investigations, "run_investigation", fake_run(calls))
    det, _ = make({"latency_p95": {"delivery-service": fault_at(40, 600)}})

    outcomes = run_ticks(det, T0 - 600, 80)  # 10 min of normal, then the fault persists
    assert outcomes.count("started") == 1
    done = wait_finished(2)  # both ablation variants

    assert {i.trigger for i in done} == {"polling"}
    alert = done[0].alerts[0]
    assert alert.alertname == "LatencyAnomaly" and alert.job == "delivery-service"
    assert "600 ms" in alert.summary and "baseline of 40 ms" in alert.summary
    assert alert.starts_at >= datetime.fromtimestamp(T0, UTC)  # detection is not before the fault
    assert len({q for q, _ in calls}) == 1  # both variants got the same text


def test_a_short_blip_does_not_fire():
    det, _ = make({"latency_p95": {"x": fault_at(40, 600, start=T0, end=T0 + 30)}})
    assert "started" not in run_ticks(det, T0 - 600, 40)
    assert det.detections == type(det.detections)(maxlen=50)  # nothing recorded


def test_confirmation_needs_consecutive_polls():
    det, _ = make({"latency_p95": {"x": fault_at(40, 600)}})
    outcomes = run_ticks(det, T0 - 600, 80)
    first_fire = outcomes.index("started") if "started" in outcomes else None
    # the fault begins at index 40-? -> fires only after confirm_polls polls of it
    fault_index = 600 // 15
    assert first_fire is not None and first_fire >= fault_index + settings.detector_confirm_polls - 1


def test_several_services_in_one_fault_are_one_investigation(monkeypatch):
    calls = []
    monkeypatch.setattr(investigations, "run_investigation", fake_run(calls))
    det, _ = make(
        {
            "latency_p95": {"delivery-service": fault_at(40, 600)},
            "error_ratio": {"catalog-service": fault_at(0.0, 0.5)},
        }
    )
    outcomes = run_ticks(det, T0 - 600, 80)
    assert outcomes.count("started") == 1
    wait_finished(2)
    names = {a.alertname for a in investigations.list_investigations()[0].alerts}
    assert names == {"LatencyAnomaly", "ErrorRateAnomaly"}


def test_group_wait_delays_the_investigation(monkeypatch):
    monkeypatch.setattr(settings, "detector_group_wait_seconds", 60)
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    det, _ = make({"latency_p95": {"x": fault_at(40, 600)}})
    outcomes = run_ticks(det, T0 - 600, 60)
    assert "pending" in outcomes
    assert outcomes.index("pending") < outcomes.index("started")


def test_series_that_only_exist_during_the_fault_are_detected(monkeypatch):
    # CPU throttling series appear only once a quota is set: no history at all.
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    det, _ = make({"cpu_throttling": {"transcoding-service-worker": lambda t: 0.9 if t >= T0 else None}})
    assert "started" in run_ticks(det, T0 - 600, 80)
    assert investigations.list_investigations()[0].alerts[0].alertname == "CpuThrottlingAnomaly"


def test_target_down_is_detected(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    det, _ = make({"target_down": {"catalog-service": fault_at(0.0, 1.0)}})
    assert "started" in run_ticks(det, T0 - 600, 80)


def test_cold_start_without_history_does_not_fire():
    # latency has no "absent means zero" — a service whose first minutes look slow is not an anomaly
    det, _ = make({"latency_p95": {"x": lambda t: 600.0 if t >= T0 - 60 else None}})
    assert "started" not in run_ticks(det, T0 - 45, 20)


def test_ignored_jobs_are_never_judged():
    det, _ = make({"latency_p95": {"agent-service": fault_at(40, 9000)}})
    assert "started" not in run_ticks(det, T0 - 600, 40)


# ---- detector: incident handling ----


def test_baseline_is_frozen_while_the_fault_lasts(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    det, _ = make({"latency_p95": {"delivery-service": fault_at(40, 600)}})
    run_ticks(det, T0 - 600, 80)  # 20 minutes into the fault
    assert det._state[("latency_p95", "delivery-service")].baseline.median == 40


def test_no_second_investigation_while_the_fault_persists(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    det, _ = make({"latency_p95": {"delivery-service": fault_at(40, 600)}})
    assert run_ticks(det, T0 - 600, 120).count("started") == 1


def test_incident_closes_after_the_fault_clears_and_the_next_fault_investigates(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    det, _ = make({"latency_p95": {"delivery-service": fault_at(40, 600, start=T0, end=T0 + 300)}})
    outcomes = run_ticks(det, T0 - 600, 80)
    assert outcomes.count("started") == 1 and "closed" in outcomes
    assert investigations.incident_open() is False
    # a second, later fault on the same signal
    second = Detector(fetch=FakeProm({"latency_p95": {"delivery-service": fault_at(40, 600, start=T0 + 2000)}}).fetch)
    assert "started" in run_ticks(second, T0 + 1400, 80)


def test_an_incident_opened_by_alertmanager_suppresses_the_detector(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    payload = AlertmanagerWebhook(
        status="firing",
        groupKey="g",
        alerts=[{"status": "firing", "labels": {"alertname": "HighLatency", "job": "delivery-service"}}],
    )
    detection_mode.set_mode("both")
    assert investigations.handle_alert_webhook(payload) == "started"
    det, _ = make({"latency_p95": {"delivery-service": fault_at(40, 600)}})
    outcomes = run_ticks(det, T0 - 600, 40)
    assert "started" not in outcomes and "suppressed" not in outcomes
    assert len([i for i in investigations.list_investigations() if i.trigger == "polling"]) == 0


def test_in_both_mode_firing_rules_keep_the_incident_open(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    detection_mode.set_mode("both")
    det, _ = make({"latency_p95": {"x": fault_at(40, 600, start=T0, end=T0 + 300)}}, rules_firing=True)
    outcomes = run_ticks(det, T0 - 600, 80)
    assert "started" in outcomes and "closed" not in outcomes  # alert still firing in Prometheus


def test_disabled_investigations_still_record_the_detection_once():
    settings.alert_investigations_enabled = False
    det, _ = make({"latency_p95": {"delivery-service": fault_at(40, 600)}})
    outcomes = run_ticks(det, T0 - 600, 80)
    assert outcomes.count("disabled") == 1  # latched, not re-fired every poll
    assert det.snapshot()["recent_detections"][0]["signals"][0]["job"] == "delivery-service"
    assert investigations.list_investigations() == []


# ---- modes ----


def test_polling_mode_ignores_alertmanager(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    payload = AlertmanagerWebhook(
        status="firing",
        groupKey="g",
        alerts=[{"status": "firing", "labels": {"alertname": "TargetDown", "job": "catalog-service"}}],
    )
    detection_mode.set_mode("polling")
    assert investigations.handle_alert_webhook(payload) == "ignored"
    assert investigations.list_investigations() == []


def test_rules_mode_still_handles_alertmanager(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    payload = AlertmanagerWebhook(
        status="firing",
        groupKey="g",
        alerts=[{"status": "firing", "labels": {"alertname": "TargetDown", "job": "catalog-service"}}],
    )
    detection_mode.set_mode("rules")
    assert investigations.handle_alert_webhook(payload) == "started"
    wait_finished(2)
    assert {i.trigger for i in investigations.list_investigations()} == {"alertmanager"}


def test_switching_mode_resets_the_detector():
    from agent_service.services.detector import detector

    detector._latched = True
    detection_mode.set_mode("rules")
    assert detector._latched is False


def test_unknown_mode_is_rejected():
    with pytest.raises(ValueError):
        detection_mode.set_mode("magic")
