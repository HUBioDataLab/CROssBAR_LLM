"""The knowledge graph as an MCP server, served by the API at `/mcp`.

Any MCP client (Claude Code, Claude Desktop, LangChain's MCP adapters, other
agent frameworks) can connect with the Streamable HTTP transport and a bearer
key — the same keys and rate limits as the REST routes under `/v1/kg`, and the
same `KnowledgeGraphService` behind both.

The server runs stateless with JSON responses: every POST is self-contained, so
no session has to stick to one process and nothing is kept between calls.
"""
from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
from typing import Annotated, Any, TypeVar

import anyio
from fastapi import FastAPI, status
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from crossbar_llm.api.core.api_keys import AccessDeniedError, ApiAccess
from crossbar_llm.api.schemas.kg import (
    AskResponse,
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
    KgUnavailableError,
    KnowledgeGraphService,
)

MCP_PATH = "/mcp"
APP_STATE_KEY = "kg_mcp_server"

INSTRUCTIONS = """\
CROssBARv2 is a large biomedical knowledge graph (Neo4j) linking genes,
proteins, drugs/small molecules, diseases, phenotypes, pathways, GO terms,
protein domains, EC numbers, side effects and organisms.

Recommended workflow:
1. get_schema once, to learn labels, properties and relationship patterns.
2. search_entities to turn names (e.g. "TP53", "imatinib") into node ids.
3. get_node / get_neighbors for simple lookups around one node.
4. run_cypher for anything else: read-only Cypher, values as $parameters.
Results never include embedding vectors unless a query returns one explicitly.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=False)
T = TypeVar("T")

# Same bounds as the REST routes, so neither transport accepts more.
Label = Annotated[str, Field(min_length=1, max_length=100)]
NodeId = Annotated[str, Field(min_length=1, max_length=500)]
Limit = Annotated[int, Field(ge=1)]

ServiceProvider = Callable[[], KnowledgeGraphService]
AccessProvider = Callable[[], ApiAccess]


async def _call(fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a blocking service call in a worker thread; errors become tool errors."""
    try:
        return await anyio.to_thread.run_sync(partial(fn, *args, **kwargs))
    except (KgQueryError, KgUnavailableError, KgFeatureDisabledError) as error:
        raise ToolError(str(error)) from None


