"""Evaluate BioHopR results and write hierarchical Excel summaries.

The group summary keeps BioHopR subsets separate and gives every model equal
weight after averaging that model's available reasoning configurations.
"""
from __future__ import annotations

import argparse
import gc
import json
import math
import os
import re
import statistics
import time
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

os.environ.setdefault("HF_HOME", "/media/ubuntu/8TB/bunyamin/hgface_cache")

import pandas as pd
import torch
import torch.nn.functional as F
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from thefuzz import fuzz, process, utils as fuzz_utils
from transformers import AutoModel, AutoTokenizer


RESULTS_DIR = Path("/media/ubuntu/8TB/bunyamin/langchain_agent_crossbar/crossbar_llm_github/benchmarks/biohopr/benchmark_results")
QUESTIONS_DIR = Path("/media/ubuntu/8TB/bunyamin/langchain_agent_crossbar/crossbar_llm_github/benchmarks/biohopr/benchmark_questions")
DEFAULT_OUTPUT_NAME = "biohopr_evaluation_summary.xlsx"
EXPECTED_QUESTIONS = 50
EMBEDDING_MODEL = "FremyCompany/BioLORD-2023-C"
EMBEDDING_THRESHOLD = 0.9
EMBEDDING_BATCH_SIZE = 512
EMBEDDING_PROGRESS_INTERVAL_SECONDS = 5.0
ERROR_RATE_WARNING_THRESHOLD = 0.25
STRING_SIMILARITY_THRESHOLD = 90
SHORT_REFERENCE_LENGTH = 5
SUPPORTED_AGENTS = {
    "base_llm",
    "paperclip_agent",
    "pubtator3_agent",
    "unified_agent",
    "cypher_agent",
    "spoke_kg_rag",
}
SUBSETS = "disease_protein_drug|drug_protein_disease|protein_disease_drug"
RESULT_FILE_PATTERN = re.compile(
    rf"^(?P<engine>base_llm|paperclip|pubtator3|unified_agent|cypher|spoke_kg_rag)_"
    rf"(?P<subset>{SUBSETS})_"
    r"(?P<seed>\d+)_(?P<configuration>.+)\.json$"
)
REASONING_SUFFIX_PATTERN = re.compile(r"_reasoning_(?P<effort>low|medium|high)$")
MODEL_ALIASES = {"claude-haiku-4.5": "claude-haiku-4-5"}
METRICS = (
    "string_recall", "embedding_recall", "input_tokens", "output_tokens",
    "reasoning_tokens", "run_error", "extraction_error", "error",
    "multiple_attempts", "attempt_count",
)

UNIFIED_SOURCES = ("knowledge_graph", "paperclip", "pubtator3")
UNIFIED_RUNTIME_ERROR_KEYS = frozenset(UNIFIED_SOURCES)
UNIFIED_EXTRACTION_ERROR_KEYS = frozenset({
    "knowledge_graph_entity_extraction",
    "paperclip_entity_extraction",
    "pubtator3_entity_extraction",
})

REASONING_COMPARISON_MODELS = (
    "deepseek-v4-flash",
    "deepseek-v4-pro",
    "gpt-5.4-mini",
    "gpt-5.4-nano",
)


@dataclass(frozen=True)
class GroupDefinition:
    name: str
    dimension: str
    models: tuple[str, ...]
    reasoning_states: tuple[str, ...]


GROUP_DEFINITIONS = (
    GroupDefinition(
        name="reasoning_medium",
        dimension="reasoning",
        models=REASONING_COMPARISON_MODELS,
        reasoning_states=("medium",),
    ),
    GroupDefinition(
        name="reasoning_off",
        dimension="reasoning",
        models=REASONING_COMPARISON_MODELS,
        reasoning_states=("off",),
    ),
    GroupDefinition(
        name="open_source",
        dimension="source",
        models=("deepseek-v4-flash", "deepseek-v4-pro", "glm-5.2"),
        reasoning_states=("off", "medium"),
    ),
    GroupDefinition(
        name="closed_source",
        dimension="source",
        models=("gpt-5.4-mini", "gpt-5.4-nano", "claude-haiku-4-5"),
        reasoning_states=("off", "medium"),
    ),
)


class ResultEvaluationError(ValueError):
    """A result cannot be evaluated safely."""


@dataclass(frozen=True)
class ResultIdentity:
    agent: str
    subset: str
    seed: int
    model: str
    reasoning_enabled: bool
    reasoning_effort: str | None
    path: Path

    @property
    def configuration(self) -> str:
        if not self.reasoning_enabled:
            return self.model
        return f"{self.model}_reasoning_{self.reasoning_effort}"


