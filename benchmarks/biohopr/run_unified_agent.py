"""Run BioHopR through KG, Paperclip, and PubTator3 entity sources.

Unlike the conversational unified agent, this benchmark runner does not ask a
fourth model to synthesize an answer.  It keeps the source outputs auditable,
extracts answer entities from each source, and merges those entity lists.

Example:
    uv run python -u -m benchmarks.biohopr.run_unified_agent \
        --dataset disease_protein_drug_49 --n 3 \
        --model gpt-5.4-mini --provider openai \
        --output-dir benchmarks/biohopr/benchmark_results/unified_agent
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, cast
from uuid import uuid4
from zoneinfo import ZoneInfo

from langchain_core.prompts import (
    ChatPromptTemplate,
    HumanMessagePromptTemplate,
    SystemMessagePromptTemplate,
)
from langgraph.checkpoint.memory import MemorySaver
from pydantic import BaseModel, Field

from benchmarks.bioasq.llm_judge_metrics import overlap_score
from crossbar_llm.agent_tools.callback_handler import UsageMetricsCallback
from crossbar_llm.agent_tools.config import (
    LLMConfig,
    ModelsConfig,
    Neo4jConfig,
    ReasoningConfig,
)
from crossbar_llm.agent_tools.cypher_agent import CypherAgent, CypherAgentState
from crossbar_llm.agent_tools.llm_factory import LLMFactory
from crossbar_llm.paperclip_tools.adapter import PaperclipAdapter
from crossbar_llm.paperclip_tools.agent import build_graph as build_paperclip_graph
from crossbar_llm.paperclip_tools.llm import build_chat_model as build_paperclip_model
from crossbar_llm.paperclip_tools.schemas import PaperclipState
from crossbar_llm.paperclip_tools.usage import (
    ainvoke_with_usage_capture as invoke_paperclip,
)
from crossbar_llm.pubtator3_tools.agent import build_graph as build_pubtator3_graph
from crossbar_llm.pubtator3_tools.llm import build_chat_model as build_pubtator3_model
from crossbar_llm.pubtator3_tools.schemas import PubTator3State
from crossbar_llm.pubtator3_tools.usage import (
    ainvoke_with_usage_capture as invoke_pubtator3,
)


logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")

BENCH_DIR = Path(__file__).parent / "benchmark_questions"
RELATION_PATHS = (
    "disease_protein_drug",
    "drug_protein_disease",
    "protein_disease_drug",
)
DATASETS: dict[str, dict[str, Any]] = {
    f"{relation_path}_{seed}": {
        "path": BENCH_DIR / f"{relation_path}_{seed}.json",
        "question_field": "hop2_question_multi",
        "reference_field": "answer",
        "target_field": "target_type",
    }
    for relation_path in RELATION_PATHS
    for seed in range(48, 51)
}

EXTRACTOR_MODEL = "minimax/minimax-m3.1-flash"
EXTRACTOR_PROVIDER = "openrouter"
QUESTION_TIMEZONE = ZoneInfo("Europe/Istanbul")
SOURCE_ORDER = ("knowledge_graph", "paperclip", "pubtator3")
KG_QUESTION_INSTRUCTION = (
    "Only return requested entity's name. Also put 'CYPHER runtime=parallel' "
    "at first line of the cypher query. Do not use any aggregation functions "
    "or aggregation-based rewrites. Specifically avoid collect(), WITH "
    "collect(...), count(), sum(), avg(), min(), max(), and list-building "
    "followed by UNWIND. Deduplicate only with RETURN DISTINCT."
)
TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read",
    "cache_write",
    "reasoning",
)

EXTRACTOR_SYSTEM_PROMPT = """You extract answer entities from a biomedical answer.

Return only entity names of the requested target type that the answer explicitly
presents as answers to the question.

Rules:
- Extract the target entities, not intermediate entities used to connect the
  question to the answer.
- Treat this as extraction, not fact-checking. Include a named target entity
  that the answer offers as a possible, experimental, indirect, off-label, or
  otherwise caveated answer. Exclude it only when the answer explicitly says
  it is unrelated or not an answer to the question.
