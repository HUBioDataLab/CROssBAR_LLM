"""Read-only access to the CROssBARv2 knowledge graph for other programs.

This is what the REST routes under `/v1/kg` and the MCP tools at `/mcp` call.
It offers two kinds of access:

* Deterministic lookups (schema, full-text entity search, node, neighbors and
  read-only Cypher). No LLM is involved, so they are cheap, repeatable and
  suited to agents that write their own queries, such as BioAgents.
* `ask`: the same LLM Cypher agent the chat UI uses, for callers that would
  rather send a question than a query. It is billed to this server, so it is
  off unless `KG_API_ASK_ENABLED` is set.

Labels and relationship types cannot be Cypher parameters, so every one a
caller supplies is checked against the graph schema before it is put in a
query. Everything else is passed as a parameter.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from time import monotonic
from typing import Any
from uuid import uuid4

import neo4j
from neo4j import unit_of_work
from neo4j.exceptions import (
    AuthError,
    ClientError,
    Neo4jError,
    ServiceUnavailable,
    SessionExpired,
)

from crossbar_llm.agent_tools.config import (
    FullTextIndexMappings,
    LLMConfig,
    Neo4jConfig,
    VectorMappings,
)
from crossbar_llm.agent_tools.logging_config import get_logger
from crossbar_llm.agent_tools.neo4j_client import Neo4jClient
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.schemas.common import ExecutionControl, SearchMode
from crossbar_llm.api.schemas.kg import (
    AskResponse,
    CypherResult,
    Direction,
    EntityHit,
    EntitySearchResponse,
    KgSchemaResponse,
    NeighborRecord,
    NeighborsResponse,
    NodeRecord,
    NodeTypeSpec,
    PropertySpec,
    RelationshipSpec,
    RelationshipTypeSpec,
    VectorIndexSpec,
)
from crossbar_llm.api.services.kg_cypher_guard import ensure_read_only
from crossbar_llm.api.services.kg_runner import initial_kg_state

logger = get_logger(__name__)

EMBEDDING_SUFFIX = "_embedding"
MAX_SEARCH_LIMIT = 100
TIMEOUT_CODES = frozenset({
    "Neo.ClientError.Transaction.TransactionTimedOut",
    "Neo.ClientError.Transaction.TransactionTimedOutClientConfiguration",
})
_EDGE_PATTERN = re.compile(r"^\(:(\w+)\)-\[:(\w+)\]->\(:(\w+)\)$")
# Labels and relationship types are put into queries between back-quotes, so
# the catalog only ever holds plain names.
_PLAIN_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

SCHEMA_NOTES = [
    "Every node has a string `id` property (a CURIE such as 'uniprot:P04637'); "
    "use it with get_node and get_neighbors.",
    "Use search_entities to turn a name into node ids before writing Cypher.",
    "Properties ending in '_embedding' are vectors; they are left out of node "
    "results. Return one explicitly (e.g. `RETURN n.esm2_embedding AS e`) if you need it.",
    "Cypher is read-only: write clauses, LOAD CSV, SHOW and apoc/dbms/gds calls are refused.",
    "Pass values as $parameters instead of formatting them into the query.",
]


class KgQueryError(ValueError):
    """The caller's request is invalid or the query failed in Neo4j."""


class KgQueryTimeoutError(KgQueryError):
    """The query ran past the API's transaction timeout."""


class KgUnavailableError(RuntimeError):
    """Neo4j cannot be reached, or the server is not configured for it."""


class KgFeatureDisabledError(RuntimeError):
    """The requested feature is switched off on this server."""


# --------------------------------------------------------------------- values

