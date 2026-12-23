"""One JSON line per chat request, for the operator dashboard.

Records go to `query_log_YYYY-MM-DD.jsonl` (UTC day) in the configured
directory. Writing never fails a request: a disk problem is logged and the
record is dropped.

Privacy: the record keeps the question, the answer and a short result sample,
but never the client's IP, the raw browser cookie or a user-supplied API key.
The browser is identified only by a one-way hash.
"""
from __future__ import annotations

import json
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Any

from fastapi import HTTPException

from crossbar_llm.agent_tools.logging_config import get_logger
from crossbar_llm.api.schemas.requests import ModelConfigRequest
from crossbar_llm.api.schemas.responses import ChatResponse, PendingResumeResponse
from crossbar_llm.api.services import orchestration_results as results
from crossbar_llm.api.services.orchestration_results import RequestRun

logger = get_logger(__name__)

FILE_PREFIX = "query_log_"
FILE_SUFFIX = ".jsonl"
RESUME_SEARCH_TYPE = "resume"
RESULT_SAMPLE_ROWS = 3
RESULT_SAMPLE_CHARS = 2000
ERROR_MESSAGE_CHARS = 2000

STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_PENDING = "pending"
STATUS_CANCELLED = "cancelled"

Response = ChatResponse | PendingResumeResponse


def client_hash(browser_id: str) -> str:
    """A stable, non-reversible id for one browser."""
    return "anon_" + sha256(browser_id.encode("utf-8")).hexdigest()[:16]


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


@dataclass
class QueryTrace:
    """What one request has collected so far; turned into a record at the end."""

    session_id: str
    browser_id: str
    search_type: str
    payload: ModelConfigRequest
    question: str | None = None
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_clock: float = field(default_factory=monotonic)
    run: RequestRun | None = None


# ------------------------------------------------------------------ records


def _status(response: Response | None, error: BaseException | None) -> str:
    if error is not None:
        return STATUS_FAILED if isinstance(error, Exception) else STATUS_CANCELLED
    if response is None or response.status == "awaiting_human_review":
        return STATUS_PENDING
    return STATUS_COMPLETED if response.status == "completed" else STATUS_FAILED


def _error_fields(error: BaseException | None, response: Response | None) -> dict[str, Any]:
    if error is None:
        if isinstance(response, ChatResponse) and response.status == "failed":
            return {"error": response.final_answer, "error_type": "no_answer"}
        return {"error": None, "error_type": None}
    if isinstance(error, HTTPException):
        message, kind = str(error.detail), f"http_{error.status_code}"
    elif isinstance(error, Exception):
        message, kind = str(error), type(error).__name__
    else:
        message, kind = "The client disconnected before the answer was ready.", "cancelled"
    return {"error": message[:ERROR_MESSAGE_CHARS], "error_type": kind}


def _steps(response: Response | None) -> list[dict[str, Any]]:
    orchestration = getattr(response, "orchestration", None)
    if orchestration is None:
        return []
    routing = orchestration.routing
    steps = [{
        "step_name": "routing",
        "status": "completed",
        "details": {
            "strategy": routing.strategy,
            "selected": [agent.value for agent in routing.selected],
            "skipped": {agent.value: reason for agent, reason in routing.skipped.items()},
            "standalone_question": routing.standalone_question,
        },
    }]
    for agent_id, agent in orchestration.agents.items():
        duration = agent.duration_seconds
        steps.append({
            "step_name": f"agent:{agent_id.value}",
            "status": agent.status,
            "duration_ms": round(duration * 1000, 1) if duration is not None else None,
            "error": "; ".join(agent.warnings) or None,
            "details": {"citations": len(agent.citations), "answered": bool(agent.answer)},
        })
    return steps


def _llm_calls(trace: QueryTrace) -> tuple[list[dict[str, Any]], dict[str, int]]:
    if trace.run is None:
        return [], {}
    usage = results.total_usage(trace.run)
    calls = [
        {
            "call_type": node,
            "model_name": record.get("model") or trace.payload.model,
            "provider": trace.payload.provider,
            "call_count": record.get("call_count", 0),
            "token_usage": {
                key: record.get(key, 0) or 0
                for key in ("input_tokens", "output_tokens", "total_tokens")
            },
        }
        for node, record in (usage.get("per_node_usage") or {}).items()
    ]
    totals = (usage.get("aggregated_usage") or {}).get("totals") or {}
    return calls, {key: int(totals.get(key, 0) or 0)
                   for key in ("input_tokens", "output_tokens", "total_tokens")}


def _result_sample(rows: list[Any]) -> list[Any]:
    """The first few rows; one shortened string instead when they are large."""
    sample = rows[:RESULT_SAMPLE_ROWS]
    text = json.dumps(sample, default=str, ensure_ascii=False)
    if len(text) <= RESULT_SAMPLE_CHARS:
        return json.loads(text)
    return [text[:RESULT_SAMPLE_CHARS] + "…"]