def _batches(values: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


class EmbeddingMatcher:
    """Compare every reference batch with every candidate batch."""

    def __init__(self, model_name: str, threshold: float, batch_size: int, device: str):
        self.tokenizer = AutoTokenizer.from_pretrained(model_name)
        self.model = AutoModel.from_pretrained(model_name).to(device)
        self.model.eval()
        self.threshold = threshold
        self.batch_size = batch_size
        self.device = torch.device(device)
        self._reference_cache: dict[tuple[str, ...], torch.Tensor] = {}
        self._last_progress_at = time.monotonic()

    def _token_safe_chunks(self, texts: Sequence[str]) -> list[str]:
        chunks = []
        for value in texts:
            token_ids = self.tokenizer.encode(
                value, add_special_tokens=False, verbose=False
            )
            for token_batch in _batches(token_ids, 510):
                chunks.append(
                    self.tokenizer.decode(token_batch, skip_special_tokens=True)
                )
        return chunks

    def _embed(self, texts: Sequence[str]) -> torch.Tensor:
        encoded = self.tokenizer(
            list(texts), padding=True, truncation=True, max_length=512,
            return_tensors="pt",
        )
        encoded = {key: value.to(self.device) for key, value in encoded.items()}
        with torch.inference_mode():
            output = self.model(**encoded)
        token_embeddings = output[0]
        mask = encoded["attention_mask"].unsqueeze(-1).expand(token_embeddings.size()).float()
        pooled = torch.sum(token_embeddings * mask, dim=1) / torch.clamp(
            mask.sum(dim=1), min=1e-9
        )
        return F.normalize(pooled, p=2, dim=1)

    def _reference_embeddings(self, references: Sequence[str]) -> torch.Tensor:
        key = tuple(references)
        cached = self._reference_cache.get(key)
        if cached is None:
            cached = torch.cat(
                [self._embed(batch) for batch in _batches(key, self.batch_size)],
                dim=0,
            )
            self._reference_cache[key] = cached
        return cached

    def recall(
        self, references: Sequence[str], candidates: Sequence[str], *,
        progress_label: str,
    ) -> float:
        candidates = self._token_safe_chunks(candidates)
        if not candidates:
            return 0.0
        reference_embeddings = self._reference_embeddings(references)
        hits = torch.zeros(len(references), dtype=torch.bool, device=self.device)
        total_batches = math.ceil(len(candidates) / self.batch_size)
        for batch_index, candidate_batch in enumerate(
            _batches(candidates, self.batch_size), start=1
        ):
            candidate_embeddings = self._embed(candidate_batch)
            for start in range(0, len(references), self.batch_size):
                stop = min(start + self.batch_size, len(references))
                similarities = reference_embeddings[start:stop] @ candidate_embeddings.T
                hits[start:stop] |= (similarities >= self.threshold).any(dim=1)
            now = time.monotonic()
            if now - self._last_progress_at >= EMBEDDING_PROGRESS_INTERVAL_SECONDS:
                processed = min(batch_index * self.batch_size, len(candidates))
                print(
                    "Embedding recall progress: "
                    f"{progress_label}; candidate_batch={batch_index}/{total_batches}; "
                    f"chunks={processed}/{len(candidates)}; "
                    f"matched_references={hits.sum().item()}/{len(references)}",
                    flush=True,
                )
                self._last_progress_at = now
        return float(hits.sum().item() / len(references))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Evaluate BioHopR results.")
    parser.add_argument("--results-dir", type=Path, default=RESULTS_DIR)
    parser.add_argument("--questions-dir", type=Path, default=QUESTIONS_DIR)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--expected-questions", type=int, default=EXPECTED_QUESTIONS)
    parser.add_argument("--embedding-model", default=EMBEDDING_MODEL)
    parser.add_argument("--embedding-threshold", type=float, default=EMBEDDING_THRESHOLD)
    parser.add_argument("--embedding-batch-size", type=int, default=EMBEDDING_BATCH_SIZE)
    parser.add_argument("--embedding-device", default="cpu")
    parser.add_argument("--no-embedding", action="store_true")
    return parser.parse_args()


def _normalize_model_name(model: str) -> str:
    for prefix in ("anthropic/", "deepseek/", "z-ai/", "anthropic_", "deepseek_", "z-ai_"):
        if model.startswith(prefix):
            model = model.removeprefix(prefix)
            break
    return MODEL_ALIASES.get(model, model)


def _parse_identity(path: Path, payload: dict[str, Any] | None) -> ResultIdentity:
    match = RESULT_FILE_PATTERN.fullmatch(path.name)
    if match is None:
        raise ResultEvaluationError(f"Cannot parse result filename: {path.resolve()}")
    configuration = match.group("configuration")
    suffix = REASONING_SUFFIX_PATTERN.search(configuration)
    filename_model = configuration[:suffix.start()] if suffix else configuration
    filename_effort = suffix.group("effort") if suffix else None
    run_info = payload.get("run_info") if payload else None
    reasoning = payload.get("reasoning") if payload else None
    if path.parent.name == "spoke_kg_rag":
        if not isinstance(run_info, dict):
            raise ResultEvaluationError(
                f"Invalid or missing run_info: {path.resolve()}"
            )
        run_model = run_info.get("model_id")
        run_effort = run_info.get("reasoning_effort")
        if not isinstance(run_model, str) or not run_model:
            raise ResultEvaluationError(
                f"Invalid run_info.model_id: {path.resolve()}"
            )
        if run_effort not in {"none", "low", "medium", "high"}:
            raise ResultEvaluationError(
                "Invalid run_info.reasoning_effort: "
                f"file={path.resolve()}, found={run_effort!r}."
            )
        reasoning_enabled = run_effort != "none"
        reasoning_effort = run_effort if reasoning_enabled else None
        raw_model = run_model
        if _normalize_model_name(filename_model) != _normalize_model_name(run_model):
            raise ResultEvaluationError(
                "Model in filename disagrees with run_info.model_id: "
                f"file={path.resolve()}, filename_model={filename_model!r}, "
                f"run_info.model_id={run_model!r}."
            )
        if filename_effort != reasoning_effort:
            raise ResultEvaluationError(
                "Reasoning effort in filename disagrees with run_info: "
                f"file={path.resolve()}, filename_effort={filename_effort!r}, "
                f"run_info.reasoning_effort={run_effort!r}."
            )
    elif isinstance(reasoning, dict):
        reasoning_enabled = bool(reasoning.get("enabled"))
        reasoning_effort = reasoning.get("effort") if reasoning_enabled else None
        raw_model = (
            (payload or {}).get("requested_model")
            or (payload or {}).get("agent_model")
            or filename_model
        )
    else:
        reasoning_enabled = filename_effort is not None
        reasoning_effort = filename_effort
        raw_model = (
            (payload or {}).get("requested_model")
            or (payload or {}).get("agent_model")
            or filename_model
        )
    if not isinstance(raw_model, str) or not raw_model:
        raise ResultEvaluationError(f"Invalid model identity: {path.resolve()}")
    return ResultIdentity(
        agent=path.parent.name, subset=match.group("subset"),
        seed=int(match.group("seed")), model=_normalize_model_name(raw_model),
        reasoning_enabled=reasoning_enabled, reasoning_effort=reasoning_effort,
        path=path,
    )


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ResultEvaluationError(f"Could not read {path.resolve()}: {exc}") from exc


def _load_agent_payload(path: Path) -> tuple[str, dict[str, Any]]:
    data = _read_json(path)
    if not isinstance(data, dict) or len(data) != 1:
        raise ResultEvaluationError(
            f"Invalid result root in {path.resolve()}: expected one dataset key."
        )
    dataset, payload = next(iter(data.items()))
    if not isinstance(payload, dict):
        raise ResultEvaluationError(f"Invalid dataset payload in {path.resolve()}.")
    return dataset, payload


def _load_spoke_payload(path: Path) -> tuple[dict[str, Any], list[Any]]:
    data = _read_json(path)
    if not isinstance(data, dict):
        raise ResultEvaluationError(
            f"SPOKE KG-RAG result root must be an object: {path.resolve()}"
        )
    run_info = data.get("run_info")
    results = data.get("results")
    if not isinstance(run_info, dict):
        raise ResultEvaluationError(
            f"Invalid or missing run_info: {path.resolve()}"
        )
    if not isinstance(results, list):
        raise ResultEvaluationError(
            f"Invalid or missing results list: {path.resolve()}"
        )
    return data, results


def _load_ground_truth(questions_dir: Path, identity: ResultIdentity) -> dict[str, list[str]]:
    path = questions_dir / f"{identity.subset}_{identity.seed}.json"
    data = _read_json(path)
    if not isinstance(data, list):
        raise ResultEvaluationError(f"Ground-truth root must be a list: {path.resolve()}")
    mapping = {}
    for index, entry in enumerate(data, start=1):
        if not isinstance(entry, dict):
            raise ResultEvaluationError(
                f"Ground-truth entry is not an object: file={path.resolve()}, index={index}."
            )
        question, answers = entry.get("hop2_question_multi"), entry.get("answer")
        if not isinstance(question, str) or not question:
            raise ResultEvaluationError(
                f"Invalid hop2_question_multi: file={path.resolve()}, index={index}."
            )
        if not isinstance(answers, list) or not answers or not all(
            isinstance(answer, str) and answer for answer in answers
        ):
            raise ResultEvaluationError(
                f"Invalid answer list: file={path.resolve()}, index={index}, question={question!r}."
            )
        if question in mapping:
            raise ResultEvaluationError(
                f"Duplicate ground-truth question: file={path.resolve()}, question={question!r}."
            )
        mapping[question] = answers
    return mapping


def _validate_string_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list):
        raise TypeError(f"field '{field}': expected list, found {type(value).__name__}")
    if not all(isinstance(item, str) for item in value):
        raise TypeError(f"field '{field}': every item must be a string")
    return value


