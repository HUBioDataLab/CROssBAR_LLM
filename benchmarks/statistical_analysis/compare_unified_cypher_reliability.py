"""Compare standalone Cypher with Unified Agent reliability on BioHopR.

The primary McNemar comparison uses the standalone Cypher run and Unified's
internal knowledge-graph branch.  Secondary comparisons use Unified's final
output usability and its strict evaluator error flag.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Iterable

import pandas as pd
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from statsmodels.stats.contingency_tables import mcnemar


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_WORKBOOK = (
    REPO_ROOT / "benchmarks/biohopr/benchmark_results/"
    "biohopr_evaluation_summary.xlsx"
)
DEFAULT_RESULTS_DIR = REPO_ROOT / "benchmarks/biohopr/benchmark_results"
DEFAULT_OUTPUT = (
    REPO_ROOT / "benchmarks/statistical_analysis/results/"
    "unified_vs_cypher_reliability.xlsx"
)
MATCH_KEYS = (
    "subset", "seed", "model", "reasoning_state", "question_key",
)
METRICS = ("string_recall", "embedding_recall")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compare Unified and standalone Cypher BioHopR reliability."
    )
    parser.add_argument("--workbook", type=Path, default=DEFAULT_WORKBOOK)
    parser.add_argument("--results-dir", type=Path, default=DEFAULT_RESULTS_DIR)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    return parser.parse_args()


def _reasoning_state(enabled: Any, effort: Any) -> str:
    if not bool(enabled):
        return "off"
    return str(effort).strip().lower() if pd.notna(effort) else ""


def _require_columns(table: pd.DataFrame, required: Iterable[str]) -> None:
    missing = sorted(set(required) - set(table.columns))
    if missing:
        raise ValueError(f"The per_question sheet is missing columns: {missing}")


def _question_key(value: Any) -> str:
    return " ".join(str(value).split()).casefold()


def load_evaluated_pairs(workbook: Path) -> pd.DataFrame:
    table = pd.read_excel(workbook, sheet_name="per_question")
    _require_columns(table, {
        "agent", "subset", "seed", "model", "reasoning_enabled",
        "reasoning_effort", "configuration", "mode", "file",
        "question_index", "question", "string_recall", "embedding_recall",
        "run_error", "extraction_error", "error",
    })
    table = table[table["agent"].isin(("cypher_agent", "unified_agent"))].copy()
    table["reasoning_state"] = [
        _reasoning_state(enabled, effort)
        for enabled, effort in zip(
            table["reasoning_enabled"], table["reasoning_effort"]
        )
    ]
    table["question_key"] = table["question"].map(_question_key)

    cypher = table[table["agent"] == "cypher_agent"].copy()
    unified = table[table["agent"] == "unified_agent"].copy()
    _assert_unique(cypher, "standalone Cypher")
    _assert_unique(unified, "Unified")

    cypher_columns = [
        *MATCH_KEYS, "question_index", "configuration", "mode", "file", "question",
        *METRICS, "run_error", "extraction_error", "error",
    ]
    unified_columns = cypher_columns
    pairs = cypher[cypher_columns].merge(
        unified[unified_columns],
        on=list(MATCH_KEYS),
        how="outer",
        suffixes=("_cypher", "_unified"),
        indicator=True,
        validate="one_to_one",
    )
    unmatched = pairs[pairs["_merge"] != "both"]
    if not unmatched.empty:
        sample = unmatched[[*MATCH_KEYS, "_merge"]].head(10).to_dict("records")
        raise ValueError(
            f"Cypher and Unified rows do not match one-to-one. "
            f"Unmatched rows={len(unmatched)}; sample={sample}"
        )
    pairs = pairs.drop(columns="_merge")

    pairs["cypher_success"] = pairs["run_error_cypher"].eq(0)
    pairs["unified_strict_success"] = pairs["error_unified"].eq(0)
    return pairs


def _assert_unique(table: pd.DataFrame, label: str) -> None:
    duplicates = table[table.duplicated(list(MATCH_KEYS), keep=False)]
    if not duplicates.empty:
        sample = duplicates[[*MATCH_KEYS, "file"]].head(10).to_dict("records")
        raise ValueError(f"Duplicate {label} match keys: {sample}")


def add_unified_raw_statuses(pairs: pd.DataFrame, results_dir: Path) -> pd.DataFrame:
    unified_dir = results_dir / "unified_agent"
    status_by_file_index: dict[tuple[str, int], dict[str, Any]] = {}
    files = sorted(set(pairs["file_unified"].astype(str)))
    for filename in files:
        path = unified_dir / filename
        try:
            root = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"Could not read Unified result {path}: {exc}") from exc
        if not isinstance(root, dict) or len(root) != 1:
            raise ValueError(f"Expected one dataset key in {path.resolve()}")
        payload = next(iter(root.values()))
        questions = payload.get("per_question") if isinstance(payload, dict) else None
        if not isinstance(questions, list):
            raise ValueError(f"Expected per_question list in {path.resolve()}")
        for position, question in enumerate(questions, start=1):
            if not isinstance(question, dict):
                raise ValueError(f"Invalid question {position} in {path.resolve()}")
            index = question.get("question_index", position)
            if not isinstance(index, int):
                raise ValueError(
                    f"Invalid question_index in {path.resolve()}: {index!r}"
                )
            kg = question.get("knowledge_graph")
            if not isinstance(kg, dict):
                raise ValueError(
                    f"Question {index} has no knowledge_graph object in {path.resolve()}"
                )
            kg_success = (
                kg.get("status") == "completed"
                and not kg.get("error")
                and not kg.get("entity_extraction_error")
            )
            combined = question.get("combined_entities")
            overall_success = (
                question.get("status") == "completed"
                and isinstance(combined, list)
            )
            status_by_file_index[(filename, index)] = {
                "unified_kg_success": kg_success,
                "unified_overall_success": overall_success,
                "unified_question_status": question.get("status"),
                "unified_kg_status": kg.get("status"),
                "unified_kg_error": kg.get("error"),
                "unified_kg_entity_extraction_error": (
                    kg.get("entity_extraction_error")
                ),
                "unified_combined_entity_count": (
                    len(combined) if isinstance(combined, list) else None
                ),
            }

    raw_rows = []
    for row in pairs.itertuples(index=False):
        key = (str(row.file_unified), int(row.question_index_unified))
        status = status_by_file_index.get(key)
        if status is None:
            raise ValueError(f"No raw Unified status found for {key}")
        raw_rows.append(status)
    return pd.concat(
        [pairs.reset_index(drop=True), pd.DataFrame(raw_rows)], axis=1
    )


def _strata(table: pd.DataFrame):
    yield "overall", (), table
    for keys, label in (
        (("subset",), "subset"),
        (("configuration_cypher",), "configuration"),
        (("subset", "configuration_cypher"), "subset_configuration"),
    ):
        grouper: Any = keys[0] if len(keys) == 1 else list(keys)
        for values, rows in table.groupby(grouper, sort=True, dropna=False):
            if len(keys) == 1:
                values = (values,)
            yield label, tuple(zip(keys, values)), rows


def _context(level: str, values: tuple[tuple[str, Any], ...]) -> dict[str, Any]:
    context = {
        "analysis_level": level,
        "subset": "all",
        "configuration": "all",
    }
    for key, value in values:
        output_key = "configuration" if key == "configuration_cypher" else key
        context[output_key] = value
    return context


def _mcnemar_row(
    context: dict[str, Any],
    rows: pd.DataFrame,
    unified_success_column: str,
    comparison: str,
) -> dict[str, Any]:
    cypher_success = rows["cypher_success"].astype(bool)
    unified_success = rows[unified_success_column].astype(bool)
    both_failed = int((~cypher_success & ~unified_success).sum())
    cypher_failed_unified_succeeded = int(
        (~cypher_success & unified_success).sum()
    )
    cypher_succeeded_unified_failed = int(
        (cypher_success & ~unified_success).sum()
    )
    both_succeeded = int((cypher_success & unified_success).sum())
    contingency = [
        [both_failed, cypher_failed_unified_succeeded],
        [cypher_succeeded_unified_failed, both_succeeded],
    ]
    result = mcnemar(contingency, exact=True, correction=False)
    return {
        **context,
        "comparison": comparison,
        "n_pairs": len(rows),
        "both_failed": both_failed,
        "cypher_failed_unified_succeeded_b": cypher_failed_unified_succeeded,
        "cypher_succeeded_unified_failed_a": cypher_succeeded_unified_failed,
        "both_succeeded": both_succeeded,
        "cypher_success_rate": float(cypher_success.mean()),
        "unified_success_rate": float(unified_success.mean()),
        "mcnemar_statistic": float(result.statistic),
        "mcnemar_exact_two_sided_p": float(result.pvalue),
    }


def build_reports(
    pairs: pd.DataFrame,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    mcnemar_rows: list[dict[str, Any]] = []
    recall_rows: list[dict[str, Any]] = []
    definitions = (
        ("unified_kg_success", "kg_branch_primary"),
        ("unified_overall_success", "overall_output_secondary"),
        ("unified_strict_success", "strict_pipeline_secondary"),
    )
    for level, values, rows in _strata(pairs):
        context = _context(level, values)
        for success_column, comparison in definitions:
            mcnemar_rows.append(
                _mcnemar_row(context, rows, success_column, comparison)
            )
            cypher_success = rows["cypher_success"].astype(bool)
            unified_success = rows[success_column].astype(bool)
            both_succeeded = cypher_success & unified_success
            for metric in METRICS:
                cypher_values = rows[f"{metric}_cypher"].astype(float)
                unified_values = rows[f"{metric}_unified"].astype(float)
                cypher_e2e = cypher_values.where(cypher_success, 0.0)
                unified_e2e = unified_values.where(unified_success, 0.0)
                conditional_cypher = cypher_values[both_succeeded]
                conditional_unified = unified_values[both_succeeded]
                recall_rows.append({
                    **context,
                    "comparison": comparison,
                    "metric": metric,
                    "n_pairs": len(rows),
                    "cypher_end_to_end_mean": float(cypher_e2e.mean()),
                    "unified_end_to_end_mean": float(unified_e2e.mean()),
                    "end_to_end_delta_unified_minus_cypher": float(
                        unified_e2e.mean() - cypher_e2e.mean()
                    ),
                    "n_both_succeeded": int(both_succeeded.sum()),
                    "cypher_conditional_mean": (
                        float(conditional_cypher.mean())
                        if len(conditional_cypher) else None
                    ),
                    "unified_conditional_mean": (
                        float(conditional_unified.mean())
                        if len(conditional_unified) else None
                    ),
                    "conditional_delta_unified_minus_cypher": (
                        float(conditional_unified.mean() - conditional_cypher.mean())
                        if len(conditional_cypher) else None
                    ),
                })
    return mcnemar_rows, recall_rows


def _format_worksheet(worksheet) -> None:
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    fill = PatternFill("solid", fgColor="D9EAF7")
    for cell in worksheet[1]:
        cell.font = Font(bold=True)
        cell.fill = fill
    for index, cells in enumerate(worksheet.columns, start=1):
        width = max(len(str(cell.value or "")) for cell in cells)
        worksheet.column_dimensions[get_column_letter(index)].width = min(
            max(width + 2, 12), 60
        )
    for row in worksheet.iter_rows(min_row=2):
        for cell in row:
            if isinstance(cell.value, float):
                cell.number_format = "0.0000"


def _excel_safe(table: pd.DataFrame) -> pd.DataFrame:
    """Truncate only exported strings that exceed Excel's cell limit."""
    safe = table.copy()
    text_columns = [
        column for column in safe.columns
        if pd.api.types.is_object_dtype(safe[column].dtype)
        or pd.api.types.is_string_dtype(safe[column].dtype)
    ]
    for column in text_columns:
        safe[column] = safe[column].map(
            lambda value: (
                value[:32_700] + " ... [truncated for Excel]"
                if isinstance(value, str) and len(value) > 32_700
                else value
            )
        )
    return safe