def build_mcp_server(
    service: ServiceProvider,
    access: AccessProvider,
    *,
    ask_enabled: bool,
) -> FastMCP:
    mcp = FastMCP(
        name="crossbar-kg",
        instructions=INSTRUCTIONS,
        streamable_http_path=MCP_PATH,
        stateless_http=True,
        json_response=True,
        # DNS-rebinding protection is for unauthenticated servers on a user's
        # own machine. Every request here needs a bearer key, and the public
        # host name is the reverse proxy's, so a host allow-list adds nothing.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool(annotations=READ_ONLY)
    async def get_schema() -> KgSchemaResponse:
        """Labels, properties, relationship patterns and indexes of the graph."""
        return await _call(lambda: service().schema())

    @mcp.tool(annotations=READ_ONLY)
    async def search_entities(
        query: Annotated[str, Field(min_length=1, max_length=500)],
        labels: Annotated[list[Label] | None, Field(max_length=20)] = None,
        limit: Annotated[int, Field(ge=1, le=100)] = 10,
    ) -> EntitySearchResponse:
        """Full-text search over entity names. Returns node ids, best match first.

        Args:
            query: Name to look for, e.g. "TP53", "imatinib", "breast carcinoma".
            labels: Restrict to these labels (e.g. ["Gene", "Protein"]). Default: all searchable.
            limit: Most hits to return (1-100).
        """
        return await _call(lambda: service().search_entities(query, labels, limit))

    @mcp.tool(annotations=READ_ONLY)
    async def get_node(label: Label, node_id: NodeId) -> NodeRecord:
        """One node and its properties (embedding vectors excluded).

        Args:
            label: Node label, e.g. "Protein".
            node_id: The node's id, e.g. "uniprot:P04637" (from search_entities).
        """
        node = await _call(lambda: service().get_node(label, node_id))
        if node is None:
            raise ToolError(f"No {label} node with id '{node_id}'.")
        return node

    @mcp.tool(annotations=READ_ONLY)
    async def get_neighbors(
        label: Label,
        node_id: NodeId,
        relationship_type: Label | None = None,
        neighbor_label: Label | None = None,
        direction: Direction = "both",
        limit: Limit = 50,
    ) -> NeighborsResponse:
        """A node's relationships and the nodes at their other end.

        Args:
            label: Label of the starting node.
            node_id: Id of the starting node.
            relationship_type: Only this relationship type (see get_schema).
            neighbor_label: Only neighbors with this label.
            direction: "out", "in" or "both" relative to the starting node.
            limit: Most neighbors to return.
        """
        result = await _call(lambda: service().get_neighbors(
            label,
            node_id,
            relationship_type=relationship_type,
            neighbor_label=neighbor_label,
            direction=direction,
            limit=limit,
        ))
        if result is None:
            raise ToolError(f"No {label} node with id '{node_id}'.")
        return result

    @mcp.tool(annotations=READ_ONLY)
    async def run_cypher(
        query: Annotated[str, Field(min_length=1, max_length=20_000)],
        parameters: dict[str, Any] | None = None,
        limit: Limit = 100,
    ) -> CypherResult:
        """Run a read-only Cypher query against CROssBARv2.

        Write clauses, LOAD CSV, SHOW and apoc/dbms/gds calls are refused, and
        queries time out after a few seconds' budget, so start from indexed
        lookups (ids from search_entities) rather than scanning whole labels.

        Args:
            query: Cypher, using $name for values.
            parameters: Values for the $names in the query.
            limit: Most rows to return; `truncated` says whether there were more.
        """
        return await _call(lambda: service().run_cypher(query, parameters, limit))

    if ask_enabled:

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
        async def ask(
            question: Annotated[str, Field(min_length=4, max_length=4000)],
            ctx: Context,
            top_k: Annotated[int, Field(ge=1, le=100)] = 10,
        ) -> AskResponse:
            """Answer a biomedical question with CROssBAR's own LLM Cypher agent.

            Slower and more tightly rate-limited than the other tools; prefer
            them when you can write the query yourself.

            Args:
                question: A natural-language question about the graph's contents.
                top_k: Most result rows the agent may use.
            """
            request = ctx.request_context.request
            authorization = request.headers.get("authorization") if request else None
            try:
                gate = access()
                gate.enforce(gate.authenticate(authorization), "ask")
            except AccessDeniedError as error:
                raise ToolError(error.detail) from None
            try:
                return await service().ask(question, top_k)
            except (KgQueryError, KgUnavailableError, KgFeatureDisabledError) as error:
                raise ToolError(str(error)) from None

    return mcp


class McpHttpEndpoint:
    """ASGI endpoint for `/mcp`: authenticate and rate-limit, then hand to MCP."""

    def __init__(self, access: AccessProvider):
        self._access = access

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        access = self._access()
        try:
            client = access.admit(Headers(scope=scope).get("authorization"))
            access.acquire_slot(client)
        except AccessDeniedError as error:
            response = JSONResponse(
                {"detail": error.detail}, status_code=error.status_code, headers=error.headers
            )
            await response(scope, receive, send)
            return

        try:
            server: FastMCP | None = getattr(scope["app"].state, APP_STATE_KEY, None)
            if server is None:
                response = JSONResponse(
                    {"detail": "The MCP server is not running."},
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
                await response(scope, receive, send)
                return
            await server.session_manager.handle_request(scope, receive, send)
        finally:
            access.release_slot(client)


@asynccontextmanager
async def run_mcp_server(app: FastAPI, server: FastMCP) -> AsyncIterator[None]:
    """Run `server`'s session manager for the app's lifetime.

    A fresh server per app start-up: a session manager can run only once, and
    tests start the same app many times.
    """
    server.streamable_http_app()  # creates the session manager
    async with server.session_manager.run():
        setattr(app.state, APP_STATE_KEY, server)
        try:
            yield
        finally:
            setattr(app.state, APP_STATE_KEY, None)
