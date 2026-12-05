from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="", extra="ignore")

    service_name: str = "agent-service"
    environment: str = "local"

    # Real, billed credentials — no default. A missing key must fail loudly
    # at startup (pydantic-settings raises if these are unset and no env
    # var provides them), not silently call the API with an empty string.
    # Never commit a real value — see .env.example.
    # min_length=1: docker compose substitutes an unset ${VAR} with "", which
    # a bare `str` would accept — the service must refuse to start instead.
    anthropic_api_key: str = Field(min_length=1)
    # No default on purpose: set the model explicitly (the cheapest sensible
    # choice is suggested in .env.example) so the cost of a run is a
    # conscious decision, not whatever a hardcoded default happens to be.
    anthropic_model: str = Field(min_length=1)
    # Hard cap on output tokens per model call (cost control — output tokens
    # are the expensive ones). An investigation's final answer plus its
    # ROOT_CAUSE line fits comfortably.
    llm_max_output_tokens: int = 2048

    # This project's own observability stack (vod-infra/docker-compose.yml) —
    # internal docker-compose hostnames/ports. Override in .env to
    # localhost + host-mapped ports (9090/3100/16686) when running this
    # service outside Docker — see .env.example.
    prometheus_base_url: str = "http://prometheus:9090"
    loki_base_url: str = "http://loki:3100"
    jaeger_base_url: str = "http://jaeger:16686"
    # knowledge-graph-service — only ever called when a given
    # investigation has kg_enabled=True (the ablation flag). See
    # tools/knowledge_graph.py and CLAUDE.md's "Adding the knowledge
    # graph" section (now: added).
    knowledge_graph_base_url: str = "http://knowledge-graph-service:8000"
    # Which knowledge-graph tool the kg_on variant gets: "context" is one
    # structured lookup (dependencies, dependents, related past incidents);
    # "sparql" is the original free-form query tool. The model's own SPARQL was
    # mostly the same one-hop dependency query, so the structured tool is the
    # default — "sparql" stays for comparing the two.
    kg_tool_mode: Literal["context", "sparql"] = "context"

    # Alert-driven investigations may only look at telemetry from this many
    # seconds before their first alert fired (covers the alert's `for:` delay
    # and a little baseline). Stops the agent reading earlier incidents' leftovers
    # — see tools/window.py. Alerts fire ~1 min after a fault starts.
    evidence_window_enabled: bool = True
    evidence_lead_seconds: float = 90

    # Safety cap on the tool-calling loop (services/agent.py) — an
    # investigation still calling tools after this many rounds stops (no
    # unbounded API bill on a confused model) and is asked, in one extra
    # no-tools call, for a conclusion from what it has gathered
    # (`forced_conclusion` in the results); only if that fails is it
    # "inconclusive".
    max_tool_iterations: int = 8

    # Alert-triggered investigations (POST /alerts, called by Alertmanager —
    # see vod-infra/alertmanager/alertmanager.yml). Each alert notification
    # costs real LLM API calls (one investigation per variant), so this can
    # be switched off without touching Alertmanager.
    alert_investigations_enabled: bool = True
    # Comma-separated ablation variants run side by side on the SAME alert:
    # "kg_off" (raw observability only) and/or "kg_on" (with the knowledge
    # graph). Running both on one notification gives them identical faults
    # and timing. Order is irrelevant; they run in parallel.
    alert_investigation_variants: str = "kg_off,kg_on"
    # One fault = one incident: from the first firing notification until
    # Alertmanager reports the alerts resolved, follow-up notifications
    # (Alertmanager re-sends when alerts join the group and every
    # repeat_interval) are suppressed — each investigation costs real OpenAI
    # calls. This value is only the safety cap for an alert that never
    # resolves: after this long the incident counts as closed anyway.
    alert_cooldown_seconds: int = 900
    # What wakes the agent. "rules": Prometheus alert rules via Alertmanager's
    # webhook (POST /alerts). "polling": this service's own statistical
    # detector (services/detector.py). "both": either, whichever sees the fault
    # first. Only the initial value — it can be switched at runtime
    # (PUT /detector), which is how the evaluation runner compares detectors.
    detector_mode: Literal["rules", "polling", "both"] = "rules"
    # --- polling detector (see services/detector.py for the method) ---
    detector_poll_seconds: float = 15  # matches Prometheus' scrape interval
    # Consecutive anomalous polls before a signal counts as detected — the
    # analogue of an alert rule's `for:` (3 polls ~ 30-45s, like `for: 30s`).
    detector_confirm_polls: int = 3
    # After the first signal is confirmed, wait this long for related signals
    # before starting the investigation — the analogue of Alertmanager's
    # group_wait, so one fault is one investigation, not one per symptom.
    detector_group_wait_seconds: float = 20
    # Consecutive fully-quiet polls before the incident is closed.
    detector_close_polls: int = 4
    detector_baseline_minutes: float = 30
    # The most recent seconds are left out of the baseline (they hold the
    # anomaly being judged) and are the "current" value.
    detector_baseline_exclude_seconds: float = 120
    detector_current_seconds: float = 60
    detector_min_baseline_points: int = 20
    # Robust z-score a deviation must reach (and an absolute minimum per
    # signal, see detector.SIGNALS).
    detector_z_threshold: float = 4.0
    # Jobs the detector never judges: this service itself (its own slow
    # /investigate calls are not an anomaly of the platform) and tooling.
    detector_ignored_jobs: str = "agent-service,cadvisor,alertmanager,prometheus"

    # Append-only JSONL log of investigation events, bind-mounted from
    # vod-infra/agent-state so results survive container rebuilds.
    investigations_path: str = "/app/state/investigations.jsonl"

    # OpenTelemetry
    otel_exporter_otlp_endpoint: str = "http://jaeger:4317"
    otel_metrics_port: int = 9464


settings = Settings()
