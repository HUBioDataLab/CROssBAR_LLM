"""Evaluate BioASQ results and write hierarchical Excel summaries.

Sheets:
* per_question: evaluated metrics and identifiers for every included question.
* file_summary: means across questions in each JSON file.
* model_summary: means/std across seed files for each model configuration.
* agent_summary: model-balanced means/std after averaging configurations.
* group_summary: model-balanced means/std for predefined model groups.
* issues: incomplete files and error-rate warnings.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


RESULTS_DIR = Path(
    "/media/ubuntu/8TB/bunyamin/langchain_agent_crossbar/"
    "crossbar_llm_github/benchmarks/bioasq/benchmark_results"
)
DEFAULT_OUTPUT_NAME = "bioasq_evaluation_summary.xlsx"
EXPECTED_QUESTIONS_PER_SUBSET = 100
ERROR_RATE_WARNING_THRESHOLD = 0.25
FORBIDDEN_RESPONSE_ERROR = "ForbiddenResponseError"
# Temporary: remove this filter after the affected Unified Agent runs are replaced.
EXCLUDE_FORBIDDEN_UNIFIED_FILES = True

# Different runners have used provider-qualified and punctuation variants for
# the same model. Keep aliases explicit so grouping behavior is easy to audit.
MODEL_ALIASES = {
    "claude-haiku-4.5": "claude-haiku-4-5",
    "deepseek/deepseek-v4-flash": "deepseek-v4-flash",
    "deepseek/deepseek-v4-pro": "deepseek-v4-pro",
    "z-ai/glm-5.2": "glm-5.2",
}

RESULT_FILE_PATTERN = re.compile(
    r"^(?P<file_engine>.+?)_(?P<question_type>factoid|list)_subset_"
    r"(?P<seed>\d+)_(?P<configuration>.+)\.json$"
)
REASONING_SUFFIX_PATTERN = re.compile(
    r"_reasoning_(?P<effort>low|medium|high)$"
)

# Add or remove numeric output metrics here. The first value is the key
# returned by evaluate_result_per_question; the second names Excel columns.
METRICS = (
    ("judge_score", "judge_score"),
    ("judge_recall", "judge_recall"),
    ("judge_informativeness", "judge_informativeness"),
    ("judge_clarity", "judge_clarity"),
    ("input_tokens", "input_tokens"),
    ("output_tokens", "output_tokens"),
    ("reasoning_tokens", "reasoning_tokens"),
    ("error", "error_rate"),
)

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
    """A completed result cannot be evaluated safely."""


@dataclass(frozen=True)
class ResultIdentity:
    agent: str
    question_type: str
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


def _all_expected_agents_failed(
    question_results: dict[str, Any], expected_agents: tuple[str, ...],
) -> bool:
    if not expected_agents:
        return False
    failures = question_results.get("agent_failures")
    if failures is None:
        return False
    if not isinstance(failures, dict):
        raise TypeError(
            "field 'agent_failures': expected object or null; "
            f"found {type(failures).__name__}"
        )
    return all(
        isinstance(failures.get(agent), dict)
        and failures[agent].get("status") == "failed"
        for agent in expected_agents
    )


def _token_fields(
    question_results: dict[str, Any],
) -> tuple[dict[str, Any], str, tuple[str, str, str]]:
    usage = question_results.get("usage")
    if usage is not None:
        if not isinstance(usage, dict):
            raise TypeError(
                f"field 'usage': expected object; found {type(usage).__name__}"
            )
        if isinstance(usage.get("totals"), dict):
            return (
                usage["totals"], "usage.totals",
                ("input_tokens", "output_tokens", "reasoning"),
            )
        aggregated_usage = usage.get("aggregated_usage")
        if isinstance(aggregated_usage, dict) and isinstance(
            aggregated_usage.get("totals"), dict
        ):
            return (
                aggregated_usage["totals"], "usage.aggregated_usage.totals",
                ("input_tokens", "output_tokens", "reasoning"),
            )
        raise TypeError(
            "token fields: expected either 'usage.totals' or "
            "'usage.aggregated_usage.totals' object"
        )

    token_stats = question_results.get("tokens")
    if not isinstance(token_stats, dict):
        raise TypeError(
            "token fields: expected 'usage.totals', "
            "'usage.aggregated_usage.totals', or 'tokens' object"
        )
    return token_stats, "tokens", ("input", "output", "reasoning")


def evaluate_result_per_question(
    question_results: dict[str, Any], *, expected_agents: tuple[str, ...] = (),
):
    reference_length = len(question_results["reference"])

    assert reference_length > 0, "Reference length is zero"

    judge = question_results.get("judge")
    judge_error = judge.get("error") if isinstance(judge, dict) else None
    judge_unavailable = judge is None or bool(judge_error)
    judge_unavailable_issue = None
    judge_accounting_issue = None
    if judge_unavailable:
        judge_score = 0
        judge_matched_items = []
        judge_missed_items = list(question_results["reference"])
        judge_informativeness = 0
        judge_clarity = 0
        judge_recall = 0.0
        reason = "Judge result was null" if judge is None else f"Judge failed: {judge_error}"
        judge_unavailable_issue = (
            f"{reason}; judge score, recall, informativeness, and clarity were "
            "set to 0, and the question was counted as an error."
        )
    else:
        judge_score = judge["score"]
        judge_matched_items = judge["matched_items"]
        judge_missed_items = judge["missed_items"]
        judge_informativeness = judge["informativeness"]
        judge_clarity = judge["clarity"]

        if len(judge_matched_items) + len(judge_missed_items) != reference_length:
            original_matched_items = judge_matched_items
            original_missed_items = judge_missed_items
            reference_items = set(question_results["reference"])
            if set(judge_missed_items) == reference_items:
                judge_matched_items = []
                resolution = "cleared matched_items because missed_items equals reference"
            elif set(judge_matched_items) == reference_items:
                judge_missed_items = []
                resolution = "cleared missed_items because matched_items equals reference"
            else:
                judge_matched_items = []
                judge_missed_items = list(question_results["reference"])
                resolution = "assigned recall 0 because neither set equals reference"
            judge_accounting_issue = (
                "Judge item counts were inconsistent: "
                f"reference_length={reference_length}, "
                f"matched_plus_missed={len(original_matched_items) + len(original_missed_items)}, "
                f"reference={question_results['reference']!r}, "
                f"original_matched_items={original_matched_items!r}, "
                f"original_missed_items={original_missed_items!r}; "
                f"resolution={resolution}."
            )

        judge_recall = round(len(judge_matched_items) / reference_length, 2)

    token_stats, _, token_keys = _token_fields(question_results)
    input_tokens, output_tokens, reasoning_tokens = (
        token_stats[key] for key in token_keys
    )

    if expected_agents:
        run_error = question_results.get("error") is not None
        run_error = run_error or _all_expected_agents_failed(
            question_results, expected_agents
        )
    else:
        run_error = bool(question_results.get("error"))
    error = int(run_error or judge_unavailable)

    return {
        "judge_score": judge_score,
        "judge_recall": judge_recall,
        "judge_matched_items": judge_matched_items,
        "judge_missed_items": judge_missed_items,
        "judge_informativeness": judge_informativeness,
        "judge_clarity": judge_clarity,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "run_error": int(run_error),
        "judge_error": int(judge_unavailable),
        "error": error,
        "judge_accounting_issue": judge_accounting_issue,
        "judge_unavailable_issue": judge_unavailable_issue,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate all BioASQ result directories into one workbook."
    )
    parser.add_argument(
        "--results-dir",
        type=Path,
        default=RESULTS_DIR,
        help=f"Root containing agent result directories (default: {RESULTS_DIR}).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help=f"Output path (default: <results-dir>/{DEFAULT_OUTPUT_NAME}).",
    )
    parser.add_argument(
        "--expected-questions",
        type=int,
        default=EXPECTED_QUESTIONS_PER_SUBSET,
        help="Files below this question count are treated as still running.",
    )
    return parser.parse_args()


def _load_payload(path: Path) -> tuple[str, dict[str, Any]]:
    try:
        result_data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ResultEvaluationError(f"Could not read JSON file {path}: {exc}") from exc
    if not isinstance(result_data, dict) or len(result_data) != 1:
        found = len(result_data) if isinstance(result_data, dict) else type(result_data).__name__
        raise ResultEvaluationError(
            f"Invalid result root in {path}: expected one dataset key; found {found}."
        )
    dataset_name, payload = next(iter(result_data.items()))
    if not isinstance(payload, dict):
        raise ResultEvaluationError(
            f"Invalid payload in {path} at {dataset_name!r}: expected object; "
            f"found {type(payload).__name__}."
        )
    return dataset_name, payload


def _contains_forbidden_response_error(value: Any) -> bool:
    if isinstance(value, str):
        return FORBIDDEN_RESPONSE_ERROR in value
    if isinstance(value, dict):
        return any(_contains_forbidden_response_error(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_forbidden_response_error(item) for item in value)
    return False


def _unified_expected_agents(
    payload: dict[str, Any], identity: ResultIdentity,
) -> tuple[str, ...]:
    if identity.agent != "unified_agent":
        return ()
    agents = payload.get("agents")
    if not isinstance(agents, list) or not agents:
        raise ResultEvaluationError(
            f"Unified Agent file must provide a non-empty agents list: "
            f"{identity.path.resolve()}"
        )
    if any(not isinstance(agent, str) or not agent for agent in agents):
        raise ResultEvaluationError(
            f"Unified Agent agents must be non-empty strings: "
            f"{identity.path.resolve()}"
        )
    if len(agents) != len(set(agents)):
        raise ResultEvaluationError(
            f"Unified Agent agents contain duplicates: {identity.path.resolve()}"
        )
    return tuple(agents)


def _normalize_model_name(model: str) -> str:
    if model.startswith("anthropic/"):
        model = model.removeprefix("anthropic/")
    return MODEL_ALIASES.get(model, model)


def _parse_identity(path: Path, payload: dict[str, Any]) -> ResultIdentity:
    match = RESULT_FILE_PATTERN.fullmatch(path.name)
    if match is None:
        raise ResultEvaluationError(
            f"Cannot parse filename {path}. Expected "
            "<engine>_<factoid|list>_subset_<seed>_<model>.json."
        )

    filename_configuration = match.group("configuration")
    suffix_match = REASONING_SUFFIX_PATTERN.search(filename_configuration)
    filename_effort = suffix_match.group("effort") if suffix_match else None
    filename_model = (
        filename_configuration[: suffix_match.start()]
        if suffix_match
        else filename_configuration
    )
    reasoning = payload.get("reasoning")
    if isinstance(reasoning, dict):
        reasoning_enabled = bool(reasoning.get("enabled"))
        reasoning_effort = reasoning.get("effort") if reasoning_enabled else None
    else:
        reasoning_enabled = filename_effort is not None
        reasoning_effort = filename_effort

    model = payload.get("requested_model") or payload.get("agent_model") or filename_model
    if not isinstance(model, str) or not model:
        raise ResultEvaluationError(f"Invalid model identity in {path}.")
    model = _normalize_model_name(model)
    return ResultIdentity(
        agent=path.parent.name,
        question_type=match.group("question_type"),
        seed=int(match.group("seed")),
        model=model,
        reasoning_enabled=reasoning_enabled,
        reasoning_effort=reasoning_effort,
        path=path,
    )


def _question_groups(payload: dict[str, Any], path: Path) -> dict[str, list[dict]]:
    if "per_question" in payload:
        questions = payload["per_question"]
        if not isinstance(questions, list):
            raise ResultEvaluationError(f"{path}: per_question must be a list.")
        return {"default": questions}

    per_mode = payload.get("per_mode")
    if not isinstance(per_mode, dict) or not per_mode:
        raise ResultEvaluationError(
            f"{path}: expected either per_question or non-empty per_mode."
        )
    groups = {}
    for mode, mode_payload in per_mode.items():
        if not isinstance(mode_payload, dict):
            raise ResultEvaluationError(
                f"{path}, mode={mode!r}: expected an object."
            )
        questions = mode_payload.get("per_question")
        if not isinstance(questions, list):
            raise ResultEvaluationError(
                f"{path}, mode={mode!r}: per_question must be a list."
            )
        groups[str(mode)] = questions
    return groups


def _question_location(
    identity: ResultIdentity,
    dataset_name: str,
    mode: str,
    index: int,
    question: Any,
) -> str:
    if isinstance(question, dict):
        question_id = question.get("id", "<not provided>")
        question_text = question.get("question", "<missing>")
    else:
        question_id = "<unavailable>"
        question_text = "<unavailable>"
    return (
        f"file={identity.path.resolve()}\n"
        f"dataset={dataset_name}\nmode={mode}\nquestion_index={index}\n"
        f"question_id={question_id}\nquestion={question_text!r}"
    )


def _validate_question_fields(question: Any) -> None:
    if not isinstance(question, dict):
        raise TypeError(
            f"question record: expected object; found {type(question).__name__}"
        )
    reference = question.get("reference")
    if not isinstance(reference, list):
        raise TypeError(
            f"field 'reference': expected list; found {type(reference).__name__}"
        )
    if not reference:
        raise ValueError("field 'reference': expected at least one item; found 0")

    judge = question.get("judge")
    if judge is not None and not isinstance(judge, dict):
        raise TypeError(f"field 'judge': expected object; found {type(judge).__name__}")
    if isinstance(judge, dict) and not judge.get("error"):
        for field in ("score", "informativeness", "clarity"):
            value = judge.get(field)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise TypeError(
                    f"field 'judge.{field}': expected number; "
                    f"found {type(value).__name__} ({value!r})"
                )
        for field in ("matched_items", "missed_items"):
            value = judge.get(field)
            if not isinstance(value, list):
                raise TypeError(
                    f"field 'judge.{field}': expected list; "
                    f"found {type(value).__name__}"
                )
    token_stats, prefix, required_tokens = _token_fields(question)
    for field in required_tokens:
        value = token_stats.get(field)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise TypeError(
                f"field '{prefix}.{field}': expected number; "
                f"found {type(value).__name__} ({value!r})"
            )


def _evaluate_question(
    identity: ResultIdentity,
    dataset_name: str,
    mode: str,
    index: int,
    question: Any,
    expected_agents: tuple[str, ...] = (),
) -> dict[str, Any]:
    location = _question_location(identity, dataset_name, mode, index, question)
    try:
        _validate_question_fields(question)
        return evaluate_result_per_question(
            question, expected_agents=expected_agents
        )
    except (AssertionError, KeyError, TypeError, ValueError) as exc:
        raise ResultEvaluationError(
            f"Question evaluation failed:\n{location}\n"
            f"cause={type(exc).__name__}: {exc}"
        ) from exc


def _mean(values: Iterable[float]) -> float:
    materialized = list(values)
    if not materialized:
        raise ResultEvaluationError("Cannot calculate a mean from zero values.")
    return statistics.fmean(materialized)


def _standard_deviation(values: Iterable[float]) -> float:
    materialized = list(values)
    return statistics.stdev(materialized) if len(materialized) > 1 else 0.0


def _issue(
    *, severity: str, category: str, level: str, message: str,
    agent: str = "", question_type: str = "", seed: int | str = "",
    model: str = "", mode: str = "", file: str = "",
    question_index: int | str = "", question_id: str = "", question: str = "",
) -> dict[str, Any]:
    return {
        "severity": severity, "category": category, "level": level,
        "agent": agent, "question_type": question_type, "seed": seed,
        "model": model, "mode": mode, "file": file,
        "question_index": question_index, "question_id": question_id,
        "question": question, "message": message,
    }


def _add_error_rate_issue(
    issues: list[dict[str, Any]], row: dict[str, Any], *, level: str,
) -> None:
    error_rate = row["error_rate_mean"]
    if error_rate <= ERROR_RATE_WARNING_THRESHOLD:
        return
    issues.append(
        _issue(
            severity="error", category="high_error_rate", level=level,
            agent=row["agent"], question_type=row["question_type"],
            seed=row.get("seed", ""), model=row.get("model", ""),
            mode=row["mode"], file=row.get("file", ""),
            message=(f"Error rate is {error_rate:.2%}, above the "
                     f"{ERROR_RATE_WARNING_THRESHOLD:.0%} threshold."),
        )
    )


def evaluate_files(
    results_dir: Path, expected_questions: int,
) -> tuple[
    list[dict[str, Any]],
    list[dict[str, Any]],
    list[dict[str, Any]],
]:
    question_rows: list[dict[str, Any]] = []
    file_rows: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    result_files = sorted(
        path for agent_dir in results_dir.iterdir() if agent_dir.is_dir()
        for path in agent_dir.glob("*.json")
    )
    for path in result_files:
        dataset_name, payload = _load_payload(path)
        identity = _parse_identity(path, payload)
        groups = _question_groups(payload, path)
        if (
            EXCLUDE_FORBIDDEN_UNIFIED_FILES
            and identity.agent == "unified_agent"
            and _contains_forbidden_response_error(groups)
        ):
            issues.append(
                _issue(
                    severity="error",
                    category="forbidden_response_error",
                    level="file",
                    agent=identity.agent,
                    question_type=identity.question_type,
                    seed=identity.seed,
                    model=identity.configuration,
                    file=path.name,
                    message=(
                        "Temporarily excluded because ForbiddenResponseError "
                        "was found in a Unified Agent question or judge result."
                    ),
                )
            )
            continue
        expected_agents = _unified_expected_agents(payload, identity)
        incomplete_modes = {
            mode: len(questions) for mode, questions in groups.items()
            if len(questions) < expected_questions
        }
        oversized_modes = {
            mode: len(questions) for mode, questions in groups.items()
            if len(questions) > expected_questions
        }
        if oversized_modes:
            raise ResultEvaluationError(
                f"Too many questions: file={path.resolve()}, "
                f"expected={expected_questions}, actual_by_mode={oversized_modes}."
            )
        if incomplete_modes:
            issues.append(
                _issue(
                    severity="warning", category="incomplete_file", level="file",
                    agent=identity.agent, question_type=identity.question_type,
                    seed=identity.seed, model=identity.configuration,
                    file=str(path),
                    message=("File appears to still be running and was excluded: "
                             f"expected {expected_questions} questions per mode; "
                             f"actual counts are {incomplete_modes}."),
                )
            )
            continue

        for mode, questions in groups.items():
            evaluated = [
                _evaluate_question(
                    identity, dataset_name, mode, index, question,
                    expected_agents=expected_agents,
                )
                for index, question in enumerate(questions, start=1)
            ]
            for index, (question, evaluation) in enumerate(
                zip(questions, evaluated), start=1
            ):
                question_rows.append({
                    "agent": identity.agent,
                    "question_type": identity.question_type,
                    "seed": identity.seed,
                    "model": identity.model,
                    "reasoning_enabled": identity.reasoning_enabled,
                    "reasoning_effort": identity.reasoning_effort or "",
                    "configuration": identity.configuration,
                    "mode": mode,
                    "file": path.name,
                    "dataset_key": dataset_name,
                    "question_index": index,
                    "question_id": str(question.get("id", "")),
                    "question": str(question.get("question", "")),
                    "reference_count": len(question["reference"]),
                    "matched_item_count": len(evaluation["judge_matched_items"]),
                    "missed_item_count": len(evaluation["judge_missed_items"]),
                    "judge_score": evaluation["judge_score"],
                    "judge_recall": evaluation["judge_recall"],
                    "judge_informativeness": evaluation["judge_informativeness"],
                    "judge_clarity": evaluation["judge_clarity"],
                    "input_tokens": evaluation["input_tokens"],
                    "output_tokens": evaluation["output_tokens"],
                    "reasoning_tokens": evaluation["reasoning_tokens"],
                    "run_error": evaluation["run_error"],
                    "judge_error": evaluation["judge_error"],
                    "error": evaluation["error"],
                })
                accounting_issue = evaluation["judge_accounting_issue"]
                if accounting_issue is not None:
                    issues.append(
                        _issue(
                            severity="warning",
                            category="inconsistent_judge_item_counts",
                            level="question",
                            agent=identity.agent,
                            question_type=identity.question_type,
                            seed=identity.seed,
                            model=identity.configuration,
                            mode=mode,
                            file=path.name,
                            question_index=index,
                            question_id=str(question.get("id", "")),
                            question=str(question.get("question", "")),
                            message=accounting_issue,
                        )
                    )
                unavailable_issue = evaluation["judge_unavailable_issue"]
                if unavailable_issue is not None:
                    issues.append(
                        _issue(
                            severity="error",
                            category="unavailable_judge",
                            level="question",
                            agent=identity.agent,
                            question_type=identity.question_type,
                            seed=identity.seed,
                            model=identity.configuration,
                            mode=mode,
                            file=path.name,
                            question_index=index,
                            question_id=str(question.get("id", "")),
                            question=str(question.get("question", "")),
                            message=unavailable_issue,
                        )
                    )
            row: dict[str, Any] = {
                "agent": identity.agent, "question_type": identity.question_type,
                "seed": identity.seed, "model": identity.model,
                "reasoning_enabled": identity.reasoning_enabled,
                "reasoning_effort": identity.reasoning_effort or "",
                "configuration": identity.configuration, "mode": mode,
                "file": path.name, "dataset_key": dataset_name,
                "question_count": len(evaluated),
            }
            for source, column in METRICS:
                row[f"{column}_mean"] = _mean(item[source] for item in evaluated)
            file_rows.append(row)
            _add_error_rate_issue(issues, row, level="file")
    return question_rows, file_rows, issues


def _group_rows(
    rows: list[dict[str, Any]], keys: tuple[str, ...],
) -> dict[tuple[Any, ...], list[dict[str, Any]]]:
    grouped: dict[tuple[Any, ...], list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[tuple(row[key] for key in keys)].append(row)
    return grouped


def build_model_summary(
    file_rows: list[dict[str, Any]], issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    keys = (
        "agent", "question_type", "model", "reasoning_enabled",
        "reasoning_effort", "configuration", "mode",
    )
    summary_rows = []
    for key, rows in _group_rows(file_rows, keys).items():
        row = dict(zip(keys, key))
        seeds = sorted({item["seed"] for item in rows})
        if len(seeds) != len(rows):
            files = ", ".join(item["file"] for item in rows)
            raise ResultEvaluationError(
                "Duplicate seed results for one model configuration: "
                f"agent={row['agent']}, question_type={row['question_type']}, "
                f"configuration={row['configuration']}, mode={row['mode']}, "
                f"files=[{files}]."
            )
        row.update({
            "seed_count": len(seeds), "seeds": ", ".join(map(str, seeds)),
            "file_count": len(rows),
        })
        for _, column in METRICS:
            values = [item[f"{column}_mean"] for item in rows]
            row[f"{column}_mean"] = _mean(values)
            row[f"{column}_std"] = _standard_deviation(values)
        summary_rows.append(row)
        _add_error_rate_issue(issues, row, level="model")
    return summary_rows


def build_agent_summary(
    model_rows: list[dict[str, Any]], issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build agent metrics with equal final weight for each model."""
    keys = ("agent", "question_type", "mode")
    summary_rows = []
    for key, rows in _group_rows(model_rows, keys).items():
        row = dict(zip(keys, key))
        rows_by_model = _group_rows(rows, ("model",))
        available_models = sorted(model[0] for model in rows_by_model)
        all_seeds = {
            int(seed) for item in rows for seed in item["seeds"].split(", ")
        }
        row.update({
            "aggregation_method": (
                "mean configurations within model, then mean models"
            ),
            "model_count": len(available_models),
            "model_configuration_count": len(rows),
            "models": ", ".join(available_models),
            "configurations": ", ".join(
                sorted(item["configuration"] for item in rows)
            ),
            "available_seeds": ", ".join(map(str, sorted(all_seeds))),
        })
        for _, column in METRICS:
            model_means = [
                _mean(item[f"{column}_mean"] for item in model_group)
                for model_group in rows_by_model.values()
            ]
            row[f"{column}_mean"] = _mean(model_means)
            row[f"{column}_std"] = _standard_deviation(model_means)
        summary_rows.append(row)
        _add_error_rate_issue(issues, row, level="agent")
    return summary_rows