def to_jsonable(value: Any, *, nested: bool = False) -> Any:
    """Neo4j values -> JSON-safe values, without embedding vectors in maps.

    Only nested maps (node and relationship property maps) lose their
    `*_embedding` keys. Top-level keys are the caller's own column names: a
    vector they returned on purpose is kept.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {
            str(key): to_jsonable(item, nested=True)
            for key, item in value.items()
            if not (nested and str(key).endswith(EMBEDDING_SUFFIX))
        }
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item, nested=True) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return value.hex()
    if hasattr(value, "iso_format"):  # neo4j.time.Date / DateTime / Time
        return value.iso_format()
    return str(value)


def _node_record(node_id: Any, labels: list[str], properties: dict[str, Any]) -> NodeRecord:
    return NodeRecord(
        id=None if node_id is None else str(node_id),
        labels=sorted(labels),
        properties=to_jsonable(properties, nested=True),
    )


# -------------------------------------------------------------------- catalog

@dataclass(frozen=True)
class GraphCatalog:
    """The schema, plus the lookups the service validates input against."""

    schema: KgSchemaResponse
    labels: frozenset[str]
    relationship_types: frozenset[str]
    # label -> (full-text index name, property it covers)
    search_indexes: dict[str, tuple[str, str]] = field(default_factory=dict)


def _properties(raw: list[dict[str, Any]]) -> list[PropertySpec]:
    return sorted(
        (
            PropertySpec(name=item["property"], type=item["type"])
            for item in raw
            if not str(item.get("property", "")).endswith(EMBEDDING_SUFFIX)
        ),
        key=lambda spec: spec.name,
    )


def _vector_indexes(vectors: dict[str, Any]) -> list[VectorIndexSpec]:
    specs = []
    for label, configs in vectors.items():
        for config in configs if isinstance(configs, list) else [configs]:
            specs.append(VectorIndexSpec(
                label=label,
                index_name=config["index_name"],
                property=config["property_name"],
                dimensions=config["vector_size"],
            ))
    return specs


def build_catalog(
    raw_schema: dict[str, Any],
    fulltext: dict[str, dict[str, Any]],
    vectors: dict[str, Any],
) -> GraphCatalog:
    """Turn the cached `graph_schema.json` and index mappings into a catalog."""
    labels = {label for entry in raw_schema.get("nodes", []) for label in entry.get("labels", [])}
    node_props = {entry["labels"]: entry.get("properties", []) for entry in raw_schema.get("node_properties", [])}
    labels = {label for label in labels | set(node_props) if _PLAIN_NAME.match(label)}
    search_indexes = {
        label: (config["index_name"], config["property_name"])
        for label, config in fulltext.items()
        if label in labels
    }

    relationships = []
    for edge in raw_schema.get("edges", []):
        if match := _EDGE_PATTERN.match(edge):
            source, rel_type, target = match.groups()
            relationships.append(RelationshipSpec(source=source, type=rel_type, target=target))
    rel_props = {entry["type"]: entry.get("properties", []) for entry in raw_schema.get("edge_properties", [])}
    rel_types = {
        rel_type for rel_type in {spec.type for spec in relationships} | set(rel_props)
        if _PLAIN_NAME.match(rel_type)
    }

    schema = KgSchemaResponse(
        node_types=[
            NodeTypeSpec(
                label=label,
                properties=_properties(node_props.get(label, [])),
                search_property=search_indexes.get(label, (None, None))[1],
            )
            for label in sorted(labels)
        ],
        relationships=sorted(relationships, key=lambda r: (r.type, r.source, r.target)),
        relationship_types=[
            RelationshipTypeSpec(type=rel_type, properties=_properties(rel_props.get(rel_type, [])))
            for rel_type in sorted(rel_types)
        ],
        vector_indexes=_vector_indexes(vectors),
        notes=SCHEMA_NOTES,
    )
    return GraphCatalog(
        schema=schema,
        labels=frozenset(labels),
        relationship_types=frozenset(rel_types),
        search_indexes=search_indexes,
    )


# -------------------------------------------------------------------- service

class KnowledgeGraphService:
    def __init__(
        self,
        *,
        driver: Any,
        database: str,
        catalog: GraphCatalog,
        settings: Settings,
        neo4j_config: Neo4jConfig | None = None,
    ):
        self._driver = driver
        self._database = database
        self.catalog = catalog
        self.settings = settings
        self._neo4j_config = neo4j_config

    @classmethod
    def from_config(cls, settings: Settings) -> KnowledgeGraphService:
        config = Neo4jConfig()
        client = Neo4jClient(config)
        catalog = build_catalog(
            client.create_graph_schema_variables(),
            FullTextIndexMappings().model_dump(),
            VectorMappings().model_dump(),
        )
        return cls(
            driver=client.driver,
            database=config.neo4j_db_name,
            catalog=catalog,
            settings=settings,
            neo4j_config=config,
        )

    def close(self) -> None:
        self._driver.close()

    # ---------------------------------------------------------------- helpers

    @property
    def max_rows(self) -> int:
        return self.settings.kg_api_max_rows

    def _check_label(self, label: str) -> str:
        if label not in self.catalog.labels:
            raise KgQueryError(
                f"Unknown label '{label}'. Known labels: {', '.join(sorted(self.catalog.labels))}."
            )
        return label

    def _check_relationship_type(self, rel_type: str) -> str:
        if rel_type not in self.catalog.relationship_types:
            raise KgQueryError(
                f"Unknown relationship type '{rel_type}'. See get_schema for the full list."
            )
        return rel_type

    def _check_limit(self, limit: int, ceiling: int | None = None) -> int:
        ceiling = min(ceiling or self.max_rows, self.max_rows)
        if not 1 <= limit <= ceiling:
            raise KgQueryError(f"limit must be between 1 and {ceiling}.")
        return limit

    def _read(
        self, query: str, parameters: dict[str, Any], limit: int
    ) -> tuple[list[str], list[dict[str, Any]], bool]:
        """Run one read transaction; return (columns, up to `limit` rows, truncated)."""

        @unit_of_work(timeout=self.settings.kg_api_query_timeout_seconds)
        def work(tx: neo4j.ManagedTransaction) -> tuple[list[str], list[dict[str, Any]]]:
            result = tx.run(query, parameters)
            # Pull one past the limit to learn whether there is more, then stop:
            # leaving the transaction discards the rest without computing it.
            records = result.fetch(limit + 1)
            return list(result.keys()), [record.data() for record in records]

        try:
            with self._driver.session(
                database=self._database, default_access_mode=neo4j.READ_ACCESS
            ) as session:
                columns, rows = session.execute_read(work)
        except ClientError as error:
            if error.code in TIMEOUT_CODES:
                raise KgQueryTimeoutError(
                    "The query ran longer than "
                    f"{self.settings.kg_api_query_timeout_seconds:g} s. Narrow it, "
                    "or start from indexed lookups (search_entities, ids)."
                ) from None
            # Client errors are the caller's to fix (syntax, types, unknown
            # functions), so the message is theirs to read.
            raise KgQueryError(f"{error.code}: {error.message}") from None
        except (ServiceUnavailable, SessionExpired, AuthError) as error:
            logger.error(
                "Neo4j unavailable for KG API",
                event_type="kg_api_neo4j_unavailable",
                component="KnowledgeGraphService._read",
                error_type=type(error).__name__,
            )
            raise KgUnavailableError("The knowledge graph is temporarily unavailable.") from None
        except Neo4jError as error:
            # Database and transient errors describe the server, not the query:
            # log them, and tell the caller only that it failed.
            logger.error(
                "Neo4j error in KG API query",
                event_type="kg_api_neo4j_error",
                component="KnowledgeGraphService._read",
                error_code=error.code,
                error_message=error.message,
            )
            raise KgUnavailableError(
                "The knowledge graph could not run this query right now. Try again later."
            ) from None

        return columns, rows[:limit], len(rows) > limit

    def _bounded(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """`rows` made JSON-safe, refused if they serialise past the size cap."""
        safe = [to_jsonable(row) for row in rows]
        size = len(json.dumps(safe, ensure_ascii=False).encode("utf-8"))
        if size > self.settings.kg_api_max_response_bytes:
            raise KgQueryError(
                f"The result is {size // 1024} KiB, over the "
                f"{self.settings.kg_api_max_response_bytes // 1024} KiB limit. "
                "Return fewer rows or columns, or avoid collect() over large sets."
            )
        return safe

    # -------------------------------------------------------------- operations

    def schema(self) -> KgSchemaResponse:
        return self.catalog.schema

    def search_entities(
        self, query: str, labels: list[str] | None = None, limit: int = 10
    ) -> EntitySearchResponse:
        """Full-text search over node names, best matches first."""
        query = query.strip()
        if not query:
            raise KgQueryError("query must not be empty.")
        self._check_limit(limit, MAX_SEARCH_LIMIT)
        # Deduplicated, so repeating a label cannot multiply the queries run.
        targets = (
            sorted({self._check_label(label) for label in labels})
            if labels
            else sorted(self.catalog.search_indexes)
        )
        unsearchable = [label for label in targets if label not in self.catalog.search_indexes]
        if unsearchable:
            raise KgQueryError(
                f"No full-text index for {', '.join(unsearchable)}. Searchable labels: "
                f"{', '.join(sorted(self.catalog.search_indexes))}."
            )

        lucene = Neo4jClient.escape_lucene_query(query)
        hits: list[EntityHit] = []
        for label in targets:
            index_name, prop = self.catalog.search_indexes[label]
            _, rows, _ = self._read(
                "CALL db.index.fulltext.queryNodes($index, $q) YIELD node, score "
                "RETURN node.id AS id, labels(node) AS labels, node[$prop] AS name, score "
                "ORDER BY score DESC LIMIT $limit",
                {"index": index_name, "q": lucene, "prop": prop, "limit": limit},
                limit,
            )
            hits.extend(
                EntityHit(
                    id=None if row["id"] is None else str(row["id"]),
                    label=label,
                    labels=sorted(row["labels"]),
                    name=None if row["name"] is None else str(row["name"]),
                    score=round(float(row["score"]), 4),
                )
                for row in rows
            )
        hits.sort(key=lambda hit: hit.score, reverse=True)
        return EntitySearchResponse(query=query, hits=hits[:limit])

    def get_node(self, label: str, node_id: str) -> NodeRecord | None:
        label = self._check_label(label)
        _, rows, _ = self._read(
            f"MATCH (n:`{label}` {{id: $id}}) "
            "RETURN n.id AS id, labels(n) AS labels, properties(n) AS props LIMIT 1",
            {"id": node_id},
            1,
        )
        if not rows:
            return None
        row = rows[0]
        return _node_record(row["id"], row["labels"], row["props"])

    def get_neighbors(
        self,
        label: str,
        node_id: str,
        *,
        relationship_type: str | None = None,
        neighbor_label: str | None = None,
        direction: Direction = "both",
        limit: int = 50,
    ) -> NeighborsResponse | None:
        """The node's relationships, optionally filtered by type, label and direction."""
        node = self.get_node(label, node_id)
        if node is None:
            return None
        self._check_limit(limit)
        rel = f":`{self._check_relationship_type(relationship_type)}`" if relationship_type else ""
        other = f":`{self._check_label(neighbor_label)}`" if neighbor_label else ""
        left, right = {"out": ("-", "->"), "in": ("<-", "-"), "both": ("-", "-")}[direction]
        _, rows, truncated = self._read(
            f"MATCH (n:`{label}` {{id: $id}}){left}[r{rel}]{right}(m{other}) "
            "RETURN type(r) AS rel, startNode(r) = n AS outgoing, properties(r) AS rel_props, "
            "m.id AS id, labels(m) AS labels, properties(m) AS props "
            "LIMIT $fetch",
            {"id": node_id, "fetch": limit + 1},
            limit,
        )
        neighbors = [
            NeighborRecord(
                relationship=row["rel"],
                direction="out" if row["outgoing"] else "in",
                relationship_properties=to_jsonable(row["rel_props"], nested=True),
                node=_node_record(row["id"], row["labels"], row["props"]),
            )
            for row in rows
        ]
        return NeighborsResponse(node=node, neighbors=neighbors, truncated=truncated)

    def run_cypher(
        self, query: str, parameters: dict[str, Any] | None = None, limit: int = 100
    ) -> CypherResult:
        """Run caller-written, read-only Cypher."""
        try:
            safe_query = ensure_read_only(query)
        except ValueError as error:
            raise KgQueryError(str(error)) from None
        self._check_limit(limit)
        columns, rows, truncated = self._read(safe_query, parameters or {}, limit)
        return CypherResult(columns=columns, rows=self._bounded(rows), truncated=truncated)

    async def ask(self, question: str, top_k: int = 10) -> AskResponse:
        """Answer a natural-language question with the LLM Cypher agent."""
        if not self.settings.env_settings.kg_api_ask_enabled:
            raise KgFeatureDisabledError(
                "`ask` is not enabled on this server. Use search_entities and "
                "run_cypher, or ask the operator to set KG_API_ASK_ENABLED."
            )
        if self._neo4j_config is None:
            raise KgUnavailableError("The knowledge graph is not configured on this server.")
        return await run_ask(self.settings, self._neo4j_config, question, top_k)


