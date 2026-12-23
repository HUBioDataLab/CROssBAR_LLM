"""REST access to the knowledge graph for other programs: `/v1/kg/*`.

Stateless and cookie-free: every request carries `Authorization: Bearer <key>`.
Lookups are plain GETs with query parameters so the simplest HTTP client (curl,
`httpx`, BioAgents' `biokit` HttpClient) can use them.

The service is synchronous (the Neo4j driver blocks), so these handlers are
plain `def`: FastAPI runs them in its thread pool, off the event loop.
"""
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse

from crossbar_llm.api.core.api_keys import (
    AccessDeniedError,
    ApiAccess,
    ApiClient,
    get_api_access,
    require_api_client,
)
from crossbar_llm.api.core.deps import get_kg_service
from crossbar_llm.api.schemas.kg import (
    AskRequest,
    AskResponse,
    CypherRequest,
    CypherResult,
    Direction,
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
    KnowledgeGraphService,
)

router = APIRouter(
    prefix="/v1/kg",
    tags=["knowledge-graph"],
    dependencies=[Depends(require_api_client)],
)


def _not_found(label: str, node_id: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"No {label} node with id '{node_id}'.",
    )


@router.get("/schema", response_model=KgSchemaResponse)
def get_schema(service: KnowledgeGraphService = Depends(get_kg_service)) -> KgSchemaResponse:
    """Node labels, properties, relationship patterns and indexes."""
    return service.schema()


@router.get("/entities/search", response_model=EntitySearchResponse)
def search_entities(
    q: str = Query(..., min_length=1, max_length=500, description="Name to look for."),
    label: list[str] | None = Query(
        default=None,
        max_length=20,
        description="Restrict to these labels (repeatable). Default: all searchable.",
    ),
    limit: int = Query(default=10, ge=1, le=100),
    service: KnowledgeGraphService = Depends(get_kg_service),
) -> EntitySearchResponse:
    """Full-text search over entity names; returns node ids, best match first."""
    return service.search_entities(q, label, limit)


@router.get("/node", response_model=NodeRecord)
def get_node(
    label: str = Query(..., max_length=100, description="Node label, e.g. Protein."),
    id: str = Query(..., min_length=1, max_length=500, description="Node id, e.g. uniprot:P04637."),
    service: KnowledgeGraphService = Depends(get_kg_service),
) -> NodeRecord:
    """One node and its properties (embedding vectors excluded)."""
    node = service.get_node(label, id)
    if node is None:
        raise _not_found(label, id)
    return node


@router.get("/neighbors", response_model=NeighborsResponse)
def get_neighbors(
    label: str = Query(..., max_length=100, description="Label of the starting node."),
    id: str = Query(..., min_length=1, max_length=500, description="Id of the starting node."),
    relationship_type: str | None = Query(
        default=None, max_length=100, description="Only this relationship type."
    ),
    neighbor_label: str | None = Query(
        default=None, max_length=100, description="Only neighbors with this label."
    ),
    direction: Direction = Query(default="both"),
    limit: int = Query(default=50, ge=1),
    service: KnowledgeGraphService = Depends(get_kg_service),
) -> NeighborsResponse:
    """A node's relationships and the nodes at their other end."""
    result = service.get_neighbors(
        label,
        id,
        relationship_type=relationship_type,
        neighbor_label=neighbor_label,
        direction=direction,
        limit=limit,
    )
    if result is None:
        raise _not_found(label, id)
    return result


@router.post("/cypher", response_model=CypherResult)
def run_cypher(
    payload: CypherRequest,
    service: KnowledgeGraphService = Depends(get_kg_service),
) -> CypherResult:
    """Run a read-only Cypher query (see /schema for what to query)."""
    return service.run_cypher(payload.query, payload.parameters, payload.limit)


@router.post("/ask", response_model=AskResponse)
async def ask(
    payload: AskRequest,
    client: ApiClient = Depends(require_api_client),
    access: ApiAccess = Depends(get_api_access),
    service: KnowledgeGraphService = Depends(get_kg_service),
) -> AskResponse:
    """Answer a natural-language question with the LLM Cypher agent (if enabled)."""
    try:
        access.enforce(client, "ask")
    except AccessDeniedError as error:
        raise HTTPException(
            status_code=error.status_code, detail=error.detail, headers=error.headers
        ) from None
    return await service.ask(payload.question, payload.top_k)


_ERROR_STATUS: dict[type[Exception], int] = {
    KgQueryTimeoutError: status.HTTP_504_GATEWAY_TIMEOUT,
    KgQueryError: status.HTTP_400_BAD_REQUEST,
    KgUnavailableError: status.HTTP_503_SERVICE_UNAVAILABLE,
    KgFeatureDisabledError: status.HTTP_403_FORBIDDEN,
}


def register_kg_error_handlers(app: FastAPI) -> None:
    """Turn the service's errors into HTTP responses with a `detail` message."""

    async def handle(_request: Request, error: Exception) -> JSONResponse:
        # Most specific class wins: a timeout is also a KgQueryError.
        code = next(
            code for kind, code in _ERROR_STATUS.items() if isinstance(error, kind)
        )
        return JSONResponse(status_code=code, content={"detail": str(error)})

    for kind in _ERROR_STATUS:
        app.add_exception_handler(kind, handle)
