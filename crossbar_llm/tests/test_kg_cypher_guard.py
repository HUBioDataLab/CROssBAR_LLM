"""The read-only Cypher guard of the programmatic knowledge-graph API."""
import pytest

from crossbar_llm.api.services.kg_cypher_guard import (
    MAX_QUERY_CHARS,
    UnsafeCypherError,
    ensure_read_only,
)


@pytest.mark.parametrize(
    "query",
    [
        "MATCH (p:Protein {id: $id}) RETURN p",
        "MATCH (g:Gene)-[:Gene_encodes_protein]->(p) WHERE g.gene_symbol STARTS WITH 'TP' RETURN p.id",
        "CALL db.index.fulltext.queryNodes('GeneNames', $q) YIELD node, score RETURN node.id, score",
        "CALL db.labels() YIELD label RETURN label",
        "CALL `db`.`labels`() YIELD label RETURN label",
        "MATCH (n) CALL { WITH n MATCH (n)--(m) RETURN count(m) AS c } RETURN n.id, c",
        "MATCH (n) CALL (n) { MATCH (n)--(m) RETURN count(m) AS c } RETURN c",
        "MATCH (n:Protein) RETURN n.set AS s, n.`create` AS c, $drop AS d",
        "MATCH (n:Protein) RETURN toSet(n.x)",
        # Forbidden words inside literals and comments are just text.
        "MATCH (n) WHERE n.name = 'CREATE INDEX; DROP' RETURN n // DELETE everything",
        'MATCH (n) WHERE n.name = "MERGE \\"x\\"" RETURN n /* SET n.x = 1 */',
        "UNWIND [1, 2] AS x RETURN x;",
    ],
)
def test_read_queries_are_allowed(query):
    assert ensure_read_only(query) == query.strip().rstrip(";").rstrip()


@pytest.mark.parametrize(
    ("query", "reason"),
    [
        ("CREATE (n:X) RETURN n", "CREATE"),
        ("MATCH (n) MERGE (n)-[:R]->(:X)", "MERGE"),
        ("match (n) detach delete n", "DETACH"),
        ("MATCH (n) SET n.x = 1", "SET"),
        ("MATCH (n) REMOVE n.x", "REMOVE"),
        ("DROP INDEX GeneNames", "DROP"),
        ("LOAD CSV FROM 'file:///etc/passwd' AS line RETURN line", "LOAD"),
        ("SHOW USERS", "SHOW"),
        ("USE system MATCH (n) RETURN n", "USE"),
        ("MATCH (n) FOREACH (x IN [1] | SET n.y = x)", "FOREACH"),
        ("CALL apoc.load.json('https://example.org') YIELD value RETURN value", "apoc"),
        ("RETURN apoc.text.join(['a'], ',')", "apoc"),
        ("CALL dbms.components()", "dbms"),
        ("CALL db.createLabel('X')", "db.createlabel"),
        ("CALL db.awaitIndexes", "db.awaitindexes"),
        ("MATCH (n) CALL { WITH n RETURN 1 AS x } IN TRANSACTIONS RETURN x", "IN TRANSACTIONS"),
        ("MATCH (n) RETURN n; MATCH (m) RETURN m", "one statement"),
        ("MATCH (n) WHERE n.name = 'unterminated RETURN n", "unterminated"),
        ("   ", "empty"),
        # Quoting, spacing or comments must not hide a procedure's name.
        ("CALL `apoc`.`load`.`json`('https://example.org') YIELD value RETURN value", "apoc"),
        ("CALL `apoc.load.json`('https://example.org') YIELD value RETURN value", "apoc"),
        ("CALL apoc /* hidden */ . load . json('x') YIELD value RETURN value", "not allowed"),
        ("CALL apoc /* hidden */ . meta . data() YIELD label RETURN label", "apoc"),
        ("RETURN `apoc`.text.join(['a'], ',')", "apoc"),
        ("CALL `db`.`createLabel`('X')", "db.createlabel"),
        ("OPTIONAL CALL db.awaitIndexes()", "db.awaitindexes"),
        # A quoted name, string or number glued to a keyword: Neo4j's lexer
        # splits these, so the guard must too.
        ("WITH 1 AS `x`LOAD CSV FROM 'http://127.0.0.1:1/x' AS r RETURN r", "LOAD"),
        ("CALL`dbms`.`listConfig`() YIELD name RETURN name", "dbms"),
        ("WITH 1 AS `x`CALL`apoc`.`load`.`json`('http://x') YIELD value RETURN value", "apoc"),
        ("WITH 1 AS `x`CREATE (n) RETURN n", "CREATE"),
        ("WITH 'a' AS s CALL`db`.`awaitIndexes`()", "db.awaitindexes"),
        ("WITH 1 AS x LIMIT 1LOAD CSV FROM 'http://x' AS r RETURN r", "LOAD"),
        ("RETURN 'x'LOAD", "LOAD"),
    ],
)
def test_unsafe_queries_are_refused(query, reason):
    with pytest.raises(UnsafeCypherError) as excinfo:
        ensure_read_only(query)
    assert reason.lower() in str(excinfo.value).lower()


def test_overlong_queries_are_refused():
    with pytest.raises(UnsafeCypherError, match="longer than"):
        ensure_read_only("RETURN 1 " + " " * MAX_QUERY_CHARS + "+ 1")


def test_trailing_semicolon_inside_a_string_is_kept():
    query = "RETURN ';' AS s"
    assert ensure_read_only(query) == query


def test_keyword_named_alias_is_refused_with_a_quoting_hint():
    with pytest.raises(UnsafeCypherError, match="quote it with back-quotes"):
        ensure_read_only("MATCH (n) RETURN n.id AS rename")
    assert ensure_read_only("MATCH (n) RETURN n.id AS `rename`")
