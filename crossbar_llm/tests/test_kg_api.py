"""The programmatic knowledge-graph API through the real app: REST `/v1/kg`
and MCP `/mcp`, with the service swapped for a stub (no Neo4j).

Both transports share keys, limits and the service, so the tests check that a
client sees the same data, and the same refusals, on either.
"""
import json

import pytest
from fastapi.testclient import TestClient

from crossbar_llm.api.core.api_keys import ApiAccess, get_api_access, parse_api_keys
from crossbar_llm.api.core.deps import get_kg_service
from crossbar_llm.api.main import app
from crossbar_llm.api.schemas.kg import (
    AskResponse,
    CypherResult,
    EntityHit,
    EntitySearchResponse,
    KgSchemaResponse,
    NeighborsResponse,
    NodeRecord,
)
from crossbar_llm.api.services.kg_data_service import (
    KgFeatureDisabledError,
    KgQueryError,
    KgQueryTimeoutError,
    KgUnavailableError,
)

KEY = "test-key-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {KEY}"}
MCP_HEADERS = {**AUTH, "Accept": "application/json, text/event-stream"}
P53 = NodeRecord(id="uniprot:P04637", labels=["Protein"], properties={"length": 393})


class _StubKgService:
    def __init__(self):
        self.calls = []
        self.error = None

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))
        if self.error is not None:
            raise self.error

    def schema(self):
        self._record("schema")
        return KgSchemaResponse(node_types=[], relationships=[], relationship_types=[], vector_indexes=[])

    def search_entities(self, query, labels=None, limit=10):
        self._record("search_entities", query, labels, limit)
        return EntitySearchResponse(
            query=query,
            hits=[EntityHit(id="ncbigene:7157", label="Gene", labels=["Gene"], name="TP53", score=0.9)],
        )

    def get_node(self, label, node_id):
        self._record("get_node", label, node_id)
        return P53 if node_id == P53.id else None

    def get_neighbors(self, label, node_id, **kwargs):
        self._record("get_neighbors", label, node_id, **kwargs)
        if node_id != P53.id:
            return None
        return NeighborsResponse(node=P53, neighbors=[], truncated=False)

    def run_cypher(self, query, parameters=None, limit=100):
        self._record("run_cypher", query, parameters, limit)
        return CypherResult(columns=["x"], rows=[{"x": 1}], truncated=False)

    async def ask(self, question, top_k=10):
        self._record("ask", question, top_k)
        return AskResponse(
            question=question, answered=True, answer="It encodes p53.",
            biologically_relevant=True, cypher="MATCH ...", duration_seconds=1.0,
        )


@pytest.fixture
def service():
    return _StubKgService()


@pytest.fixture
def access():
    return ApiAccess(parse_api_keys(f"tester:{KEY}"), rate_limit="1000/minute", ask_rate_limit="2/minute")


@pytest.fixture
def client(service, access):
    # The MCP endpoint honours these overrides too, so one swap covers both.
    app.dependency_overrides[get_kg_service] = lambda: service
    app.dependency_overrides[get_api_access] = lambda: access
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        app.dependency_overrides.pop(get_kg_service, None)
        app.dependency_overrides.pop(get_api_access, None)


def _mcp(client, method, params=None, headers=MCP_HEADERS):
    response = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers=headers,
    )
    return response