def _answer_fields(response: Response | None, top_k: int | None) -> dict[str, Any]:
    cypher = getattr(response, "generated_cypher", None)
    fields: dict[str, Any] = {
        "generated_query": cypher,
        "final_query": cypher,
        "neo4j_execution": None,
        "natural_language_response": None,
        "follow_up_questions": [],
        "warnings": [],
    }
    if isinstance(response, ChatResponse):
        rows = response.execution_result
        if rows is not None:
            fields["neo4j_execution"] = {
                "connection_status": "connected",
                "result_count": len(rows),
                "result_sample": _result_sample(rows),
                "top_k": top_k,
                "query": cypher,
            }
        fields["natural_language_response"] = response.final_answer
        fields["follow_up_questions"] = list(response.follow_up_questions)
    orchestration = getattr(response, "orchestration", None)
    if orchestration is not None:
        fields["warnings"] = list(orchestration.warnings)
    return fields


def _vector_index(payload: ModelConfigRequest) -> str | None:
    try:
        return getattr(payload, "vector_index", None)
    except Exception:  # An unmapped category; the request reports that itself.
        return None


def build_record(
    trace: QueryTrace,
    response: Response | None,
    error: BaseException | None,
) -> dict[str, Any]:
    payload = trace.payload
    ended_at = trace.started_at + timedelta(seconds=monotonic() - trace.started_clock)
    llm_calls, tokens = _llm_calls(trace)
    top_k = getattr(payload, "top_k", None)
    question = getattr(response, "question", None) or trace.question
    return {
        "request_id": trace.request_id,
        "timestamp": _iso(trace.started_at),
        "start_time": _iso(trace.started_at),
        "end_time": _iso(ended_at),
        "total_duration_ms": round((ended_at - trace.started_at).total_seconds() * 1000, 1),
        "session_id": trace.session_id,
        "client_id": client_hash(trace.browser_id),
        "search_type": trace.search_type,
        "status": _status(response, error),
        "question": question,
        "provider": payload.provider,
        "model_name": payload.model,
        "top_k": top_k,
        "vector_index": _vector_index(payload),
        "execution_mode": getattr(payload, "execution_mode", None),
        "review_action": getattr(payload, "action", None),
        "agents_enabled": [agent.value for agent in payload.agents.enabled()],
        "steps": _steps(response),
        "llm_calls": llm_calls,
        "token_usage": tokens,
        **_answer_fields(response, top_k),
        **_error_fields(error, response),
    }


# ------------------------------------------------------------------ storage


def _file_day(path: Path) -> date | None:
    stem = path.name.removeprefix(FILE_PREFIX).removesuffix(FILE_SUFFIX)
    try:
        return date.fromisoformat(stem)
    except ValueError:
        return None


class QueryLog:
    """Append-only daily JSONL files; read back whole for the dashboard."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._lock = threading.Lock()

    def _path_for(self, day: date) -> Path:
        return self.directory / f"{FILE_PREFIX}{day.isoformat()}{FILE_SUFFIX}"

    def write(self, record: dict[str, Any]) -> None:
        """Append to the file of the UTC day the request started on."""
        line = json.dumps(record, default=str, ensure_ascii=False)
        try:
            day = datetime.fromisoformat(record["timestamp"]).astimezone(UTC).date()
        except (KeyError, TypeError, ValueError):
            day = datetime.now(UTC).date()
        try:
            with self._lock:
                self.directory.mkdir(parents=True, exist_ok=True)
                # A lone surrogate in user text must not make the write raise.
                with self._path_for(day).open(
                    "a", encoding="utf-8", errors="replace"
                ) as handle:
                    handle.write(line + "\n")
        except (OSError, ValueError) as exc:
            logger.warning(
                "query_log_write_failed",
                event_type="query_log_write_failed",
                error=str(exc),
                request_id=record.get("request_id"),
            )

    def record(
        self, trace: QueryTrace, response: Response | None, error: BaseException | None
    ) -> None:
        try:
            record = build_record(trace, response, error)
        except Exception as exc:  # A logging bug must never fail the request.
            logger.warning(
                "query_log_build_failed",
                event_type="query_log_build_failed",
                error=repr(exc),
                request_id=trace.request_id,
            )
            return
        self.write(record)

    def _files(self, since: date | None) -> list[Path]:
        if not self.directory.is_dir():
            return []
        files = []
        for path in self.directory.glob(f"{FILE_PREFIX}*{FILE_SUFFIX}"):
            day = _file_day(path)
            if day is not None and (since is None or day >= since):
                files.append(path)
        return sorted(files)

    def entries(self, since: date | None = None) -> Iterator[dict[str, Any]]:
        """Every readable record in files from `since` (UTC day) on, oldest first."""
        for path in self._files(since):
            try:
                with path.open(encoding="utf-8") as handle:
                    for line in handle:
                        entry = _parse(line)
                        if entry is not None:
                            yield entry
            except OSError as exc:
                logger.warning(
                    "query_log_read_failed",
                    event_type="query_log_read_failed",
                    error=str(exc),
                    file=path.name,
                )


def _parse(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line:
        return None
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(entry, dict) or not entry.get("request_id"):
        return None
    for key in ("steps", "llm_calls"):
        if not isinstance(entry.get(key), list):
            entry[key] = []
    return entry


__all__ = [
    "QueryLog",
    "QueryTrace",
    "build_record",
    "client_hash",
]