- Enforce the requested semantic type even if the answer describes an entity
  imprecisely. For target type "drug", include named medicines, compounds,
  biologic drugs, or named therapeutic products; do not return genes, proteins,
  receptors, pathways, cells, or an unnamed treatment class. For target type
  "disease", include named diseases, disorders, syndromes, or clinical
  conditions; do not return genes, proteins, drugs, or pathways.
- Exclude explanations, citations, identifiers, evidence sentences, and entities
  mentioned only as background, examples, comparisons, or uncertainty.
- Preserve the entity spelling used in the answer.
- Put each distinct entity in its own list item.
- Do not infer entities that are not explicitly stated in the answer.
- If the answer supplies no target entity, return an empty list.
"""

EXTRACTOR_HUMAN_PROMPT = """Question: {question}
Requested target type: {target_type}

Agent answer:
{generated_answer}
"""


class ExtractedEntities(BaseModel):
    """Structured result returned by the literature entity extractor."""

    entities: list[str] = Field(
        default_factory=list,
        description=(
            "Distinct entity names of the requested target type that the agent "
            "answer explicitly gives as answers to the question."
        ),
    )


@dataclass
class RunnerResources:
    kg_agent: CypherAgent
    kg_graph: Any
    kg_usage: UsageMetricsCallback
    paperclip_graph: Any
    paperclip_adapter: PaperclipAdapter
    pubtator3_graph: Any
    extractor_chain: Any

    async def aclose(self) -> None:
        await self.paperclip_adapter.aclose()
        self.kg_agent.neo4j_client.close_driver()


def _existing_directory(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_dir():
        raise argparse.ArgumentTypeError(
            f"output path is not an existing directory: {path}"
        )
    return path


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def _positive_float(value: str) -> float:
    parsed = float(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("value must be greater than zero")
    return parsed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the BioHopR benchmark through the three entity sources."
    )
    parser.add_argument("--dataset", choices=[*DATASETS, "all"], default="all")
    parser.add_argument("--n", type=_positive_int, default=None)
    parser.add_argument("--output-dir", type=_existing_directory, required=True)
    parser.add_argument("--pacing", type=float, default=3.0)
    parser.add_argument("--model", default="gpt-5.4-mini")
    parser.add_argument(
        "--provider", default=None, help="Inferred from --model when omitted."
    )
    parser.add_argument("--reasoning", action="store_true")
    parser.add_argument(
        "--reasoning-effort", choices=("low", "medium", "high"), default="medium"
    )
    parser.add_argument(
        "--mode", choices=("abstracts", "full_text"), default="abstracts"
    )
    parser.add_argument("--max-documents", type=_positive_int, default=10)
    parser.add_argument(
        "--extractor-timeout", type=_positive_float, default=180.0, metavar="SECONDS"
    )
    parser.add_argument("--extractor-reasoning", action="store_true")
    parser.add_argument(
        "--extractor-reasoning-effort",
        choices=("low", "medium", "high"),
        default="medium",
    )
    return parser.parse_args()


def _resolved_provider(model: str, provider: str | None) -> str:
    return provider or ModelsConfig().get_provider_by_model(model)


def _require_paperclip_api_key() -> None:
    if not os.environ.get("PAPERCLIP_API_KEY", "").strip():
        raise RuntimeError(
            "PAPERCLIP_API_KEY is not set. Export it before running the unified "
            "benchmark so Paperclip failures cannot be mistaken for empty answers."
        )


def _reasoning(enabled: bool, effort: str) -> ReasoningConfig:
    return ReasoningConfig(enabled=enabled, effort=effort if enabled else None)


def _build_resources(args: argparse.Namespace) -> RunnerResources:
    agent_reasoning = _reasoning(args.reasoning, args.reasoning_effort)

    kg_usage = UsageMetricsCallback(session_id="biohopr-unified:knowledge_graph")
    kg_agent = CypherAgent(
        llm_config=LLMConfig(
            model=args.model,
            provider=args.provider,
            callbacks=[kg_usage],
            reasoning=agent_reasoning,
            temperature=0.0,
        ),
        neo4j_config=Neo4jConfig(),
        benchmark_mode=True,
        disable_limit=True,
    )
    kg_graph = kg_agent.build_graph(checkpointer=MemorySaver())

    paperclip_model = build_paperclip_model(
        model=args.model,
        provider=args.provider,
        reasoning=agent_reasoning,
    )
    paperclip_adapter = PaperclipAdapter()
    paperclip_graph = build_paperclip_graph(
        chat_model=paperclip_model,
        adapter=paperclip_adapter,
        max_documents=args.max_documents,
        abstracts_only=args.mode == "abstracts",
        use_map=args.mode == "full_text",
        use_filter=False,
    )

    pubtator3_model = build_pubtator3_model(
        model=args.model,
        provider=args.provider,
        reasoning=agent_reasoning,
    )
    pubtator3_graph = build_pubtator3_graph(
        chat_model=pubtator3_model,
        max_documents=args.max_documents,
        abstracts_only=args.mode == "abstracts",
    )

    extractor_factory = LLMFactory(
        LLMConfig(
            model=EXTRACTOR_MODEL,
            provider=EXTRACTOR_PROVIDER,
            temperature=0.0,
            timeout=args.extractor_timeout,
            reasoning=_reasoning(
                args.extractor_reasoning, args.extractor_reasoning_effort
            ),
        )
    )
    extractor_model = extractor_factory.get_base_model()
    structured_extractor = extractor_factory.get_with_structured_output_model(
        model=extractor_model,
        schema=ExtractedEntities,
        include_raw=False,
    )
    extractor_prompt = ChatPromptTemplate.from_messages(
        [
            SystemMessagePromptTemplate.from_template(EXTRACTOR_SYSTEM_PROMPT),
            HumanMessagePromptTemplate.from_template(EXTRACTOR_HUMAN_PROMPT),
        ]
    )

    return RunnerResources(
        kg_agent=kg_agent,
        kg_graph=kg_graph,
        kg_usage=kg_usage,
        paperclip_graph=paperclip_graph,
        paperclip_adapter=paperclip_adapter,
        pubtator3_graph=pubtator3_graph,
        extractor_chain=extractor_prompt | structured_extractor,
    )


def _initial_kg_state(question: str) -> CypherAgentState:
    return cast(
        CypherAgentState,
        {
            "question": question,
            "cypher_mode": "db_search",
            "vector_index": None,
            "embedding": None,
            "current_cypher": "",
            "retry_count": 0,
            "recent_questions": [],
            "is_ok": False,
            "cypher_attempts": [],
            "execution_result": None,
            "final_answer": None,
            "nodes": [],
            "node_properties": [],
            "edges": [],
            "edge_properties": [],
            "web_search_result": None,
            "execution_mode": "generate_and_run",
        },
    )


def _normalize_reference(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        result: list[str] = []
        for item in value:
            result.extend(_normalize_reference(item))
        return result
    return [str(value)]


def _entity_key(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    return " ".join(normalized.split()).casefold()


def _deduplicate_entities(values: Iterable[Any]) -> list[str]:
    entities: list[str] = []
    seen: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            continue
        display = " ".join(unicodedata.normalize("NFKC", value).split())
        key = _entity_key(display)
        if not key or key in seen:
            continue
        seen.add(key)
        entities.append(display)
    return entities


def _flatten_entity_values(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from _flatten_entity_values(item)


def _is_target_name_column(column: Any, target_type: str) -> bool:
    if not isinstance(column, str):
        return False
    parts = [part for part in re.split(r"[\s._:]+", column.casefold()) if part]
    return len(parts) >= 2 and parts[-1] == "name" and target_type.casefold() in parts[:-1]


def _is_name_column(column: Any) -> bool:
    if not isinstance(column, str):
        return False
    parts = [part for part in re.split(r"[\s._:]+", column.casefold()) if part]
    return bool(parts) and parts[-1] == "name"


def extract_kg_entities(
    execution_result: Any,
    target_type: str,
    *,
    allow_single_name_fallback: bool = False,
) -> tuple[list[str], str | None, list[str]]:
    """Extract only target-specific ``*.name`` fields from raw KG rows."""
    if execution_result is None:
        return [], None, []
    if not isinstance(execution_result, list):
        return (
            [],
            f"Expected execution_result to be a list, got {type(execution_result).__name__}",
            [],
        )

    columns: list[str] = []
    rows: list[dict[Any, Any]] = []
    malformed_rows: list[int] = []
    for index, row in enumerate(execution_result):
        if not isinstance(row, dict):
            malformed_rows.append(index)
            continue
        rows.append(row)
        for column, value in row.items():
            column_name = str(column)
            if column_name not in columns:
                columns.append(column_name)

    target_columns = [
        column for column in columns if _is_target_name_column(column, target_type)
    ]
    name_columns = [column for column in columns if _is_name_column(column)]
    selected_columns = target_columns
    if (
        not selected_columns
        and allow_single_name_fallback
        and len(name_columns) == 1
    ):
        # Generated Cypher commonly aliases nodes as ``sm`` or ``d``. The KG
        # instruction requires the query to return only the requested entity's
        # name, so one unambiguous *.name column is safe to consume.
        selected_columns = name_columns

    values: list[str] = []
    for row in rows:
        for column, value in row.items():
            if str(column) in selected_columns:
                values.extend(_flatten_entity_values(value))

    if malformed_rows:
        return (
            _deduplicate_entities(values),
            f"Non-object execution rows at indexes: {malformed_rows}",
            columns,
        )
    if execution_result and not selected_columns:
        expected = f"{target_type}.name"
        detail = (
            "multiple ambiguous name columns were returned"
            if len(name_columns) > 1
            else "no name column was returned"
        )
        return (
            [],
            f"Successful query returned {detail}; expected {expected!r}",
            columns,
        )
    return _deduplicate_entities(values), None, columns


def combine_entities(
    source_entities: dict[str, list[str]],
) -> tuple[list[str], dict[str, list[str]]]:
    combined: list[str] = []
    display_by_key: dict[str, str] = {}
    sources_by_key: dict[str, list[str]] = {}

    for source in SOURCE_ORDER:
        for entity in _deduplicate_entities(source_entities.get(source, [])):
            key = _entity_key(entity)
            if key not in display_by_key:
                display_by_key[key] = entity
                sources_by_key[key] = []
                combined.append(entity)
            if source not in sources_by_key[key]:
                sources_by_key[key].append(source)

    provenance = {
        display_by_key[_entity_key(entity)]: sources_by_key[_entity_key(entity)]
        for entity in combined
    }
    return combined, provenance


def _zero_usage() -> dict[str, int]:
    return {field: 0 for field in TOKEN_FIELDS}


def _callback_usage(summary: dict[str, Any] | None) -> dict[str, int]:
    totals = (summary or {}).get("aggregated_usage", {}).get("totals", {})
    return {
        "input_tokens": int(totals.get("input_tokens", 0) or 0),
        "output_tokens": int(totals.get("output_tokens", 0) or 0),
        "total_tokens": int(totals.get("total_tokens", 0) or 0),
        "cache_read": int(totals.get("cache_read", 0) or 0),
        "cache_write": int(totals.get("cache_write", 0) or 0),
        "reasoning": int(totals.get("reasoning", 0) or 0),
    }


def _literature_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    usage = usage or {}
    return {
        "input_tokens": int(usage.get("input_tokens", 0) or 0),
        "output_tokens": int(usage.get("output_tokens", 0) or 0),
        "total_tokens": int(usage.get("total_tokens", 0) or 0),
        "cache_read": int(usage.get("cache_read_tokens", 0) or 0),
        "cache_write": 0,
        "reasoning": int(usage.get("reasoning_tokens", 0) or 0),
    }


def _sum_usage(usages: Iterable[dict[str, int] | None]) -> dict[str, int]:
    total = _zero_usage()
    for usage in usages:
        for field in TOKEN_FIELDS:
            total[field] += int((usage or {}).get(field, 0) or 0)
    return total


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


async def _run_knowledge_graph(
    resources: RunnerResources,
    *,
    question: str,
    target_type: str,
    question_key: str,
) -> dict[str, Any]:
    started = time.perf_counter()
    resources.kg_usage.reset()
    state: dict[str, Any] = {}
    error: str | None = None
    try:
        kg_question = f"{question}\n\n{KG_QUESTION_INSTRUCTION}"
        state = await resources.kg_graph.ainvoke(
            _initial_kg_state(kg_question),
            config={"configurable": {"thread_id": question_key}},
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    raw_result = state.get("execution_result")
    attempts = list(state.get("cypher_attempts") or [])
    if error is None and not state.get("is_ok"):
        error = next(
            (
                str(attempt.get("execution_error"))
                for attempt in reversed(attempts)
                if attempt.get("execution_error")
            ),
            "Knowledge Graph agent did not produce a successful execution result.",
        )
    entities, extraction_error, columns = extract_kg_entities(
        raw_result,
        target_type,
        allow_single_name_fallback=True,
    )
    usage_summary = resources.kg_usage.get_summary()
    return {
        "status": "completed" if state.get("is_ok") else "failed",
        "error": error,
        "entity_extraction_error": extraction_error,
        "entities": entities,
        "question_instruction": KG_QUESTION_INSTRUCTION,
        "current_cypher": state.get("current_cypher"),
        "execution_columns": columns,
        "execution_result": _json_safe(raw_result),
        "retry_count": int(state.get("retry_count", 0) or 0),
        "cypher_attempts": _json_safe(attempts),
        "no_valid_schema_path": bool(state.get("no_valid_schema_path", False)),
        "web_search_used": bool(state.get("web_search_used", False)),
        "usage": _callback_usage(usage_summary),
        "usage_detail": _json_safe(usage_summary),
        "elapsed_s": round(time.perf_counter() - started, 3),
    }


async def _run_paperclip(resources: RunnerResources, question: str) -> dict[str, Any]:
    started = time.perf_counter()
    raw_state: dict[str, Any] = {}
    raw_usage: dict[str, Any] = {}
    error: str | None = None
    try:
        raw_state, raw_usage = await invoke_paperclip(
            resources.paperclip_graph, {"question": question, "warnings": []}
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    state = cast(PaperclipState, raw_state)
    warnings = list(state.get("warnings") or [])
    search_failure = next(
        (
            warning
            for warning in warnings
            if str(warning).strip().casefold().startswith("search failed")
        ),
        None,
    )
    if error is None and search_failure:
        error = str(search_failure).strip()
    documents = state.get("documents") or []
    return {
        "status": "completed" if state.get("final_answer") and not error else "failed",
        "error": error,
        "generated": state.get("final_answer") or "",
        "router": {
            "question_type": state.get("question_type"),
            "rationale": state.get("rationale"),
            "source": state.get("source"),
            "search_query": state.get("search_query"),
            "analogical_query": state.get("analogical_query"),
            "map_question": state.get("map_question"),
            "year": state.get("year"),
            "full_text": bool(state.get("full_text")),
            "sections": state.get("sections"),
        },
        "search": {
            "queries_used": list(state.get("queries_used") or []),
            "search_id": state.get("search_id"),
            "n_hits": len(state.get("hits") or []),
            "n_citations": len(state.get("citations") or []),
        },
        "documents": {
            "n_documents": len(documents),
            "n_with_body": sum(bool(document.body) for document in documents),
            "n_abstract_only": sum(not document.body for document in documents),
        },
        "sql": {
            "query": state.get("sql_query"),
            "columns": list(state.get("sql_columns") or []),
            "n_rows": len(state.get("sql_rows") or []),
            "error": state.get("sql_error"),
        },
        "evaluate": {
            "depth_sufficient": state.get("depth_sufficient"),
            "depth_missing": state.get("depth_missing"),
            "depth_skip_reason": state.get("depth_skip_reason"),
            "refinement_attempted": bool(state.get("refinement_attempted")),
        },
        "warnings": warnings,
        "usage": _literature_usage(raw_usage),
        "usage_detail": _json_safe(raw_usage),
        "elapsed_s": round(time.perf_counter() - started, 3),
    }


async def _run_pubtator3(resources: RunnerResources, question: str) -> dict[str, Any]:
    started = time.perf_counter()
    raw_state: dict[str, Any] = {}
    raw_usage: dict[str, Any] = {}
    error: str | None = None
    try:
        raw_state, raw_usage = await invoke_pubtator3(
            resources.pubtator3_graph, {"question": question, "warnings": []}
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    state = cast(PubTator3State, raw_state)
    passages = state.get("passages") or []
    section_counts: dict[str, int] = {}
    for passage in passages:
        section_counts[passage.section] = section_counts.get(passage.section, 0) + 1

    return {
        "status": "completed" if state.get("final_answer") and not error else "failed",
        "error": error,
        "generated": state.get("final_answer") or "",
        "router": {
            "question_type": state.get("question_type"),
            "rationale": state.get("rationale"),
            "mentions": [
                {
                    "text": mention.text,
                    "type": mention.suggested_type,
                    "role": mention.role,
                }
                for mention in (state.get("mentions") or [])
            ],
            "relation": state.get("relation"),
            "e2_type": state.get("e2_type"),
            "keyword_query": state.get("keyword_query"),
            "full_text": bool(state.get("full_text")),
            "sections": state.get("sections"),
        },
        "resolve": {
            "resolved": {
                key: candidate.accession
                for key, candidate in (state.get("resolved") or {}).items()
            },
            "unresolved": list(state.get("unresolved") or []),
        },
        "partner_discovery": {
            "n_partners": len(state.get("partners") or []),
        },
        "search": {
            "queries_used": list(state.get("queries_used") or []),
            "n_pmids": len(state.get("pmids") or []),
            "total_articles": state.get("total_articles", 0),
        },
        "export": {
            "n_documents": len(state.get("documents") or []),
            "n_passages": len(passages),
            "n_relations": len(state.get("document_relations") or []),
            "section_breakdown": dict(sorted(section_counts.items())),
        },
        "evaluate": {
            "depth_sufficient": state.get("depth_sufficient"),
            "depth_missing": state.get("depth_missing"),
            "depth_skip_reason": state.get("depth_skip_reason"),
            "refinement_attempted": bool(state.get("refinement_attempted")),
        },
        "warnings": list(state.get("warnings") or []),
        "usage": _literature_usage(raw_usage),
        "usage_detail": _json_safe(raw_usage),
        "elapsed_s": round(time.perf_counter() - started, 3),
    }


async def extract_literature_entities(
    extractor_chain: Any,
    *,
    question: str,
    target_type: str,
    generated_answer: str,
    source: str,
    timeout: float,
) -> dict[str, Any]:
    started = time.perf_counter()
    if not generated_answer.strip():
        return {
            "status": "skipped",
            "entities": [],
            "error": None,
            "usage": _zero_usage(),
            "usage_detail": None,
            "elapsed_s": 0.0,
        }

    callback = UsageMetricsCallback(
        session_id=f"biohopr-unified:{source}:extract:{uuid4().hex}",
        strict=False,
    )
    error: str | None = None
    entities: list[str] = []
    try:
        extracted = await asyncio.wait_for(
            extractor_chain.ainvoke(
                {
                    "question": question,
                    "target_type": target_type,
                    "generated_answer": generated_answer,
                },
                config={
                    "callbacks": [callback],
                    "metadata": {"node_name": f"{source}.extract_entities"},
                },
            ),
            timeout=timeout,
        )
        if not isinstance(extracted, ExtractedEntities):
            raise TypeError(
                "Structured extractor returned "
                f"{type(extracted).__name__}, expected ExtractedEntities"
            )
        entities = _deduplicate_entities(extracted.entities)
    except TimeoutError:
        error = f"Entity extraction timed out after {timeout:g} seconds"
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    usage_summary = callback.get_summary()
    return {
        "status": "failed" if error else "completed",
        "entities": entities,
        "error": error,
        "usage": _callback_usage(usage_summary),
        "usage_detail": _json_safe(usage_summary),
        "elapsed_s": round(time.perf_counter() - started, 3),
    }


async def _run_one(
    resources: RunnerResources,
    *,
    args: argparse.Namespace,
    dataset_name: str,
    question_index: int,
    question: str,
    target_type: str,
    reference: list[str],
) -> dict[str, Any]:
    started = time.perf_counter()
    question_key = f"{dataset_name}:{question_index}:{uuid4().hex}"

    kg_result, paperclip_result, pubtator3_result = await asyncio.gather(
        _run_knowledge_graph(
            resources,
            question=question,
            target_type=target_type,
            question_key=question_key,
        ),
        _run_paperclip(resources, question),
        _run_pubtator3(resources, question),
    )

    paperclip_extraction, pubtator3_extraction = await asyncio.gather(
        extract_literature_entities(
            resources.extractor_chain,
            question=question,
            target_type=target_type,
            generated_answer=(
                paperclip_result["generated"]
                if paperclip_result["status"] == "completed"
                else ""
            ),
            source="paperclip",
            timeout=args.extractor_timeout,
        ),
        extract_literature_entities(
            resources.extractor_chain,
            question=question,
            target_type=target_type,
            generated_answer=(
                pubtator3_result["generated"]
                if pubtator3_result["status"] == "completed"
                else ""
            ),
            source="pubtator3",
            timeout=args.extractor_timeout,
        ),
    )
    paperclip_result["extraction"] = paperclip_extraction
    paperclip_result["entities"] = paperclip_extraction["entities"]
    pubtator3_result["extraction"] = pubtator3_extraction
    pubtator3_result["entities"] = pubtator3_extraction["entities"]

    source_entities = {
        "knowledge_graph": kg_result["entities"],
        "paperclip": paperclip_result["entities"],
        "pubtator3": pubtator3_result["entities"],
    }
    source_entities = {
        source: _deduplicate_entities(source_entities.get(source, []))
        for source in SOURCE_ORDER
    }
    combined_entities, entity_provenance = combine_entities(source_entities)
    overlap = overlap_score("\n".join(combined_entities), reference, kind="list")

    source_usage = {
        "knowledge_graph": kg_result["usage"],
        "paperclip": paperclip_result["usage"],
        "pubtator3": pubtator3_result["usage"],
    }
    extraction_usage = {
        "paperclip": paperclip_extraction["usage"],
        "pubtator3": pubtator3_extraction["usage"],
    }
    errors = {
        "knowledge_graph": kg_result["error"],
        "knowledge_graph_entity_extraction": kg_result["entity_extraction_error"],
        "paperclip": paperclip_result["error"],
        "paperclip_entity_extraction": paperclip_extraction["error"],
        "pubtator3": pubtator3_result["error"],
        "pubtator3_entity_extraction": pubtator3_extraction["error"],
    }
    errors = {key: value for key, value in errors.items() if value}

    return {
        "timestamp": datetime.now(QUESTION_TIMEZONE).isoformat(),
        "question_index": question_index,
        "question": question,
        "target_type": target_type,
        "reference": reference,
        "status": "completed" if combined_entities else "failed",
        "errors": errors,
        "knowledge_graph": kg_result,
        "paperclip": paperclip_result,
        "pubtator3": pubtator3_result,
        "combined_entities": combined_entities,
        "entity_sources": source_entities,
        "entity_provenance": entity_provenance,
        "overlap_preview": overlap,
        "usage": {
            "sources": source_usage,
            "extraction": extraction_usage,
            "totals": _sum_usage(
                [*source_usage.values(), *extraction_usage.values()]
            ),
        },
        "elapsed_s": round(time.perf_counter() - started, 3),
    }


def _aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    divisor = len(results) or 1
    source_usage_totals = {
        source: _sum_usage(
            result.get("usage", {}).get("sources", {}).get(source)
            for result in results
        )
        for source in SOURCE_ORDER
    }
    extraction_usage_totals = {
        source: _sum_usage(
            result.get("usage", {}).get("extraction", {}).get(source)
            for result in results
        )
        for source in ("paperclip", "pubtator3")
    }
    usage_totals = _sum_usage(
        result.get("usage", {}).get("totals") for result in results
    )
    elapsed = [float(result.get("elapsed_s", 0) or 0) for result in results]
    return {
        "n": len(results),
        "n_completed": sum(result.get("status") == "completed" for result in results),
        "n_with_errors": sum(bool(result.get("errors")) for result in results),
        "hit_rate": sum(
            bool(result.get("overlap_preview", {}).get("hit")) for result in results
        )
        / divisor,
        "mean_recall_preview": sum(
            float(result.get("overlap_preview", {}).get("recall", 0) or 0)
            for result in results
        )
        / divisor,
        "source_usage_totals": source_usage_totals,
        "extraction_usage_totals": extraction_usage_totals,
        "usage_totals": usage_totals,
        "total_elapsed_s": round(sum(elapsed), 3),
        "mean_elapsed_s": sum(elapsed) / len(elapsed) if elapsed else None,
        "max_elapsed_s": max(elapsed) if elapsed else None,
    }


def _build_dataset_result(
    args: argparse.Namespace,
    *,
    provider: str,
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "engine": "unified_agent",
        "agent_model": args.model,
        "agent_provider": provider,
        "reasoning": {
            "enabled": args.reasoning,
            "effort": args.reasoning_effort if args.reasoning else None,
        },
        "extractor": {
            "model": EXTRACTOR_MODEL,
            "provider": EXTRACTOR_PROVIDER,
            "timeout_s": args.extractor_timeout,
            "reasoning_enabled": args.extractor_reasoning,
            "reasoning_effort": (
                args.extractor_reasoning_effort if args.extractor_reasoning else None
            ),
        },
        "knowledge_graph": {
            "benchmark_mode": True,
            "limit_disabled": True,
        },
        "literature": {
            "mode": args.mode,
            "max_documents": args.max_documents,
            "paperclip_use_map": args.mode == "full_text",
            "paperclip_use_filter": False,
            "depth_evaluation_enabled": True,
        },
        **_aggregate(results),
        "per_question": results,
    }


def _filename_component(value: str) -> str:
    component = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return component or "unnamed"


def _output_path(
    output_dir: Path, args: argparse.Namespace, dataset_name: str
) -> Path:
    reasoning_suffix = (
        f"_reasoning_{args.reasoning_effort}" if args.reasoning else ""
    )
    return output_dir / (
        f"unified_agent_{_filename_component(dataset_name)}_"
        f"{_filename_component(args.model)}{reasoning_suffix}.json"
    )


def _write_result(path: Path, dataset_name: str, result: dict[str, Any]) -> None:
    temporary_path = path.with_suffix(f"{path.suffix}.tmp")
    temporary_path.write_text(
        json.dumps({dataset_name: _json_safe(result)}, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    temporary_path.replace(path)


def _print_question(result: dict[str, Any], total: int) -> None:
    print(
        f"[{result['question_index']}/{total}] status={result['status']} "
        f"entities={len(result['combined_entities'])} "
        f"recall_preview={result['overlap_preview']['recall']:.3f} "
        f"elapsed={result['elapsed_s']:.1f}s",
        flush=True,
    )
    if result["errors"]:
        print(f"  errors: {result['errors']}", flush=True)


async def _amain(args: argparse.Namespace) -> int:
    _require_paperclip_api_key()
    provider = _resolved_provider(args.model, args.provider)
    resources = _build_resources(args)
    datasets = list(DATASETS) if args.dataset == "all" else [args.dataset]
    try:
        for dataset_name in datasets:
            dataset = DATASETS[dataset_name]
            items = json.loads(dataset["path"].read_text(encoding="utf-8"))
            if args.n is not None:
                items = items[: args.n]

            print(
                f"\n=== unified_agent BioHopR: {dataset_name} "
                f"({len(items)} questions, {args.mode}) ===",
                flush=True,
            )
            results: list[dict[str, Any]] = []
            output_path = _output_path(args.output_dir, args, dataset_name)
            for index, item in enumerate(items, start=1):
                if index > 1 and args.pacing > 0:
                    await asyncio.sleep(args.pacing)
                question = str(item[dataset["question_field"]])
                reference = _normalize_reference(item[dataset["reference_field"]])
                target_type = str(item[dataset["target_field"]]).strip().casefold()
                print(f"\n[{index}/{len(items)}] Q: {question}", flush=True)
                result = await _run_one(
                    resources,
                    args=args,
                    dataset_name=dataset_name,
                    question_index=index,
                    question=question,
                    target_type=target_type,
                    reference=reference,
                )
                results.append(result)
                _write_result(
                    output_path,
                    dataset_name,
                    _build_dataset_result(args, provider=provider, results=results),
                )
                _print_question(result, len(items))

            summary = _build_dataset_result(args, provider=provider, results=results)
            _write_result(output_path, dataset_name, summary)
            print(
                f"\nWrote {summary['n_completed']}/{summary['n']} completed "
                f"questions to {output_path}",
                flush=True,
            )
    finally:
        await resources.aclose()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_amain(parse_args())))


if __name__ == "__main__":
    main()
