import copy
import logging
import re
from dataclasses import dataclass, field

import anthropic
from opentelemetry import metrics

from agent_service.clients.anthropic_client import get_anthropic_client
from agent_service.config import settings
from agent_service.schemas import TokenUsage, ToolCallRecord
from agent_service.tools.registry import build_tools, get_tool_handlers

logger = logging.getLogger(__name__)

_meter = metrics.get_meter(__name__)
_investigations_total = _meter.create_counter(
    "agent_investigations_total",
    unit="1",
    description="Number of investigations run, by outcome",
)
_tool_calls_total = _meter.create_counter(
    "agent_tool_calls_total",
    unit="1",
    description="Number of tool calls made during investigations, by tool name",
)
_llm_tokens_total = _meter.create_counter(
    "agent_llm_tokens_total",
    unit="1",
    description="LLM tokens consumed, by type (input/output/cache_read/cache_creation)",
)

# Deliberately says nothing about the knowledge graph — that paragraph only
# gets appended (see `_KG_GUIDANCE_*` below) when `kg_enabled` is True, so the
# no-KG ablation condition's prompt has zero trace of the graph existing.
_BASE_SYSTEM_PROMPT = """You are an on-call SRE assistant investigating a media \
upload/transcoding/streaming (VOD) platform made of these services: \
upload-service, catalog-service, transcoding-service, delivery-service, \
notification-service (each also has SQS worker processes, e.g. \
catalog-service-worker, catalog-service-transcoding-worker, \
transcoding-service-worker, notification-service-worker). The pipeline: a \
user uploads a file (upload-service) -> an event queues a transcoding job \
(transcoding-service) -> catalog-service tracks title/availability -> \
delivery-service serves playback -> notification-service tells the user.

You have tools to query this platform's real observability stack \
(Prometheus metrics, Loki logs, Jaeger traces) — use them to investigate, \
don't guess. Call as many tools as you need, but be economical: stop and \
answer once you have enough evidence to explain what's happening and, if \
something is wrong, which service is the root cause. Be explicit about your \
confidence and cite what evidence supports your conclusion."""

_KG_GUIDANCE_SPARQL = """

You also have a `query_knowledge_graph` tool exposing this platform's \
service topology and incident history as a semantic graph. Prefer checking \
it early when a dependency chain matters — e.g. to confirm what a service \
actually depends on, or whether a similar incident happened before — and \
treat it as a complementary grounding source alongside the observability \
tools above, not a replacement for checking real telemetry."""

_KG_GUIDANCE_CONTEXT = """

You also have a `get_component_context` tool backed by a knowledge graph of \
this platform. One call for a component returns what it depends on, what \
depends on it, and past incidents caused by it or its dependencies. Prefer \
checking it early when a dependency chain matters, and treat it as a \
complementary grounding source alongside the observability tools above, not \
a replacement for checking real telemetry."""


# Appended for alert-triggered investigations (identically for both ablation
# variants) so the conclusion carries a machine-readable root cause the
# evaluation can score. The vocabulary names every component that can be a
# root cause, including the shared infrastructure services run on — it
# gives both variants the same list of candidates, but says nothing about
# which depends on which (that is what the knowledge graph adds).
_CONCLUSION_FORMAT = """

Finish your final answer with exactly one last line of the form
`ROOT_CAUSE: <component>` where <component> is the single component you \
conclude is the root cause, one of: upload-service, catalog-service, \
transcoding-service, delivery-service, notification-service, or a shared \
infrastructure component: s3, dynamodb, sqs, sns, localstack. Use \
`ROOT_CAUSE: none` only if you find no abnormal behaviour. If a component is \
down, stopped or degraded, name it as the root cause even when the trigger \
came from outside it (for example its process was terminated or its resources \
were limited)."""

