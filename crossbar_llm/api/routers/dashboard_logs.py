"""Data for the dashboard's Overview and Logs pages, read from the chat records.

Gated exactly like the API keys page: only requests carrying the proxy's
shared secret get in, everything else sees a 404.
"""
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status

from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.routers.dashboard_kg_keys import require_dashboard_operator
from crossbar_llm.api.routers.kg_keys import get_settings
from crossbar_llm.api.services import query_log_stats as stats
from crossbar_llm.api.services.query_log import QueryLog

router = APIRouter(
    prefix="/dashboard/api",
    tags=["dashboard"],
    include_in_schema=False,
    dependencies=[Depends(require_dashboard_operator)],
)

MAX_DAYS = 365
MAX_PAGE_SIZE = 200
REQUEST_ID_PATTERN = r"^[A-Za-z0-9_.:-]{1,128}$"


def get_query_log(settings: Settings = Depends(get_settings)) -> QueryLog:
    return QueryLog(settings.query_log_directory)


def _window(days: int) -> tuple[datetime, datetime]:
    now = datetime.now(UTC)
    return now - timedelta(days=days), now


def _recent(log: QueryLog, cutoff: datetime) -> list[dict[str, Any]]:
    return stats.since(log.entries(since=cutoff.date()), cutoff)


@router.get("/stats")
def get_stats(
    days: int = Query(default=30, ge=1, le=MAX_DAYS),
    log: QueryLog = Depends(get_query_log),
) -> dict[str, Any]:
    cutoff, _ = _window(days)
    return stats.summary(_recent(log, cutoff), days)


@router.get("/stats/timeline")
def get_timeline(
    days: int = Query(default=7, ge=1, le=MAX_DAYS),
    granularity: Literal["hour", "day"] = Query(default="hour"),
    log: QueryLog = Depends(get_query_log),
) -> list[dict[str, Any]]:
    cutoff, now = _window(days)
    return stats.timeline(_recent(log, cutoff), cutoff=cutoff, now=now, granularity=granularity)


@router.get("/filters")
def get_filters(log: QueryLog = Depends(get_query_log)) -> dict[str, list[str]]:
    return stats.filter_options(list(log.entries()))


@router.get("/logs")
def get_logs(
    page: int = Query(default=1, ge=1),
    limit: int = Query(default=50, ge=1, le=MAX_PAGE_SIZE),
    search: str | None = Query(default=None, max_length=500),
    status_filter: str | None = Query(default=None, alias="status", max_length=64),
    model: str | None = Query(default=None, max_length=200),
    provider: str | None = Query(default=None, max_length=100),
    search_type: str | None = Query(default=None, max_length=64),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    sort_by: stats.SortField = Query(default="timestamp"),
    sort_order: Literal["asc", "desc"] = Query(default="desc"),
    log: QueryLog = Depends(get_query_log),
) -> dict[str, Any]:
    query = stats.LogQuery(
        page=page,
        limit=limit,
        search=search or None,
        status=status_filter or None,
        model=model or None,
        provider=provider or None,
        search_type=search_type or None,
        date_from=date_from,
        date_to=date_to,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return stats.page_of(list(log.entries(since=date_from)), query)


@router.get("/logs/{request_id}")
def get_log(
    request_id: str = Path(pattern=REQUEST_ID_PATTERN),
    log: QueryLog = Depends(get_query_log),
) -> dict[str, Any]:
    for entry in log.entries():
        if entry.get("request_id") == request_id:
            return entry
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Log entry not found.")
