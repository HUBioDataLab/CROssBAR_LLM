"""KnowledgeGraphService without a database: catalog, validation, value
conversion, and how Neo4j outcomes map to the service's errors.

The queries themselves are exercised against a real Neo4j in
`test_kg_data_service_live.py`.
"""
import json
from types import SimpleNamespace

import pytest
from neo4j.exceptions import Neo4jError, ServiceUnavailable

from crossbar_llm.agent_tools.config import ConfigPaths, FullTextIndexMappings, VectorMappings
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.services.kg_data_service import (
    KgFeatureDisabledError,
    KgQueryError,
    KgQueryTimeoutError,
    KgUnavailableError,
    KnowledgeGraphService,
    build_catalog,
    to_jsonable,
)

SCHEMA_FILE = ConfigPaths.BASE_DIR / "graph_schema.json"


@pytest.fixture(scope="module")
def catalog():
    return build_catalog(
        json.loads(SCHEMA_FILE.read_text()),
        FullTextIndexMappings().model_dump(),
        VectorMappings().model_dump(),
    )


class _Result:
    def __init__(self, columns, rows):
        self._columns, self._rows = columns, rows
        self.fetched = None

    def keys(self):
        return self._columns

    def fetch(self, n):
        self.fetched = n
        return [SimpleNamespace(data=lambda row=row: row) for row in self._rows[:n]]


class _FakeDriver:
    """Records every query; answers with canned rows or raises."""

    def __init__(self, responses=None, error=None):
        self.responses = list(responses or [])
        self.error = error
        self.queries = []
        self.sessions = []
        self.closed = False

    def session(self, **kwargs):
        self.sessions.append(kwargs)
        driver = self

        class _Session:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute_read(self, work):
                tx = SimpleNamespace(run=driver._run)
                return work(tx)

        return _Session()

    def _run(self, query, parameters):
        self.queries.append((query, parameters))
        if self.error is not None:
            raise self.error
        columns, rows = self.responses.pop(0) if self.responses else ([], [])
        return _Result(columns, rows)

    def close(self):
        self.closed = True


def _service(catalog, driver=None, **settings):
    return KnowledgeGraphService(
        driver=driver or _FakeDriver(),
        database="crossbar",
        catalog=catalog,
        settings=Settings(**settings),
    )


# ------------------------------------------------------------------- catalog

def test_catalog_covers_the_real_schema(catalog):
    labels = {spec.label for spec in catalog.schema.node_types}

    assert {"Protein", "Gene", "Drug", "SmallMolecule", "Disease"} <= labels
    assert labels == catalog.labels
    assert "Gene_encodes_protein" in catalog.relationship_types
    assert any(
        (r.source, r.type, r.target) == ("Gene", "Gene_encodes_protein", "Protein")
        for r in catalog.schema.relationships
    )
    assert catalog.search_indexes["Gene"] == ("GeneNames", "gene_symbol")


def test_catalog_hides_embedding_properties_but_lists_vector_indexes(catalog):
    protein = next(spec for spec in catalog.schema.node_types if spec.label == "Protein")
    names = {prop.name for prop in protein.properties}

    assert "sequence" in names and "id" in names
    assert not any(name.endswith("_embedding") for name in names)
    assert protein.search_property == "primary_protein_name"
    assert {"Esm2Embeddings", "Prott5Embeddings"} <= {v.index_name for v in catalog.schema.vector_indexes}


def test_catalog_ignores_malformed_edges():
    catalog = build_catalog(
        {"nodes": [{"labels": ["A", "B"]}], "edges": ["(:A)-[:R]->(:B)", "garbage"]},
        {"A": {"index_name": "ANames", "property_name": "name"}, "Missing": {"index_name": "X", "property_name": "y"}},
        {},
    )

    assert catalog.relationship_types == {"R"}
    assert catalog.search_indexes == {"A": ("ANames", "name")}


# ---------------------------------------------------------------- conversion

def test_to_jsonable_drops_embeddings_only_inside_maps():
    class _Date:
        def iso_format(self):
            return "2024-01-02"

    row = {
        "n.esm2_embedding": [0.1, 0.2],
        "n": {"id": "uniprot:P04637", "esm2_embedding": [0.1], "names": ("a", "b")},
        "when": _Date(),
        "raw": b"\x01\x02",
        "other": object.__new__(type("Point", (), {"__str__": lambda self: "POINT(1 2)"})),
    }

    assert to_jsonable(row) == {
        "n.esm2_embedding": [0.1, 0.2],
        "n": {"id": "uniprot:P04637", "names": ["a", "b"]},
        "when": "2024-01-02",
        "raw": "0102",
        "other": "POINT(1 2)",
    }