def _reasoning_state(row: dict[str, Any]) -> str:
    if not row["reasoning_enabled"]:
        return "off"
    return str(row["reasoning_effort"])


def build_group_summary(
    model_rows: list[dict[str, Any]], issues: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build group metrics with equal weight for every available model."""
    keys = ("agent", "question_type", "mode")
    summary_rows = []
    for key, context_rows in _group_rows(model_rows, keys).items():
        for definition in GROUP_DEFINITIONS:
            rows = [
                item for item in context_rows
                if item["model"] in definition.models
                and _reasoning_state(item) in definition.reasoning_states
            ]
            if not rows:
                continue

            rows_by_model = _group_rows(rows, ("model",))
            available_models = sorted(model[0] for model in rows_by_model)
            missing_models = sorted(set(definition.models) - set(available_models))
            all_seeds = {
                int(seed)
                for item in rows
                for seed in item["seeds"].split(", ")
                if seed
            }
            row: dict[str, Any] = dict(zip(keys, key))
            row.update({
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
                    sorted(item["configuration"] for item in rows)
                ),
                "available_seeds": ", ".join(map(str, sorted(all_seeds))),
            })
            for _, column in METRICS:
                model_means = [
                    _mean(item[f"{column}_mean"] for item in model_group)
                    for model_group in rows_by_model.values()
                ]
                row[f"{column}_mean"] = _mean(model_means)
                row[f"{column}_std"] = _standard_deviation(model_means)
            summary_rows.append(row)
            _add_error_rate_issue(issues, row, level="group")
    return summary_rows


def _format_worksheet(worksheet) -> None:
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    header_fill = PatternFill("solid", fgColor="D9EAF7")
    for cell in worksheet[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill
    for index, cells in enumerate(worksheet.columns, start=1):
        width = max(
            len(str(cell.value)) if cell.value is not None else 0 for cell in cells
        )
        worksheet.column_dimensions[get_column_letter(index)].width = min(
            max(width + 2, 12), 60
        )
    for row in worksheet.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, float):
                cell.number_format = "0.0000"


def write_workbook(
    output_path: Path, question_rows: list[dict[str, Any]],
    file_rows: list[dict[str, Any]],
    model_rows: list[dict[str, Any]], agent_rows: list[dict[str, Any]],
    group_rows: list[dict[str, Any]], issues: list[dict[str, Any]],
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tables = {
        "per_question": pd.DataFrame(question_rows),
        "file_summary": pd.DataFrame(file_rows),
        "model_summary": pd.DataFrame(model_rows),
        "agent_summary": pd.DataFrame(agent_rows),
        "group_summary": pd.DataFrame(group_rows),
        "issues": pd.DataFrame(issues),
    }
    sort_columns = {
        "per_question": [
            "agent", "question_type", "model", "reasoning_enabled",
            "reasoning_effort", "mode", "seed", "question_index",
        ],
        "file_summary": ["agent", "question_type", "model", "mode", "seed"],
        "model_summary": ["agent", "question_type", "model", "mode"],
        "agent_summary": ["agent", "question_type", "mode"],
        "group_summary": [
            "agent", "question_type", "mode", "group_dimension", "group_name",
        ],
        "issues": ["severity", "category", "agent", "question_type", "model"],
    }
    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        for sheet_name, table in tables.items():
            columns = [name for name in sort_columns[sheet_name] if name in table]
            if columns and not table.empty:
                table = table.sort_values(columns, kind="stable")
            table.to_excel(writer, sheet_name=sheet_name, index=False)
            _format_worksheet(writer.sheets[sheet_name])


def main() -> None:
    args = parse_args()
    results_dir = args.results_dir.expanduser().resolve()
    if not results_dir.is_dir():
        raise NotADirectoryError(f"Results directory does not exist: {results_dir}")
    if args.expected_questions <= 0:
        raise ValueError("--expected-questions must be greater than zero")
    output_path = (
        args.output.expanduser().resolve()
        if args.output is not None else results_dir / DEFAULT_OUTPUT_NAME
    )
    question_rows, file_rows, issues = evaluate_files(
        results_dir, args.expected_questions
    )
    model_rows = build_model_summary(file_rows, issues)
    agent_rows = build_agent_summary(model_rows, issues)
    group_rows = build_group_summary(model_rows, issues)
    write_workbook(
        output_path, question_rows, file_rows, model_rows, agent_rows,
        group_rows, issues,
    )
    print(f"Evaluated {len(question_rows)} question results.")
    print(f"Evaluated {len(file_rows)} file/mode results.")
    print(f"Created {len(model_rows)} model summaries.")
    print(f"Created {len(agent_rows)} agent summaries.")
    print(f"Created {len(group_rows)} group summaries.")
    print(f"Recorded {len(issues)} issues.")
    print(f"Wrote {output_path}")


if __name__ == "__main__":
    main()
