from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field


class ToolCallRecord(BaseModel):
    """One tool call made during an investigation — kept for the response
    body and, eventually, the evaluation protocol's "number of tool calls
    to conclusion" metric."""

    name: str
    arguments: dict


class TokenUsage(BaseModel):
    """Tokens consumed by one investigation, summed over all its model calls.
    `cache_read_tokens` are input tokens served from the prompt cache (billed
    at a fraction of normal input); `cache_creation_tokens` are written to it
    (billed at a premium). Kept so a run's real cost can be computed."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


class InvestigateRequest(BaseModel):
    question: str
    # The ablation flag — see tools/registry.py::build_tools. Defaults to
    # False (no knowledge graph), matching this project's "agent without
    # semantic layer" baseline condition.
    kg_enabled: bool = False


class InvestigateResponse(BaseModel):
    answer: str
    tool_calls: list[ToolCallRecord]
    inconclusive: bool = False
    # True if the round limit was hit and the answer came from the extra
    # no-tools "give your conclusion" call.
    forced_conclusion: bool = False
    usage: TokenUsage = Field(default_factory=TokenUsage)


class Alert(BaseModel):
    """One alert from Alertmanager's webhook payload (v4) — only the fields used."""

    status: str
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: datetime | None = None


class AlertmanagerWebhook(BaseModel):
    status: str  # "firing" | "resolved" — of the group as a whole
    groupKey: str = ""
    alerts: list[Alert] = Field(default_factory=list)


class InvestigationStatus(StrEnum):
    RUNNING = "running"
    CONCLUDED = "concluded"
    INCONCLUSIVE = "inconclusive"
    ERROR = "error"


class AlertSummary(BaseModel):
    alertname: str
    job: str | None = None
    severity: str | None = None
    summary: str | None = None
    starts_at: datetime | None = None


class Investigation(BaseModel):
    """One alert-triggered investigation, folded from the JSONL event log."""

    investigation_id: str
    kg_enabled: bool
    # What started it: "alertmanager" (a Prometheus alert rule) or "polling"
    # (the agent's own detector). None on records from before detectors existed.
    trigger: str | None = None
    alerts: list[AlertSummary]
    # Earliest `startsAt` among the alerts — when the symptom was first
    # detected by Prometheus (the "time to detect" end of the interval).
    alert_started_at: datetime | None = None
    started_at: datetime
    finished_at: datetime | None = None
    status: InvestigationStatus
    answer: str | None = None
    root_cause: str | None = None
    forced_conclusion: bool = False
    tool_calls: list[ToolCallRecord] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)
