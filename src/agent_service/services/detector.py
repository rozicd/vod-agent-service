"""Polling anomaly detector — the statistical alternative to Prometheus alert rules.

Every `detector_poll_seconds` it asks Prometheus for a handful of per-service
signals (latency, errors, availability, CPU throttling, OOM kills) over the
last `detector_baseline_minutes`, and compares each signal's *current* value
(last minute) with that signal's own recent history using a robust z-score
(median / MAD, so one earlier spike does not distort the baseline). A
deviation has to be both statistically large (z-score) and practically large
(an absolute minimum per signal) and has to persist for `detector_confirm_polls`
polls before it counts.

When signals are confirmed it waits `detector_group_wait_seconds` for related
ones and starts ONE investigation through the same path Alertmanager uses
(`investigations.try_start_incident`), so cooldown/incident handling, the
ablation variants and result storage are identical whichever detector fired.

What it deliberately does NOT do: tune thresholds to the chaos scenarios (the
signals and floors are generic, like the alert rules), or say anything about
causes — the generated alert text only states the symptom.

Baseline poisoning: while a signal is anomalous, or an incident is open, its
baseline is frozen at the last clean value instead of being re-learned from the
fault itself.
"""

import logging
import math
import statistics
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from opentelemetry import metrics

from agent_service.clients.prometheus import get_prometheus_client
from agent_service.config import settings
from agent_service.schemas import Alert
from agent_service.services import detection_mode, investigations

logger = logging.getLogger(__name__)

_meter = metrics.get_meter(__name__)
_polls_total = _meter.create_counter("agent_detector_polls_total", unit="1", description="Polling-detector polls, by outcome")
_detections_total = _meter.create_counter(
    "agent_detector_detections_total", unit="1", description="Anomalies the polling detector confirmed, by signal"
)

# (timestamp seconds, value) per job.
Series = dict[str, list[tuple[float, float]]]
Fetch = Callable[[str, float, float, float], Series]

_REQUEST_RATE = 'sum by (job) (rate(http_server_duration_milliseconds_count{http_target!~"/health.*"}[1m]))'


@dataclass(frozen=True)
class Signal:
    key: str
    alertname: str
    promql: str
    # The deviation (current - baseline, in the signal's own unit) must be at
    # least this large, however small the baseline's noise is.
    min_delta: float
    # Optionally the current value must also be this many times the baseline.
    min_ratio: float | None
    # Series that only exist while something is wrong (CPU throttling appears
    # once a quota is set, errors only once there are any): a missing baseline
    # means "zero", not "not enough data".
    absent_is_zero: bool
    describe: Callable[[str, float, float], str]


SIGNALS: tuple[Signal, ...] = (
    Signal(
        key="latency_p95",
        alertname="LatencyAnomaly",
        promql=(
            'histogram_quantile(0.95, sum by (job, le) (rate(http_server_duration_milliseconds_bucket{http_target!~"/health.*"}[1m])))'
            f" and on (job) ({_REQUEST_RATE} > 0.05)"
        ),
        min_delta=100.0,  # ms
        min_ratio=2.0,
        absent_is_zero=False,
        describe=lambda job, cur, base: f"p95 request latency of {job} is {cur:.0f} ms, well above its recent baseline of {base:.0f} ms",
    ),
    Signal(
        key="error_ratio",
        alertname="ErrorRateAnomaly",
        promql=(
            'sum by (job) (rate(http_server_duration_milliseconds_count{http_status_code=~"5..", http_target!~"/health.*"}[1m]))'
            f" / {_REQUEST_RATE}"
            f" and on (job) ({_REQUEST_RATE} > 0.05)"
        ),
        min_delta=0.05,  # 5 percentage points of responses
        min_ratio=None,
        absent_is_zero=True,
        describe=lambda job, cur, base: f"{cur:.0%} of {job}'s HTTP responses are 5xx (baseline {base:.0%})",
    ),
    Signal(
        key="target_down",
        alertname="TargetUnreachable",
        promql="1 - min by (job) (up)",
        min_delta=1.0,
        min_ratio=None,
        absent_is_zero=True,
        describe=lambda job, cur, base: f"{job}'s metrics endpoint is not responding",
    ),
    Signal(
        key="cpu_throttling",
        alertname="CpuThrottlingAnomaly",
        promql=(
            "sum by (job) (rate(container_cpu_cfs_throttled_periods_total[1m]))"
            " / sum by (job) (rate(container_cpu_cfs_periods_total[1m]))"
        ),
        min_delta=0.3,  # share of scheduling periods that were throttled
        min_ratio=None,
        absent_is_zero=True,
        describe=lambda job, cur, base: f"{job} is CPU-throttled in {cur:.0%} of its scheduling periods (baseline {base:.0%})",
    ),
    Signal(
        key="oom_kills",
        alertname="OomKillAnomaly",
        promql="sum by (job) (increase(container_oom_events_total[1m]))",
        min_delta=0.5,
        min_ratio=None,
        absent_is_zero=True,
        describe=lambda job, cur, base: f"{job} had {cur:.0f} out-of-memory kill(s) in the last minute",
    ),
)