# Models routinely decorate the line with markdown (`**ROOT_CAUSE: sqs**`,
# `ROOT_CAUSE: \`sqs\``, `**ROOT_CAUSE:** sqs`) despite being asked for a
# plain line, so tolerate emphasis/backticks/quote markers around it and
# trailing punctuation — a correct answer must not be scored as a miss because
# of formatting.
_ROOT_CAUSE_RE = re.compile(
    r"^[\s>*_`#-]*ROOT_CAUSE\s*:?[\s*_`]*([A-Za-z][\w-]*)[\s*_`.]*$", re.MULTILINE
)


def parse_root_cause(answer: str) -> str | None:
    """The component named on the last `ROOT_CAUSE:` line, or None if the
    model didn't follow the format."""
    matches = _ROOT_CAUSE_RE.findall(answer)
    return matches[-1] if matches else None


def build_system_prompt(kg_enabled: bool = False, structured_conclusion: bool = False) -> str:
    prompt = _BASE_SYSTEM_PROMPT
    if kg_enabled:
        prompt += _KG_GUIDANCE_CONTEXT if settings.kg_tool_mode == "context" else _KG_GUIDANCE_SPARQL
    if structured_conclusion:
        prompt += _CONCLUSION_FORMAT
    return prompt


@dataclass
class InvestigationResult:
    answer: str
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    inconclusive: bool = False
    usage: TokenUsage = field(default_factory=TokenUsage)
    # True when the round limit was hit and the answer comes from the extra
    # no-tools call that asks for a conclusion (see `_force_conclusion`).
    forced_conclusion: bool = False


def _with_cache_breakpoint(messages: list[dict]) -> list[dict]:
    """A copy of `messages` with one prompt-cache breakpoint on the last block.

    The whole conversation is re-sent on every tool round, so caching the
    prefix (tools -> system -> messages up to here) lets each later round read
    the earlier ones at a fraction of the input price. A single breakpoint,
    moved forward each call, is enough; the API only allows four, and leaving
    old ones in place would run into that after a few rounds. (A prefix below
    the model's minimum cacheable length is simply not cached — harmless.)
    """
    marked = copy.deepcopy(messages)
    last = marked[-1]
    if isinstance(last["content"], str):
        last["content"] = [{"type": "text", "text": last["content"]}]
    last["content"][-1]["cache_control"] = {"type": "ephemeral"}
    return marked


def _add_usage(total: TokenUsage, usage) -> None:
    for field_name, attr in (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("cache_read_tokens", "cache_read_input_tokens"),
        ("cache_creation_tokens", "cache_creation_input_tokens"),
    ):
        value = getattr(usage, attr, None) or 0
        setattr(total, field_name, getattr(total, field_name) + value)
        _llm_tokens_total.add(value, {"type": field_name.removesuffix("_tokens")})


def _force_conclusion_prompt(structured_conclusion: bool) -> str:
    prompt = (
        f"You have used your investigation budget ({settings.max_tool_iterations} tool-calling rounds). "
        "Do not call any more tools. Based only on the evidence you have gathered so far, give your final "
        "conclusion now: what is wrong, which component is the root cause, and your confidence."
    )
    if structured_conclusion:
        prompt += " End with the ROOT_CAUSE line exactly as specified in your instructions."
    return prompt


def _force_conclusion(
    client, system: str, tools: list[dict], messages: list[dict], result: InvestigationResult,
    structured_conclusion: bool,
) -> bool:
    """One last model call with tools disabled, asking for a conclusion.

    Without this, an investigation that is still gathering evidence at the
    round limit returns nothing, which scores as a miss for reasons unrelated
    to its reasoning — and penalizes whichever ablation variant happens to use
    more rounds (the knowledge-graph variant has an extra tool to call). The
    answer is flagged `forced_conclusion` so it stays visible in the results.

    `tools` must still be sent (the history contains tool_use blocks); the
    `tool_choice: none` is what stops the model from calling them. Returns
    False if the call failed or produced no text.
    """
    last = messages[-1]  # the user turn holding the final round's tool results
    last["content"] = [*last["content"], {"type": "text", "text": _force_conclusion_prompt(structured_conclusion)}]
    try:
        response = client.messages.create(
            model=settings.anthropic_model,
            max_tokens=settings.llm_max_output_tokens,
            system=system,
            tools=tools,
            tool_choice={"type": "none"},
            messages=_with_cache_breakpoint(messages),
        )
    except anthropic.AnthropicError as exc:
        logger.exception("Anthropic call failed while forcing a conclusion")
        result.answer = f"Investigation failed: {exc}"
        return False
    _add_usage(result.usage, response.usage)
    text = "".join(block.text for block in response.content if block.type == "text").strip()
    if not text:
        return False
    result.answer = text
    result.forced_conclusion = True
    return True


