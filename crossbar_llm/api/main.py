from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.routing import Route

from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from crossbar_llm.api.core.rate_limit import limiter
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.routers.session import router as session_router
from crossbar_llm.api.routers.health import router as health_router
from crossbar_llm.api.routers.db_search import router as db_search_router
from crossbar_llm.api.routers.resume import router as resume_router
from crossbar_llm.api.routers.vector_search import router as vector_search_router
from crossbar_llm.api.routers.models import router as models_router
from crossbar_llm.api.routers.agents import router as agents_router
from crossbar_llm.api.routers.kg import router as kg_router, register_kg_error_handlers
from crossbar_llm.api.routers.kg_keys import router as kg_keys_router
from crossbar_llm.api.routers.dashboard_kg_keys import router as dashboard_kg_keys_router
from crossbar_llm.api.routers.dashboard_logs import router as dashboard_logs_router
from crossbar_llm.api.core.api_keys import get_api_access
from crossbar_llm.api.core.deps import get_kg_service, get_runtime_service
from crossbar_llm.api.mcp_server import MCP_PATH, McpHttpEndpoint, build_mcp_server, run_mcp_server

settings = Settings()


def _provider(dependency):
    """`dependency`, honouring `app.dependency_overrides` like `Depends` does.

    The MCP endpoint is plain ASGI, outside FastAPI's dependency injection;
    resolving through the overrides keeps it on the same service and keys as
    the REST routes, in production and in tests alike.
    """
    return lambda: app.dependency_overrides.get(dependency, dependency)()


@asynccontextmanager
async def lifespan(app: FastAPI):
    if settings.env_settings.kg_api_enabled:
        mcp_server = build_mcp_server(
            _provider(get_kg_service),
            _provider(get_api_access),
            ask_enabled=settings.env_settings.kg_api_ask_enabled,
        )
        async with run_mcp_server(app, mcp_server):
            yield
    else:
        yield
    if get_kg_service.cache_info().currsize:
        get_kg_service().close()
        get_kg_service.cache_clear()
    # Only close a service that was actually built. `get_runtime_service` is
    # lru_cached, so calling it unconditionally here would CONSTRUCT one at
    # shutdown — Neo4j config and all — in any process that never served a
    # request, purely to close nothing, and would fail the shutdown outright
    # where that config is absent.
    if get_runtime_service.cache_info().currsize:
        await get_runtime_service().aclose()
        get_runtime_service.cache_clear()

app = FastAPI(
    title=settings.app_name,
    debug=settings.debug,
    lifespan=lifespan,
    docs_url="/docs" if settings.is_dev else None,
    redoc_url="/redoc" if settings.is_dev else None,
    openapi_url="/openapi.json" if settings.is_dev else None,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# In development the React dev server (localhost:3000) talks to the API (localhost:8000)
# cross-origin with credentials, so it needs an explicit CORS allow-list.
if settings.is_dev:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=settings.allowed_credentials,
        allow_methods=settings.allowed_methods,
        allow_headers=settings.allowed_headers,
    )


app.include_router(
    health_router
)

app.include_router(
    session_router
)


app.include_router(
    db_search_router
)

app.include_router(
    resume_router
)

app.include_router(
    vector_search_router
)

app.include_router(
    models_router
)

app.include_router(
    agents_router
)

# Programmatic access for other programs (BioAgents, notebooks, MCP clients):
# bearer-key authenticated, see api/core/api_keys.py. Without KG_API_ENABLED none
# of these routes exist, and the website hides its page when /v1/kg/info is missing.
if settings.env_settings.kg_api_enabled:
    app.include_router(
        kg_keys_router
    )
    app.include_router(
        kg_router
    )
    register_kg_error_handlers(app)
    app.router.routes.append(Route(MCP_PATH, endpoint=McpHttpEndpoint(_provider(get_api_access))))
# Operator dashboard data (API keys, chat records); see the modules for how
# they are protected.
app.include_router(
    dashboard_kg_keys_router
)
app.include_router(
    dashboard_logs_router
)

