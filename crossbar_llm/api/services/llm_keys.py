"""Whose LLM provider key a chat request runs on."""
from __future__ import annotations

import re

from fastapi import HTTPException, status

from crossbar_llm.agent_tools.config import APIKeyConfig, ModelsConfig
from crossbar_llm.api.schemas.requests import ModelConfigRequest


def server_has_llm_key(provider: str) -> bool:
    """A key in this instance's environment is shared with its visitors.

    To make visitors bring their own, leave the provider's key out of the
    environment: there is then nothing of ours to spend.
    """
    return APIKeyConfig().has_api_key(_provider_name(provider))


def require_llm_key(payload: ModelConfigRequest) -> None:
    """Refuse a request that has no usable key, before any model is called."""
    key = payload.llm_api_key
    if key is not None and not re.fullmatch(r"[!-~]+", key.get_secret_value()):
        # Keys travel in HTTP headers, which only carry plain ASCII.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Your API key contains spaces or unusual characters. Copy it again and paste it.",
        )
    if key is None and not server_has_llm_key(payload.provider):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Enter your own {_provider_name(payload.provider)} API key in "
                "Model Settings to ask a question."
            ),
        )


def user_key_problem(error: BaseException, payload: ModelConfigRequest) -> str | None:
    """A plain message when the provider refused the user's own key, else None.

    Upstream error text is never passed on: some providers echo part of the key.
    """
    if payload.llm_api_key is None:
        return None
    name = _provider_name(payload.provider)
    current: BaseException | None = error
    while current is not None:
        code = getattr(current, "status_code", None) or getattr(current, "code", None)
        text = str(current)
        if code in (401, 403) or "API_KEY_INVALID" in text or "API key not valid" in text:
            return f"{name} rejected your API key. Check the key in Model Settings and try again."
        if code in (402, 429) or "RESOURCE_EXHAUSTED" in text:
            return f"Your {name} account is out of credit or rate limited. Check it and try again."
        current = current.__cause__
    return None


def _provider_name(provider: str) -> str:
    return ModelsConfig().provider_aliases.get(provider, provider)