# ---------------------------------------------------------------- validation

def test_unknown_label_is_rejected_before_any_query(catalog):
    driver = _FakeDriver()

    with pytest.raises(KgQueryError, match="Unknown label 'Bogus'"):
        _service(catalog, driver).get_node("Bogus", "x")
    assert driver.queries == []


def test_unknown_relationship_type_cannot_reach_the_query(catalog):
    driver = _FakeDriver(responses=[(["id", "labels", "props"], [{"id": "p", "labels": ["Protein"], "props": {}}])])

    with pytest.raises(KgQueryError, match="Unknown relationship type"):
        _service(catalog, driver).get_neighbors(
            "Protein", "p", relationship_type="R]-() DETACH DELETE n //"
        )
    assert len(driver.queries) == 1  # only the node lookup ran


@pytest.mark.parametrize("limit", [0, 501])
def test_limit_must_fit_the_configured_ceiling(catalog, limit):
    with pytest.raises(KgQueryError, match="limit must be between 1 and 500"):
        _service(catalog).run_cypher("RETURN 1", limit=limit)


def test_search_requires_a_query_and_searchable_labels(catalog):
    service = _service(catalog)

    with pytest.raises(KgQueryError, match="must not be empty"):
        service.search_entities("   ")
    with pytest.raises(KgQueryError, match="No full-text index for Drug"):
        service.search_entities("imatinib", ["Drug"])
    with pytest.raises(KgQueryError, match="between 1 and 100"):
        service.search_entities("x", limit=101)


def test_unsafe_cypher_never_reaches_the_driver(catalog):
    driver = _FakeDriver()

    with pytest.raises(KgQueryError, match="read-only"):
        _service(catalog, driver).run_cypher("MATCH (n) DETACH DELETE n")
    assert driver.queries == []


# ------------------------------------------------------------------ queries

def test_search_merges_labels_by_score_and_escapes_lucene(catalog):
    driver = _FakeDriver(responses=[
        (["id", "labels", "name", "score"], [{"id": "ncbigene:7157", "labels": ["Gene"], "name": "TP53", "score": 0.5}]),
        (["id", "labels", "name", "score"], [{"id": "uniprot:P04637", "labels": ["Protein"], "name": "p53", "score": 0.9}]),
    ])

    result = _service(catalog, driver).search_entities("TP53 (human)", ["Gene", "Protein"], 5)

    assert [hit.id for hit in result.hits] == ["uniprot:P04637", "ncbigene:7157"]
    assert [hit.label for hit in result.hits] == ["Protein", "Gene"]
    _, params = driver.queries[0]
    assert params == {"index": "GeneNames", "q": "TP53 \\(human\\)", "prop": "gene_symbol", "limit": 5}


def test_search_deduplicates_labels(catalog):
    driver = _FakeDriver()

    _service(catalog, driver).search_entities("TP53", ["Gene"] * 50 + ["Protein"])

    assert [params["index"] for _, params in driver.queries] == ["GeneNames", "ProteinNames"]


def test_oversized_results_are_refused(catalog):
    big = [{"s": "x" * 600}, {"s": "y" * 600}]
    service = _service(catalog, _FakeDriver(responses=[(["s"], big)]), kg_api_max_response_bytes=1024)

    with pytest.raises(KgQueryError, match="over the 1 KiB limit"):
        service.run_cypher("MATCH (n) RETURN n.s AS s")


def test_catalog_keeps_only_plain_names():
    catalog = build_catalog(
        {"nodes": [{"labels": ["Gene", "Bad`]-()"]}], "edges": ["(:Gene)-[:R1]->(:Gene)"],
         "edge_properties": [{"type": "x`y", "properties": []}]},
        {},
        {},
    )

    assert catalog.labels == {"Gene"}
    assert catalog.relationship_types == {"R1"}


def test_reads_use_a_read_session_on_the_configured_database(catalog):
    driver = _FakeDriver(responses=[(["x"], [{"x": 1}])])

    _service(catalog, driver).run_cypher("RETURN 1 AS x")

    assert driver.sessions == [{"database": "crossbar", "default_access_mode": "READ"}]


