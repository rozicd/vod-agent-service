from agent_service.config import settings
from agent_service.tools.knowledge_graph import (
    GET_COMPONENT_CONTEXT_TOOL,
    QUERY_KNOWLEDGE_GRAPH_TOOL,
    get_component_context,
    query_knowledge_graph,
)
from agent_service.tools.logs import SEARCH_LOGS_TOOL, search_logs
from agent_service.tools.metrics import QUERY_METRICS_TOOL, query_metrics
from agent_service.tools.traces import GET_TRACES_TOOL, get_traces

_BASE_TOOLS = [QUERY_METRICS_TOOL, SEARCH_LOGS_TOOL, GET_TRACES_TOOL]
_BASE_HANDLERS = {
    "query_metrics": query_metrics,
    "search_logs": search_logs,
    "get_traces": get_traces,
}


# The KG tool the kg_on variant gets, by `settings.kg_tool_mode`.
_KG_TOOLS = {
    "context": (GET_COMPONENT_CONTEXT_TOOL, get_component_context),
    "sparql": (QUERY_KNOWLEDGE_GRAPH_TOOL, query_knowledge_graph),
}


def kg_tool_name() -> str:
    return _KG_TOOLS[settings.kg_tool_mode][0]["name"]


def build_tools(kg_enabled: bool = False) -> list[dict]:
    """The tool schema list sent to the model for one investigation.

    `kg_enabled` is this project's ablation flag (agent with/without the
    semantic knowledge graph — see the thesis spec's evaluation protocol).
    The property that must hold regardless of what's in this function:
    when `kg_enabled` is False, `QUERY_KNOWLEDGE_GRAPH_TOOL` must be
    genuinely absent from the returned list, not present-but-disabled —
    the model must have no way to even attempt calling it, otherwise a
    failed/rejected call pollutes the "number of tool calls to
    conclusion" metric this flag exists to keep clean between the two
    ablation conditions. Verified (throwaway check, not yet a committed
    test): `'query_knowledge_graph' not in [t['name'] for t in
    build_tools(False)]`.
    """
    tools = list(_BASE_TOOLS)
    if kg_enabled:
        tools.append(_KG_TOOLS[settings.kg_tool_mode][0])
    return tools


def get_tool_handlers(kg_enabled: bool = False) -> dict:
    """The name -> callable dispatch table matching `build_tools`'s output
    for the same `kg_enabled` value — always build both from the same flag
    together (see services/agent.py::run_investigation), never let them
    drift independently."""
    handlers = dict(_BASE_HANDLERS)
    if kg_enabled:
        tool, handler = _KG_TOOLS[settings.kg_tool_mode]
        handlers[tool["name"]] = handler
    return handlers
