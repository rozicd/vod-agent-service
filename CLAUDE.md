# agent-service — conventions

The AI agent itself: reasoning layer (LLM + tool-calling) over this platform's
observability stack, with an optional semantic knowledge graph tool. See root
`../CLAUDE.md` for the overall system context.

## Status

Built to answer "what would an end-to-end flow even look like" — see
`services/agent.py`. What exists: a single `POST /investigate` endpoint that
runs a tool-calling loop with **four** real tools (`query_metrics` →
Prometheus, `search_logs` → Loki, `get_traces` → Jaeger, and now
`query_knowledge_graph` → `knowledge-graph-service`, gated behind the
`kg_enabled` ablation flag), grounded entirely in this project's
already-running stack — no mocked data anywhere, including the knowledge
graph integration (verified against the real running
`knowledge-graph-service` container, not just unit-level). **Deliberately
not built yet**, in order of what's needed next:

- **A frontend chat panel.** No CORS middleware even (see `main.py`'s
  comment) — nothing calls this from a browser yet.
- **Deployment history tool.** Dropped on purpose: the app is never deployed anywhere,
  so there is no deployment history to query. Four tools is the final set.
- **Tests.** The alert/investigation layer and the polling detector are covered (`tests/`, run
  with `uv run python -m pytest`); the tool-calling loop and the three HTTP
  tools still have none — mock the three HTTP clients with `respx`,
  and mock `get_anthropic_client()`'s `.messages.create` for
  `services/agent.py`'s loop — `tests/test_agent_loop.py` already does this
  with a `FakeClient`.

## Alert-triggered investigations (added 2026-10-04)

The automatic path: Prometheus alert rules → Alertmanager → `POST /alerts`
(`api/routes/alerts.py`) → one investigation **per ablation variant**
(`kg_off`, `kg_on`), run in parallel on a thread pool from the *same* alert
text. Both variants therefore see an identical fault and identical timing.
`services/investigations.py` owns all of it.

- **Webhook** returns 200 immediately (Alertmanager gives up after ~10s and
  retries on non-2xx). `resolved` notifications start nothing.
- **One fault = one incident** (`incident_open()`): from the first firing
  notification that started investigations until Alertmanager's resolved
  notification (`incident_closed` event), follow-up notifications are
  `suppressed` — Alertmanager re-sends when alerts join the group and every
  `repeat_interval`, and each investigation costs real LLM API calls. The next
  fault investigates as soon as the previous one resolves, no fixed timer.
  `alert_cooldown_seconds` (900) is only a safety cap for an alert that never
  resolves. `GET /alerts/state` → `{"incident_open": bool}` — the evaluation
  runner waits for it to go false between trials.
- **Kill switch:** `ALERT_INVESTIGATIONS_ENABLED=false` (vod-infra `.env`).
  `ALERT_INVESTIGATION_VARIANTS` picks `kg_off`, `kg_on` or both.
- **The prompt** (`build_question`) is the alerts as observed — name, job,
  severity, summary, firing-since — nothing else. Never add scenario or
  root-cause information to it.
- **Structured conclusion:** alert investigations append `_CONCLUSION_FORMAT`
  to the system prompt (identically for both variants): the answer must end
  with `ROOT_CAUSE: <component>` from a fixed list (the five services plus
  `s3`/`dynamodb`/`sqs`/`sns`/`localstack`), parsed into `root_cause` for
  scoring. The list gives both variants the same *candidates*; only the KG
  variant knows the *dependencies*. `/investigate` is unchanged.
