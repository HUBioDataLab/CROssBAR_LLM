"""KnowledgeGraphService against a real, throwaway Neo4j.

Skipped unless KG_API_TEST_NEO4J_URI is set. The test WIPES that database, so it
refuses to run on one holding more than a handful of nodes. To run it:

    docker run -d --rm --name kg-test -p 127.0.0.1:17687:7687 \\
        -e NEO4J_AUTH=neo4j/testpassword123 neo4j:5.26-community
    KG_API_TEST_NEO4J_URI=bolt://127.0.0.1:17687 \\
        KG_API_TEST_NEO4J_PASSWORD=testpassword123 \\
        uv run pytest -m integration crossbar_llm/tests/test_kg_data_service_live.py
"""
import json
import os
import time

import pytest

from crossbar_llm.agent_tools.config import ConfigPaths, FullTextIndexMappings, VectorMappings
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.services.kg_data_service import (
    KgQueryError,
    KgQueryTimeoutError,
    KnowledgeGraphService,
    build_catalog,
)

URI = os.environ.get("KG_API_TEST_NEO4J_URI")
MAX_EXISTING_NODES = 50

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not URI, reason="KG_API_TEST_NEO4J_URI is not set"),
]

SEED = """
CREATE (g:Gene {id: 'ncbigene:7157', gene_symbol: 'TP53', nt_embedding: [0.1, 0.2]})
CREATE (p:Protein {id: 'uniprot:P04637', primary_protein_name: 'Cellular tumor antigen p53',
                   length: 393, esm2_embedding: [0.3, 0.4]})
CREATE (d:SmallMolecule:Drug {id: 'drugbank:DB0001', name: 'Testinib'})
CREATE (g)-[:Gene_encodes_protein]->(p)
CREATE (d)-[:Drug_targets_protein {source: 'test', score: 0.9}]->(p)
"""


@pytest.fixture(scope="module")
def driver():
    from neo4j import GraphDatabase

    drv = GraphDatabase.driver(
        URI,
        auth=(
            os.environ.get("KG_API_TEST_NEO4J_USER", "neo4j"),
            os.environ.get("KG_API_TEST_NEO4J_PASSWORD", ""),
        ),
    )
    for _ in range(30):
        try:
            drv.verify_connectivity()
            break
        except Exception:  # noqa: BLE001 - the container may still be starting
            time.sleep(2)
    with drv.session() as session:
        existing = session.run("MATCH (n) RETURN count(n) AS c").single()["c"]
        if existing > MAX_EXISTING_NODES:
            pytest.fail(
                f"{URI} holds {existing} nodes; this test wipes its database. "
                "Point KG_API_TEST_NEO4J_URI at a throwaway instance."
            )
        session.run("MATCH (n) DETACH DELETE n").consume()
        session.run(SEED).consume()
        for label, config in FullTextIndexMappings().model_dump().items():
            session.run(
                f"CREATE FULLTEXT INDEX {config['index_name']} IF NOT EXISTS "
                f"FOR (n:{label}) ON EACH [n.{config['property_name']}]"
            ).consume()
        session.run("CALL db.awaitIndexes(60)").consume()
    yield drv
    drv.close()


@pytest.fixture
def service(driver):
    catalog = build_catalog(
        json.loads((ConfigPaths.BASE_DIR / "graph_schema.json").read_text()),
        FullTextIndexMappings().model_dump(),
        VectorMappings().model_dump(),
    )
    return KnowledgeGraphService(
        driver=driver,
        database=os.environ.get("KG_API_TEST_NEO4J_DB", "neo4j"),
        catalog=catalog,
        settings=Settings(kg_api_query_timeout_seconds=1),
    )


def test_search_finds_entities_with_ids(service):
    hits = service.search_entities("TP53").hits
    assert [(h.id, h.label, h.name) for h in hits] == [("ncbigene:7157", "Gene", "TP53")]

    hits = service.search_entities("p53 (human)/[x]", ["Protein"]).hits
    assert hits == [] or hits[0].id == "uniprot:P04637"  # special characters are escaped, not fatal


def test_node_lookup_hides_embeddings(service):
    node = service.get_node("Protein", "uniprot:P04637")

    assert node.properties == {
        "id": "uniprot:P04637", "primary_protein_name": "Cellular tumor antigen p53", "length": 393,
    }
    assert service.get_node("Protein", "missing") is None


def test_neighbors_directions_filters_and_truncation(service):
    both = service.get_neighbors("Protein", "uniprot:P04637")
    assert {(n.relationship, n.direction) for n in both.neighbors} == {
        ("Gene_encodes_protein", "in"), ("Drug_targets_protein", "in"),
    }
    assert service.get_neighbors("Protein", "uniprot:P04637", direction="out").neighbors == []

    drugs = service.get_neighbors(
        "Protein", "uniprot:P04637", relationship_type="Drug_targets_protein", neighbor_label="Drug"
    )
    assert [(n.node.id, n.relationship_properties) for n in drugs.neighbors] == [
        ("drugbank:DB0001", {"score": 0.9, "source": "test"})
    ]

    first = service.get_neighbors("Protein", "uniprot:P04637", limit=1)
    assert (len(first.neighbors), first.truncated) == (1, True)


def test_cypher_values_are_json_safe(service):
    result = service.run_cypher(
        "MATCH p = (g:Gene)-[r]->(x) RETURN p, r, x, x.esm2_embedding AS emb, date('2024-01-02') AS d",
        limit=5,
    )

    row = result.rows[0]
    assert row["x"] == {"id": "uniprot:P04637", "primary_protein_name": "Cellular tumor antigen p53", "length": 393}
    assert row["emb"] == [0.3, 0.4]  # returned explicitly, so kept
    assert row["d"] == "2024-01-02"
    json.dumps(result.rows)


def test_writes_are_refused_by_neo4j_even_past_the_guard(service, driver):
    with pytest.raises(KgQueryError, match="AccessMode"):
        service._read("CREATE (n:Gene {id: 'pwned'}) RETURN n", {}, 1)
    with driver.session() as session:
        assert session.run("MATCH (n {id: 'pwned'}) RETURN count(n) AS c").single()["c"] == 0


def test_slow_queries_time_out(service):
    with pytest.raises(KgQueryTimeoutError):
        service.run_cypher(
            "UNWIND range(1, 2000000000) AS x WITH x WHERE x % 7 = 123456789 RETURN count(*) AS c"
        )