def _tool(client, name, arguments):
    response = _mcp(client, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.text
    return response.json()["result"]


# ---------------------------------------------------------------------- REST

@pytest.mark.parametrize(
    ("method", "path"),
    [("get", "/v1/kg/schema"), ("get", "/v1/kg/entities/search?q=TP53"), ("post", "/v1/kg/cypher")],
)
def test_rest_requires_a_key(client, service, method, path):
    response = getattr(client, method)(path)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert service.calls == []


def test_rest_rejects_a_wrong_key(client):
    response = client.get("/v1/kg/schema", headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401


def test_rest_search_passes_repeated_labels(client, service):
    response = client.get(
        "/v1/kg/entities/search", params={"q": "TP53", "label": ["Gene", "Protein"], "limit": 3}, headers=AUTH
    )

    assert response.status_code == 200
    assert response.json()["hits"][0]["id"] == "ncbigene:7157"
    assert service.calls == [("search_entities", ("TP53", ["Gene", "Protein"], 3), {})]


def test_rest_node_and_404(client):
    found = client.get("/v1/kg/node", params={"label": "Protein", "id": P53.id}, headers=AUTH)
    missing = client.get("/v1/kg/node", params={"label": "Protein", "id": "nope"}, headers=AUTH)

    assert found.status_code == 200
    assert found.json() == P53.model_dump()
    assert missing.status_code == 404
    assert "nope" in missing.json()["detail"]


def test_rest_neighbors_forwards_filters(client, service):
    response = client.get(
        "/v1/kg/neighbors",
        params={"label": "Protein", "id": P53.id, "relationship_type": "Drug_targets_protein",
                "neighbor_label": "Drug", "direction": "in", "limit": 5},
        headers=AUTH,
    )

    assert response.status_code == 200
    assert service.calls == [(
        "get_neighbors", ("Protein", P53.id),
        {"relationship_type": "Drug_targets_protein", "neighbor_label": "Drug", "direction": "in", "limit": 5},
    )]


def test_rest_neighbors_rejects_bad_direction(client):
    response = client.get(
        "/v1/kg/neighbors", params={"label": "Protein", "id": P53.id, "direction": "sideways"}, headers=AUTH
    )
    assert response.status_code == 422


def test_rest_cypher(client, service):
    response = client.post(
        "/v1/kg/cypher", json={"query": "RETURN $x AS x", "parameters": {"x": 1}, "limit": 5}, headers=AUTH
    )

    assert response.status_code == 200
    assert response.json() == {"columns": ["x"], "rows": [{"x": 1}], "truncated": False}
    assert service.calls == [("run_cypher", ("RETURN $x AS x", {"x": 1}, 5), {})]


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (KgQueryError("'CREATE' is not allowed"), 400),
        (KgQueryTimeoutError("too slow"), 504),
        (KgUnavailableError("down"), 503),
        (KgFeatureDisabledError("off"), 403),
    ],
)
def test_rest_maps_service_errors(client, service, error, status):
    service.error = error

    response = client.post("/v1/kg/cypher", json={"query": "RETURN 1"}, headers=AUTH)

    assert response.status_code == status
    assert response.json() == {"detail": str(error)}


def test_rest_ask_has_its_own_tighter_limit(client, service):
    body = {"question": "What does TP53 encode?"}

    assert client.post("/v1/kg/ask", json=body, headers=AUTH).json()["answer"] == "It encodes p53."
    assert client.post("/v1/kg/ask", json=body, headers=AUTH).status_code == 200
    third = client.post("/v1/kg/ask", json=body, headers=AUTH)

    assert third.status_code == 429
    assert [call[0] for call in service.calls] == ["ask", "ask"]
    # Ordinary lookups still go through.
    assert client.get("/v1/kg/schema", headers=AUTH).status_code == 200


def test_rest_api_is_off_without_configured_keys(client):
    app.dependency_overrides[get_api_access] = lambda: ApiAccess(
        {}, rate_limit="10/minute", ask_rate_limit="1/minute"
    )

    response = client.get("/v1/kg/schema", headers=AUTH)

    assert response.status_code == 503
    assert "not enabled" in response.json()["detail"]


# ----------------------------------------------------------------------- MCP

def test_mcp_requires_a_key(client, service):
    response = _mcp(client, "tools/list", headers={"Accept": "application/json, text/event-stream"})

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_mcp_lists_read_only_tools_without_ask_by_default(client):
    response = _mcp(client, "tools/list")

    assert response.status_code == 200
    tools = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
    assert set(tools) == {"get_schema", "search_entities", "get_node", "get_neighbors", "run_cypher"}
    assert all(tool["annotations"]["readOnlyHint"] is True for tool in tools.values())