def _token_totals(question: dict[str, Any], *, cypher: bool = False) -> tuple[float, float, float]:
    if cypher:
        totals = (question.get("aggregated_usage") or {}).get("totals")
        prefix, keys = "aggregated_usage.totals", ("input_tokens", "output_tokens", "reasoning")
    elif question.get("usage") is not None:
        totals = question.get("usage", {}).get("totals")
        prefix, keys = "usage.totals", ("input_tokens", "output_tokens", "reasoning")
    else:
        totals = question.get("tokens")
        prefix, keys = "tokens", ("input", "output", "reasoning")
    if not isinstance(totals, dict):
        raise TypeError(f"field '{prefix}': expected object")
    values = []
    for key in keys:
        value = totals.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise TypeError(f"field '{prefix}.{key}': expected number, found {value!r}")
        values.append(float(value))
    return values[0], values[1], values[2]


def _usage_values(usage: Any, field: str) -> tuple[float, float, float]:
    if not isinstance(usage, dict):
        raise TypeError(f"field '{field}': expected object")
    values = []
    for key in ("input_tokens", "output_tokens", "reasoning"):
        value = usage.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise TypeError(
                f"field '{field}.{key}': expected number, found {value!r}"
            )
        values.append(float(value))
    return values[0], values[1], values[2]


def _unified_token_totals(question: dict[str, Any]) -> tuple[float, float, float]:
    usage = question.get("usage")
    if not isinstance(usage, dict):
        raise TypeError("field 'usage': expected object")
    sources = usage.get("sources")
    if not isinstance(sources, dict):
        raise TypeError("field 'usage.sources': expected object")

    totals = [0.0, 0.0, 0.0]
    for source in UNIFIED_SOURCES:
        source_values = _usage_values(
            sources.get(source), f"usage.sources.{source}"
        )
        source_result = question.get(source)
        if not isinstance(source_result, dict):
            raise TypeError(f"field '{source}': expected object")
        nested_values = _usage_values(
            source_result.get("usage"), f"{source}.usage"
        )
        if source_values != nested_values:
            raise ValueError(
                f"fields 'usage.sources.{source}' and '{source}.usage' disagree: "
                f"source_usage={source_values!r}, nested_usage={nested_values!r}"
            )
        totals = [total + value for total, value in zip(totals, source_values)]
    return totals[0], totals[1], totals[2]


def _spoke_token_totals(question: dict[str, Any]) -> tuple[float, float, float]:
    values = []
    for key in ("input_tokens", "output_tokens", "reasoning_tokens"):
        value = question.get(key)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise TypeError(f"field '{key}': expected number, found {value!r}")
        values.append(float(value))
    return values[0], values[1], values[2]


def _split_spoke_candidates(candidates: Sequence[str]) -> list[str]:
    """Flatten semicolon-separated SPOKE answers and trim each part."""
    return [
        part
        for candidate in candidates
        for raw_part in candidate.split(";")
        if (part := raw_part.strip())
    ]


