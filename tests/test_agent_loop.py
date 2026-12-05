from types import SimpleNamespace as NS

import anthropic
import httpx
import pytest

from agent_service.config import settings
from agent_service.services import agent
from agent_service.tools import registry


def text(t):
    return NS(type="text", text=t)


def tool_use(id_, name, **inp):
    return NS(type="tool_use", id=id_, name=name, input=inp)


def response(*blocks, **usage):
    return NS(content=list(blocks), usage=NS(input_tokens=usage.get("i", 100), output_tokens=usage.get("o", 20),
                                             cache_read_input_tokens=usage.get("cr", 0),
                                             cache_creation_input_tokens=usage.get("cc", 0)))


class FakeClient:
    """Stands in for anthropic.Anthropic: replays canned responses and records
    each request so tests can inspect exactly what would have been sent."""

    def __init__(self, *responses):
        self._responses = list(responses)
        self.calls = []
        self.messages = NS(create=self._create)

    def _create(self, **kwargs):
        # snapshot: the loop mutates its own messages list after each call
        import copy
        self.calls.append(copy.deepcopy({k: v for k, v in kwargs.items() if k != "tools"}) | {"tools": kwargs["tools"]})
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.fixture
def use_client(monkeypatch):
    def _use(*responses):
        client = FakeClient(*responses)
        monkeypatch.setattr(agent, "get_anthropic_client", lambda: client)
        return client

    return _use


def test_tool_round_trip_then_final_answer(monkeypatch, use_client):
    monkeypatch.setitem(registry._BASE_HANDLERS, "query_metrics", lambda promql: f"result for {promql}")
    client = use_client(
        response(text("let me check"), tool_use("tu1", "query_metrics", promql="up"), i=1000, o=50),
        response(text("It is the catalog.\nROOT_CAUSE: catalog-service"), i=1500, o=80, cr=900),
    )
    result = agent.run_investigation("alerts fired", structured_conclusion=True)

    assert result.answer.endswith("ROOT_CAUSE: catalog-service") and not result.inconclusive
    assert [(t.name, t.arguments) for t in result.tool_calls] == [("query_metrics", {"promql": "up"})]
    assert (result.usage.input_tokens, result.usage.output_tokens, result.usage.cache_read_tokens) == (2500, 130, 900)

    # second request carries the assistant turn and the tool result back, in Anthropic's shape
    second = client.calls[1]["messages"]
    assert second[1]["role"] == "assistant"
    assert second[2]["role"] == "user"
    block = second[2]["content"][0]
    assert block["type"] == "tool_result" and block["tool_use_id"] == "tu1" and block["content"] == "result for up"
    assert client.calls[0]["system"] == agent.build_system_prompt(False, True)
    assert client.calls[0]["max_tokens"] == settings.llm_max_output_tokens


def test_exactly_one_cache_breakpoint_on_the_last_block_every_call(monkeypatch, use_client):
    monkeypatch.setitem(registry._BASE_HANDLERS, "query_metrics", lambda promql: "r")
    client = use_client(
        response(tool_use("a", "query_metrics", promql="1")),
        response(tool_use("b", "query_metrics", promql="2")),
        response(text("done")),
    )
    agent.run_investigation("q")
    for call in client.calls:
        blocks = [b for m in call["messages"] if isinstance(m["content"], list) for b in m["content"] if isinstance(b, dict)]
        marked = [b for b in blocks if "cache_control" in b]
        assert len(marked) == 1 and marked[0] is blocks[-1]  # old breakpoints are not left behind


def test_kg_tool_absent_when_disabled_and_present_when_enabled(use_client):
    off = use_client(response(text("ok")))
    agent.run_investigation("q", kg_enabled=False)
    off_names = [t["name"] for t in off.calls[0]["tools"]]
    assert "query_knowledge_graph" not in off_names and "get_component_context" not in off_names
    assert "knowledge" not in off.calls[0]["system"].lower()

    on = use_client(response(text("ok")))
    agent.run_investigation("q", kg_enabled=True)
    names = [t["name"] for t in on.calls[0]["tools"]]
    assert "get_component_context" in names and "query_knowledge_graph" not in names  # default mode


def test_unknown_tool_is_reported_back_to_the_model_not_crashed(use_client):
    client = use_client(response(tool_use("x", "nonexistent_tool")), response(text("fine")))
    result = agent.run_investigation("q")
    assert client.calls[1]["messages"][2]["content"][0]["content"] == "Unknown tool: nonexistent_tool"
    assert not result.inconclusive


def test_unexpected_tool_argument_is_reported_back_not_crashed(monkeypatch, use_client):
    monkeypatch.setitem(registry._BASE_HANDLERS, "search_logs", lambda logql: "logs")
    client = use_client(response(tool_use("x", "search_logs", logql="{}", limit=5)), response(text("fine")))
    result = agent.run_investigation("q")
    assert client.calls[1]["messages"][2]["content"][0]["content"].startswith("Invalid arguments for search_logs")
    assert not result.inconclusive


