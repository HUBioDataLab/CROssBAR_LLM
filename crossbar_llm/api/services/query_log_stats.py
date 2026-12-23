"""Summaries, timelines and paged listings over chat records, for the dashboard.

Pure functions over the records `QueryLog.entries()` yields, so they are easy
to test without files. Timestamps are compared as UTC datetimes, never as
strings, and every bucket time is sent with an explicit `Z`.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal

Granularity = Literal["hour", "day"]
SortField = Literal[
    "timestamp", "question", "model_name", "search_type", "status", "total_duration_ms"
]
RECENT_ERRORS = 5
SEARCHABLE_FIELDS = ("question", "request_id", "generated_query", "final_query")
FILTER_FIELDS = {
    "search_types": "search_type",
    "statuses": "status",
    "models": "model_name",
    "providers": "provider",
}


def entry_time(entry: dict[str, Any]) -> datetime | None:
    raw = entry.get("timestamp")
    if not isinstance(raw, str):
        return None
    try:
        moment = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _tokens(entry: dict[str, Any]) -> int:
    usage = entry.get("token_usage")
    if isinstance(usage, dict) and usage.get("total_tokens") is not None:
        return int(usage["total_tokens"] or 0)
    total = 0
    for call in entry.get("llm_calls") or []:
        call_usage = call.get("token_usage") if isinstance(call, dict) else None
        if isinstance(call_usage, dict):
            total += int(call_usage.get("total_tokens", 0) or 0)
    return total


def since(entries: Iterable[dict[str, Any]], cutoff: datetime) -> list[dict[str, Any]]:
    kept = []
    for entry in entries:
        moment = entry_time(entry)
        if moment is not None and moment >= cutoff:
            kept.append(entry)
    return kept


# ------------------------------------------------------------------ overview


def _error_summary(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "request_id": entry.get("request_id"),
        "question": entry.get("question"),
        "error": entry.get("error"),
        "error_type": entry.get("error_type"),
        "model_name": entry.get("model_name"),
        "timestamp": entry.get("timestamp"),
    }


def summary(entries: list[dict[str, Any]], days: int) -> dict[str, Any]:
    total = len(entries)
    statuses = Counter(entry.get("status") for entry in entries)
    durations = [
        entry["total_duration_ms"]
        for entry in entries
        if isinstance(entry.get("total_duration_ms"), (int, float))
    ]
    models = Counter(entry.get("model_name") or "unknown" for entry in entries)
    failed = [entry for entry in entries if entry.get("status") == "failed"]
    failed.sort(key=lambda entry: entry_time(entry) or datetime.min.replace(tzinfo=UTC))
    return {
        "total_queries": total,
        "completed": statuses["completed"],
        "failed": statuses["failed"],
        "success_rate": round(statuses["completed"] / total * 100, 1) if total else 0,
        "avg_duration_ms": round(sum(durations) / len(durations), 1) if durations else 0,
        "total_tokens": sum(_tokens(entry) for entry in entries),
        "model_distribution": [
            {"model": model, "count": count} for model, count in models.most_common()
        ],
        "recent_errors": [_error_summary(entry) for entry in reversed(failed[-RECENT_ERRORS:])],
        "period_days": days,
    }


def _bucket_start(moment: datetime, granularity: Granularity) -> datetime:
    moment = moment.astimezone(UTC)
    if granularity == "day":
        return datetime.combine(moment.date(), time(), tzinfo=UTC)
    return moment.replace(minute=0, second=0, microsecond=0)


def timeline(
    entries: list[dict[str, Any]],
    *,
    cutoff: datetime,
    now: datetime,
    granularity: Granularity,
) -> list[dict[str, Any]]:
    """Counts per hour or day from `cutoff` to `now`, empty buckets included."""
    step = timedelta(days=1) if granularity == "day" else timedelta(hours=1)
    buckets: dict[datetime, dict[str, Any]] = {}
    cursor = _bucket_start(cutoff, granularity)
    while cursor <= now:
        buckets[cursor] = {"total": 0, "completed": 0, "failed": 0, "tokens": 0, "durations": []}
        cursor += step

    for entry in entries:
        moment = entry_time(entry)
        bucket = buckets.get(_bucket_start(moment, granularity)) if moment else None
        if bucket is None:
            continue
        bucket["total"] += 1
        if entry.get("status") in ("completed", "failed"):
            bucket[entry["status"]] += 1
        bucket["tokens"] += _tokens(entry)
        if isinstance(entry.get("total_duration_ms"), (int, float)):
            bucket["durations"].append(entry["total_duration_ms"])

    return [
        {
            "time": _iso(start),
            "total": bucket["total"],
            "completed": bucket["completed"],
            "failed": bucket["failed"],
            "tokens": bucket["tokens"],
            "avg_duration_ms": (
                round(sum(bucket["durations"]) / len(bucket["durations"]), 1)
                if bucket["durations"] else 0
            ),
        }
        for start, bucket in buckets.items()
    ]


def filter_options(entries: list[dict[str, Any]]) -> dict[str, list[str]]:
    return {
        name: sorted({str(entry[field]) for entry in entries if entry.get(field)})
        for name, field in FILTER_FIELDS.items()
    }


# ------------------------------------------------------------------ listing


@dataclass(frozen=True)
class LogQuery:
    page: int = 1
    limit: int = 50
    search: str | None = None
    status: str | None = None
    model: str | None = None
    provider: str | None = None
    search_type: str | None = None
    date_from: date | None = None
    date_to: date | None = None
    sort_by: SortField = "timestamp"
    sort_order: Literal["asc", "desc"] = "desc"


def _matches(entry: dict[str, Any], query: LogQuery) -> bool:
    if query.status and entry.get("status") != query.status:
        return False
    if query.model and entry.get("model_name") != query.model:
        return False
    if query.provider and (entry.get("provider") or "").lower() != query.provider.lower():
        return False
    if query.search_type and entry.get("search_type") != query.search_type:
        return False
    if query.date_from or query.date_to:
        moment = entry_time(entry)
        if moment is None:
            return False
        day = moment.date()
        if (query.date_from and day < query.date_from) or (query.date_to and day > query.date_to):
            return False
    if query.search:
        needle = query.search.lower()
        return any(needle in str(entry.get(field) or "").lower() for field in SEARCHABLE_FIELDS)
    return True


def _sorted(entries: list[dict[str, Any]], field: SortField, descending: bool) -> list[dict[str, Any]]:
    """Sort on one field; records without it always go last."""
    if field == "timestamp":
        value_of = entry_time
    elif field == "total_duration_ms":
        def value_of(entry):
            value = entry.get(field)
            return value if isinstance(value, (int, float)) else None
    else:
        def value_of(entry):
            value = entry.get(field)
            return str(value).lower() if value not in (None, "") else None
    present = [entry for entry in entries if value_of(entry) is not None]
    missing = [entry for entry in entries if value_of(entry) is None]
    return sorted(present, key=value_of, reverse=descending) + missing


def page_of(entries: list[dict[str, Any]], query: LogQuery) -> dict[str, Any]:
    matched = _sorted(
        [entry for entry in entries if _matches(entry, query)],
        query.sort_by,
        descending=query.sort_order == "desc",
    )
    total = len(matched)
    start = (query.page - 1) * query.limit
    return {
        "items": matched[start:start + query.limit],
        "total": total,
        "page": query.page,
        "limit": query.limit,
        "pages": max(1, -(-total // query.limit)),
    }


__all__ = [
    "LogQuery",
    "entry_time",
    "filter_options",
    "page_of",
    "since",
    "summary",
    "timeline",
]
