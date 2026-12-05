import time
from datetime import UTC, datetime

from agent_service.schemas import Alert, AlertmanagerWebhook, TokenUsage, ToolCallRecord
from agent_service.services import agent, investigations
from agent_service.services.agent import InvestigationResult
from agent_service.config import settings


def webhook(status="firing", alerts=None) -> AlertmanagerWebhook:
    alerts = alerts if alerts is not None else [
        Alert(
            status="firing",
            labels={"alertname": "TargetDown", "job": "catalog-service", "severity": "critical"},
            annotations={"summary": "catalog-service metrics endpoint is not responding"},
            startsAt=datetime(2026, 10, 4, 18, 0, tzinfo=UTC),
        )
    ]
    return AlertmanagerWebhook(status=status, groupKey="g", alerts=alerts)


def wait_for_finished(n, timeout=5):
    deadline = time.time() + timeout
    while time.time() < deadline:
        done = [i for i in investigations.list_investigations() if i.finished_at]
        if len(done) >= n:
            return done
        time.sleep(0.05)
    raise AssertionError("investigations did not finish")


def fake_run(calls):
    def run(question, kg_enabled=False, structured_conclusion=False):
        calls.append((question, kg_enabled, structured_conclusion))
        return InvestigationResult(
            answer="It is catalog.\nROOT_CAUSE: catalog-service",
            tool_calls=[ToolCallRecord(name="query_metrics", arguments={"q": "up"})],
            usage=TokenUsage(input_tokens=1000, output_tokens=200, cache_read_tokens=500),
            forced_conclusion=True,
        )
    return run


def test_firing_alert_runs_both_variants_on_the_same_question(monkeypatch):
    calls = []
    monkeypatch.setattr(investigations, "run_investigation", fake_run(calls))

    assert investigations.handle_alert_webhook(webhook()) == "started"
    done = wait_for_finished(2)

    assert sorted(kg for _, kg, _ in calls) == [False, True]
    assert len({q for q, _, _ in calls}) == 1  # identical prompt for both variants
    assert all(structured for _, _, structured in calls)
    assert {i.kg_enabled for i in done} == {False, True}
    inv = done[0]
    assert inv.root_cause == "catalog-service" and inv.status == "concluded"
    assert inv.tool_calls[0].name == "query_metrics"
    assert inv.usage.input_tokens == 1000 and inv.usage.cache_read_tokens == 500
    assert inv.forced_conclusion is True  # persisted and read back
    assert inv.alert_started_at == datetime(2026, 10, 4, 18, 0, tzinfo=UTC)
    assert inv.started_at <= inv.finished_at


def test_question_contains_symptoms_only():
    inv_alerts = [investigations._summarize(a) for a in webhook().alerts]
    q = investigations.build_question(inv_alerts)
    assert "TargetDown on catalog-service" in q
    assert "scenario" not in q.lower() and "inject" not in q.lower()


def test_resolved_notification_starts_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(investigations, "run_investigation", fake_run(calls))
    resolved = webhook("resolved", [Alert(status="resolved", labels={"alertname": "X"})])
    assert investigations.handle_alert_webhook(resolved) == "resolved"
    assert calls == [] and investigations.list_investigations() == []


def test_followup_notification_while_incident_open_is_suppressed(monkeypatch):
    calls = []
    monkeypatch.setattr(investigations, "run_investigation", fake_run(calls))
    assert investigations.handle_alert_webhook(webhook()) == "started"
    assert investigations.incident_open()
    assert investigations.handle_alert_webhook(webhook()) == "suppressed"
    wait_for_finished(2)
    assert len(calls) == 2  # not 4


def test_resolved_notification_closes_the_incident_so_the_next_fault_investigates(monkeypatch):
    calls = []
    monkeypatch.setattr(investigations, "run_investigation", fake_run(calls))
    assert investigations.handle_alert_webhook(webhook()) == "started"
    wait_for_finished(2)
    resolved = webhook("resolved", [Alert(status="resolved", labels={"alertname": "TargetDown"})])
    assert investigations.handle_alert_webhook(resolved) == "resolved"
    assert not investigations.incident_open()
    assert investigations.handle_alert_webhook(webhook()) == "started"
    wait_for_finished(4)
    assert len(calls) == 4


def test_incident_closes_by_itself_after_the_safety_cap(monkeypatch):
    monkeypatch.setattr(investigations, "run_investigation", fake_run([]))
    assert investigations.handle_alert_webhook(webhook()) == "started"
    settings.alert_cooldown_seconds = 0  # cap elapsed
    assert not investigations.incident_open()
    assert investigations.handle_alert_webhook(webhook()) == "started"


def test_resolved_with_no_open_incident_writes_nothing():
    resolved = webhook("resolved", [Alert(status="resolved", labels={"alertname": "X"})])
    assert investigations.handle_alert_webhook(resolved) == "resolved"
    assert not investigations.incident_open()
    assert investigations._read_events() == []


def test_disabled_flag_starts_nothing(monkeypatch):
    calls = []
    monkeypatch.setattr(investigations, "run_investigation", fake_run(calls))
    settings.alert_investigations_enabled = False
    assert investigations.handle_alert_webhook(webhook()) == "disabled"
    assert calls == []


def test_single_variant_config(monkeypatch):
    calls = []
    monkeypatch.setattr(investigations, "run_investigation", fake_run(calls))
    settings.alert_investigation_variants = "kg_on"
    investigations.handle_alert_webhook(webhook())
    wait_for_finished(1)
    assert [kg for _, kg, _ in calls] == [True]


def test_crashed_investigation_is_recorded_as_error(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(investigations, "run_investigation", boom)
    settings.alert_investigation_variants = "kg_off"
    investigations.handle_alert_webhook(webhook())
    inv = wait_for_finished(1)[0]
    assert inv.status == "error" and "kaboom" in inv.answer


def test_parse_root_cause():
    assert agent.parse_root_cause("blah\nROOT_CAUSE: sqs") == "sqs"
    assert agent.parse_root_cause("ROOT_CAUSE: a\nmore\nROOT_CAUSE: transcoding-service\n") == "transcoding-service"
    assert agent.parse_root_cause("no format here") is None


def test_parse_root_cause_tolerates_markdown_decoration():
    for line in (
        "**ROOT_CAUSE: localstack**",
        "**ROOT_CAUSE:** localstack",
        "ROOT_CAUSE: `localstack`",
        "`ROOT_CAUSE: localstack`",
        "> ROOT_CAUSE: localstack.",
        "### ROOT_CAUSE: localstack",
        "  ROOT_CAUSE:   localstack  ",
    ):
        assert agent.parse_root_cause(f"analysis...\n\n{line}") == "localstack", line
    # prose mentioning it mid-sentence must not match
    assert agent.parse_root_cause("the ROOT_CAUSE: is unclear but maybe sqs, see below") is None


def test_ablation_property_kg_absent_when_disabled_and_format_applies_to_both():
    off = agent.build_system_prompt(kg_enabled=False, structured_conclusion=True)
    on = agent.build_system_prompt(kg_enabled=True, structured_conclusion=True)
    assert "knowledge_graph" not in off and "ROOT_CAUSE" in off and "ROOT_CAUSE" in on