def test_cypher_fetches_one_extra_row_to_report_truncation(catalog):
    rows = [{"n": {"id": str(i), "esm2_embedding": [0.0]}} for i in range(4)]
    driver = _FakeDriver(responses=[(["n"], rows)])

    result = _service(catalog, driver).run_cypher("MATCH (n) RETURN n", {"a": 1}, limit=3)

    assert result.columns == ["n"]
    assert result.rows == [{"n": {"id": "0"}}, {"n": {"id": "1"}}, {"n": {"id": "2"}}]
    assert result.truncated is True
    assert driver.queries == [("MATCH (n) RETURN n", {"a": 1})]


def test_get_node_returns_none_when_missing(catalog):
    assert _service(catalog, _FakeDriver(responses=[(["id"], [])])).get_node("Protein", "nope") is None


def test_neighbors_build_a_directional_filtered_pattern(catalog):
    driver = _FakeDriver(responses=[
        (["id", "labels", "props"], [{"id": "uniprot:P04637", "labels": ["Protein"], "props": {"esm2_embedding": [1.0]}}]),
        (
            ["rel", "outgoing", "rel_props", "id", "labels", "props"],
            [
                {"rel": "Drug_targets_protein", "outgoing": False, "rel_props": {"score": 0.9},
                 "id": "drugbank:DB1", "labels": ["SmallMolecule", "Drug"], "props": {"name": "x"}},
                {"rel": "Drug_targets_protein", "outgoing": False, "rel_props": {},
                 "id": "drugbank:DB2", "labels": ["Drug"], "props": {}},
            ],
        ),
    ])

    result = _service(catalog, driver).get_neighbors(
        "Protein", "uniprot:P04637",
        relationship_type="Drug_targets_protein", neighbor_label="Drug", direction="in", limit=1,
    )

    query, params = driver.queries[1]
    assert "MATCH (n:`Protein` {id: $id})<-[r:`Drug_targets_protein`]-(m:`Drug`)" in query
    assert params == {"id": "uniprot:P04637", "fetch": 2}
    assert result.node.properties == {}
    assert result.truncated is True
    assert len(result.neighbors) == 1
    neighbor = result.neighbors[0]
    assert (neighbor.direction, neighbor.node.labels) == ("in", ["Drug", "SmallMolecule"])


# ------------------------------------------------------------------- errors

def _neo4j_error(code):
    return Neo4jError._hydrate_neo4j(code=code, message="details")


def test_transaction_timeout_becomes_a_timeout_error(catalog):
    driver = _FakeDriver(error=_neo4j_error("Neo.ClientError.Transaction.TransactionTimedOut"))

    with pytest.raises(KgQueryTimeoutError, match="longer than 7 s"):
        _service(catalog, driver, kg_api_query_timeout_seconds=7).run_cypher("RETURN 1")


@pytest.mark.parametrize(
    "code", ["Neo.ClientError.Statement.SyntaxError", "Neo.ClientError.Statement.AccessMode"]
)
def test_query_failures_become_query_errors_with_the_code(catalog, code):
    with pytest.raises(KgQueryError, match=code) as excinfo:
        _service(catalog, _FakeDriver(error=_neo4j_error(code))).run_cypher("RETURN 1")
    assert not isinstance(excinfo.value, KgQueryTimeoutError)


@pytest.mark.parametrize(
    "code", ["Neo.DatabaseError.General.UnknownError", "Neo.TransientError.General.MemoryPoolOutOfMemoryError"]
)
def test_server_side_failures_do_not_leak_details(catalog, code):
    with pytest.raises(KgUnavailableError) as excinfo:
        _service(catalog, _FakeDriver(error=_neo4j_error(code))).run_cypher("RETURN 1")
    assert "details" not in str(excinfo.value) and code not in str(excinfo.value)


def test_unreachable_database_is_unavailable(catalog):
    with pytest.raises(KgUnavailableError):
        _service(catalog, _FakeDriver(error=ServiceUnavailable("down"))).run_cypher("RETURN 1")


@pytest.mark.asyncio
async def test_ask_is_refused_unless_enabled(catalog):
    with pytest.raises(KgFeatureDisabledError, match="KG_API_ASK_ENABLED"):
        await _service(catalog).ask("What does TP53 encode?")


def test_close_closes_the_driver(catalog):
    driver = _FakeDriver()
    _service(catalog, driver).close()
    assert driver.closed is True
