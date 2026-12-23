"""Request and response models of the programmatic knowledge-graph API.

Shared by the REST routes (`/v1/kg`) and the MCP tools, so both transports
describe and return exactly the same data.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, EmailStr, Field, field_validator

Direction = Literal["out", "in", "both"]


class PropertySpec(BaseModel):
    name: str
    type: str


class NodeTypeSpec(BaseModel):
    label: str
    properties: list[PropertySpec] = Field(default_factory=list)
    search_property: str | None = Field(
        default=None,
        description="Property matched by `search_entities` for this label, if it is searchable.",
    )


class RelationshipSpec(BaseModel):
    source: str
    type: str
    target: str


class RelationshipTypeSpec(BaseModel):
    type: str
    properties: list[PropertySpec] = Field(default_factory=list)


class VectorIndexSpec(BaseModel):
    label: str
    index_name: str
    property: str
    dimensions: int


class KgSchemaResponse(BaseModel):
    """What the CROssBARv2 graph contains and how to query it."""

    node_types: list[NodeTypeSpec]
    relationships: list[RelationshipSpec] = Field(
        description="Every (source)-[type]->(target) pattern that occurs in the graph."
    )
    relationship_types: list[RelationshipTypeSpec]
    vector_indexes: list[VectorIndexSpec]
    notes: list[str] = Field(default_factory=list)


class EntityHit(BaseModel):
    id: str | None = Field(description="The node's `id` property: pass it to get_node / get_neighbors.")
    label: str = Field(description="The label whose full-text index matched.")
    labels: list[str] = Field(description="All labels on the node.")
    name: str | None
    score: float


class EntitySearchResponse(BaseModel):
    query: str
    hits: list[EntityHit]


class NodeRecord(BaseModel):
    id: str | None
    labels: list[str]
    properties: dict[str, Any] = Field(
        description="All properties except embedding vectors."
    )


class NeighborRecord(BaseModel):
    relationship: str
    direction: Literal["out", "in"] = Field(
        description="'out' when the queried node is the relationship's source."
    )
    relationship_properties: dict[str, Any] = Field(default_factory=dict)
    node: NodeRecord


class NeighborsResponse(BaseModel):
    node: NodeRecord
    neighbors: list[NeighborRecord]
    truncated: bool = Field(description="True when more neighbors exist than `limit`.")


class CypherRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=20_000)
    parameters: dict[str, Any] = Field(
        default_factory=dict,
        description="Query parameters, referenced as $name. Prefer these to string formatting.",
    )
    limit: int = Field(default=100, ge=1, description="Most rows to return.")


class CypherResult(BaseModel):
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool = Field(description="True when the query produced more rows than `limit`.")


class AskRequest(BaseModel):
    question: str = Field(..., min_length=4, max_length=4000)
    top_k: int = Field(default=10, ge=1, le=100)

    @field_validator("question")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Question cannot be empty or whitespace")
        return value


class AskResponse(BaseModel):
    question: str
    answered: bool
    answer: str | None
    biologically_relevant: bool | None = Field(
        description="False when the question was refused as outside biology/biomedicine."
    )
    cypher: str | None = Field(description="The Cypher query that produced `rows`.")
    rows: list[dict[str, Any]] = Field(default_factory=list)
    follow_up_questions: list[str] = Field(default_factory=list)
    usage: dict[str, Any] = Field(default_factory=dict)
    duration_seconds: float


# ------------------------------------------------------------ self-service keys

class TierLimitsInfo(BaseModel):
    rate_limit: str = Field(description="e.g. '60/minute;1000/hour;5000/day'")
    max_concurrent: int


class KgApiInfo(BaseModel):
    """Public description of the programmatic API, for the website."""

    enabled: bool
    self_service_enabled: bool
    ask_enabled: bool = Field(description="True when operator keys may use `ask`.")
    rest_base_path: str
    mcp_path: str
    self_service_limits: TierLimitsInfo
    max_rows: int
    query_timeout_seconds: float
    max_response_bytes: int


class ApiKeyRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=100)
    email: EmailStr = Field(..., max_length=254)
    purpose: str = Field(
        ..., min_length=20, max_length=1000,
        description="What the key will be used for: project, tool, rough volume.",
    )
    accept_terms: Literal[True] = Field(
        description="Must be true: agrees to fair use and to the details being stored."
    )

    @field_validator("name", "purpose")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("Must not be blank")
        return value


class IssuedApiKey(BaseModel):
    key_id: str
    api_key: str = Field(description="Shown only once. Store it now; it cannot be recovered.")
    created_at: datetime
    limits: TierLimitsInfo


class RevokedApiKey(BaseModel):
    key_id: str
    revoked: bool


class DashboardApiKey(BaseModel):
    """A self-service key request as operators see it (never the secret)."""

    key_id: str
    name: str
    email: str
    purpose: str
    created_at: datetime
    revoked_at: datetime | None
    active: bool


class DashboardApiKeyList(BaseModel):
    self_service_enabled: bool
    active_count: int
    total_count: int
    keys: list[DashboardApiKey] = Field(description="Newest first.")