@dataclass(frozen=True)
class Baseline:
    median: float
    mad: float  # median absolute deviation


@dataclass(frozen=True)
class Verdict:
    anomalous: bool
    current: float
    baseline: float
    z: float


def _finite(values: list[float]) -> list[float]:
    return [v for v in values if math.isfinite(v)]


def baseline_of(values: list[float]) -> Baseline:
    median = statistics.median(values)
    return Baseline(median=median, mad=statistics.median([abs(v - median) for v in values]))


def judge(signal: Signal, baseline: Baseline, current: float, z_threshold: float) -> Verdict:
    """Is `current` anomalously high versus `baseline`? Only upward deviations
    count — every signal here is "higher is worse"."""
    delta = current - baseline.median
    # 1.4826 * MAD estimates the standard deviation; the floor keeps a
    # perfectly flat baseline (MAD = 0) from turning any wiggle into a huge z.
    scale = max(1.4826 * baseline.mad, signal.min_delta / z_threshold)
    z = delta / scale
    anomalous = (
        delta >= signal.min_delta
        and z >= z_threshold
        and (signal.min_ratio is None or baseline.median <= 0 or current >= signal.min_ratio * baseline.median)
    )
    return Verdict(anomalous=anomalous, current=current, baseline=baseline.median, z=round(z, 1))


def prometheus_fetch(promql: str, start: float, end: float, step: float) -> Series:
    response = get_prometheus_client().get(
        "/api/v1/query_range", params={"query": promql, "start": start, "end": end, "step": step}
    )
    response.raise_for_status()
    body = response.json()
    if body.get("status") != "success":
        raise RuntimeError(f"Prometheus returned {body}")
    out: Series = {}
    for series in body["data"]["result"]:
        job = series["metric"].get("job")
        if job:
            out[job] = [(float(t), float(v)) for t, v in series["values"]]
    return out


def prometheus_rules_firing() -> bool:
    response = get_prometheus_client().get("/api/v1/query", params={"query": 'count(ALERTS{alertstate="firing"})'})
    response.raise_for_status()
    result = response.json()["data"]["result"]
    return bool(result) and float(result[0]["value"][1]) > 0


@dataclass
class _KeyState:
    streak: int = 0
    confirmed_at: float | None = None
    baseline: Baseline | None = None  # last clean baseline, frozen while anomalous
    last: Verdict | None = None