def _capped_client(use_client, monkeypatch, final):
    """A client whose model keeps calling tools for the whole round budget (2
    rounds), then returns `final` (a response or an exception) when asked to conclude."""
    monkeypatch.setitem(registry._BASE_HANDLERS, "query_metrics", lambda promql: "r")
    monkeypatch.setattr(settings, "max_tool_iterations", 2)
    return use_client(*[response(tool_use(str(i), "query_metrics", promql="x")) for i in range(2)], final)


def test_round_limit_forces_a_final_answer_instead_of_returning_nothing(monkeypatch, use_client):
    client = _capped_client(use_client, monkeypatch, response(text("Best guess: it is the catalog.\nROOT_CAUSE: catalog-service"), i=700, o=60))
    result = agent.run_investigation("q", structured_conclusion=True)

    assert result.forced_conclusion and not result.inconclusive
    assert result.answer.endswith("ROOT_CAUSE: catalog-service")
    assert len(result.tool_calls) == 2
    assert result.usage.input_tokens == 100 + 100 + 700  # the extra call is counted

    # exactly one extra call, with tools disabled but still declared (the history has tool_use blocks)
    assert len(client.calls) == 3
    forced = client.calls[2]
    assert forced["tool_choice"] == {"type": "none"} and forced["tools"]
    assert all("tool_choice" not in c for c in client.calls[:2])
    last_blocks = forced["messages"][-1]["content"]
    assert last_blocks[0]["type"] == "tool_result"  # the final round's results are kept
    assert last_blocks[-1]["type"] == "text" and "Do not call any more tools" in last_blocks[-1]["text"]
    assert "ROOT_CAUSE" in last_blocks[-1]["text"]  # structured runs are reminded of the format


def test_forced_prompt_omits_the_format_reminder_for_plain_investigations(monkeypatch, use_client):
    client = _capped_client(use_client, monkeypatch, response(text("done")))
    agent.run_investigation("q", structured_conclusion=False)
    assert "ROOT_CAUSE" not in client.calls[2]["messages"][-1]["content"][-1]["text"]


def test_a_normal_conclusion_is_not_marked_forced(use_client):
    use_client(response(text("done")))
    assert agent.run_investigation("q").forced_conclusion is False


def test_failed_forced_call_is_an_error_not_a_silent_inconclusive(monkeypatch, use_client):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.RateLimitError("slow down", response=httpx.Response(429, request=request), body=None)
    _capped_client(use_client, monkeypatch, err)
    result = agent.run_investigation("q")
    assert result.inconclusive and not result.forced_conclusion
    assert result.answer.startswith("Investigation failed:")


def test_empty_forced_answer_stays_inconclusive(monkeypatch, use_client):
    _capped_client(use_client, monkeypatch, response())  # no content blocks
    result = agent.run_investigation("q")
    assert result.inconclusive and "tool-call limit" in result.answer and not result.forced_conclusion


def test_api_failure_ends_the_investigation_cleanly(use_client):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.AuthenticationError("bad key", response=httpx.Response(401, request=request), body=None)
    use_client(err)
    result = agent.run_investigation("q")
    assert result.inconclusive and result.answer.startswith("Investigation failed:")


def test_conclusion_format_reserves_none_for_no_abnormal_behaviour():
    prompt = agent.build_system_prompt(structured_conclusion=True)
    assert "only if you find no abnormal behaviour" in prompt
    assert "down, stopped or degraded" in prompt


def test_harness_components_are_invisible_to_log_and_metric_tools(monkeypatch):
    from agent_service.tools import logs, metrics

    class Boom:
        def get(self, *a, **k):
            raise AssertionError("must not be queried")

    monkeypatch.setattr(logs, "get_loki_client", lambda: Boom())
    monkeypatch.setattr(metrics, "get_prometheus_client", lambda: Boom())
    assert "No log lines matched" in logs.search_logs('{container="vod-infra-chaos-injector-1"}')
    assert "No log lines matched" in logs.search_logs('{container=~"vod-infra-TOXIPROXY.*"}')
    assert metrics.query_metrics('chaos_fault_active') == "No data returned for this query."