def write_report(
    output: Path,
    mcnemar_rows: list[dict[str, Any]],
    recall_rows: list[dict[str, Any]],
    pairs: pd.DataFrame,
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    tables = {
        "mcnemar": pd.DataFrame(mcnemar_rows),
        "recall_comparison": pd.DataFrame(recall_rows),
        "matched_pairs": pairs,
    }
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for sheet, table in tables.items():
            _excel_safe(table).to_excel(writer, sheet_name=sheet, index=False)
            _format_worksheet(writer.sheets[sheet])


def main() -> None:
    args = parse_args()
    workbook = args.workbook.expanduser().resolve()
    results_dir = args.results_dir.expanduser().resolve()
    if not workbook.is_file():
        raise FileNotFoundError(workbook)
    if not results_dir.is_dir():
        raise NotADirectoryError(results_dir)

    pairs = load_evaluated_pairs(workbook)
    pairs = add_unified_raw_statuses(pairs, results_dir)
    mcnemar_rows, recall_rows = build_reports(pairs)
    output = args.output.expanduser().resolve()
    write_report(output, mcnemar_rows, recall_rows, pairs)
    print(f"Matched {len(pairs)} Unified/Cypher question configurations.")
    print(f"Wrote {output}")


if __name__ == "__main__":
    main()
