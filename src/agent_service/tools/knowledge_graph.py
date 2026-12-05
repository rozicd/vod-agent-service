import logging

import httpx

from agent_service.clients.knowledge_graph import get_knowledge_graph_client

logger = logging.getLogger(__name__)

QUERY_KNOWLEDGE_GRAPH_TOOL = {
    "name": "query_knowledge_graph",
    "description": (
        "Run a SPARQL query against this platform's semantic knowledge "
        "graph — service topology and incident history, complementary "
        "grounding alongside the observability tools above, not a "
        "replacement for checking real telemetry. Namespace prefix: "
        "PREFIX vod: <http://vod-platform.local/kg#>. Entities: "
        "vod:Service (includes shared infrastructure typed as "
        "vod:InfrastructureComponent: vod:localstack, vod:s3, "
        "vod:dynamodb, vod:sqs, vod:sns), vod:Deployment (no instances yet — no "
        "deploy-history source exists), vod:Incident, vod:FaultType "
        "(instances: vod:Latency, vod:ErrorRate, "
        "vod:ResourceExhaustion, vod:CascadingFailure, "
        "vod:DependencyTimeout). Relations: vod:dependsOn "
        "(Service->Service, transitive — querying it returns both "
        "direct and indirect dependencies already), vod:causedBy "
        "(Incident->Service), vod:hasFaultType (Incident->FaultType), "
        "vod:hasSymptom (Incident->string), vod:occurredAt "
        "(Incident->dateTime), vod:similarTo (Incident->Incident, "
        "symmetric). Example: 'PREFIX vod: "
        "<http://vod-platform.local/kg#> SELECT ?dep WHERE { "
        "vod:delivery-service vod:dependsOn ?dep }' returns every "
        "service delivery-service depends on, direct or transitive."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "sparql": {"type": "string", "description": "A valid SPARQL query."}
        },
        "required": ["sparql"],
    },
}


def query_knowledge_graph(sparql: str) -> str:
    try:
        response = get_knowledge_graph_client().post("/sparql", json={"query": sparql})
        response.raise_for_status()
    except httpx.HTTPError as exc:
        # Same reasoning as every other tool here: a real
        # "knowledge-graph-service unreachable" failure becomes evidence
        # the model can reason about, not a crashed investigation.
        logger.exception("query_knowledge_graph failed")
        return f"query_knowledge_graph error: {exc}"

    data = response.json()
    rows = data.get("rows", [])
    if not rows:
        return "No results for this query."

    lines = []
    for row in rows[:20]:
        lines.append(", ".join(f"{k}={v}" for k, v in row.items()))
    if len(rows) > 20:
        lines.append(f"... ({len(rows) - 20} more rows omitted)")
    return "\n".join(lines)


GET_COMPONENT_CONTEXT_TOOL = {
    "name": "get_component_context",
    "description": (
        "Look up one component in the platform's knowledge graph and get, in a "
        "single call: what it depends on (direct and indirect), what depends on "
        "it, and past incidents caused by it or by anything it depends on. "
        "Components: upload-service, catalog-service, transcoding-service, "
        "delivery-service, notification-service, frontend, localstack, s3, "
        "dynamodb, sqs, sns. Complements real telemetry, does not replace it."
    ),
    "input_schema": {
        "type": "object",
        "properties": {"component": {"type": "string", "description": "A component name from the list."}},
        "required": ["component"],
    },
}

_VOD_PREFIX = "PREFIX vod: <http://vod-platform.local/kg#>"
_MAX_INCIDENTS = 5


def _local(uri: str) -> str:
    return uri.rsplit("#", 1)[-1]


def _join(names: list[str]) -> str:
    return ", ".join(sorted(names)) if names else "none"


def get_component_context(component: str) -> str:
    name = component.strip().lower().removeprefix("vod:")
    try:
        client = get_knowledge_graph_client()
        topology = client.get("/topology")
        topology.raise_for_status()
        data = topology.json()
        known = data["services"]
        if name not in known:
            return f"Unknown component '{component}'. Known components: {', '.join(known)}."

        edges = data["edges"]
        deps = [e for e in edges if e["service"] == name]
        users = [e for e in edges if e["depends_on"] == name]
        causes = [name] + [e["depends_on"] for e in deps]  # known names only: safe to inline

        query = (
            f"{_VOD_PREFIX} SELECT ?cause ?fault ?symptom ?time WHERE {{ "
            "?i vod:causedBy ?cause ; vod:hasFaultType ?fault ; vod:occurredAt ?time . "
            "OPTIONAL { ?i vod:hasSymptom ?symptom } "
            f"VALUES ?cause {{ {' '.join('vod:' + c for c in causes)} }} }} ORDER BY DESC(?time)"
        )
        response = client.post("/sparql", json={"query": query})
        response.raise_for_status()
        rows = response.json().get("rows", [])
    except httpx.HTTPError as exc:
        # Same reasoning as every other tool here: an unreachable
        # knowledge-graph-service is evidence for the model, not a crash.
        logger.exception("get_component_context failed")
        return f"get_component_context error: {exc}"

    incidents: dict[tuple, list[str]] = {}
    for row in rows:
        key = (_local(row["cause"]), _local(row["fault"]), row["time"])
        symptoms = incidents.setdefault(key, [])
        if row.get("symptom"):
            symptoms.append(row["symptom"])

    lines = [
        name,
        f"  depends on (direct): {_join([e['depends_on'] for e in deps if not e['inferred']])}",
        f"  depends on (indirect): {_join([e['depends_on'] for e in deps if e['inferred']])}",
        f"  depended on by (direct): {_join([e['service'] for e in users if not e['inferred']])}",
        f"  depended on by (indirect): {_join([e['service'] for e in users if e['inferred']])}",
    ]
    if not incidents:
        lines.append("  past incidents (caused by it or its dependencies): none recorded")
    else:
        lines.append("  past incidents (caused by it or its dependencies), most recent first:")
        for (cause, fault, _time), symptoms in list(incidents.items())[:_MAX_INCIDENTS]:
            lines.append(f"    - caused by {cause}: {fault}" + (f" — {'; '.join(symptoms)}" if symptoms else ""))
        if len(incidents) > _MAX_INCIDENTS:
            lines.append(f"    ... ({len(incidents) - _MAX_INCIDENTS} older incidents omitted)")
    return "\n".join(lines)
