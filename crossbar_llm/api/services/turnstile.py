import httpx
from fastapi import HTTPException, status

from crossbar_llm.api.core.settings import EnvSettings, Settings

VERIFICATION_UNAVAILABLE = (
    "Chat verification is temporarily unavailable. Please try again shortly."
)


async def verify_turnstile_token(
    token: str | None,
    settings: EnvSettings,
) -> None:
    """Check the browser's Turnstile token before creating a chat session."""
    if not token or not token.strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Please complete the browser verification to start a chat.",
        )

    secret = settings.turnstile_secret_key
    hostname = settings.turnstile_hostname
    if secret is None or not hostname:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=VERIFICATION_UNAVAILABLE,
        )

    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            response = await client.post(
                Settings.SITEVERIFY_URL,
                json={
                    "secret": secret.get_secret_value(),
                    "response": token,
                },
            )
            response.raise_for_status()
            result = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=VERIFICATION_UNAVAILABLE,
        ) from None

    if not isinstance(result, dict) or not isinstance(result.get("success"), bool):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=VERIFICATION_UNAVAILABLE,
        )

    error_codes = result.get("error-codes", [])
    if isinstance(error_codes, list) and any(
        code in error_codes
        for code in ("internal-error", "invalid-input-secret", "missing-input-secret")
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=VERIFICATION_UNAVAILABLE,
        )

    if (
        result["success"] is not True
        or result.get("hostname") != hostname.strip()
        or result.get("action") != Settings.CHAT_SESSION_ACTION
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Browser verification failed or expired. Please verify again.",
        )
