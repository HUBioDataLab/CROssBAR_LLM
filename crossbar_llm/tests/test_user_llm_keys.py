import pytest
from fastapi import HTTPException
from pydantic import SecretStr

from crossbar_llm.agent_tools.config import APIKeyConfig, LLMConfig
from crossbar_llm.agent_tools.llm_factory import LLMFactory
from crossbar_llm.api.schemas.requests import DbSearchRequest, UploadVectorSearchRequest
from crossbar_llm.api.services.llm_keys import (
    require_llm_key,
    server_has_llm_key,
    user_key_problem,
)

USER_KEY = "user-key-123"


@pytest.fixture(autouse=True)
def server_keys(monkeypatch):
    for name in ("OPENAI", "ANTHROPIC", "GEMINI", "GROQ", "OPENROUTER"):
        monkeypatch.setenv(f"{name}_API_KEY", "server-key")


def _payload(**overrides):
    return DbSearchRequest(
        **{"provider": "openai", "model": "gpt-5.4-mini", "question": "What is TP53?", **overrides}
    )


def _factory(provider="openai", model="gpt-5.4-mini", key=USER_KEY):
    return LLMFactory(
        LLMConfig(
            model=model,
            provider=provider,
            api_key=SecretStr(key) if key else None,
        )
    )


@pytest.mark.parametrize("value, shared", [("server-key", True), ("", False), ("  ", False), (None, False)])
def test_a_key_in_the_environment_is_shared_per_provider(monkeypatch, value, shared):
    if value is None:
        monkeypatch.delenv("ANTHROPIC_API_KEY")
    else:
        monkeypatch.setenv("ANTHROPIC_API_KEY", value)
    assert server_has_llm_key("anthropic") is shared
    assert server_has_llm_key("openai") is True


@pytest.mark.parametrize("key", [None, "", "   "])
def test_a_missing_or_blank_key_is_refused_without_a_server_key(monkeypatch, key):
    require_llm_key(_payload(llm_api_key=key))
    monkeypatch.setenv("OPENAI_API_KEY", "")
    with pytest.raises(HTTPException) as refused:
        require_llm_key(_payload(llm_api_key=key))
    assert refused.value.status_code == 400


@pytest.mark.parametrize("key", ["sk-ş", "••••••", "sk one", "sk\none"])
def test_a_key_that_cannot_be_a_header_is_refused(key):
    with pytest.raises(HTTPException, match="unusual characters"):
        require_llm_key(_payload(llm_api_key=key))


def test_the_env_placeholder_of_the_old_app_is_just_a_wrong_key():
    assert _factory(key="env")._resolve_api_key("openai").get_secret_value() == "env"


def test_a_users_key_never_goes_to_another_provider():
    with pytest.raises(ValueError, match="cannot be used for 'anthropic'"):
        _factory()._resolve_api_key("anthropic")


def test_the_server_key_is_used_only_without_a_user_key():
    assert _factory()._resolve_api_key("openai").get_secret_value() == USER_KEY
    assert _factory(key=None)._resolve_api_key("openai").get_secret_value() == "server-key"


def test_relevance_check_uses_the_chosen_model_without_an_openai_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "")
    seen = []
    original = LLMFactory.get_base_model
    monkeypatch.setattr(
        LLMFactory, "get_base_model",
        lambda self, *a, **k: seen.append(k.get("model_override")) or original(self, *a, **k),
    )
    _factory("anthropic", "claude-sonnet-4-6", key=None).create_biological_relevance_validator_llm()
    assert seen == [None]


@pytest.mark.parametrize(
    "provider, model, expected",
    [("openai", "gpt-5.4-mini", "gpt-5.4-nano"), ("anthropic", "claude-sonnet-4-6", None)],
)
def test_relevance_check_runs_on_the_users_key(provider, model, expected, monkeypatch):
    monkeypatch.setattr(
        APIKeyConfig, "get_api_key", lambda *a, **k: pytest.fail("server key used")
    )
    seen = []
    original = LLMFactory.get_base_model

    def spy(self, *args, **kwargs):
        seen.append(kwargs.get("model_override"))
        return original(self, *args, **kwargs)

    monkeypatch.setattr(LLMFactory, "get_base_model", spy)
    _factory(provider, model).create_biological_relevance_validator_llm()
    assert seen == [expected]


def test_the_key_stays_out_of_dumps_and_reprs():
    payload = _payload(llm_api_key=f" {USER_KEY} ")
    assert payload.llm_api_key.get_secret_value() == USER_KEY
    config = _factory().cfg
    for text in (str(config.model_dump()), repr(config), repr(payload), payload.model_dump_json()):
        assert USER_KEY not in text


def test_the_upload_form_accepts_the_key():
    form = UploadVectorSearchRequest.as_form(
        question="Similar proteins?", execution_mode="generate_and_run", provider="openai",
        model="gpt-5.4-mini", llm_api_key=SecretStr(USER_KEY), top_k=10, reasoning_enabled=False,
        reasoning_effort=None, knowledge_graph=True, paperclip=False, pubtator3=False,
        vector_category="Protein", embedding_type="Esm2",
    )
    assert form.llm_api_key.get_secret_value() == USER_KEY


@pytest.mark.parametrize("code, text", [(401, "rejected"), (403, "rejected"), (429, "out of credit")])
def test_provider_errors_about_the_users_key_are_explained(code, text):
    error = RuntimeError("wrapped")
    error.__cause__ = type("Upstream", (Exception,), {"status_code": code})(f"bad {USER_KEY}")
    message = user_key_problem(error, _payload(llm_api_key=USER_KEY))
    assert text in message and USER_KEY not in message
    assert user_key_problem(error, _payload()) is None


def test_the_models_endpoint_names_providers_and_says_who_needs_a_key(monkeypatch):
    import asyncio

    from crossbar_llm.api.routers.models import list_models

    monkeypatch.setenv("GEMINI_API_KEY", "")
    providers = asyncio.run(list_models()).providers
    assert {key: value.name for key, value in providers.items()} == {
        "openai": "OpenAI", "anthropic": "Anthropic", "google_genai": "Google",
        "groq": "Groq", "openrouter": "OpenRouter", "ollama": "Ollama",
    }
    assert providers["google_genai"].requires_user_key is True
    assert providers["openai"].requires_user_key is False