- **Storage:** append-only JSONL (`investigations_path`, bind-mounted to
  `vod-infra/agent-state/`, gitignored), `started`/`finished` events folded
  into `Investigation` records — same pattern as chaos-injector's
  ground-truth log. `GET /investigations?since=<iso>` and
  `GET /investigations/{id}`. Fields: variant (`kg_enabled`), alerts,
  `alert_started_at` (Prometheus' `startsAt` — the detection moment),
  `started_at`/`finished_at`, status, answer, `root_cause`, `tool_calls`.
- Metric: `agent_alert_notifications_total{outcome}`
  (`started`/`resolved`/`suppressed`/`disabled`/`ignored`).

## Detection: rules, polling, or both (added 2026-12-05)

What wakes the agent is a runtime setting (`services/detection_mode.py`),
initial value `DETECTOR_MODE` (`rules` default), switchable with
`PUT /detector {"mode": "rules"|"polling"|"both"}`; `GET /detector` shows the mode,
what the polling detector is tracking and its recent detections. The
evaluation runner sets it per run (`chaos-eval run --detector ...`) and restores it.

- **`rules`** — Prometheus alert rules → Alertmanager → `POST /alerts` (above).
- **`polling`** — `services/detector.py`, a background thread (started in
  `main.py`'s lifespan, polls only while the mode enables it). Alertmanager
  notifications are answered `ignored` (outcome label), so they can't start or
  close anything.
- **`both`** — either, whichever sees the fault first; one incident either way.

Both detectors start investigations through the same function
(`investigations.try_start_incident`) and close them through
`close_incident`, so cooldown/incident handling, ablation variants and storage
are identical. `Investigation.trigger` (`alertmanager` | `polling`) records
which one woke the agent.

**How the polling detector works.** Every `DETECTOR_POLL_SECONDS` (15) it runs
one `query_range` per signal over the last 30 min: p95 latency, 5xx ratio,
target up/down, CPU-throttling ratio and OOM kills (the last two come from
cAdvisor), per `job`. The *current* value (median of the last 60 s) is compared
with that series' own baseline (older than the last 120 s) via a robust z-score
(median/MAD). A deviation must be statistically large (z ≥ 4) **and**
practically large (per-signal absolute floor, e.g. +100 ms and 2x for latency,
+0.3 for throttling) and persist for 3 polls (the analogue of `for: 30s`).
Confirmed signals wait 20 s for related ones (the analogue of Alertmanager's
`group_wait`), then one investigation starts with all of them. The generated
alert text states symptoms only ("p95 latency of X is 556 ms, well above its
recent baseline of 24 ms") — same rule as the prompt: no causes, no scenario info.
All thresholds are generic and `DETECTOR_*` in `config.py`; **never tune them to a
scenario** (same rule as the alert rules).

Decisions worth knowing:
- *Baseline freezing:* while a signal is anomalous or an incident is open its
  baseline stays at the last clean value, so a long fault doesn't become "normal".
- *Absent means zero* for series that only exist during a fault (CPU throttling
  appears only once a container has a quota; errors only once there are any),
  *not enough history* (cold start, < 20 points) for latency — so a service whose
  first minutes are slow is not flagged.
- *Closing:* 4 consecutive fully-quiet polls close the incident; in `both` mode
  a still-firing Prometheus alert keeps it open.
- *Ignored jobs* (`DETECTOR_IGNORED_JOBS`): `agent-service` itself (its own long
  `/investigate` requests are not a platform anomaly), `cadvisor`, `alertmanager`, `prometheus`.
- *Verification without LLM cost:* with `ALERT_INVESTIGATIONS_ENABLED=false` the
  detector still records what it would start (`outcome: disabled` in
  `recent_detections`).
- *Measured (2026-12-05, live):* CPU-starved `delivery-service` — polling at
  +100 s (latency 556 ms vs 24 ms baseline *and* 68% throttling; the old 1 s
  latency rule never fired), `HighCpuThrottling` rule at +79 s. Throttled
  transcoding worker: polling +105 s, rule +75 s. 64 MiB memory limit (OOM-kills
  the worker): polling +90 s, rule +30 s. Polling is slower by design (30 s
  baseline smoothing + confirmation + group wait); its edge is faults a fixed
  threshold misses.
- Metrics: `agent_detector_polls_total{outcome}`, `agent_detector_detections_total{signal}`.

## LLM provider: Anthropic (switched from OpenAI on 2026-10-05)

Anthropic's **Messages API** (`anthropic` SDK), as the spec and root
`CLAUDE.md` always said. The first slice used OpenAI only because credits
were available; when they ran out the loop was rewritten, as that history
predicted: `clients/anthropic_client.py`, the loop in `services/agent.py`
(assistant `content` blocks `text`/`tool_use`; tool results go back as a
`user` message of `tool_result` blocks), and the four tool schemas are now in
Anthropic's native shape (`{"name", "description", "input_schema"}`). The
handlers, `tools/registry.py` and the ablation machinery did not change.

- **Config:** `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL` (no defaults, on purpose —
  the cost of a run should be a conscious choice), `LLM_MAX_OUTPUT_TOKENS`
  (default 2048, per model call; output tokens are the expensive ones).
  `.env.example` suggests **`claude-haiku-4-5-20251001`**, the cheapest sensible
  model for many short tool-calling investigations.
- **Cost controls built in:** (1) *prompt caching* — `_with_cache_breakpoint`
  puts a single `cache_control` breakpoint on the last block each call, since
  the whole conversation is re-sent every tool round; old breakpoints are
  stripped (the API allows four). A prefix under the model's minimum cacheable
  length just isn't cached. (2) *Token accounting* — `InvestigationResult.usage`
  (`input`/`output`/`cache_read`/`cache_creation`) is stored on every alert
  investigation, returned by `/investigate`, exported as
  `agent_llm_tokens_total{type}`, and copied into the evaluation runner's rows,
  so real spend can be computed after a pilot run. Cached savings are
  *expected, not yet measured* — check `cache_read_tokens` in a real run.
- `run_investigation` returns an `InvestigationResult` dataclass (answer, tool
  calls, inconclusive, usage). API errors (`anthropic.AnthropicError`: bad
  key, rate limit, network) end the investigation cleanly as `error`.

## Project layout

- Managed with **uv** (`pyproject.toml` + `uv.lock`), same as every other
  service.
- `src/agent_service/` — src-layout package.
- `src/agent_service/config.py` — `pydantic-settings` `Settings`.
  `anthropic_api_key`/`anthropic_model` have **no defaults** (see above) — a
  missing value fails loudly at startup rather than silently misbehaving.
- `src/agent_service/telemetry.py` — same OTel setup as every other
  service, **minus `BotocoreInstrumentor`** (this is the first service
  with zero AWS/LocalStack involvement) and **plus** the note that
  `HTTPXClientInstrumentor` also covers the `anthropic` SDK's own calls,
  since it's httpx-based under the hood — a model round trip shows up as
  its own span in Jaeger, same as the Prometheus/Loki/Jaeger query calls.
- `src/agent_service/clients/` — `@lru_cache`'d singletons, matching every
  other service's pattern: `get_prometheus_client()`/`get_loki_client()`/
  `get_jaeger_client()`/`get_knowledge_graph_client()` (plain
  `httpx.Client`s) and `get_anthropic_client()` (the `anthropic.Anthropic` SDK
  client).
- `src/agent_service/tools/` — one module per tool
  (`metrics.py`/`logs.py`/`traces.py`/`knowledge_graph.py`), each
  exporting a `*_TOOL` Anthropic tool-schema dict and a plain
  handler function with the same signature as the schema's parameters.
  `registry.py` assembles the active set for one investigation — see "The
  knowledge graph tool" below for how `knowledge_graph.py` is gated
  differently from the other three.
- `src/agent_service/services/agent.py` — `build_system_prompt`,
  `run_investigation` (the tool-calling loop).
- `src/agent_service/schemas.py` — `InvestigateRequest`/`InvestigateResponse`/
  `ToolCallRecord`.
- `src/agent_service/services/investigations.py` — alert handling, store,
  background runs (see "Alert-triggered investigations").
- `src/agent_service/api/routes/` — `health.py`, `investigate.py`
  (`POST /investigate`), `alerts.py` (`POST /alerts`), `investigations.py`
  (`GET /investigations[/{id}]`), `detector.py` (`GET`/`PUT /detector`).
- `src/agent_service/services/detector.py` — the polling detector;
  `services/detection_mode.py` — the runtime mode switch.

## The knowledge graph tool — built, gated behind `kg_enabled`

`query_knowledge_graph` (`tools/knowledge_graph.py`) hands the model raw
SPARQL access to `knowledge-graph-service`'s `POST /sparql`, same
"raw-query-language tool" shape as `query_metrics`. Its tool description
teaches the model the ontology directly (namespace prefix, the five
classes/properties, the seeded `FaultType` instances) rather than assuming
the model already knows this platform's specific schema — mirrors
`query_metrics`'s own approach of listing real metric names as examples.

Wired into `tools/registry.py` exactly per the shape this section used to
describe as a to-do — now done: `build_tools`'s `if kg_enabled:` branch
appends `QUERY_KNOWLEDGE_GRAPH_TOOL`, `get_tool_handlers`'s appends the
handler. `services/agent.py` needed zero changes, confirmed — it already
threaded `kg_enabled` into both `build_tools` and `build_system_prompt`
before the real tool existed. `InvestigateRequest.kg_enabled: bool = False`
(`schemas.py`) is the actual knob — `POST /investigate` with
`{"kg_enabled": true}` gets the tool; the default (`false`) doesn't.

**The property that must keep holding, unchanged from before**: when
`kg_enabled` is `False`, the tool is genuinely absent from `build_tools`'s
returned list and the prompt genuinely silent about it — not
present-but-disabled. Verified (throwaway check, not yet a committed
test — see "Status" above): `'query_knowledge_graph' not in build_tools(False)`'s
tool names, `not in get_tool_handlers(False)`, and
`not in build_system_prompt(False)`'s text — all three, since a
tool that's absent from the list but still guessable-callable via a
handler, or hinted at in the prompt, would just move the leak rather than
close it.

Also verified against the **real running `knowledge-graph-service`
container** (not a mock): `query_knowledge_graph` querying
`vod:delivery-service vod:dependsOn ?dep` correctly returned
`catalog-service` (asserted) plus `upload-service`/`transcoding-service`
(only reachable via that service's own hand-rolled transitive closure —
see its `CLAUDE.md`) — i.e. the reasoning result is actually visible
through the tool, not just at the source.

## The tool-calling loop (`services/agent.py::run_investigation`)

Standard Anthropic tool-use loop: send `system` + `messages` + `tools`, get
back `content` blocks — no `tool_use` block means done, otherwise dispatch each
via `tools/registry.py`'s handler dict → append the assistant turn and one
`user` message of `tool_result` blocks → loop. Capped at
`settings.max_tool_iterations` (default 8 *rounds*; one round can contain several
parallel tool calls) so a confused model can't run up an unbounded bill. **At
the cap the agent is not just cut off:** `_force_conclusion` makes one extra
call with `tool_choice: none` (tools still declared, since the history holds
`tool_use` blocks) and a user turn asking for a conclusion from the evidence so
far — with the `ROOT_CAUSE` reminder for structured runs. Without it, an
investigation still gathering evidence returned nothing and scored as a miss,
which penalized whichever variant used more rounds (the KG variant has an extra
tool; in the first pilot one KG run hit the cap with 18 tool calls). The result
is flagged `forced_conclusion` (stored, returned by `/investigate`, a column in
the evaluation rows/report). Only if the forced call fails or returns no text is
the investigation `inconclusive`/`error`.

Every tool handler (and the model call itself) catches its own transport
errors and returns/uses them as a normal string result / early return,
rather than raising — a real "Prometheus unreachable" or "API
rate-limited" failure becomes evidence the agent can reason about (or a
clean `inconclusive` response), not a crashed request. This matches root
`CLAUDE.md`'s whole framing: a dependency being down is a realistic chaos
scenario to surface, not a bug to hide behind a 500.

Metrics: `agent_investigations_total{status}` (`concluded`/`inconclusive`/
`error`) and `agent_tool_calls_total{tool}` — the latter is this service's
own live version of the evaluation protocol's "number of tool calls to
conclusion" metric, visible in Prometheus/Grafana today even before any
formal evaluation harness exists.

## The four tools

- **`query_metrics`** — one instant PromQL query against `prometheus_base_url`
  (`/api/v1/query`). The model writes the PromQL itself; the tool's
  description lists this project's own real metric names as examples
  (`uploads_total`, `transcoding_job_duration_seconds`, etc. — verified
  against a live Prometheus query when this was built, not guessed).
- **`search_logs`** — one LogQL range query against `loki_base_url`
  (`/loki/api/v1/query_range`), default 15-minute lookback, capped at 50
  lines. Container names follow `vod-infra-<service>-1` (Alloy's own
  `container` label — see `vod-infra/alloy/config.alloy`).
- **`get_traces`** — `jaeger_base_url`'s `/api/traces` (Jaeger's own
  internal, "intentionally undocumented" query API — see
  `clients/jaeger.py`'s docstring; this is what Jaeger's UI and Grafana's
  Jaeger datasource both use under the hood, and has been stable for a
  long time, but isn't a versioned public contract). `start`/`end` are
  computed as Unix microseconds from `lookback_minutes` rather than
  relying on an assumed `lookback` convenience parameter.
- **`query_knowledge_graph`** — see "The knowledge graph tool" above. The
  one tool of the four that isn't always in `build_tools`'s output —
  gated behind `kg_enabled`.

## Health endpoints

- `GET /health/live` — liveness only, no dependency checks.
- `GET /health/ready` — checks Prometheus (`/-/ready`), Loki (`/ready`),
  and Jaeger (`/`) reachability. **Deliberately does not check Anthropic** —
  unlike the other three, a call to it costs real money, and a health
  probe firing every few seconds must not incur that. If the API is
  actually unreachable/unauthorized, `POST /investigate` surfaces that on
  the next real call instead (see `services/agent.py`'s `anthropic.AnthropicError`
  handling). **Also deliberately does not check knowledge-graph-service**
  — it's an optional, per-request dependency (only used when
  `kg_enabled=True`), not something every investigation needs; a failure
  there surfaces on the specific investigation that asked for it instead
  (see `tools/knowledge_graph.py`).

## Telemetry conventions

Same as every other service: OTel SDK traces → OTLP/gRPC → Jaeger,
metrics → `PrometheusMetricReader` → a separate scrape port (`9464`) from
the API port (`8000`). `service.name` is `agent-service`. See
`telemetry.py`'s docstring for the two things that differ from every other
service (no `BotocoreInstrumentor`; `HTTPXClientInstrumentor` also traces
the `anthropic` SDK's own calls).

## Docker / Docker Compose

Same `Dockerfile` pattern as every other service (`uv` image, `README.md`
copied in for `uv_build`, deps synced before app code for layer caching). No
OS packages needed. Wired into `vod-infra/docker-compose.yml` as `agent-service`
(`8005`→`8000`, `9473`→`9464`), depending on `prometheus`/`loki`/`jaeger`/
`knowledge-graph-service` being started. `ANTHROPIC_API_KEY`/`ANTHROPIC_MODEL` are passed through from
`vod-infra/.env` (gitignored, real credentials — see `vod-infra/.env.example`) via
`${...}` substitution in `docker-compose.yml`, **not** hardcoded there —
this is the only service so far with a real, billed credential to protect,
unlike the fake `test`/`test` AWS creds every other service uses against
LocalStack.

## KG tool modes (`KG_TOOL_MODE`)

The kg_on variant gets one KG tool, chosen by `settings.kg_tool_mode`:
- `context` (default) — `get_component_context(component)`: one call returns direct/indirect dependencies, direct/indirect dependents, and past incidents caused by the component or anything it depends on (5 most recent). Built from `GET /topology` plus one SPARQL query; unknown names get the list of known components.
- `sparql` — the original free-form `query_knowledge_graph`.

Why: in `full3`, 48 of kg_on's 519 tool calls were KG queries; 25 were the same one-hop "dependencies of X" query copied from the tool description, and 12 asked for incidents. A structured tool answers those in one call with no SPARQL to get wrong and a much shorter tool description. When the KG is off, neither tool is in the list. Mode is part of the treatment — state it when reporting results.

## Evidence window (`tools/window.py`)

Alert-driven investigations can only see telemetry from `EVIDENCE_LEAD_SECONDS` (default 90) before their first alert's `startsAt`. `search_logs`/`get_traces` lookbacks and PromQL range selectors/offsets in `query_metrics` are clamped to it (context variable set in `investigations._run`; tool signatures unchanged). Reason: evaluation trials run ~3–4 min apart but the tools looked back 15 min, so the agent read the previous trial's errors (e.g. a paused catalog blamed on dynamodb because of `pause-localstack` log lines 4 min earlier). Manual `/investigate` has no window. Known gaps: compound PromQL durations (`1h30m`) aren't rewritten; `EVIDENCE_WINDOW_ENABLED=false` turns it off. Results from before this change (`full`–`full4`) are not comparable.
