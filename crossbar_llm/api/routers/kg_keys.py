"""Public routes of the programmatic API: what it offers, and self-service keys.

These sit outside `/v1/kg`'s bearer-key dependency because they are how a
visitor learns about the API and gets a key in the first place.
"""
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, status

from crossbar_llm.agent_tools.logging_config import get_logger
from crossbar_llm.api.core.api_keys import ApiAccess, ApiClient, get_api_access, require_api_client
from crossbar_llm.api.core.rate_limit import rate_limit_key
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.schemas.kg import (
    ApiKeyRequest,
    IssuedApiKey,
    KgApiInfo,
    RevokedApiKey,
    TierLimitsInfo,
)
from crossbar_llm.api.mcp_server import MCP_PATH

logger = get_logger(__name__)

router = APIRouter(prefix="/v1/kg", tags=["knowledge-graph-keys"])

ISSUE_WINDOW = timedelta(days=1)


def get_settings() -> Settings:
    return Settings()


def _self_service_limits(settings: Settings) -> TierLimitsInfo:
    return TierLimitsInfo(
        rate_limit=settings.kg_api_self_service_rate_limit,
        max_concurrent=settings.kg_api_self_service_max_concurrent,
    )


@router.get("/info", response_model=KgApiInfo)
def api_info(
    settings: Settings = Depends(get_settings),
    access: ApiAccess = Depends(get_api_access),
) -> KgApiInfo:
    """What the programmatic API offers on this server, and whether keys can be issued."""
    return KgApiInfo(
        enabled=access.enabled,
        self_service_enabled=access.store is not None,
        ask_enabled=settings.env_settings.kg_api_ask_enabled,
        rest_base_path=router.prefix,
        mcp_path=MCP_PATH,
        self_service_limits=_self_service_limits(settings),
        max_rows=settings.kg_api_max_rows,
        query_timeout_seconds=settings.kg_api_query_timeout_seconds,
        max_response_bytes=settings.kg_api_max_response_bytes,
    )


@router.post("/keys", response_model=IssuedApiKey, status_code=status.HTTP_201_CREATED)
def issue_key(
    request: Request,
    payload: ApiKeyRequest,
    settings: Settings = Depends(get_settings),
    access: ApiAccess = Depends(get_api_access),
) -> IssuedApiKey:
    """Issue a self-service API key. The secret is in this response only."""
    store = access.store
    if store is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Self-service API keys are not available on this server.",
        )
    ip_hash = rate_limit_key(request)
    if store.issued_since(ip_hash, ISSUE_WINDOW) >= settings.kg_api_keys_per_ip_per_day:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many keys requested from this network today. Try again tomorrow.",
        )
    if store.active_count_for_email(payload.email) >= settings.kg_api_active_keys_per_email:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This e-mail address already has {settings.kg_api_active_keys_per_email} "
                "active keys. Revoke one you no longer use, then request a new one."
            ),
        )

    issued = store.issue(
        name=payload.name, email=payload.email, purpose=payload.purpose, ip_hash=ip_hash
    )
    # The key id identifies the key in logs and to operators; the secret and
    # the requester's details stay out of the logs.
    logger.info(
        "Self-service KG API key issued",
        event_type="kg_api_key_issued",
        component="kg_keys.issue_key",
        key_id=issued.key_id,
    )
    return IssuedApiKey(
        key_id=issued.key_id,
        api_key=issued.api_key,
        created_at=issued.created_at,
        limits=_self_service_limits(settings),
    )


@router.delete("/keys/current", response_model=RevokedApiKey)
def revoke_current_key(
    client: ApiClient = Depends(require_api_client),
    access: ApiAccess = Depends(get_api_access),
) -> RevokedApiKey:
    """Revoke the key this request is authenticated with (self-service keys only)."""
    if client.tier != "self_service" or client.key_id is None or access.store is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only self-service keys can be revoked here; ask the operators for others.",
        )
    revoked = access.store.revoke(client.key_id)
    logger.info(
        "Self-service KG API key revoked by its holder",
        event_type="kg_api_key_revoked",
        component="kg_keys.revoke_current_key",
        key_id=client.key_id,
    )
    return RevokedApiKey(key_id=client.key_id, revoked=revoked)
