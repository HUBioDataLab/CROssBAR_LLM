"""Self-service API keys: the SQLite store, tiered access, and the public routes."""
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from crossbar_llm.api.core.api_keys import (
    AccessDeniedError,
    ApiAccess,
    TierLimits,
    get_api_access,
    parse_api_keys,
)
from crossbar_llm.api.core.deps import get_kg_service
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.main import app
from crossbar_llm.api.routers.kg_keys import get_settings
from crossbar_llm.api.schemas.kg import KgSchemaResponse
from crossbar_llm.api.services.api_key_store import ApiKeyStore, digest_secret
from crossbar_llm.api.kg_api_keys import main as keys_cli

OPERATOR = "operator-secret-0123456789"
REQUEST = {
    "name": "Ada Lovelace",
    "email": "Ada@Example.org",
    "purpose": "Drug-target lookups for the BioAgents benchmark.",
    "accept_terms": True,
}


@pytest.fixture
def store(tmp_path):
    return ApiKeyStore(tmp_path / "keys" / "kg.sqlite3")


def _access(store, **limits):
    return ApiAccess(
        parse_api_keys(f"bioagents:{OPERATOR}"),
        rate_limit="100/minute",
        ask_rate_limit="10/minute",
        max_concurrent=4,
        store=store,
        self_service=TierLimits(
            rate_limit=limits.get("rate_limit", "2/minute"),
            max_concurrent=limits.get("max_concurrent", 1),
        ),
    )


# --------------------------------------------------------------------- store

def test_store_issues_unique_prefixed_keys_and_keeps_only_digests(store):
    first = store.issue(name="A", email="A@x.org", purpose="p" * 20, ip_hash="ip1")
    second = store.issue(name="B", email="b@x.org", purpose="p" * 20, ip_hash="ip1")

    assert first.api_key.startswith(f"cbk_{first.key_id}_")
    assert len(first.api_key) > 50
    assert first.api_key != second.api_key
    assert first.api_key.encode() not in store.path.read_bytes()
    assert store.find_active(digest_secret(first.api_key)) == first.key_id
    assert store.find_active(digest_secret("cbk_nope")) is None


def test_store_counts_and_revocation(store):
    key = store.issue(name="A", email="A@x.org", purpose="p" * 20, ip_hash="ip1")
    store.issue(name="A", email="a@X.org", purpose="p" * 20, ip_hash="ip2")

    assert store.active_count_for_email("a@x.org") == 2  # case-insensitive
    assert store.issued_since("ip1", timedelta(days=1)) == 1
    assert store.issued_since("ip1", timedelta(seconds=-1)) == 0

    assert store.revoke(key.key_id) is True
    assert store.revoke(key.key_id) is False
    assert store.find_active(digest_secret(key.api_key)) is None
    assert store.active_count_for_email("a@x.org") == 1
    assert store.issued_since("ip1", timedelta(days=1)) == 1  # revoked still counts
    assert len(store.list_keys()) == 1
    assert [k.active for k in store.list_keys(include_revoked=True)] == [False, True]


# ----------------------------------------------------------------- tiers

def test_self_service_keys_authenticate_with_their_own_tier(store):
    access = _access(store)
    issued = store.issue(name="A", email="a@x.org", purpose="p" * 20, ip_hash=None)

    client = access.authenticate(f"Bearer {issued.api_key}")

    assert (client.tier, client.key_id, client.name) == ("self_service", issued.key_id, f"self-{issued.key_id}")
    assert access.authenticate(f"Bearer {OPERATOR}").tier == "operator"


def test_self_service_limits_are_separate_and_lower(store):
    access = _access(store, rate_limit="2/minute", max_concurrent=1)
    client = access.authenticate(f"Bearer {store.issue(name='A', email='a@x.org', purpose='p' * 20, ip_hash=None).api_key}")

    access.enforce(client)
    access.enforce(client)
    with pytest.raises(AccessDeniedError) as excinfo:
        access.enforce(client)
    assert excinfo.value.status_code == 429

    with access.slot(client), pytest.raises(AccessDeniedError, match="At most 1 concurrent"):
        access.acquire_slot(client)


def test_self_service_keys_cannot_ask(store):
    access = _access(store)
    client = access.authenticate(f"Bearer {store.issue(name='A', email='a@x.org', purpose='p' * 20, ip_hash=None).api_key}")

    with pytest.raises(AccessDeniedError, match="'ask' is not available") as excinfo:
        access.enforce(client, "ask")
    assert excinfo.value.status_code == 403


def test_revoked_keys_stop_working(store):
    access = _access(store)
    issued = store.issue(name="A", email="a@x.org", purpose="p" * 20, ip_hash=None)
    store.revoke(issued.key_id)

    with pytest.raises(AccessDeniedError, match="Invalid API key"):
        access.authenticate(f"Bearer {issued.api_key}")


def test_store_alone_enables_the_api(store):
    access = ApiAccess({}, rate_limit="1/minute", ask_rate_limit="1/minute", store=store)
    assert access.enabled is True