def run_investigation(
    question: str, kg_enabled: bool = False, structured_conclusion: bool = False
) -> InvestigationResult:
    """Runs the tool-calling loop to completion (or until
    `settings.max_tool_iterations` is exhausted).

    `kg_enabled` is threaded straight through to `build_tools`/
    `build_system_prompt` — both are rebuilt from it on every call rather
    than cached, so this function is the single place that has to stay
    correct for the ablation to be clean; see tools/registry.py's own
    docstring for why that matters.
    """
    client = get_anthropic_client()
    tools = build_tools(kg_enabled=kg_enabled)
    handlers = get_tool_handlers(kg_enabled=kg_enabled)
    system = build_system_prompt(kg_enabled=kg_enabled, structured_conclusion=structured_conclusion)

    messages: list[dict] = [{"role": "user", "content": question}]
    result = InvestigationResult(answer="")

    for _ in range(settings.max_tool_iterations):
        try:
            response = client.messages.create(
                model=settings.anthropic_model,
                max_tokens=settings.llm_max_output_tokens,
                system=system,
                tools=tools,
                messages=_with_cache_breakpoint(messages),
            )
        except anthropic.AnthropicError as exc:
            # Same reasoning as the tool handlers themselves: a real
            # "API unreachable/rate-limited/unauthorized" failure ends the
            # investigation cleanly instead of crashing the request.
            logger.exception("Anthropic call failed")
            _investigations_total.add(1, {"status": "error"})
            result.answer = f"Investigation failed: {exc}"
            result.inconclusive = True
            return result

        _add_usage(result.usage, response.usage)
        messages.append({"role": "assistant", "content": response.content})

        tool_uses = [block for block in response.content if block.type == "tool_use"]
        if not tool_uses:
            _investigations_total.add(1, {"status": "concluded"})
            result.answer = "".join(block.text for block in response.content if block.type == "text")
            return result

        tool_results = []
        for block in tool_uses:
            handler = handlers.get(block.name)
            if handler is None:
                output = f"Unknown tool: {block.name}"
            else:
                try:
                    output = handler(**block.input)
                except TypeError as exc:
                    # The model sent arguments the tool doesn't take; tell it so it can retry
                    # instead of losing the whole investigation.
                    output = f"Invalid arguments for {block.name}: {exc}"
            result.tool_calls.append(ToolCallRecord(name=block.name, arguments=block.input))
            _tool_calls_total.add(1, {"tool": block.name})
            tool_results.append({"type": "tool_result", "tool_use_id": block.id, "content": output})
        messages.append({"role": "user", "content": tool_results})

    # Round limit reached with the model still calling tools: ask for a conclusion
    # instead of returning nothing.
    if _force_conclusion(client, system, tools, messages, result, structured_conclusion):
        _investigations_total.add(1, {"status": "forced_conclusion"})
        return result

    if not result.answer.startswith("Investigation failed:"):
        result.answer = (
            f"Investigation inconclusive: reached the tool-call limit "
            f"({settings.max_tool_iterations}) without a final answer."
        )
        _investigations_total.add(1, {"status": "inconclusive"})
    else:
        _investigations_total.add(1, {"status": "error"})
    result.inconclusive = True
    return result
