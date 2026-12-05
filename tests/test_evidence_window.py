import time
from datetime import UTC, datetime, timedelta

from agent_service.config import settings
from agent_service.schemas import Alert
from agent_service.services import investigations
from agent_service.services.agent import InvestigationResult
from agent_service.tools import logs, metrics, traces
from agent_service.tools import window
from agent_service.tools.window import clamp_promql, evidence_window, window_seconds

NOW = 1_000_000.0


def at(seconds_ago):
    return datetime.fromtimestamp(NOW - seconds_ago, tz=UTC)


def test_no_window_leaves_everything_unrestricted():
    assert window_seconds(900, now=NOW) == 900
    assert clamp_promql("rate(x[15m])", now=NOW) == "rate(x[15m])"


def test_lookback_is_clamped_to_the_window_start():
    with evidence_window(at(120)):
        assert window_seconds(900, now=NOW) == 120
        assert window_seconds(60, now=NOW) == 60  # shorter than the window: untouched
    assert window_seconds(900, now=NOW) == 900  # restored afterwards


def test_disabled_flag_turns_the_window_off(monkeypatch):
    monkeypatch.setattr(settings, "evidence_window_enabled", False)
    with evidence_window(at(120)):
        assert window_seconds(900, now=NOW) == 900


def test_promql_range_selectors_offsets_and_subqueries_are_clamped():
    with evidence_window(at(120)):
        c = lambda q: clamp_promql(q, now=NOW)
        assert c("rate(x[15m])") == "rate(x[120s])"
        assert c("rate(x[1m])") == "rate(x[60s])"  # inside the window; only rewritten to seconds
        assert c("max_over_time(rate(x[1m])[15m:30s])") == "max_over_time(rate(x[60s])[120s:30s])"
        assert c("rate(x[1m] offset 10m)") == "rate(x[60s] offset 60s)"  # pushed back only as far as the window allows
        assert c("rate(x[15m] offset 10m)") == "rate(x[120s])"  # no room left: offset dropped
        assert c("up") == "up"
        assert c("rate(x[1h30m])") == "rate(x[1h30m])"  # compound durations are left alone


def test_log_search_starts_no_earlier_than_the_window(monkeypatch):
    seen = {}

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"status": "success", "data": {"result": []}}

    class Client:
        def get(self, path, params): seen.update(params); return Resp()

    monkeypatch.setattr(logs, "get_loki_client", lambda: Client())
    with evidence_window(datetime.now(UTC) - timedelta(seconds=120)):
        out = logs.search_logs('{container="x"}', lookback_minutes=15)
    span = (seen["end"] - seen["start"]) / 1e9
    assert 119 <= span <= 121
    assert "last 2.0 minutes" in out


def test_trace_search_starts_no_earlier_than_the_window(monkeypatch):
    seen = {}

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"data": []}

    class Client:
        def get(self, path, params): seen.update(params); return Resp()

    monkeypatch.setattr(traces, "get_jaeger_client", lambda: Client())
    with evidence_window(datetime.now(UTC) - timedelta(seconds=120)):
        traces.get_traces("delivery-service", lookback_minutes=15)
    assert 119 <= (seen["end"] - seen["start"]) / 1e6 <= 121


def test_metric_query_is_clamped_before_it_reaches_prometheus(monkeypatch):
    seen = {}

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"status": "success", "data": {"result": []}}

    class Client:
        def get(self, path, params): seen.update(params); return Resp()

    monkeypatch.setattr(metrics, "get_prometheus_client", lambda: Client())
    with evidence_window(datetime.now(UTC) - timedelta(seconds=120)):
        metrics.query_metrics("rate(x[15m])")
    assert seen["query"] in ("rate(x[120s])", "rate(x[121s])", "rate(x[119s])")


def test_alert_investigation_window_starts_before_the_first_alert(monkeypatch):
    seen = []

    def fake_run(question, kg_enabled=False, structured_conclusion=False):
        seen.append(window._not_before.get())
        return InvestigationResult(answer="ok\nROOT_CAUSE: none")

    monkeypatch.setattr(investigations, "run_investigation", fake_run)
    first, second = datetime(2026, 10, 4, 18, 0, tzinfo=UTC), datetime(2026, 10, 4, 18, 0, 20, tzinfo=UTC)
    alerts = [
        Alert(status="firing", labels={"alertname": "A"}, startsAt=second),
        Alert(status="firing", labels={"alertname": "B"}, startsAt=first),
    ]
    investigations.handle_alert_webhook(
        investigations.AlertmanagerWebhook(status="firing", groupKey="g", alerts=alerts)
    )
    deadline = time.time() + 5
    while len(seen) < 2 and time.time() < deadline:
        time.sleep(0.02)
    expected = (first - timedelta(seconds=settings.evidence_lead_seconds)).timestamp()
    assert seen == [expected, expected]
    assert window._not_before.get() is None  # nothing leaks out of the worker threads' context
