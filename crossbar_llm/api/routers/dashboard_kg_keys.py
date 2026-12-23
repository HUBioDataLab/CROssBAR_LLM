"""Operator view of self-service API keys, for the dashboard's "API keys" page.

The proxy puts `/dashboard/*` behind an OAuth login, but this backend is also
reachable through the public `/api/*` route, where `/api/dashboard/api/...`
lands on these same paths without any login. So these routes trust only a
shared secret that the proxy adds as a request header on its protected
dashboard route and nowhere else (`DASHBOARD_PROXY_SECRET`). Anything else
gets a 404, so the routes do not advertise themselves.
"""
import hmac

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status

from crossbar_llm.agent_tools.logging_config import get_logger
from crossbar_llm.api.core.api_keys import ApiAccess, get_api_access
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.routers.kg_keys import get_settings
from crossbar_llm.api.schemas.kg import DashboardApiKey, DashboardApiKeyList, RevokedApiKey
from crossbar_llm.api.services.api_key_store import ApiKeyStore

logger = get_logger(__name__)

router = APIRouter(prefix="/dashboard/api/kg-keys", tags=["dashboard"], include_in_schema=False)

PROXY_SECRET_HEADER = "X-Dashboard-Proxy-Secret"
# Set by the proxy's forward-auth after login (and cleared from client input on that route).
OPERATOR_HEADER = "X-Forwarded-User"
KEY_ID_PATTERN = r"^[0-9a-f]{12}$"
LOCAL_OPERATOR = "local-development"


def require_dashboard_operator(
    request: Request, settings: Settings = Depends(get_settings)
) -> str:
    """Admit requests that came through the proxy's protected dashboard route.

    Returns who the operator is, for the audit log. With no secret configured
    the routes are open in development (for local work) and off in production.
    """
    secret = settings.env_settings.dashboard_proxy_secret
    if secret is None:
        if settings.is_dev:
            return LOCAL_OPERATOR
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    sent = request.headers.get(PROXY_SECRET_HEADER, "")
    if not hmac.compare_digest(sent.encode(), secret.get_secret_value().encode()):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
    return request.headers.get(OPERATOR_HEADER) or "unknown"


def _store(access: ApiAccess, settings: Settings) -> ApiKeyStore | None:
    """The key store, also when self-service issuing is switched off later on."""
    if access.store is not None:
        return access.store
    path = settings.kg_api_key_db_file
    return ApiKeyStore(path) if path.exists() else None


@router.get("", response_model=DashboardApiKeyList)
def list_keys(
    include_revoked: bool = Query(default=True),
    _operator: str = Depends(require_dashboard_operator),
    settings: Settings = Depends(get_settings),
    access: ApiAccess = Depends(get_api_access),
) -> DashboardApiKeyList:
    """Every self-service key request: who asked, why, and whether it is still active."""
    store = _store(access, settings)
    stored = store.list_keys(include_revoked=include_revoked) if store else []
    keys = [
        DashboardApiKey(
            key_id=key.key_id,
            name=key.name,
            email=key.email,
            purpose=key.purpose,
            created_at=key.created_at,
            revoked_at=key.revoked_at,
            active=key.active,
        )
        for key in reversed(stored)
    ]
    return DashboardApiKeyList(
        self_service_enabled=access.store is not None,
        active_count=sum(key.active for key in keys),
        total_count=len(keys),
        keys=keys,
    )


@router.post("/{key_id}/revoke", response_model=RevokedApiKey)
def revoke_key(
    key_id: str = Path(..., pattern=KEY_ID_PATTERN),
    operator: str = Depends(require_dashboard_operator),
    settings: Settings = Depends(get_settings),
    access: ApiAccess = Depends(get_api_access),
) -> RevokedApiKey:
    """Revoke a self-service key on the operator's behalf."""
    store = _store(access, settings)
    if store is None or not store.revoke(key_id):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="No active key with this id."
        )
    logger.info(
        "Self-service KG API key revoked from the dashboard",
        event_type="kg_api_key_revoked",
        component="dashboard_kg_keys.revoke_key",
        key_id=key_id,
        operator=operator,
    )
    return RevokedApiKey(key_id=key_id, revoked=True)
