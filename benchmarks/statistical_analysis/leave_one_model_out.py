"""Measure how individual models influence open-vs-closed group means.

This is a descriptive sensitivity analysis, not a significance test.  It uses
the model-balanced summaries produced by the BioHopR and BioASQ evaluators.
"""
from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pandas as pd
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BIOHOPR_WORKBOOK = (
    REPO_ROOT / "benchmarks/biohopr/benchmark_results/"
    "biohopr_evaluation_summary.xlsx"
)
DEFAULT_BIOASQ_WORKBOOK = (
    REPO_ROOT / "benchmarks/bioasq/benchmark_results/"
    "bioasq_evaluation_summary.xlsx"
)
DEFAULT_OUTPUT = (
    REPO_ROOT / "benchmarks/statistical_analysis/results/"
    "leave_one_model_out.xlsx"
)

OPEN_MODELS = (
    "deepseek-v4-flash",
    "deepseek-v4-pro",
    "glm-5.2",
)
CLOSED_MODELS = (
    "claude-haiku-4-5",
    "gpt-5.4-mini",
    "gpt-5.4-nano",
)
ALLOWED_REASONING_STATES = {"off", "medium"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run leave-one-model-out open-vs-closed sensitivity analysis."
    )
    parser.add_argument(
        "--biohopr-workbook", type=Path, default=DEFAULT_BIOHOPR_WORKBOOK
    )
    parser.add_argument(
        "--bioasq-workbook", type=Path, default=DEFAULT_BIOASQ_WORKBOOK
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    return parser.parse_args()


def _reasoning_state(row: pd.Series) -> str:
    if not bool(row["reasoning_enabled"]):
        return "off"
    effort = row.get("reasoning_effort")
    return str(effort).strip().lower() if pd.notna(effort) else ""


def _load_biohopr(path: Path) -> pd.DataFrame:
    table = pd.read_excel(path, sheet_name="subset_model_summary")
    required = {
        "agent", "subset", "model", "reasoning_enabled", "reasoning_effort",
        "mode", "string_recall_mean", "embedding_recall_mean", "error_mean",
    }
    _require_columns(table, required, path, "subset_model_summary")
    table = table.copy()
    table["benchmark"] = "biohopr"
    table["endpoint"] = table["subset"]
    return table.rename(columns={
        "string_recall_mean": "string_recall",
        "embedding_recall_mean": "embedding_recall",
        "error_mean": "error_rate",
    })


def _load_bioasq(path: Path) -> pd.DataFrame:
    table = pd.read_excel(path, sheet_name="model_summary")
    required = {
        "agent", "question_type", "model", "reasoning_enabled",
        "reasoning_effort", "mode", "judge_recall_mean", "judge_score_mean",
        "error_rate_mean",
    }
    _require_columns(table, required, path, "model_summary")
    table = table.copy()
    table["benchmark"] = "bioasq"
    table["endpoint"] = table["question_type"]
    return table.rename(columns={
        "judge_recall_mean": "judge_recall",
        "judge_score_mean": "judge_score",
        "error_rate_mean": "error_rate",
    })


def _require_columns(
    table: pd.DataFrame,
    required: set[str],
    path: Path,
    sheet: str,
) -> None:
    missing = sorted(required - set(table.columns))
    if missing:
        raise ValueError(
            f"Missing columns in {path.resolve()} sheet {sheet!r}: {missing}"
        )


def _model_means(
    rows: pd.DataFrame,
    models: tuple[str, ...],
    metric: str,
) -> dict[str, float]:
    selected = rows[
        rows["model"].isin(models)
        & rows["reasoning_state"].isin(ALLOWED_REASONING_STATES)
    ]
    return {
        str(model): float(model_rows[metric].mean())
        for model, model_rows in selected.groupby("model", sort=True)
    }


def _mean(values: dict[str, float]) -> float:
    if not values:
        raise ValueError("Cannot calculate a group mean without models.")
    return float(sum(values.values()) / len(values))


def _sign(value: float, tolerance: float = 1e-12) -> int:
    if value > tolerance:
        return 1
    if value < -tolerance:
        return -1
    return 0


def build_analysis(
    table: pd.DataFrame,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    # SPOKE KG-RAG is intentionally outside the article's open/closed analysis.
    table = table[table["agent"] != "spoke_kg_rag"].copy()
    table["reasoning_state"] = table.apply(_reasoning_state, axis=1)
    context_keys = ["benchmark", "agent", "endpoint", "mode"]
    metrics = [
        metric
        for metric in ("string_recall", "embedding_recall", "judge_recall",
                       "judge_score", "error_rate")
        if metric in table.columns
    ]
    rows: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []

    for context, context_rows in table.groupby(context_keys, sort=True, dropna=False):
        context_data = dict(zip(context_keys, context))
        for metric in metrics:
            if context_rows[metric].dropna().empty:
                continue
            open_means = _model_means(context_rows, OPEN_MODELS, metric)
            closed_means = _model_means(context_rows, CLOSED_MODELS, metric)
            if not open_means or not closed_means:
                issues.append({
                    **context_data,
                    "metric": metric,
                    "message": "Skipped because one source group has no results.",
                })
                continue

            missing_open = sorted(set(OPEN_MODELS) - set(open_means))
            missing_closed = sorted(set(CLOSED_MODELS) - set(closed_means))
            if missing_open or missing_closed:
                issues.append({
                    **context_data,
                    "metric": metric,
                    "message": (
                        f"Incomplete source groups: missing_open={missing_open}; "
                        f"missing_closed={missing_closed}. Available models were used."
                    ),
                })

            full_open = _mean(open_means)
            full_closed = _mean(closed_means)
            full_gap = full_open - full_closed

            for omitted_group, model_means in (
                ("open_source", open_means),
                ("closed_source", closed_means),
            ):
                if len(model_means) < 2:
                    continue
                for omitted_model in sorted(model_means):
                    reduced = {
                        model: value for model, value in model_means.items()
                        if model != omitted_model
                    }
                    reduced_open = (
                        _mean(reduced) if omitted_group == "open_source" else full_open
                    )
                    reduced_closed = (
                        _mean(reduced) if omitted_group == "closed_source" else full_closed
                    )
                    reduced_gap = reduced_open - reduced_closed
                    rows.append({
                        **context_data,
                        "metric": metric,
                        "omitted_group": omitted_group,
                        "omitted_model": omitted_model,
                        "open_models": ", ".join(sorted(open_means)),
                        "closed_models": ", ".join(sorted(closed_means)),
                        "full_open_mean": full_open,
                        "full_closed_mean": full_closed,
                        "full_gap_open_minus_closed": full_gap,
                        "reduced_open_mean": reduced_open,
                        "reduced_closed_mean": reduced_closed,
                        "reduced_gap_open_minus_closed": reduced_gap,
                        "gap_change_reduced_minus_full": reduced_gap - full_gap,
                        "omitted_model_support_for_open_advantage": (
                            full_gap - reduced_gap
                        ),
                        "sign_reversed": _sign(full_gap) != _sign(reduced_gap),
                    })
    return rows, issues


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


def write_report(
    output: Path,
    rows: list[dict[str, Any]],
    issues: list[dict[str, Any]],
) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    analysis = pd.DataFrame(rows)
    reversals = (
        analysis[analysis["sign_reversed"]].copy()
        if not analysis.empty else pd.DataFrame()
    )
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for name, table in (
            ("leave_one_out", analysis),
            ("sign_reversals", reversals),
            ("issues", pd.DataFrame(issues)),
        ):
            table.to_excel(writer, sheet_name=name, index=False)
            _format_worksheet(writer.sheets[name])


def main() -> None:
    args = parse_args()
    biohopr_path = args.biohopr_workbook.expanduser().resolve()
    bioasq_path = args.bioasq_workbook.expanduser().resolve()
    for path in (biohopr_path, bioasq_path):
        if not path.is_file():
            raise FileNotFoundError(path)

    table = pd.concat(
        [_load_biohopr(biohopr_path), _load_bioasq(bioasq_path)],
        ignore_index=True,
        sort=False,
    )
    rows, issues = build_analysis(table)
    output = args.output.expanduser().resolve()
    write_report(output, rows, issues)
    print(f"Created {len(rows)} leave-one-model-out comparisons.")
    print(f"Found {sum(bool(row['sign_reversed']) for row in rows)} sign reversals.")
    print(f"Recorded {len(issues)} data-availability issues.")
    print(f"Wrote {output}")


if __name__ == "__main__":
    main()
