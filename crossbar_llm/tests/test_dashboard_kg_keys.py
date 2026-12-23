"""The dashboard's operator view of self-service keys, and how it is gated."""
import pytest
from fastapi.testclient import TestClient

from crossbar_llm.api.core.api_keys import ApiAccess, TierLimits, get_api_access
from crossbar_llm.api.core.settings import EnvSettings, Settings
from crossbar_llm.api.main import app
from crossbar_llm.api.routers.dashboard_kg_keys import PROXY_SECRET_HEADER
from crossbar_llm.api.routers.kg_keys import get_settings
from crossbar_llm.api.services.api_key_store import ApiKeyStore, digest_secret

PROXY_SECRET = "proxy-secret-0123456789abcdef"
BASE = "/dashboard/api/kg-keys"
PURPOSE = "Drug-target lookups for the BioAgents benchmark."


def _settings(*, app_env="production", proxy_secret=PROXY_SECRET, db_path=None):
    env = {
        "APP_ENV": app_env,
        "BROWSER_COOKIE_SECRET": "x",
        "RATE_LIMIT_IP_HASH_SECRET": "x",
        "DASHBOARD_PROXY_SECRET": proxy_secret or "",
        "KG_API_KEY_DB_PATH": str(db_path) if db_path else "",
    }
    return Settings(env_settings=EnvSettings(_env_file=None, **env))


@pytest.fixture
def store(tmp_path):
    return ApiKeyStore(tmp_path / "kg.sqlite3")


def _client(store, settings):
    access = ApiAccess(
        {}, rate_limit="100/minute", ask_rate_limit="10/minute",
        store=store, self_service=TierLimits("100/minute", 2),
    )
    app.dependency_overrides[get_api_access] = lambda: access
    app.dependency_overrides[get_settings] = lambda: settings
    return TestClient(app)


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    for dependency in (get_api_access, get_settings):
        app.dependency_overrides.pop(dependency, None)


def _issue(store, name="Ada", email="ada@example.org"):
    return store.issue(name=name, email=email, purpose=PURPOSE, ip_hash="ip")


# ------------------------------------------------------------------ the gate

@pytest.mark.parametrize("headers", [{}, {PROXY_SECRET_HEADER: "wrong"}, {PROXY_SECRET_HEADER: ""}])
def test_requests_without_the_proxy_secret_get_404(store, headers):
    client = _client(store, _settings())

    assert client.get(BASE, headers=headers).status_code == 404
    assert client.post(f"{BASE}/{_issue(store).key_id}/revoke", headers=headers).status_code == 404


def test_spoofed_login_header_alone_does_not_get_in(store):
    """The public route lets clients send X-Forwarded-User; it must not count."""
    client = _client(store, _settings())

    response = client.get(BASE, headers={"X-Forwarded-User": "admin@example.org"})

    assert response.status_code == 404


def test_without_a_configured_secret_the_view_is_off_in_production(store):
    client = _client(store, _settings(proxy_secret=None))

    assert client.get(BASE, headers={PROXY_SECRET_HEADER: PROXY_SECRET}).status_code == 404


def test_without_a_configured_secret_the_view_is_open_in_development(store):
    client = _client(store, _settings(app_env="development", proxy_secret=None))

    assert client.get(BASE).status_code == 200


def test_a_configured_secret_is_enforced_in_development_too(store):
    client = _client(store, _settings(app_env="development"))

    assert client.get(BASE).status_code == 404


# ------------------------------------------------------------------- the view

def test_lists_requests_newest_first_with_details_but_no_secrets(store):
    first = _issue(store, name="Ada", email="ada@example.org")
    second = _issue(store, name="Grace", email="grace@example.org")
    store.revoke(first.key_id)
    client = _client(store, _settings())

    response = client.get(BASE, headers={PROXY_SECRET_HEADER: PROXY_SECRET})

    assert response.status_code == 200
    body = response.json()
    assert body["self_service_enabled"] is True
    assert (body["total_count"], body["active_count"]) == (2, 1)
    assert [key["key_id"] for key in body["keys"]] == [second.key_id, first.key_id]
    assert body["keys"][0] | {"created_at": None} == {
        "key_id": second.key_id, "name": "Grace", "email": "grace@example.org",
        "purpose": PURPOSE, "created_at": None, "revoked_at": None, "active": True,
    }
    assert body["keys"][1]["active"] is False and body["keys"][1]["revoked_at"]
    assert first.api_key not in response.text and second.api_key not in response.text


def test_can_hide_revoked_keys(store):
    store.revoke(_issue(store).key_id)
    _issue(store, email="b@example.org")
    client = _client(store, _settings())

    body = client.get(BASE, params={"include_revoked": False},
                      headers={PROXY_SECRET_HEADER: PROXY_SECRET}).json()

    assert [key["active"] for key in body["keys"]] == [True]


def test_revoke_from_the_dashboard_disables_the_key(store):
    issued = _issue(store)
    client = _client(store, _settings())
    headers = {PROXY_SECRET_HEADER: PROXY_SECRET, "X-Forwarded-User": "op@example.org"}

    first = client.post(f"{BASE}/{issued.key_id}/revoke", headers=headers)
    again = client.post(f"{BASE}/{issued.key_id}/revoke", headers=headers)

    assert first.status_code == 200 and first.json() == {"key_id": issued.key_id, "revoked": True}
    assert again.status_code == 404
    assert store.find_active(digest_secret(issued.api_key)) is None


@pytest.mark.parametrize("key_id", ["nothex000000", "abc", "0123456789abcdef"])
def test_revoke_rejects_malformed_ids(store, key_id):
    client = _client(store, _settings())

    response = client.post(f"{BASE}/{key_id}/revoke", headers={PROXY_SECRET_HEADER: PROXY_SECRET})

    assert response.status_code == 422


def test_shows_stored_keys_after_self_service_is_switched_off(store):
    issued = _issue(store)
    access = ApiAccess({}, rate_limit="100/minute", ask_rate_limit="10/minute")
    app.dependency_overrides[get_api_access] = lambda: access
    app.dependency_overrides[get_settings] = lambda: _settings(db_path=store.path)
    client = TestClient(app)

    body = client.get(BASE, headers={PROXY_SECRET_HEADER: PROXY_SECRET}).json()

    assert body["self_service_enabled"] is False
    assert [key["key_id"] for key in body["keys"]] == [issued.key_id]