@dataclass
class Detector:
    fetch: Fetch = prometheus_fetch
    rules_firing: Callable[[], bool] = prometheus_rules_firing
    clock: Callable[[], float] = time.time

    _state: dict[tuple[str, str], _KeyState] = field(default_factory=dict)
    _pending_since: float | None = None
    _latched: bool = False  # we started (or would have started) an incident and have not seen quiet since
    _quiet_polls: int = 0
    # Recent detections, newest last — visible via GET /detector (also lets the
    # detector be checked without spending LLM calls: with
    # ALERT_INVESTIGATIONS_ENABLED=false it still records what it would start).
    detections: deque = field(default_factory=lambda: deque(maxlen=50))

    def reset(self) -> None:
        self._state.clear()
        self._pending_since = None
        self._latched = False
        self._quiet_polls = 0

    # ---- one poll ----

    def _evaluate(self, now: float) -> dict[tuple[str, str], Verdict]:
        """Anomalous (signal, job) pairs right now."""
        cfg = settings
        ignored = {j.strip() for j in cfg.detector_ignored_jobs.split(",") if j.strip()}
        frozen_all = investigations.incident_open() or self._latched
        start = now - cfg.detector_baseline_minutes * 60
        step = cfg.detector_poll_seconds
        anomalous: dict[tuple[str, str], Verdict] = {}
        for signal in SIGNALS:
            try:
                series = self.fetch(signal.promql, start, now, step)
            except Exception:
                logger.exception("detector: query for %s failed", signal.key)
                _polls_total.add(1, {"outcome": "query_error"})
                continue
            for job, points in series.items():
                if job in ignored:
                    continue
                key = (signal.key, job)
                state = self._state.setdefault(key, _KeyState())
                current_cut = now - cfg.detector_current_seconds
                baseline_cut = now - cfg.detector_baseline_exclude_seconds
                current = _finite([v for t, v in points if t > current_cut])
                if len(current) < 2:
                    continue
                if state.baseline is not None and (state.streak > 0 or frozen_all):
                    baseline = state.baseline  # frozen: do not learn from the fault itself
                else:
                    history = _finite([v for t, v in points if t <= baseline_cut])
                    if len(history) < cfg.detector_min_baseline_points:
                        if not signal.absent_is_zero:
                            continue  # not enough history to judge (cold start)
                        history = history + [0.0] * (cfg.detector_min_baseline_points - len(history))
                    baseline = state.baseline = baseline_of(history)
                verdict = judge(signal, baseline, statistics.median(current), cfg.detector_z_threshold)
                state.last = verdict
                if verdict.anomalous:
                    anomalous[key] = verdict
        # Streaks: consecutive anomalous polls, reset the moment a poll is clean.
        for key, state in self._state.items():
            if key in anomalous:
                state.streak += 1
                if state.streak >= cfg.detector_confirm_polls and state.confirmed_at is None:
                    state.confirmed_at = now
            else:
                state.streak = 0
                state.confirmed_at = None
        return anomalous

    def tick(self, now: float | None = None) -> str:
        """One poll. Returns what happened (also the metric label)."""
        now = self.clock() if now is None else now
        anomalous = self._evaluate(now)
        confirmed = {k: v for k, v in anomalous.items() if self._state[k].confirmed_at is not None}
        open_ = investigations.incident_open() or self._latched

        if open_:
            self._pending_since = None
            self._quiet_polls = 0 if anomalous else self._quiet_polls + 1
            if self._quiet_polls >= settings.detector_close_polls and not self._rules_still_firing():
                self._latched = False
                self._quiet_polls = 0
                if detection_mode.polling_enabled():
                    investigations.close_incident()
                _polls_total.add(1, {"outcome": "closed"})
                return "closed"
            _polls_total.add(1, {"outcome": "incident_open"})
            return "incident_open"

        if not confirmed:
            self._pending_since = None
            _polls_total.add(1, {"outcome": "quiet"})
            return "quiet"
        if self._pending_since is None:
            self._pending_since = now
        if now - self._pending_since < settings.detector_group_wait_seconds:
            _polls_total.add(1, {"outcome": "pending"})
            return "pending"
        self._pending_since = None
        return self._fire(confirmed)

    def _rules_still_firing(self) -> bool:
        # With rules also enabled, an alert that is still firing keeps the incident open.
        if detection_mode.get() != "both":
            return False
        try:
            return self.rules_firing()
        except Exception:
            logger.exception("detector: could not read firing alerts")
            return True

    def _fire(self, confirmed: dict[tuple[str, str], Verdict]) -> str:
        signals = {s.key: s for s in SIGNALS}
        alerts = []
        for (signal_key, job), verdict in sorted(confirmed.items()):
            signal = signals[signal_key]
            _detections_total.add(1, {"signal": signal_key})
            confirmed_at = self._state[(signal_key, job)].confirmed_at
            alerts.append(
                Alert(
                    status="firing",
                    labels={"alertname": signal.alertname, "job": job, "severity": "warning"},
                    annotations={"summary": signal.describe(job, verdict.current, verdict.baseline)},
                    startsAt=datetime.fromtimestamp(confirmed_at, UTC) if confirmed_at else None,
                )
            )
        outcome = investigations.try_start_incident(alerts, "polling", trigger="polling")
        if outcome in ("started", "disabled"):
            self._latched = True  # stay quiet until the anomaly has actually cleared
        self.detections.append(
            {
                "at": datetime.now(UTC).isoformat(),
                "outcome": outcome,
                "signals": [
                    {
                        "signal": k[0],
                        "job": k[1],
                        "current": round(v.current, 3),
                        "baseline": round(v.baseline, 3),
                        "z": v.z,
                    }
                    for k, v in sorted(confirmed.items())
                ],
            }
        )
        logger.info("detector fired: outcome=%s signals=%s", outcome, [f"{k[0]}:{k[1]}" for k in confirmed])
        _polls_total.add(1, {"outcome": outcome})
        return outcome

    def snapshot(self) -> dict:
        return {
            "mode": detection_mode.get(),
            "latched": self._latched,
            "tracking": {
                f"{k[0]}:{k[1]}": {"streak": s.streak, "z": s.last.z if s.last else None}
                for k, s in sorted(self._state.items())
                if s.streak > 0
            },
            "recent_detections": list(self.detections),
        }


detector = Detector()
detection_mode.on_change(lambda _mode: detector.reset())  # a mode switch starts from a clean slate


class _Loop:
    """Background thread that polls while the mode enables polling."""

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="detector", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            if detection_mode.polling_enabled():
                try:
                    detector.tick()
                except Exception:
                    logger.exception("detector tick failed")
            self._stop.wait(settings.detector_poll_seconds)


loop = _Loop()