def test_harness_series_and_streams_are_filtered_from_broad_queries(monkeypatch):
    from agent_service.tools import logs, metrics

    class Resp:
        def __init__(self, payload): self.payload = payload
        def raise_for_status(self): pass
        def json(self): return self.payload

    class Client:
        def __init__(self, payload): self.payload = payload
        def get(self, *a, **k): return Resp(self.payload)

    loki = {"status": "success", "data": {"result": [
        {"stream": {"container": "vod-infra-chaos-injector-1"}, "values": [["1", "applying fault"]]},
        {"stream": {"container": "vod-infra-catalog-service-1"}, "values": [["2", "ok"]]}]}}
    monkeypatch.setattr(logs, "get_loki_client", lambda: Client(loki))
    out = logs.search_logs('{container=~".+"}')
    assert "ok" in out and "applying fault" not in out

    prom = {"status": "success", "data": {"result": [
        {"metric": {"__name__": "up", "job": "chaos-injector"}, "value": [0, "1"]},
        {"metric": {"__name__": "up", "job": "catalog-service"}, "value": [0, "1"]}]}}
    monkeypatch.setattr(metrics, "get_prometheus_client", lambda: Client(prom))
    out = metrics.query_metrics("up")
    assert 'job="catalog-service"' in out and "chaos" not in out


def test_sparql_mode_swaps_the_kg_tool_and_guidance(monkeypatch, use_client):
    monkeypatch.setattr(settings, "kg_tool_mode", "sparql")
    on = use_client(response(text("ok")))
    agent.run_investigation("q", kg_enabled=True)
    names = [t["name"] for t in on.calls[0]["tools"]]
    assert "query_knowledge_graph" in names and "get_component_context" not in names
    assert "query_knowledge_graph" in on.calls[0]["system"]
    off = use_client(response(text("ok")))
    agent.run_investigation("q", kg_enabled=False)
    assert "query_knowledge_graph" not in [t["name"] for t in off.calls[0]["tools"]]


# ---- get_component_context

class _KGResp:
    def __init__(self, payload): self.payload = payload
    def raise_for_status(self): pass
    def json(self): return self.payload


class _KGClient:
    def __init__(self, topology, rows):
        self.topology, self.rows, self.queries = topology, rows, []
    def get(self, path): return _KGResp(self.topology)
    def post(self, path, json): self.queries.append(json["query"]); return _KGResp({"rows": self.rows})


TOPOLOGY = {
    "services": ["delivery-service", "catalog-service", "dynamodb", "localstack"],
    "edges": [
        {"service": "delivery-service", "depends_on": "catalog-service", "inferred": False},
        {"service": "delivery-service", "depends_on": "localstack", "inferred": True},
        {"service": "catalog-service", "depends_on": "dynamodb", "inferred": False},
        {"service": "catalog-service", "depends_on": "localstack", "inferred": False},
    ],
}
KG_NS = "http://vod-platform.local/kg#"


def _use_kg(monkeypatch, rows=()):
    from agent_service.tools import knowledge_graph as kg
    client = _KGClient(TOPOLOGY, list(rows))
    monkeypatch.setattr(kg, "get_knowledge_graph_client", lambda: client)
    return kg, client


def test_component_context_lists_dependencies_dependents_and_incidents_in_one_call(monkeypatch):
    rows = [
        {"cause": KG_NS + "localstack", "fault": KG_NS + "Latency", "symptom": "slow s3", "time": "2026-01-02"},
        {"cause": KG_NS + "localstack", "fault": KG_NS + "Latency", "symptom": "slow sqs", "time": "2026-01-02"},
        {"cause": KG_NS + "catalog-service", "fault": KG_NS + "ErrorRate", "symptom": None, "time": "2026-01-01"},
    ]
    kg, client = _use_kg(monkeypatch, rows)
    out = kg.get_component_context("Catalog-Service")
    assert "depends on (direct): dynamodb, localstack" in out
    assert "depended on by (direct): delivery-service" in out
    assert out.count("caused by localstack: Latency — slow s3; slow sqs") == 1  # symptoms grouped per incident
    assert "caused by catalog-service: ErrorRate" in out
    assert len(client.queries) == 1 and "vod:catalog-service vod:dynamodb vod:localstack" in client.queries[0]


def test_component_context_marks_indirect_edges_and_empty_history(monkeypatch):
    kg, _ = _use_kg(monkeypatch)
    out = kg.get_component_context("delivery-service")
    assert "depends on (direct): catalog-service" in out and "depends on (indirect): localstack" in out
    assert "none recorded" in out


def test_component_context_unknown_component_lists_known_ones_without_querying(monkeypatch):
    kg, client = _use_kg(monkeypatch)
    out = kg.get_component_context("chaos-injector")
    assert out.startswith("Unknown component") and "catalog-service" in out
    assert client.queries == []


def test_component_context_reports_an_unreachable_graph_instead_of_raising(monkeypatch):
    import httpx
    from agent_service.tools import knowledge_graph as kg

    class Down:
        def get(self, *a, **k): raise httpx.ConnectError("down")

    monkeypatch.setattr(kg, "get_knowledge_graph_client", lambda: Down())
    assert kg.get_component_context("catalog-service").startswith("get_component_context error")