def test_mcp_tools_return_the_same_data_as_rest(client, service):
    search = _tool(client, "search_entities", {"query": "TP53", "labels": ["Gene"], "limit": 2})
    rest = client.get("/v1/kg/entities/search", params={"q": "TP53", "label": "Gene", "limit": 2}, headers=AUTH)

    assert search["isError"] is False
    assert search["structuredContent"] == rest.json()
    assert service.calls[0] == ("search_entities", ("TP53", ["Gene"], 2), {})


def test_mcp_cypher_tool(client, service):
    result = _tool(client, "run_cypher", {"query": "RETURN $x AS x", "parameters": {"x": 1}})

    assert result["structuredContent"] == {"columns": ["x"], "rows": [{"x": 1}], "truncated": False}
    assert service.calls == [("run_cypher", ("RETURN $x AS x", {"x": 1}, 100), {})]


def test_mcp_reports_service_errors_as_tool_errors(client, service):
    service.error = KgQueryError("'CREATE' is not allowed: the API is read-only.")

    result = _tool(client, "run_cypher", {"query": "CREATE (n)"})

    assert result["isError"] is True
    assert "read-only" in result["content"][0]["text"]


def test_mcp_missing_node_is_a_tool_error(client):
    result = _tool(client, "get_node", {"label": "Protein", "node_id": "nope"})

    assert result["isError"] is True
    assert "No Protein node with id 'nope'" in result["content"][0]["text"]


def test_mcp_ask_tool_is_registered_when_enabled(service, access):
    from crossbar_llm.api.mcp_server import build_mcp_server

    server = build_mcp_server(lambda: service, lambda: access, ask_enabled=True)

    assert "ask" in {tool.name for tool in server._tool_manager.list_tools()}
    schema = next(t for t in server._tool_manager.list_tools() if t.name == "ask").parameters
    assert set(schema["properties"]) == {"question", "top_k"}  # ctx is not exposed


def test_mcp_and_rest_share_one_rate_limit(service):
    access = ApiAccess(parse_api_keys(f"tester:{KEY}"), rate_limit="2/minute", ask_rate_limit="1/minute")
    app.dependency_overrides[get_kg_service] = lambda: service
    app.dependency_overrides[get_api_access] = lambda: access
    try:
        with TestClient(app) as client:
            assert client.get("/v1/kg/schema", headers=AUTH).status_code == 200
            assert _mcp(client, "tools/list").status_code == 200
            assert _mcp(client, "tools/list").status_code == 429
            assert client.get("/v1/kg/schema", headers=AUTH).status_code == 429
    finally:
        app.dependency_overrides.pop(get_kg_service, None)
        app.dependency_overrides.pop(get_api_access, None)


def test_mcp_response_is_plain_json(client):
    response = _mcp(client, "tools/list")

    assert response.headers["content-type"].startswith("application/json")
    json.loads(response.text)


def test_rest_rejects_too_many_search_labels(client, service):
    response = client.get(
        "/v1/kg/entities/search", params={"q": "TP53", "label": ["Gene"] * 21}, headers=AUTH
    )

    assert response.status_code == 422
    assert service.calls == []


def test_mcp_rejects_oversized_arguments(client, service):
    result = _tool(client, "get_node", {"label": "Protein", "node_id": "x" * 501})

    assert result["isError"] is True
    assert service.calls == []


def test_rest_concurrency_slot_is_released_after_each_request(client, access):
    for _ in range(10):  # more than max_concurrent, sequentially
        assert client.get("/v1/kg/schema", headers=AUTH).status_code == 200
    assert access._in_flight == {"tester": 0}
    assert _mcp(client, "tools/list").status_code == 200
    assert access._in_flight == {"tester": 0}
