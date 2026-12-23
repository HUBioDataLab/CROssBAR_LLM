"""The dashboard's Overview and Logs data, read back from the chat records."""
import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from crossbar_llm.api.core.settings import EnvSettings, Settings
from crossbar_llm.api.main import app
from crossbar_llm.api.routers.dashboard_kg_keys import PROXY_SECRET_HEADER
from crossbar_llm.api.routers.kg_keys import get_settings
from crossbar_llm.api.services import query_log_stats as stats
from crossbar_llm.api.services.query_log import QueryLog

PROXY_SECRET = "proxy-secret-0123456789abcdef"
HEADERS = {PROXY_SECRET_HEADER: PROXY_SECRET}
NOW = datetime.now(UTC)


def _record(request_id, *, hours_ago=1, status="completed", model="gpt-4o-mini",
            provider="openai", duration=1200.0, tokens=100, question=None,
            search_type="db_search", cypher="MATCH (g:Gene) RETURN g"):
    moment = NOW - timedelta(hours=hours_ago)
    return {
        "request_id": request_id,
        "timestamp": moment.isoformat().replace("+00:00", "Z"),
        "status": status,
        "model_name": model,
        "provider": provider,
        "search_type": search_type,
        "question": question or f"Question {request_id}",
        "total_duration_ms": duration,
        "generated_query": cypher,
        "final_query": cypher,
        "token_usage": {"total_tokens": tokens},
        "llm_calls": [],
        "steps": [],
        "error": "boom" if status == "failed" else None,
        "error_type": "RuntimeError" if status == "failed" else None,
    }


def _write(directory, records):
    directory.mkdir(parents=True, exist_ok=True)
    by_day = {}
    for record in records:
        day = record["timestamp"][:10]
        by_day.setdefault(day, []).append(json.dumps(record))
    for day, lines in by_day.items():
        (directory / f"query_log_{day}.jsonl").write_text("\n".join(lines) + "\n")


@pytest.fixture
def log_dir(tmp_path):
    return tmp_path / "queries"


@pytest.fixture
def client(log_dir):
    env = {
        "APP_ENV": "production",
        "BROWSER_COOKIE_SECRET": "x",
        "RATE_LIMIT_IP_HASH_SECRET": "x",
        "DASHBOARD_PROXY_SECRET": PROXY_SECRET,
        "QUERY_LOG_DIR": str(log_dir),
    }
    settings = Settings(env_settings=EnvSettings(_env_file=None, **env))
    app.dependency_overrides[get_settings] = lambda: settings
    yield TestClient(app)
    app.dependency_overrides.pop(get_settings, None)


# ------------------------------------------------------------------ the gate

@pytest.mark.parametrize("path", [
    "/dashboard/api/stats", "/dashboard/api/stats/timeline", "/dashboard/api/filters",
    "/dashboard/api/logs", "/dashboard/api/logs/abc",
])
def test_every_route_is_hidden_without_the_proxy_secret(client, path):
    assert client.get(path).status_code == 404
    assert client.get(path, headers={PROXY_SECRET_HEADER: "wrong"}).status_code == 404


def test_an_empty_log_gives_zeroes_not_errors(client):
    body = client.get("/dashboard/api/stats", headers=HEADERS).json()

    assert body["total_queries"] == 0
    assert body["success_rate"] == 0
    assert body["avg_duration_ms"] == 0
    assert body["recent_errors"] == []
    assert client.get("/dashboard/api/logs", headers=HEADERS).json()["items"] == []


# ------------------------------------------------------------------ overview

def test_stats_cover_only_the_requested_period(client, log_dir):
    _write(log_dir, [
        _record("a", hours_ago=2, duration=1000, tokens=50),
        _record("b", hours_ago=3, status="failed", duration=3000, tokens=150, model="gpt-5"),
        _record("old", hours_ago=24 * 40),
    ])

    body = client.get("/dashboard/api/stats?days=30", headers=HEADERS).json()

    assert body["total_queries"] == 2
    assert body["completed"] == 1
    assert body["failed"] == 1
    assert body["success_rate"] == 50.0
    assert body["avg_duration_ms"] == 2000.0
    assert body["total_tokens"] == 200
    assert {item["model"] for item in body["model_distribution"]} == {"gpt-4o-mini", "gpt-5"}
    assert [error["request_id"] for error in body["recent_errors"]] == ["b"]
    assert body["period_days"] == 30


def test_timeline_buckets_carry_a_utc_offset_and_include_empty_ones(client, log_dir):
    _write(log_dir, [_record("a", hours_ago=0), _record("b", hours_ago=0, status="failed")])

    buckets = client.get(
        "/dashboard/api/stats/timeline?days=2&granularity=day", headers=HEADERS
    ).json()

    assert len(buckets) >= 2
    assert all(bucket["time"].endswith("Z") for bucket in buckets)
    assert buckets[-1]["total"] == 2
    assert buckets[-1]["failed"] == 1
    assert sum(bucket["total"] for bucket in buckets) == 2


