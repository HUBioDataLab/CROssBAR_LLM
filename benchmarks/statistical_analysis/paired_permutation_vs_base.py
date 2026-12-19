"""Run paired two-sided permutation tests for agents versus Base LLM.

Three analysis levels are reported:
1. exact configuration within each seed;
2. exact configuration pooled across seeds;
3. model-balanced groups matching the article tables.

SPOKE KG-RAG is intentionally excluded.  Holm correction is applied within
each benchmark endpoint, metric, and analysis level.
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
from typing import Any, Iterable

import numpy as np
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
    "paired_permutation_vs_base.xlsx"
)
DEFAULT_PERMUTATIONS = 10_000
DEFAULT_BOOTSTRAPS = 10_000
DEFAULT_RANDOM_SEED = 49

AGENTS = {
    "biohopr": (
        "cypher_agent", "paperclip_agent", "pubtator3_agent", "unified_agent",
    ),
    "bioasq": ("paperclip_agent", "pubtator3_agent", "unified_agent"),
}
METRICS = {
    "biohopr": ("string_recall", "embedding_recall"),
    "bioasq": ("judge_recall", "judge_score"),
}
REASONING_MODELS = (
    "deepseek-v4-flash", "deepseek-v4-pro", "gpt-5.4-mini", "gpt-5.4-nano",
)
OPEN_MODELS = ("deepseek-v4-flash", "deepseek-v4-pro", "glm-5.2")
CLOSED_MODELS = ("claude-haiku-4-5", "gpt-5.4-mini", "gpt-5.4-nano")
ALL_MODELS = (*OPEN_MODELS, *CLOSED_MODELS)
GROUPS = {
    "reasoning_medium": (REASONING_MODELS, ("medium",)),
    "reasoning_off": (REASONING_MODELS, ("off",)),
    "open_source": (OPEN_MODELS, ("off", "medium")),
    "closed_source": (CLOSED_MODELS, ("off", "medium")),
    "all_models": (ALL_MODELS, ("off", "medium")),
}
EXPECTED_STATES_BY_MODEL = {
    "claude-haiku-4-5": ("off",),
    "deepseek-v4-flash": ("off", "medium"),
    "deepseek-v4-pro": ("off", "medium"),
    "glm-5.2": ("off",),
    "gpt-5.4-mini": ("off", "medium"),
    "gpt-5.4-nano": ("off", "medium"),
}
MATCH_KEYS = (
    "endpoint", "seed", "question_key", "model", "reasoning_state",
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Paired permutation tests for benchmark agents versus Base LLM."
    )
    parser.add_argument(
        "--biohopr-workbook", type=Path, default=DEFAULT_BIOHOPR_WORKBOOK
    )
    parser.add_argument(
        "--bioasq-workbook", type=Path, default=DEFAULT_BIOASQ_WORKBOOK
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--permutations", type=int, default=DEFAULT_PERMUTATIONS
    )
    parser.add_argument(
        "--bootstrap-samples", type=int, default=DEFAULT_BOOTSTRAPS
    )
    parser.add_argument("--random-seed", type=int, default=DEFAULT_RANDOM_SEED)
    return parser.parse_args()


def _require_columns(
    table: pd.DataFrame, required: Iterable[str], path: Path,
) -> None:
    missing = sorted(set(required) - set(table.columns))
    if missing:
        raise ValueError(
            f"The per_question sheet in {path.resolve()} is missing: {missing}. "
            "Regenerate the evaluation workbook with the current evaluator."
        )


def _reasoning_state(enabled: Any, effort: Any) -> str:
    if not bool(enabled):
        return "off"
    return str(effort).strip().lower() if pd.notna(effort) else ""


def _question_key(value: Any) -> str:
    return " ".join(str(value).split()).casefold()


def load_questions(path: Path, benchmark: str) -> pd.DataFrame:
    table = pd.read_excel(path, sheet_name="per_question")
    endpoint_source = "subset" if benchmark == "biohopr" else "question_type"
    required = {
        "agent", endpoint_source, "seed", "model", "reasoning_enabled",
        "reasoning_effort", "mode", "file", "question_index", "question",
        "error", *METRICS[benchmark],
    }
    _require_columns(table, required, path)
    table = table.copy()
    table["benchmark"] = benchmark
    table["endpoint"] = table[endpoint_source]
    table["reasoning_state"] = [
        _reasoning_state(enabled, effort)
        for enabled, effort in zip(
            table["reasoning_enabled"], table["reasoning_effort"]
        )
    ]
    table["question_key"] = table["question"].map(_question_key)
    return table[
        table["agent"].isin(("base_llm", *AGENTS[benchmark]))
    ].copy()


def _assert_unique(table: pd.DataFrame, label: str) -> None:
    duplicates = table[table.duplicated(list(MATCH_KEYS), keep=False)]
    if not duplicates.empty:
        sample = duplicates[[*MATCH_KEYS, "mode", "file"]].head(10)
        raise ValueError(
            f"{label} has duplicate match keys, usually because multiple modes "
            f"were included. Sample: {sample.to_dict('records')}"
        )


def build_exact_pairs(table: pd.DataFrame, benchmark: str) -> pd.DataFrame:
    base = table[table["agent"] == "base_llm"].copy()
    _assert_unique(base, f"{benchmark} Base LLM")
    outputs: list[pd.DataFrame] = []
    shared = [
        *MATCH_KEYS, "question_index", "mode", "file", "question", "error",
        *METRICS[benchmark],
    ]
    for agent in AGENTS[benchmark]:
        agent_rows = table[table["agent"] == agent].copy()
        _assert_unique(agent_rows, f"{benchmark} {agent}")
        pairs = base[shared].merge(
            agent_rows[shared],
            on=list(MATCH_KEYS),
            how="inner",
            suffixes=("_base", "_agent"),
            validate="one_to_one",
        )
        if pairs.empty:
            raise ValueError(f"No matched rows for {benchmark} {agent} versus Base LLM")
        pairs.insert(0, "benchmark", benchmark)
        pairs.insert(1, "agent", agent)
        outputs.append(pairs)
    return pd.concat(outputs, ignore_index=True)


def exact_metric_observations(
    pairs: pd.DataFrame, benchmark: str,
) -> pd.DataFrame:
    rows: list[pd.DataFrame] = []
    identity = [
        "benchmark", "agent", "endpoint", "seed", "question_key", "model",
        "reasoning_state", "mode_base", "mode_agent", "file_base", "file_agent",
        "question_index_base", "question_index_agent", "question_base",
        "error_base", "error_agent",
    ]
    for metric in METRICS[benchmark]:
        selected = pairs[identity].copy()
        selected["metric"] = metric
        selected["base_value"] = pairs[f"{metric}_base"].astype(float)
        selected["agent_value"] = pairs[f"{metric}_agent"].astype(float)
        selected["difference_agent_minus_base"] = (
            selected["agent_value"] - selected["base_value"]
        )
        rows.append(selected)
    return pd.concat(rows, ignore_index=True)


def _stable_seed(master_seed: int, test_id: str) -> int:
    digest = hashlib.sha256(test_id.encode("utf-8")).digest()
    return master_seed ^ int.from_bytes(digest[:8], "little")


def paired_permutation_pvalue(
    differences: np.ndarray,
    permutations: int,
    seed: int,
) -> float:
    observed = float(differences.mean())
    if np.allclose(differences, 0.0):
        return 1.0
    rng = np.random.default_rng(seed)
    extreme = 0
    remaining = permutations
    tolerance = 1e-15
    while remaining:
        size = min(1_000, remaining)
        signs = rng.choice((-1.0, 1.0), size=(size, len(differences)))
        simulated = (signs * differences).mean(axis=1)
        extreme += int(
            (np.abs(simulated) >= abs(observed) - tolerance).sum()
        )
        remaining -= size
    return (extreme + 1) / (permutations + 1)


def paired_bootstrap_interval(
    differences: np.ndarray,
    samples: int,
    seed: int,
) -> tuple[float | None, float | None]:
    if samples <= 0:
        return None, None
    rng = np.random.default_rng(seed)
    means = np.empty(samples, dtype=float)
    for index in range(samples):
        sampled = rng.choice(differences, size=len(differences), replace=True)
        means[index] = sampled.mean()
    low, high = np.quantile(means, (0.025, 0.975))
    return float(low), float(high)


def _test_row(
    rows: pd.DataFrame,
    identity: dict[str, Any],
    permutations: int,
    bootstrap_samples: int,
    master_seed: int,
) -> dict[str, Any]:
    differences = rows["difference_agent_minus_base"].to_numpy(dtype=float)
    if len(differences) == 0:
        raise ValueError(f"Cannot test zero pairs: {identity}")
    test_id = "|".join(f"{key}={value}" for key, value in identity.items())
    permutation_seed = _stable_seed(master_seed, f"permutation|{test_id}")
    bootstrap_seed = _stable_seed(master_seed, f"bootstrap|{test_id}")
    ci_low, ci_high = paired_bootstrap_interval(
        differences, bootstrap_samples, bootstrap_seed
    )
    return {
        **identity,
        "n_pairs": len(rows),
        "base_mean": float(rows["base_value"].mean()),
        "agent_mean": float(rows["agent_value"].mean()),
        "mean_difference_agent_minus_base": float(differences.mean()),
        "median_difference": float(np.median(differences)),
        "positive_pairs": int((differences > 0).sum()),
        "negative_pairs": int((differences < 0).sum()),
        "tied_pairs": int((differences == 0).sum()),
        "bootstrap_95_ci_low": ci_low,
        "bootstrap_95_ci_high": ci_high,
        "permutations": permutations,
        "random_seed": master_seed,
        "raw_two_sided_p": paired_permutation_pvalue(
            differences, permutations, permutation_seed
        ),
        "base_error_rate": float(rows["error_base"].mean()),
        "agent_error_rate": float(rows["error_agent"].mean()),
    }


def build_configuration_tests(
    observations: pd.DataFrame,
    permutations: int,
    bootstrap_samples: int,
    seed: int,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    common = ["benchmark", "endpoint", "metric", "agent", "model", "reasoning_state"]
    pooled_rows = []
    for values, rows in observations.groupby(common, sort=True, dropna=False):
        identity = dict(zip(common, values))
        identity["analysis_level"] = "configuration_pooled_seeds"
        pooled_rows.append(
            _test_row(rows, identity, permutations, bootstrap_samples, seed)
        )

    seed_rows = []
    keys = [*common, "seed"]
    for values, rows in observations.groupby(keys, sort=True, dropna=False):
        identity = dict(zip(keys, values))
        identity["analysis_level"] = "configuration_within_seed"
        seed_rows.append(
            _test_row(rows, identity, permutations, bootstrap_samples, seed)
        )
    return pd.DataFrame(pooled_rows), pd.DataFrame(seed_rows)


def _expected_configurations(
    models: tuple[str, ...], states: tuple[str, ...],
) -> set[tuple[str, str]]:
    return {
        (model, state)
        for model in models
        for state in EXPECTED_STATES_BY_MODEL[model]
        if state in states
    }


def build_group_observations(
    observations: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    output: list[pd.DataFrame] = []
    issues: list[dict[str, Any]] = []
    context_keys = ["benchmark", "endpoint", "metric", "agent"]
    question_keys = ["seed", "question_key"]

    for context, context_rows in observations.groupby(
        context_keys, sort=True, dropna=False
    ):
        context_data = dict(zip(context_keys, context))
        for group_name, (models, states) in GROUPS.items():
            selected = context_rows[
                context_rows["model"].isin(models)
                & context_rows["reasoning_state"].isin(states)
            ].copy()
            if selected.empty:
                continue
            expected = _expected_configurations(models, states)
            available = set(
                selected[["model", "reasoning_state"]]
                .drop_duplicates().itertuples(index=False, name=None)
            )
            missing = sorted(expected - available)
            unexpected = sorted(available - expected)
            if missing or unexpected:
                issues.append({
                    **context_data,
                    "group_name": group_name,
                    "category": "configuration_coverage",
                    "message": (
                        f"missing={missing}; unexpected={unexpected}; "
                        "group test uses the available common configurations"
                    ),
                })

            expected_available = frozenset(available)
            complete_questions = []
            incomplete_count = 0
            for _, question_rows in selected.groupby(question_keys, sort=False):
                question_configs = set(
                    question_rows[["model", "reasoning_state"]]
                    .itertuples(index=False, name=None)
                )
                if question_configs == expected_available:
                    complete_questions.append(question_rows)
                else:
                    incomplete_count += 1
            if incomplete_count:
                issues.append({
                    **context_data,
                    "group_name": group_name,
                    "category": "incomplete_questions",
                    "message": (
                        f"Excluded {incomplete_count} questions lacking the same "
                        "common configurations as the rest of the group."
                    ),
                })
            if not complete_questions:
                continue
            complete = pd.concat(complete_questions, ignore_index=True)

            # Configurations are averaged within model; models then receive equal weight.
            per_model = complete.groupby(
                [*question_keys, "model"], as_index=False
            ).agg(
                base_value=("base_value", "mean"),
                agent_value=("agent_value", "mean"),
                error_base=("error_base", "mean"),
                error_agent=("error_agent", "mean"),
            )
            per_question = per_model.groupby(question_keys, as_index=False).agg(
                base_value=("base_value", "mean"),
                agent_value=("agent_value", "mean"),
                error_base=("error_base", "mean"),
                error_agent=("error_agent", "mean"),
                model_count=("model", "nunique"),
            )
            per_question["difference_agent_minus_base"] = (
                per_question["agent_value"] - per_question["base_value"]
            )
            for key, value in context_data.items():
                per_question[key] = value
            per_question["group_name"] = group_name
            per_question["configurations_used"] = ", ".join(
                f"{model}:{state}" for model, state in sorted(available)
            )
            output.append(per_question)

    group_observations = (
        pd.concat(output, ignore_index=True) if output else pd.DataFrame()
    )
    return group_observations, pd.DataFrame(issues)


def build_group_tests(
    observations: pd.DataFrame,
    permutations: int,
    bootstrap_samples: int,
    seed: int,
) -> pd.DataFrame:
    keys = ["benchmark", "endpoint", "metric", "agent", "group_name"]
    rows = []
    for values, group in observations.groupby(keys, sort=True, dropna=False):
        identity = dict(zip(keys, values))
        identity["analysis_level"] = "model_balanced_group"
        result = _test_row(
            group, identity, permutations, bootstrap_samples, seed
        )
        result["models_per_question"] = int(group["model_count"].iloc[0])
        result["configurations_used"] = group["configurations_used"].iloc[0]
        rows.append(result)
    return pd.DataFrame(rows)


def add_holm_correction(table: pd.DataFrame) -> pd.DataFrame:
    if table.empty:
        return table
    table = table.copy()
    table["holm_family"] = (
        table["benchmark"].astype(str) + " / "
        + table["endpoint"].astype(str) + " / "
        + table["metric"].astype(str) + " / "
        + table["analysis_level"].astype(str)
    )
    table["holm_adjusted_p"] = np.nan
    for _, indices in table.groupby("holm_family", sort=True).groups.items():
        family = table.loc[list(indices)]
        ordered = family["raw_two_sided_p"].sort_values(kind="stable")
        count = len(ordered)
        adjusted_values: dict[Any, float] = {}
        running_max = 0.0
        for rank, (index, raw_p) in enumerate(ordered.items(), start=1):
            candidate = min(1.0, (count - rank + 1) * float(raw_p))
            running_max = max(running_max, candidate)
            adjusted_values[index] = running_max
        for index, value in adjusted_values.items():
            table.at[index, "holm_adjusted_p"] = value
    is_significant = table["holm_adjusted_p"] < 0.05
    mean_difference = table["mean_difference_agent_minus_base"]

    table["significant_after_holm_0_05"] = is_significant
    table["significantly_better_after_holm_0_05"] = (
        is_significant & (mean_difference > 0)
    )
    table["significantly_worse_after_holm_0_05"] = (
        is_significant & (mean_difference < 0)
    )
    return table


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


def write_report(output: Path, tables: dict[str, pd.DataFrame]) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for sheet, table in tables.items():
            table.to_excel(writer, sheet_name=sheet, index=False)
            _format_worksheet(writer.sheets[sheet])


def main() -> None:
    args = parse_args()
    if args.permutations <= 0:
        raise ValueError("--permutations must be greater than zero")
    if args.bootstrap_samples < 0:
        raise ValueError("--bootstrap-samples cannot be negative")

    paths = {
        "biohopr": args.biohopr_workbook.expanduser().resolve(),
        "bioasq": args.bioasq_workbook.expanduser().resolve(),
    }
    for path in paths.values():
        if not path.is_file():
            raise FileNotFoundError(path)

    exact_tables = []
    for benchmark, path in paths.items():
        questions = load_questions(path, benchmark)
        pairs = build_exact_pairs(questions, benchmark)
        exact_tables.append(exact_metric_observations(pairs, benchmark))
    exact_observations = pd.concat(exact_tables, ignore_index=True)

    configuration_tests, seed_tests = build_configuration_tests(
        exact_observations,
        args.permutations,
        args.bootstrap_samples,
        args.random_seed,
    )
    group_observations, group_issues = build_group_observations(
        exact_observations
    )
    group_tests = build_group_tests(
        group_observations,
        args.permutations,
        args.bootstrap_samples,
        args.random_seed,
    )

    configuration_tests = add_holm_correction(configuration_tests)
    seed_tests = add_holm_correction(seed_tests)
    group_tests = add_holm_correction(group_tests)
    output = args.output.expanduser().resolve()
    write_report(output, {
        "group_tests": group_tests,
        "configuration_tests": configuration_tests,
        "configuration_seed": seed_tests,
        "group_observations": group_observations,
        "exact_observations": exact_observations,
        "issues": group_issues,
    })
    print(f"Created {len(group_tests)} model-group tests.")
    print(f"Created {len(configuration_tests)} pooled configuration tests.")
    print(f"Created {len(seed_tests)} within-seed configuration tests.")
    print(f"Wrote {output}")


if __name__ == "__main__":
    main()
