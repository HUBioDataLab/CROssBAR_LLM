"""API keys and per-key rate limits of the programmatic knowledge-graph API."""
import os
import subprocess
import sys

import pytest

from crossbar_llm.api.core.api_keys import (
    AccessDeniedError,
    ApiAccess,
    ApiClient,
    parse_api_keys,
)


ALPHA = "alpha-secret-0123456789"
BETA = "beta-secret-0123456789"


def _access(raw=f"bioagents:{ALPHA},{BETA}", rate_limit="3/minute", ask_rate_limit="1/minute", **kwargs):
    return ApiAccess(parse_api_keys(raw), rate_limit=rate_limit, ask_rate_limit=ask_rate_limit, **kwargs)


def test_parse_named_and_bare_keys():
    keys = parse_api_keys(f" bioagents : {ALPHA} , {BETA} ,, ")

    names = sorted(client.name for client in keys.values())
    assert names[0] == "bioagents"
    assert names[1].startswith("key-") and len(names[1]) == len("key-") + 8
    # Secrets are stored only as digests.
    assert all(isinstance(digest, bytes) and len(digest) == 32 for digest in keys)


@pytest.mark.parametrize("raw", ["bioagents:", "bioagents:short", "tooshort"])
def test_parse_rejects_short_secrets_without_echoing_them(raw):
    with pytest.raises(ValueError, match="entry 1: the secret must be at least 16") as excinfo:
        parse_api_keys(raw)
    assert "short" not in str(excinfo.value)


@pytest.mark.parametrize(
    "raw", [f"a:{ALPHA},a:{BETA}", f"a:{ALPHA},b:{ALPHA}", f"{ALPHA},{ALPHA}"]
)
def test_parse_rejects_duplicate_names_and_secrets(raw):
    with pytest.raises(ValueError, match="entry 2: duplicate"):
        parse_api_keys(raw)


def test_no_keys_means_api_disabled():
    access = _access(raw=None)

    assert access.enabled is False
    with pytest.raises(AccessDeniedError) as excinfo:
        access.authenticate("Bearer anything")
    assert excinfo.value.status_code == 503


@pytest.mark.parametrize("header", [None, "", "Basic abc", "alpha"])
def test_missing_bearer_is_401(header):
    with pytest.raises(AccessDeniedError) as excinfo:
        _access().authenticate(header)
    assert excinfo.value.status_code == 401
    assert excinfo.value.headers["WWW-Authenticate"] == "Bearer"


def test_wrong_key_is_401():
    with pytest.raises(AccessDeniedError, match="Invalid API key") as excinfo:
        _access().authenticate("Bearer gamma-secret-0123456789")
    assert excinfo.value.status_code == 401


def test_valid_keys_identify_their_client():
    access = _access()

    assert access.authenticate(f"Bearer {ALPHA}") == ApiClient(name="bioagents")
    assert access.authenticate(f"bearer   {BETA} ").name.startswith("key-")


def test_rate_limit_is_per_key_and_per_bucket():
    access = _access()
    bioagents = access.authenticate(f"Bearer {ALPHA}")
    other = access.authenticate(f"Bearer {BETA}")

    for _ in range(3):
        access.enforce(bioagents)
    with pytest.raises(AccessDeniedError) as excinfo:
        access.enforce(bioagents)
    assert excinfo.value.status_code == 429
    assert "Retry-After" in excinfo.value.headers

    # Another key, and the separate `ask` bucket, are unaffected.
    access.enforce(other)
    access.enforce(bioagents, "ask")
    with pytest.raises(AccessDeniedError):
        access.enforce(bioagents, "ask")


def test_admit_authenticates_then_counts():
    access = _access(rate_limit="1/minute")

    assert access.admit(f"Bearer {ALPHA}").name == "bioagents"
    with pytest.raises(AccessDeniedError) as excinfo:
        access.admit(f"Bearer {ALPHA}")
    assert excinfo.value.status_code == 429


@pytest.mark.parametrize(("raw", "expected"), [("", False), ("  ", False), ("true", True), ("0", False)])
def test_ask_flag_blank_means_off(monkeypatch, raw, expected):
    from crossbar_llm.api.core.settings import EnvSettings

    monkeypatch.setenv("KG_API_ASK_ENABLED", raw)
    monkeypatch.setenv("KG_API_KEYS", "")

    env = EnvSettings()
    assert env.kg_api_ask_enabled is expected
    assert env.kg_api_keys is None


def test_concurrent_slots_are_per_key_and_released():
    access = _access(max_concurrent=2)
    bioagents = ApiClient(name="bioagents")
    other = ApiClient(name="other")

    with access.slot(bioagents), access.slot(bioagents):
        with pytest.raises(AccessDeniedError, match="At most 2 concurrent") as excinfo:
            access.acquire_slot(bioagents)
        assert excinfo.value.status_code == 429
        access.acquire_slot(other)  # another key is unaffected
    # Released on exit, including after an error inside the block.
    with pytest.raises(RuntimeError), access.slot(bioagents), access.slot(bioagents):
        raise RuntimeError("boom")
    with access.slot(bioagents), access.slot(bioagents):
        pass


@pytest.mark.parametrize("switch, is_on", [("true", True), ("false", False), ("", False)])
def test_one_switch_turns_every_kind_of_key_on_or_off(monkeypatch, tmp_path, switch, is_on):
    from crossbar_llm.api.core.settings import Settings

    monkeypatch.setenv("KG_API_ENABLED", switch)
    monkeypatch.setenv("KG_API_KEYS", "partner:0123456789abcdef0123")
    monkeypatch.setenv("KG_API_KEY_DB_PATH", str(tmp_path / "keys.sqlite3"))

    access = ApiAccess.from_settings(Settings())

    assert access.enabled is is_on
    assert (access.store is not None) is is_on
    if is_on:
        assert access.authenticate("Bearer 0123456789abcdef0123").name == "partner"
    else:
        with pytest.raises(AccessDeniedError):
            access.authenticate("Bearer 0123456789abcdef0123")


@pytest.mark.parametrize("switch, expected", [("true", "True"), ("false", "False")])
def test_routes_exist_only_when_the_api_is_on(switch, expected):
    # The app reads the switch at import, so each state needs its own process.
    code = (
        "from crossbar_llm.api.main import app\n"
        "paths = [getattr(route, 'path', '') for route in app.router.routes]\n"
        "print(any(p == '/mcp' or p.startswith('/v1/kg') for p in paths))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "KG_API_ENABLED": switch},
        capture_output=True, text=True, check=True,
    )
    assert result.stdout.split()[-1] == expected