def _clear_cuda_cache(matcher: EmbeddingMatcher | None) -> None:
    if matcher is None or matcher.device.type != "cuda":
        return
    gc.collect()
    torch.cuda.empty_cache()


def _compact_normalized(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _token_sort_key(value: str) -> str:
    processed = fuzz_utils.full_process(
        unicodedata.normalize("NFKC", value), force_ascii=False
    )
    return " ".join(sorted(processed.split()))


def _string_recall(references: Sequence[str], candidates: Sequence[str]) -> float:
    """Calculate recall using maximum one-to-one reference/candidate matching."""
    unique_candidates = []
    seen_candidates = set()
    for candidate in candidates:
        normalized_candidate = _compact_normalized(candidate)
        if normalized_candidate and normalized_candidate not in seen_candidates:
            seen_candidates.add(normalized_candidate)
            unique_candidates.append(candidate)

    candidate_token_keys = {
        index: _token_sort_key(candidate)
        for index, candidate in enumerate(unique_candidates)
    }
    candidate_indexes_by_compact_name = {
        _compact_normalized(candidate): index
        for index, candidate in enumerate(unique_candidates)
    }
    adjacency = []
    for reference in references:
        normalized_reference = _compact_normalized(reference)
        if len(normalized_reference) <= SHORT_REFERENCE_LENGTH:
            candidate_index = candidate_indexes_by_compact_name.get(normalized_reference)
            adjacency.append([] if candidate_index is None else [candidate_index])
            continue

        # This is token_sort_ratio in bulk: preprocess and sort tokens once,
        # then use TheFuzz's optimized ratio search over those stable keys.
        matches = process.extractBests(
            _token_sort_key(reference),
            candidate_token_keys,
            processor=None,
            scorer=fuzz.ratio,
            score_cutoff=STRING_SIMILARITY_THRESHOLD,
            limit=None,
        )
        adjacency.append([candidate_index for _, _, candidate_index in matches])

    candidate_matches: dict[int, int] = {}

    def assign(reference_index: int, visited: set[int]) -> bool:
        for candidate_index in adjacency[reference_index]:
            if candidate_index in visited:
                continue
            visited.add(candidate_index)
            previous_reference = candidate_matches.get(candidate_index)
            if previous_reference is None or assign(previous_reference, visited):
                candidate_matches[candidate_index] = reference_index
                return True
        return False

    matched_count = sum(
        assign(reference_index, set()) for reference_index in range(len(references))
    )
    return matched_count / len(references)


def _agent_candidates(question: dict[str, Any], agent: str) -> list[str]:
    if agent == "base_llm":
        answer = question.get("answer")
        return [] if answer is None else _validate_string_list(answer, "answer")
    if agent in {"paperclip_agent", "pubtator3_agent"}:
        return _validate_string_list(question.get("entities"), "entities")
    if agent == "unified_agent":
        return _validate_string_list(
            question.get("combined_entities"), "combined_entities"
        )
    raise ValueError(f"unsupported entity-list agent: {agent!r}")


def _literature_errors(question: dict[str, Any]) -> tuple[int, int, str | None]:
    run_error = int(bool(question.get("error")))
    extraction = question.get("extraction")
    if not isinstance(extraction, dict):
        raise TypeError("field 'extraction': expected object")
    status = extraction.get("status")
    if status not in {"completed", "skipped", "failed"}:
        raise ValueError(
            "field 'extraction.status': expected completed, skipped, or failed; "
            f"found {status!r}"
        )
    extraction_error = int(status == "failed" or bool(extraction.get("error")))
    if status == "skipped" and question.get("entities") != []:
        raise ValueError(
            "fields 'extraction.status' and 'entities' disagree: skipped "
            "extraction must have an empty entity list"
        )
    message = None
    if extraction_error:
        message = str(extraction.get("error") or "entity extraction failed")
    return run_error, extraction_error, message


def _unified_errors(question: dict[str, Any]) -> tuple[int, int]:
    errors = question.get("errors")
    if not isinstance(errors, dict):
        raise TypeError("field 'errors': expected object")
    unknown_keys = set(errors) - (
        UNIFIED_RUNTIME_ERROR_KEYS | UNIFIED_EXTRACTION_ERROR_KEYS
    )
    if unknown_keys:
        raise ValueError(
            f"field 'errors': unknown keys {sorted(unknown_keys)!r}"
        )

    all_sources_failed = True
    for source in UNIFIED_SOURCES:
        source_result = question.get(source)
        if not isinstance(source_result, dict):
            raise TypeError(f"field '{source}': expected object")
        status = source_result.get("status")
        if status not in {"completed", "failed"}:
            raise ValueError(
                f"field '{source}.status': expected completed or failed, "
                f"found {status!r}"
            )
        all_sources_failed &= status == "failed"

    run_error = int(
        any(key in errors for key in UNIFIED_RUNTIME_ERROR_KEYS)
        or all_sources_failed
    )
    extraction_error = int(
        any(key in errors for key in UNIFIED_EXTRACTION_ERROR_KEYS)
    )
    return run_error, extraction_error


def _extract_cypher_candidates(question: dict[str, Any]) -> list[str]:
    filtered = question.get("filtered_execution_result")
    if filtered is not None:
        if not isinstance(filtered, list):
            raise TypeError("field 'filtered_execution_result': expected list or null")
        non_null_filtered = [value for value in filtered if value is not None]
        if non_null_filtered:
            return _validate_string_list(
                non_null_filtered, "filtered_execution_result"
            )
    execution = question.get("execution_result")
    if execution is None:
        return []
    if not isinstance(execution, list):
        raise TypeError("field 'execution_result': expected list or null")
    candidates = []
    for row_index, row in enumerate(execution, start=1):
        if not isinstance(row, dict):
            raise TypeError(f"field 'execution_result[{row_index}]': expected object")
        values = [value for value in row.values() if value is not None]
        if len(values) > 1:
            raise ValueError(
                f"field 'execution_result[{row_index}]': expected at most one non-null "
                f"value, found {len(values)}"
            )
        if values:
            if not isinstance(values[0], str):
                raise TypeError(
                    f"field 'execution_result[{row_index}]': returned value must be a string"
                )
            candidates.append(values[0])
    return list(dict.fromkeys(candidates))


def _location(identity: ResultIdentity, mode: str, index: int, question: str) -> str:
    return (
        f"file={identity.path.resolve()}\nagent={identity.agent}\n"
        f"subset={identity.subset}\nseed={identity.seed}\n"
        f"model={identity.configuration}\nmode={mode}\n"
        f"question_index={index}\nquestion={question!r}"
    )


def _evaluate_agent_question(
    identity: ResultIdentity, mode: str, index: int, question: Any,
    expected_references: list[str], matcher: EmbeddingMatcher | None,
) -> tuple[dict[str, Any], str | None]:
    text = question.get("question", "<missing>") if isinstance(question, dict) else "<invalid>"
    try:
        if not isinstance(question, dict):
            raise TypeError("question record must be an object")
        if not isinstance(text, str) or not text:
            raise TypeError("field 'question': expected non-empty string")
        references = _validate_string_list(question.get("reference"), "reference")
        if not references:
            raise ValueError("field 'reference': expected at least one item")
        if references != expected_references:
            raise ValueError(
                "field 'reference' disagrees with the matching benchmark question: "
                f"result_reference={references!r}, "
                f"benchmark_reference={expected_references!r}"
            )
        candidates = _agent_candidates(question, identity.agent)
        issue = None
        if identity.agent == "unified_agent":
            input_tokens, output_tokens, reasoning_tokens = (
                _unified_token_totals(question)
            )
            run_error, extraction_error = _unified_errors(question)
        else:
            input_tokens, output_tokens, reasoning_tokens = _token_totals(question)
            if identity.agent in {"paperclip_agent", "pubtator3_agent"}:
                run_error, extraction_error, issue = _literature_errors(question)
            else:
                run_error = int(bool(question.get("error")))
                extraction_error = 0
        return {
            "question": text, "reference_count": len(references),
            "candidate_count": len(candidates),
            "string_recall": _string_recall(references, candidates),
            "embedding_recall": (
                matcher.recall(
                    references,
                    candidates,
                    progress_label=(
                        f"file={identity.path.name}; mode={mode}; question={index}"
                    ),
                )
                if matcher else float("nan")
            ),
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens, "run_error": run_error,
            "extraction_error": extraction_error,
            "error": int(bool(run_error or extraction_error)),
            "multiple_attempts": 0, "attempt_count": 0,
        }, issue
    except (KeyError, TypeError, ValueError) as exc:
        raise ResultEvaluationError(
            f"Question evaluation failed:\n{_location(identity, mode, index, str(text))}\n"
            f"cause={type(exc).__name__}: {exc}"
        ) from exc


def _evaluate_cypher_question(
    identity: ResultIdentity, index: int, text: Any, question: Any,
    references: list[str], matcher: EmbeddingMatcher | None,
) -> dict[str, Any]:
    try:
        if not isinstance(text, str) or not text:
            raise TypeError("question key must be a non-empty string")
        if not isinstance(question, dict):
            raise TypeError("question result must be an object")
        candidates = _extract_cypher_candidates(question)
        attempts = question.get("cypher_attempts")
        if not isinstance(attempts, list):
            raise TypeError("field 'cypher_attempts': expected list")
        attempt_count = len(attempts)
        retry_count = question.get("retry_count")
        if not isinstance(retry_count, int) or isinstance(retry_count, bool):
            raise TypeError("field 'retry_count': expected integer")
        if attempt_count != retry_count + 1:
            raise ValueError(
                "fields 'cypher_attempts' and 'retry_count' disagree: "
                f"attempt_count={attempt_count}, retry_count={retry_count}"
            )
        input_tokens, output_tokens, reasoning_tokens = _token_totals(question, cypher=True)
        run_error = int(question.get("is_ok") is not True)
        return {
            "question": text, "reference_count": len(references),
            "candidate_count": len(candidates),
            "string_recall": _string_recall(references, candidates),
            "embedding_recall": (
                matcher.recall(
                    references,
                    candidates,
                    progress_label=f"file={identity.path.name}; question={index}",
                )
                if matcher else float("nan")
            ),
            "input_tokens": input_tokens, "output_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens, "run_error": run_error,
            "extraction_error": 0, "error": run_error,
            "multiple_attempts": int(attempt_count > 1),
            "attempt_count": attempt_count,
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise ResultEvaluationError(
            f"Question evaluation failed:\n{_location(identity, 'default', index, str(text))}\n"
            f"cause={type(exc).__name__}: {exc}"
        ) from exc


def _evaluate_spoke_question(
    identity: ResultIdentity, index: int, question: Any,
    expected_references: list[str], matcher: EmbeddingMatcher | None,
) -> dict[str, Any]:
    text = question.get("question", "<missing>") if isinstance(question, dict) else "<invalid>"
    try:
        if not isinstance(question, dict):
            raise TypeError("question record must be an object")
        if not isinstance(text, str) or not text:
            raise TypeError("field 'question': expected non-empty string")
        references = _validate_string_list(
            question.get("correct_answer"), "correct_answer"
        )
        if not references:
            raise ValueError("field 'correct_answer': expected at least one item")
        if references != expected_references:
            raise ValueError(
                "field 'correct_answer' disagrees with the matching benchmark question: "
                f"result_reference={references!r}, "
                f"benchmark_reference={expected_references!r}"
            )
        candidates = _split_spoke_candidates(
            _validate_string_list(
                question.get("model_output_list"), "model_output_list"
            )
        )
        input_tokens, output_tokens, reasoning_tokens = _spoke_token_totals(question)
        return {
            "question": text,
            "reference_count": len(references),
            "candidate_count": len(candidates),
            "string_recall": _string_recall(references, candidates),
            "embedding_recall": (
                matcher.recall(
                    references,
                    candidates,
                    progress_label=f"file={identity.path.name}; question={index}",
                )
                if matcher else float("nan")
            ),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "reasoning_tokens": reasoning_tokens,
            # A valid empty answer is an evaluation miss, not an execution error.
            "run_error": 0,
            "extraction_error": 0,
            "error": 0,
            "multiple_attempts": 0,
            "attempt_count": 0,
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise ResultEvaluationError(
            f"Question evaluation failed:\n"
            f"{_location(identity, 'default', index, str(text))}\n"
            f"cause={type(exc).__name__}: {exc}"
        ) from exc


def _mean(values: Iterable[float]) -> float:
    values = list(values)
    if not values:
        raise ResultEvaluationError("Cannot calculate a mean from zero values.")
    return statistics.fmean(values)


def _std(values: Iterable[float]) -> float:
    values = list(values)
    if any(math.isnan(value) for value in values):
        return float("nan")
    return statistics.stdev(values) if len(values) > 1 else 0.0


def _issue(**values: Any) -> dict[str, Any]:
    row = {
        "severity": "warning", "category": "", "level": "", "agent": "",
        "subset": "", "seed": "", "model": "", "mode": "", "file": "",
        "question_index": "", "question": "", "message": "",
    }
    row.update(values)
    return row


def _question_groups(payload: dict[str, Any], path: Path) -> dict[str, list[Any]]:
    if isinstance(payload.get("per_question"), list):
        return {"default": payload["per_question"]}
    per_mode = payload.get("per_mode")
    if not isinstance(per_mode, dict) or not per_mode:
        raise ResultEvaluationError(f"Expected per_question or per_mode in {path.resolve()}")
    groups = {}
    for mode, mode_payload in per_mode.items():
        questions = mode_payload.get("per_question") if isinstance(mode_payload, dict) else None
        if not isinstance(questions, list):
            raise ResultEvaluationError(
                f"Invalid per_question: file={path.resolve()}, mode={mode!r}"
            )
        groups[str(mode)] = questions
    return groups


def _question_row(
    identity: ResultIdentity, mode: str, index: int, evaluation: dict[str, Any]
) -> dict[str, Any]:
    return {
        "agent": identity.agent, "subset": identity.subset, "seed": identity.seed,
        "model": identity.model, "reasoning_enabled": identity.reasoning_enabled,
        "reasoning_effort": identity.reasoning_effort or "",
        "configuration": identity.configuration, "mode": mode,
        "file": identity.path.name, "question_index": index, **evaluation,
    }


def _file_row(
    identity: ResultIdentity, mode: str, rows: list[dict[str, Any]]
) -> dict[str, Any]:
    result = {
        "agent": identity.agent, "subset": identity.subset, "seed": identity.seed,
        "model": identity.model, "reasoning_enabled": identity.reasoning_enabled,
        "reasoning_effort": identity.reasoning_effort or "",
        "configuration": identity.configuration, "mode": mode,
        "file": identity.path.name, "question_count": len(rows),
    }
    for metric in METRICS:
        result[f"{metric}_mean"] = _mean(row[metric] for row in rows)
    return result


def evaluate_files(
    results_dir: Path, questions_dir: Path, expected_questions: int,
    matcher: EmbeddingMatcher | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    question_rows, file_rows, issues = [], [], []
    paths = sorted(
        path for agent in SUPPORTED_AGENTS if (results_dir / agent).is_dir()
        for path in (results_dir / agent).glob("*.json")
    )
    if matcher is not None:
        print(f"Embedding recall evaluation: {len(paths)} result files.", flush=True)
    for path_index, path in enumerate(paths, start=1):
        if matcher is not None:
            print(
                f"[embedding file {path_index}/{len(paths)}] {path.parent.name}/{path.name}",
                flush=True,
            )
        if path.parent.name == "cypher_agent":
            data = _read_json(path)
            if not isinstance(data, dict):
                raise ResultEvaluationError(
                    f"Cypher result root must be an object: {path.resolve()}"
                )
            identity, groups = _parse_identity(path, None), {"default": data}
        elif path.parent.name == "spoke_kg_rag":
            payload, records = _load_spoke_payload(path)
            identity = _parse_identity(path, payload)
            groups = {"default": records}
        else:
            dataset, payload = _load_agent_payload(path)
            identity = _parse_identity(path, payload)
            expected_dataset = f"{identity.subset}_{identity.seed}"
            if dataset != expected_dataset:
                raise ResultEvaluationError(
                    f"Dataset key disagrees with filename: file={path.resolve()}, "
                    f"expected={expected_dataset!r}, found={dataset!r}."
                )
            if identity.agent == "unified_agent":
                literature = payload.get("literature")
                if not isinstance(literature, dict):
                    raise ResultEvaluationError(
                        f"Invalid literature configuration: {path.resolve()}"
                    )
                mode = literature.get("mode")
                records = payload.get("per_question")
                if not isinstance(mode, str) or not mode:
                    raise ResultEvaluationError(
                        f"Invalid literature.mode: {path.resolve()}"
                    )
                if not isinstance(records, list):
                    raise ResultEvaluationError(
                        f"Invalid per_question: {path.resolve()}"
                    )
                groups = {mode: records}
            else:
                groups = _question_groups(payload, path)
        ground_truth = _load_ground_truth(questions_dir, identity)
        for mode, records in groups.items():
            count = len(records)
            if count < expected_questions:
                issues.append(_issue(
                    category="incomplete_file", level="file", agent=identity.agent,
                    subset=identity.subset, seed=identity.seed,
                    model=identity.configuration, mode=mode, file=path.name,
                    message=(
                        f"Excluded as still running: expected {expected_questions} "
                        f"questions, found {count}."
                    ),
                ))
                continue
            if count > expected_questions:
                raise ResultEvaluationError(
                    f"Too many questions: file={path.resolve()}, mode={mode}, "
                    f"expected={expected_questions}, found={count}."
                )
            evaluated = []
            if identity.agent == "cypher_agent":
                for index, (text, record) in enumerate(records.items(), start=1):
                    references = ground_truth.get(text)
                    if references is None:
                        raise ResultEvaluationError(
                            "Ground truth question not found:\n"
                            f"{_location(identity, mode, index, str(text))}"
                        )
                    result = _evaluate_cypher_question(
                        identity, index, text, record, references, matcher
                    )
                    evaluated.append(_question_row(identity, mode, index, result))
            elif identity.agent == "spoke_kg_rag":
                for index, record in enumerate(records, start=1):
                    text = record.get("question") if isinstance(record, dict) else None
                    references = ground_truth.get(text)
                    if references is None:
                        raise ResultEvaluationError(
                            "Ground truth question not found:\n"
                            f"{_location(identity, mode, index, str(text))}"
                        )
                    result = _evaluate_spoke_question(
                        identity, index, record, references, matcher
                    )
                    evaluated.append(_question_row(identity, mode, index, result))
            else:
                for index, record in enumerate(records, start=1):
                    text = record.get("question") if isinstance(record, dict) else None
                    references = ground_truth.get(text)
                    if references is None:
                        raise ResultEvaluationError(
                            "Ground truth question not found:\n"
                            f"{_location(identity, mode, index, str(text))}"
                        )
                    result, message = _evaluate_agent_question(
                        identity, mode, index, record, references, matcher
                    )
                    evaluated.append(_question_row(identity, mode, index, result))
                    if message:
                        issues.append(_issue(
                            severity="error",
                            category="entity_extraction_failed",
                            level="question", agent=identity.agent,
                            subset=identity.subset, seed=identity.seed,
                            model=identity.configuration, mode=mode, file=path.name,
                            question_index=index, question=result["question"],
                            message=message,
                        ))
            question_rows.extend(evaluated)
            summary = _file_row(identity, mode, evaluated)
            file_rows.append(summary)
            if summary["error_mean"] > ERROR_RATE_WARNING_THRESHOLD:
                issues.append(_issue(
                    severity="error", category="high_error_rate", level="file",
                    agent=identity.agent, subset=identity.subset, seed=identity.seed,
                    model=identity.configuration, mode=mode, file=path.name,
                    message=(
                        f"Error rate {summary['error_mean']:.2%} exceeds "
                        f"{ERROR_RATE_WARNING_THRESHOLD:.0%}."
                    ),
                ))
        _clear_cuda_cache(matcher)
    return question_rows, file_rows, issues


def _group_rows(
    rows: list[dict[str, Any]], keys: tuple[str, ...]
) -> dict[tuple[Any, ...], list[dict[str, Any]]]:
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[tuple(row[key] for key in keys)].append(row)
    return groups


def build_subset_model_summary(file_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = (
        "agent", "subset", "model", "reasoning_enabled", "reasoning_effort",
        "configuration", "mode",
    )
    results = []
    for key, rows in _group_rows(file_rows, keys).items():
        result = dict(zip(keys, key))
        seeds = sorted(row["seed"] for row in rows)
        if len(seeds) != len(set(seeds)):
            raise ResultEvaluationError(
                f"Duplicate seed files for group={result}, files={[r['file'] for r in rows]}."
            )
        result.update(
            seed_count=len(seeds), seeds=", ".join(map(str, seeds)), file_count=len(rows)
        )
        for metric in METRICS:
            values = [row[f"{metric}_mean"] for row in rows]
            result[f"{metric}_mean"], result[f"{metric}_std"] = _mean(values), _std(values)
        results.append(result)
    return results


def build_model_summary(file_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    keys = (
        "agent", "model", "reasoning_enabled", "reasoning_effort",
        "configuration", "mode",
    )
    results = []
    for key, rows in _group_rows(file_rows, keys).items():
        result = dict(zip(keys, key))
        subsets, seeds = sorted({r["subset"] for r in rows}), sorted({r["seed"] for r in rows})
        result.update(
            subset_count=len(subsets), subsets=", ".join(subsets),
            seed_count=len(seeds), seeds=", ".join(map(str, seeds)), file_count=len(rows),
        )
        seed_groups = _group_rows(rows, ("seed",))
        for metric in METRICS:
            values = [row[f"{metric}_mean"] for row in rows]
            seed_means = [
                _mean(row[f"{metric}_mean"] for row in seed_rows)
                for seed_rows in seed_groups.values()
            ]
            result[f"{metric}_mean"] = _mean(values)
            result[f"{metric}_std_across_seeds"] = _std(seed_means)
        results.append(result)
    return results


def build_agent_summary(
    subset_model_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build subset-specific agent metrics with equal weight for each model.

    Configurations belonging to the same model are averaged first. The
    resulting model means are then averaged so that every model has equal
    final weight, even when models have different numbers of configurations.

    Args:
        subset_model_rows: Rows produced by ``build_subset_model_summary``.

    Returns:
        One summary row per agent, subset, and mode.
    """
    results = []
    keys = ("agent", "subset", "mode")
    for key, rows in _group_rows(subset_model_rows, keys).items():
        rows_by_model = _group_rows(rows, ("model",))
        available_models = sorted(model[0] for model in rows_by_model)
        result: dict[str, Any] = dict(zip(keys, key))
        result.update({
            "aggregation_method": (
                "mean configurations within model, then mean models"
            ),
            "model_count": len(available_models),
            "model_configuration_count": len(rows),
            "models": ", ".join(available_models),
            "configurations": ", ".join(
                sorted(row["configuration"] for row in rows)
            ),
        })
        for metric in METRICS:
            model_means = [
                _mean(row[f"{metric}_mean"] for row in model_rows)
                for model_rows in rows_by_model.values()
            ]
            result[f"{metric}_mean"] = _mean(model_means)
            result[f"{metric}_std"] = _std(model_means)
        results.append(result)
    return results


def _reasoning_state(row: dict[str, Any]) -> str:
    if not row["reasoning_enabled"]:
        return "off"
    return str(row["reasoning_effort"])


def build_group_summary(
    subset_model_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build subset-level group metrics with equal weight for each model."""
    keys = ("agent", "subset", "mode")
    results = []
    for key, context_rows in _group_rows(subset_model_rows, keys).items():
        for definition in GROUP_DEFINITIONS:
            rows = [
                row for row in context_rows
                if row["model"] in definition.models
                and _reasoning_state(row) in definition.reasoning_states
            ]
            if not rows:
                continue

            rows_by_model = _group_rows(rows, ("model",))
            available_models = sorted(model[0] for model in rows_by_model)
            missing_models = sorted(set(definition.models) - set(available_models))
            all_seeds = {
                int(seed)
                for row in rows
                for seed in row["seeds"].split(", ")
                if seed
            }
            result: dict[str, Any] = dict(zip(keys, key))
            result.update({
                "group_name": definition.name,
                "group_dimension": definition.dimension,
                "aggregation_method": (
                    "mean configurations within model, then mean models"
                ),
                "reasoning_states": ", ".join(definition.reasoning_states),
                "expected_model_count": len(definition.models),
                "model_count": len(available_models),
                "model_configuration_count": len(rows),
                "models": ", ".join(available_models),
                "missing_models": ", ".join(missing_models),
                "configurations": ", ".join(
                    sorted(row["configuration"] for row in rows)
                ),
                "available_seeds": ", ".join(map(str, sorted(all_seeds))),
            })
            for metric in METRICS:
                model_means = [
                    _mean(row[f"{metric}_mean"] for row in model_rows)
                    for model_rows in rows_by_model.values()
                ]
                result[f"{metric}_mean"] = _mean(model_means)
                result[f"{metric}_std"] = _std(model_means)
            results.append(result)
    return results


def _format_worksheet(worksheet) -> None:
    worksheet.freeze_panes, worksheet.auto_filter.ref = "A2", worksheet.dimensions
    fill = PatternFill("solid", fgColor="D9EAF7")
    for cell in worksheet[1]:
        cell.font, cell.fill = Font(bold=True), fill
    for index, cells in enumerate(worksheet.columns, start=1):
        width = max(len(str(cell.value)) if cell.value is not None else 0 for cell in cells)
        worksheet.column_dimensions[get_column_letter(index)].width = min(max(width + 2, 12), 60)
    for row in worksheet.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, float):
                cell.number_format = "0.0000"


def write_workbook(
    output: Path, question_rows: list[dict[str, Any]], file_rows: list[dict[str, Any]],
    subset_rows: list[dict[str, Any]], model_rows: list[dict[str, Any]],
    agent_rows: list[dict[str, Any]], group_rows: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    tables = {
        "per_question": pd.DataFrame(question_rows),
        "file_summary": pd.DataFrame(file_rows),
        "subset_model_summary": pd.DataFrame(subset_rows),
        "model_summary": pd.DataFrame(model_rows),
        "agent_summary": pd.DataFrame(agent_rows),
        "group_summary": pd.DataFrame(group_rows),
        "issues": pd.DataFrame(issues),
    }
    sorts = {
        "per_question": ["agent", "subset", "model", "mode", "seed", "question_index"],
        "file_summary": ["agent", "subset", "model", "mode", "seed"],
        "subset_model_summary": ["agent", "subset", "model", "mode"],
        "model_summary": ["agent", "model", "mode"],
        "agent_summary": ["agent", "subset", "mode"],
        "group_summary": [
            "agent", "subset", "mode", "group_dimension", "group_name",
        ],
        "issues": ["severity", "category", "agent", "subset", "model", "seed"],
    }
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for name, table in tables.items():
            columns = [column for column in sorts[name] if column in table]
            if columns and not table.empty:
                table = table.sort_values(columns, kind="stable")
            table.to_excel(writer, sheet_name=name, index=False)
            _format_worksheet(writer.sheets[name])


def main() -> None:
    args = parse_args()
    results_dir, questions_dir = args.results_dir.resolve(), args.questions_dir.resolve()
    if not results_dir.is_dir():
        raise NotADirectoryError(f"Results directory not found: {results_dir}")
    if not questions_dir.is_dir():
        raise NotADirectoryError(f"Questions directory not found: {questions_dir}")
    if args.expected_questions <= 0 or args.embedding_batch_size <= 0:
        raise ValueError("Question and embedding batch sizes must be positive.")
    if not 0 <= args.embedding_threshold <= 1:
        raise ValueError("--embedding-threshold must be between 0 and 1.")
    output = args.output.resolve() if args.output else results_dir / DEFAULT_OUTPUT_NAME
    matcher = None
    if not args.no_embedding:
        print(f"Loading embedding model {args.embedding_model}...", flush=True)
        matcher = EmbeddingMatcher(
            args.embedding_model, args.embedding_threshold,
            args.embedding_batch_size, args.embedding_device,
        )
    question_rows, file_rows, issues = evaluate_files(
        results_dir, questions_dir, args.expected_questions, matcher
    )
    subset_rows = build_subset_model_summary(file_rows)
    model_rows = build_model_summary(file_rows)
    agent_rows = build_agent_summary(subset_rows)
    group_rows = build_group_summary(subset_rows)
    write_workbook(
        output, question_rows, file_rows, subset_rows, model_rows, agent_rows,
        group_rows, issues,
    )
    print(f"Evaluated {len(question_rows)} questions from {len(file_rows)} files/modes.")
    print(f"Recorded {len(issues)} issues.")
    print(f"Created {len(group_rows)} group summaries.")
    print(f"Wrote {output}")


if __name__ == "__main__":
    main()