async def run_ask(
    settings: Settings, neo4j_config: Neo4jConfig, question: str, top_k: int
) -> AskResponse:
    # Imported here: the agent pulls in LangGraph and every provider SDK, which
    # the deterministic endpoints never need.
    from langgraph.checkpoint.memory import MemorySaver

    from crossbar_llm.agent_tools.callback_handler import UsageMetricsCallback
    from crossbar_llm.agent_tools.cypher_agent import CypherAgent

    run_id = f"kg-api-{uuid4().hex}"
    usage = UsageMetricsCallback(session_id=run_id, strict=False)
    llm_config = LLMConfig(
        model=settings.kg_api_ask_model,
        provider=settings.kg_api_ask_provider,
        callbacks=[usage],
    )
    started = monotonic()
    # Building the agent reads the schema over a blocking driver.
    agent = await asyncio.to_thread(
        CypherAgent, llm_config=llm_config, neo4j_config=neo4j_config, top_k=top_k
    )
    try:
        graph = agent.build_graph(checkpointer=MemorySaver())
        state = await graph.ainvoke(
            initial_kg_state(
                question=question,
                execution_mode=ExecutionControl.GENERATE_AND_RUN.value,
                cypher_mode=SearchMode.DB_SEARCH.value,
            ),
            config={"configurable": {"thread_id": run_id}},
        )
    finally:
        await asyncio.to_thread(agent.neo4j_client.close_driver)

    answered = state.get("is_ok") is True and bool(state.get("final_answer"))
    return AskResponse(
        question=question,
        answered=answered,
        answer=state.get("final_answer"),
        biologically_relevant=state.get("biological_relevance"),
        cypher=state.get("current_cypher") or None,
        rows=[to_jsonable(row) for row in (state.get("execution_result") or [])] if answered else [],
        follow_up_questions=list(state.get("follow_up_questions") or []),
        usage=usage.get_total_usage(),
        duration_seconds=round(monotonic() - started, 2),
    )