# ----------------------------------------------------------------- routes

class _Schema:
    def schema(self):
        return KgSchemaResponse(node_types=[], relationships=[], relationship_types=[], vector_indexes=[])


@pytest.fixture
def client(store):
    access = _access(store, rate_limit="100/minute", max_concurrent=2)
    app.dependency_overrides[get_api_access] = lambda: access
    app.dependency_overrides[get_kg_service] = lambda: _Schema()
    app.dependency_overrides[get_settings] = lambda: Settings(
        kg_api_keys_per_ip_per_day=3, kg_api_active_keys_per_email=2
    )
    try:
        with TestClient(app) as test_client:
            yield test_client
    finally:
        for dependency in (get_api_access, get_kg_service, get_settings):
            app.dependency_overrides.pop(dependency, None)


def test_info_is_public_and_describes_the_server(client):
    response = client.get("/v1/kg/info")

    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is True
    assert body["self_service_enabled"] is True
    assert body["rest_base_path"] == "/v1/kg"
    assert body["mcp_path"] == "/mcp"
    defaults = Settings()
    assert body["self_service_limits"] == {
        "rate_limit": defaults.kg_api_self_service_rate_limit,
        "max_concurrent": defaults.kg_api_self_service_max_concurrent,
    }
    assert body["max_rows"] == defaults.kg_api_max_rows


def test_issue_key_then_use_it_on_rest_and_mcp(client, store):
    response = client.post("/v1/kg/keys", json=REQUEST)

    assert response.status_code == 201
    body = response.json()
    key = body["api_key"]
    assert key.startswith(f"cbk_{body['key_id']}_")
    stored = store.list_keys()[0]
    assert (stored.name, stored.email) == ("Ada Lovelace", "ada@example.org")

    auth = {"Authorization": f"Bearer {key}"}
    assert client.get("/v1/kg/schema", headers=auth).status_code == 200
    mcp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        headers={**auth, "Accept": "application/json, text/event-stream"},
    )
    assert mcp.status_code == 200


@pytest.mark.parametrize(
    "change",
    [
        {"accept_terms": False},
        {"email": "not-an-email"},
        {"purpose": "too short"},
        {"name": " "},
    ],
)
def test_issue_key_validates_the_form(client, store, change):
    response = client.post("/v1/kg/keys", json={**REQUEST, **change})

    assert response.status_code == 422
    assert store.list_keys() == []


def test_issue_key_caps_keys_per_email(client):
    assert client.post("/v1/kg/keys", json=REQUEST).status_code == 201
    assert client.post("/v1/kg/keys", json={**REQUEST, "email": "ada@example.org"}).status_code == 201

    third = client.post("/v1/kg/keys", json=REQUEST)
    assert third.status_code == 409
    assert "already has 2 active keys" in third.json()["detail"]


def test_issue_key_caps_keys_per_ip_per_day(client):
    for index in range(3):
        assert client.post("/v1/kg/keys", json={**REQUEST, "email": f"u{index}@x.org"}).status_code == 201

    fourth = client.post("/v1/kg/keys", json={**REQUEST, "email": "u9@x.org"})
    assert fourth.status_code == 429


def test_holder_can_revoke_their_own_key(client):
    key = client.post("/v1/kg/keys", json=REQUEST).json()["api_key"]
    auth = {"Authorization": f"Bearer {key}"}

    revoked = client.delete("/v1/kg/keys/current", headers=auth)

    assert revoked.status_code == 200
    assert revoked.json()["revoked"] is True
    assert client.get("/v1/kg/schema", headers=auth).status_code == 401


def test_operator_keys_cannot_be_revoked_from_the_api(client):
    response = client.delete("/v1/kg/keys/current", headers={"Authorization": f"Bearer {OPERATOR}"})
    assert response.status_code == 400


def test_issue_key_unavailable_without_store(client):
    app.dependency_overrides[get_api_access] = lambda: ApiAccess(
        parse_api_keys(f"bioagents:{OPERATOR}"), rate_limit="1/minute", ask_rate_limit="1/minute"
    )

    assert client.get("/v1/kg/info").json()["self_service_enabled"] is False
    assert client.post("/v1/kg/keys", json=REQUEST).status_code == 503


# -------------------------------------------------------------------- CLI

def test_cli_lists_and_revokes(store, monkeypatch, capsys):
    issued = store.issue(name="Ada", email="ada@x.org", purpose="Benchmarks for BioAgents", ip_hash=None)
    monkeypatch.setenv("KG_API_KEY_DB_PATH", str(store.path))

    assert keys_cli(["list"]) == 0
    listed = capsys.readouterr().out
    assert issued.key_id in listed and "ada@x.org" in listed and issued.api_key not in listed

    assert keys_cli(["revoke", issued.key_id]) == 0
    assert keys_cli(["revoke", issued.key_id]) == 1
    assert store.list_keys() == []