def test_timeline_by_hour_spans_the_whole_window():
    entries = [_record("a", hours_ago=5)]
    cutoff = NOW - timedelta(days=1)

    buckets = stats.timeline(entries, cutoff=cutoff, now=NOW, granularity="hour")

    assert 24 <= len(buckets) <= 25
    assert sum(bucket["total"] for bucket in buckets) == 1


def test_filters_list_the_values_seen(client, log_dir):
    _write(log_dir, [
        _record("a"), _record("b", status="failed", model="gpt-5", provider="anthropic",
                              search_type="resume"),
    ])

    body = client.get("/dashboard/api/filters", headers=HEADERS).json()

    assert body == {
        "search_types": ["db_search", "resume"],
        "statuses": ["completed", "failed"],
        "models": ["gpt-4o-mini", "gpt-5"],
        "providers": ["anthropic", "openai"],
    }


# ------------------------------------------------------------------ logs

def test_logs_are_newest_first_and_paged(client, log_dir):
    _write(log_dir, [_record(str(index), hours_ago=index) for index in range(1, 8)])

    first = client.get("/dashboard/api/logs?limit=3", headers=HEADERS).json()
    last = client.get("/dashboard/api/logs?limit=3&page=3", headers=HEADERS).json()

    assert [item["request_id"] for item in first["items"]] == ["1", "2", "3"]
    assert first["total"] == 7
    assert first["pages"] == 3
    assert [item["request_id"] for item in last["items"]] == ["7"]


def test_logs_filter_and_search(client, log_dir):
    _write(log_dir, [
        _record("a", question="EGFR in lung cancer"),
        _record("b", status="failed", question="BRCA1 variants"),
        _record("c", model="gpt-5", question="EGFR inhibitors"),
    ])

    def ids(query):
        body = client.get(f"/dashboard/api/logs?{query}", headers=HEADERS).json()
        return sorted(item["request_id"] for item in body["items"])

    assert ids("search=egfr") == ["a", "c"]
    assert ids("status=failed") == ["b"]
    assert ids("model=gpt-5") == ["c"]
    assert ids("provider=OPENAI") == ["a", "b", "c"]
    assert ids("search=egfr&model=gpt-4o-mini") == ["a"]


def test_logs_filter_by_utc_day(client, log_dir):
    _write(log_dir, [_record("today", hours_ago=0), _record("earlier", hours_ago=24 * 5)])
    today = NOW.date().isoformat()

    body = client.get(f"/dashboard/api/logs?date_from={today}&date_to={today}", headers=HEADERS)

    assert [item["request_id"] for item in body.json()["items"]] == ["today"]


def test_sorting_puts_records_without_the_field_last(client, log_dir):
    _write(log_dir, [
        _record("slow", duration=5000), _record("fast", duration=10),
        _record("unknown", duration=None),
    ])

    def order(direction):
        body = client.get(
            f"/dashboard/api/logs?sort_by=total_duration_ms&sort_order={direction}",
            headers=HEADERS,
        ).json()
        return [item["request_id"] for item in body["items"]]

    assert order("asc") == ["fast", "slow", "unknown"]
    assert order("desc") == ["slow", "fast", "unknown"]


def test_invalid_listing_parameters_are_422(client):
    for query in ("sort_by=error", "limit=1000", "page=0", "date_from=yesterday"):
        assert client.get(f"/dashboard/api/logs?{query}", headers=HEADERS).status_code == 422


def test_log_detail_by_id(client, log_dir):
    _write(log_dir, [_record("4f1c-uuid")])

    found = client.get("/dashboard/api/logs/4f1c-uuid", headers=HEADERS)
    missing = client.get("/dashboard/api/logs/nope", headers=HEADERS)

    assert found.status_code == 200
    assert found.json()["question"] == "Question 4f1c-uuid"
    assert missing.status_code == 404


def test_broken_lines_are_skipped(log_dir):
    _write(log_dir, [_record("good")])
    path = next(log_dir.iterdir())
    path.write_text(path.read_text() + "{not json\n" + '{"no_id": 1}\n' + "\n")

    assert [entry["request_id"] for entry in QueryLog(log_dir).entries()] == ["good"]


def test_a_lone_surrogate_in_user_text_is_written_not_raised(log_dir):
    record = _record("odd", question="a\ud800b")

    QueryLog(log_dir).write(record)

    [entry] = QueryLog(log_dir).entries()
    assert entry["request_id"] == "odd"
