"""Run BioASQ benchmark subsets against a base chat model.

Example:
    uv run python -u -m benchmarks.bioasq.run_base_llm \
        --dataset factoid_subset_49 --model gpt-5.4-mini --provider openai \
        --judge --output-dir benchmarks/bioasq/benchmark_results/base_llm
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from langchain_core.language_models import BaseChatModel
from langchain_core.prompts import (
    ChatPromptTemplate,
    HumanMessagePromptTemplate,
    SystemMessagePromptTemplate,
)
from pydantic import BaseModel, Field

from crossbar_llm.agent_tools.callback_handler import UsageMetricsCallback
from crossbar_llm.agent_tools.config import LLMConfig, ReasoningConfig
from crossbar_llm.agent_tools.llm_factory import LLMFactory

from .llm_judge_metrics import llm_judge, overlap_score


logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")

BENCH_DIR = Path(__file__).parent / "benchmark_questions"
DATASETS: dict[str, dict[str, Any]] = {
    f"{kind}_subset_{edition}": {
        "path": BENCH_DIR / f"{kind}_subset_{edition}.json",
        "question_field": "body",
        "reference_field": "exact_answer",
        "kind": kind,
    }
    for kind in ("factoid", "list")
    for edition in range(47, 52)
}
QuestionKind = Literal["factoid", "list"]
DEFAULT_JUDGE_MODEL = "meta-llama/llama-3.3-70b-instruct"
QUESTION_TIMEZONE = ZoneInfo("Europe/Istanbul")
TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read",
    "cache_write",
    "reasoning",
)


class FactoidOutput(BaseModel):
    answers: str = Field(
        ...,
        description="The concise final answer to the biomedical factoid question.",
    )
    natural_language_response: str = Field(
        ...,
        description=(
            "A fluent, self-contained, user-facing response that directly answers "
            "the question in natural prose. It must clearly present the answer from "
            "`answers` and must not introduce a different or conflicting answer."
        ),
    )
    reasoning: str = Field(
        ...,
        description="A concise explanation supporting the answer.",
    )


class ListOutput(BaseModel):
    answers: list[str] = Field(
        ...,
        description=(
            "A machine-readable list of the distinct entities or terms that directly "
            "answer the question. Each list element must contain exactly one answer "
            "item, without prose, explanations, numbering, or duplicate items."
        ),
    )
    natural_language_response: str = Field(
        ...,
        description=(
            "A fluent, self-contained, user-facing response that directly answers "
            "the question in natural prose. It must clearly present every item from "
            "`answers`, must not use list syntax, and must not introduce additional "
            "answer items that are absent from `answers`."
        ),
    )
    reasoning: str = Field(
        ...,
        description="A concise explanation supporting the listed answers.",
    )


ANSWER_PROMPT = ChatPromptTemplate.from_messages(
    [
        SystemMessagePromptTemplate.from_template(
            "You are a biomedical question-answering expert. Answer from your "
            "internal knowledge without claiming to have searched external sources. "
            "Return the answer and concise supporting reasoning in the requested "
            "structured format."
        ),
        HumanMessagePromptTemplate.from_template("{question}"),
    ]
)


def _existing_directory(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_dir():
        raise argparse.ArgumentTypeError(
            f"output path is not an existing directory: {path}"
        )
    return path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run a base LLM against BioASQ benchmark subsets."
    )
    parser.add_argument(
        "--dataset", choices=[*DATASETS, "all"], default="all"
    )
    parser.add_argument("--n", type=int, default=None)
    parser.add_argument("--judge", action="store_true")
    parser.add_argument(
        "--judge-model",
        default=DEFAULT_JUDGE_MODEL,
        help=(
            "Model used only for LLM-as-judge scoring. Defaults to OpenRouter's "
            "Llama 3.3 70B Instruct model."
        ),
    )
    parser.add_argument(
        "--judge-provider",
        default=None,
        help="Optional judge provider; inferred from --judge-model when omitted.",
    )
    parser.add_argument("--pacing", type=float, default=3.0)
    parser.add_argument(
        "--output-dir",
        "--output",
        dest="output_dir",
        type=_existing_directory,
        required=True,
        help="Existing directory where one JSON file per benchmark is written.",
    )
    parser.add_argument("--model", default="gpt-5.4-mini")
    parser.add_argument(
        "--provider", default=None, help="Inferred from --model when omitted."
    )
    parser.add_argument(
        "--reasoning",
        action="store_true",
        help="Enable reasoning for the evaluated model.",
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=("low", "medium", "high"),
        default="medium",
        help="Reasoning effort used when --reasoning is enabled.",
    )
    return parser.parse_args()


def _filename_component(value: str) -> str:
    component = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return component or "unnamed"


def _write_result(
    output_dir: Path,
    *,
    model_name: str,
    dataset_name: str,
    reasoning_enabled: bool,
    reasoning_effort: str,
    result: dict[str, Any],
    status: str = "Wrote",
) -> None:
    reasoning_suffix = (
        f"_reasoning_{reasoning_effort}" if reasoning_enabled else ""
    )
    filename = (
        f"base_llm_{_filename_component(dataset_name)}_"
        f"{_filename_component(model_name)}{reasoning_suffix}.json"
    )
    output_path = output_dir / filename
    temporary_path = output_path.with_suffix(f"{output_path.suffix}.tmp")
    temporary_path.write_text(
        json.dumps({dataset_name: result}, indent=2, default=str),
        encoding="utf-8",
    )
    temporary_path.replace(output_path)
    print(f"\n{status} {output_path}")


def _build_chat_model(args: argparse.Namespace) -> BaseChatModel:
    config = LLMConfig(
        model=args.model,
        provider=args.provider,
        temperature=0.0,
        reasoning=ReasoningConfig(
            enabled=args.reasoning,
            effort=args.reasoning_effort if args.reasoning else None,
        ),
    )
    return LLMFactory(config).get_base_model()


def _build_judge_model(args: argparse.Namespace) -> BaseChatModel:
    config = LLMConfig(
        model=args.judge_model,
        provider=args.judge_provider,
        temperature=0.0,
    )
    return LLMFactory(config).get_base_model()


def _normalize_reference(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        normalized: list[str] = []
        for item in value:
            normalized.extend(_normalize_reference(item))
        return normalized
    return [str(value)]


def _actual_model(aggregated_usage: dict[str, Any]) -> str | None:
    models = aggregated_usage.get("models_by_node", {}).get("unknown_node", [])
    return models[0] if models else None


async def _run_one(
    *,
    structured_model: Any,
    output_schema: type[FactoidOutput] | type[ListOutput],
    judge_model: BaseChatModel | None,
    question_id: str,
    question: str,
    reference: list[str],
    kind: QuestionKind,
    run_judge: bool,
    judge_name: str,
) -> dict[str, Any]:
    started = time.perf_counter()
    callback = UsageMetricsCallback(session_id=question_id)
    answer: str | list[str] | None = None
    natural_language_response: str | None = None
    reasoning = ""
    generated = ""
    answer_text = ""
    error: str | None = None

    try:
        messages = ANSWER_PROMPT.format_messages(question=question)
        raw_output = await structured_model.ainvoke(
            messages,
            config={"callbacks": [callback]},
        )
        output = (
            raw_output
            if isinstance(raw_output, output_schema)
            else output_schema.model_validate(raw_output)
        )
        answer = output.answers
        natural_language_response = output.natural_language_response.strip()
        reasoning = output.reasoning.strip()
        if isinstance(output, ListOutput):
            answer_text = natural_language_response
        else:
            answer_text = output.answers.strip()
        generated = natural_language_response

    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    usage_summary = callback.get_summary()
    aggregated_usage = usage_summary.get("aggregated_usage", {})
    actual_model = _actual_model(aggregated_usage)
    saved_usage = dict(aggregated_usage)
    saved_usage.pop("models_by_node", None)
    overlap = overlap_score(answer_text, reference, kind=kind)

    judge_verdict: dict[str, Any] | None = None
    if run_judge and generated and judge_model is not None:
        print(
            f"  [JUDGE] Requesting verdict from {judge_name}...",
            flush=True,
        )
        try:
            verdict = await llm_judge(
                question,
                generated,
                reference,
                judge_model,
                kind=kind,
            )
            judge_verdict = verdict.model_dump()
            print("  [JUDGE] Verdict received.", flush=True)
        except Exception as exc:
            judge_verdict = {"error": f"{type(exc).__name__}: {exc}"}
            print(f"  [JUDGE] Failed: {type(exc).__name__}: {exc}", flush=True)

    return {
        "id": question_id,
        "timestamp": datetime.now(QUESTION_TIMEZONE).isoformat(timespec="seconds"),
        "question": question,
        "reference": reference,
        "answer": answer,
        "natural_language_response": natural_language_response,
        "reasoning": reasoning,
        "error": error,
        "elapsed_s": round(time.perf_counter() - started, 1),
        "overlap": overlap,
        "judge": judge_verdict,
        "usage": saved_usage,
        "actual_model": actual_model,
    }


def _usage_totals(result: dict[str, Any]) -> dict[str, int]:
    totals = result.get("usage", {}).get("totals", {})
    return {field: int(totals.get(field, 0) or 0) for field in TOKEN_FIELDS}


def _aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    divisor = len(results) or 1
    judge_verdicts = [
        result["judge"]
        for result in results
        if result.get("judge") and "score" in result["judge"]
    ]
    judge_scores = [verdict["score"] for verdict in judge_verdicts]
    informativeness_scores = [
        verdict["informativeness"]
        for verdict in judge_verdicts
        if "informativeness" in verdict
    ]
    clarity_scores = [
        verdict["clarity"] for verdict in judge_verdicts if "clarity" in verdict
    ]
    token_totals = {
        field: sum(_usage_totals(result)[field] for result in results)
        for field in TOKEN_FIELDS
    }
    elapsed = [result["elapsed_s"] for result in results]
    return {
        "n": len(results),
        "n_completed": sum(
            bool(result["answer"]) and not result["error"] for result in results
        ),
        "hit_rate": sum(result["overlap"]["hit"] for result in results) / divisor,
        "mean_recall": (
            sum(result["overlap"]["recall"] for result in results) / divisor
        ),
        "mean_judge": (
            sum(judge_scores) / len(judge_scores) if judge_scores else None
        ),
        "mean_informativeness": (
            sum(informativeness_scores) / len(informativeness_scores)
            if informativeness_scores
            else None
        ),
        "mean_clarity": (
            sum(clarity_scores) / len(clarity_scores) if clarity_scores else None
        ),
        "usage_totals": token_totals,
        "mean_tokens": token_totals["total_tokens"] / divisor,
        "total_elapsed_s": sum(elapsed),
        "mean_elapsed_s": sum(elapsed) / len(elapsed) if elapsed else None,
        "max_elapsed_s": max(elapsed) if elapsed else None,
    }


def _build_dataset_result(
    args: argparse.Namespace,
    results: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    summary = _aggregate(results)
    actual_models = list(
        dict.fromkeys(
            result["actual_model"]
            for result in results
            if result.get("actual_model")
        )
    )
    result = {
        "engine": "base_llm",
        "requested_model": args.model,
        "provider": args.provider,
        "actual_models": actual_models,
        "reasoning": {
            "enabled": args.reasoning,
            "effort": args.reasoning_effort if args.reasoning else None,
        },
        "judge_model": args.judge_model if args.judge else None,
        "judge_provider": args.judge_provider if args.judge else None,
        **summary,
        "per_question": results,
    }
    return result, summary


def _print_question_detail(result: dict[str, Any], reference: list[str]) -> None:
    if result["answer"]:
        print("  [ANSWER]")
        print(f"    answer        : {result['answer']}")
        if result["natural_language_response"]:
            print(
                "    response      : "
                f"{result['natural_language_response']}"
            )
        print(f"    reasoning     : {result['reasoning']}")
    print("  [SCORING]")
    print(
        f"    overlap       : hit={result['overlap']['hit']}, "
        f"recall={result['overlap']['recall']:.2f}, "
        f"matched={len(result['overlap']['matched'])}/{len(reference)}"
    )
    judge = result["judge"]
    if judge:
        if "error" in judge:
            print(f"    judge         : error: {judge['error']}")
        else:
            print(
                f"    judge         : score={judge['score']}/5, "
                f"informativeness={judge['informativeness']}/5, "
                f"clarity={judge['clarity']}/5"
            )
    totals = _usage_totals(result)
    print("  [USAGE]")
    print(f"    actual model  : {result['actual_model']}")
    print(
        f"    input={totals['input_tokens']} output={totals['output_tokens']} "
        f"reasoning={totals['reasoning']} total={totals['total_tokens']}"
    )
    print(f"  [TIMING] {result['elapsed_s']:.1f}s")
    print(f"  [TIMESTAMP] {result['timestamp']}")
    if result["error"]:
        print(f"  [ERROR] {result['error']}")


def _print_aggregate(dataset_name: str, summary: dict[str, Any]) -> None:
    print(f"\n  --- {dataset_name} aggregate ---")
    print(f"  completed      : {summary['n_completed']}/{summary['n']}")
    print(f"  hit rate       : {summary['hit_rate']:.2f}")
    print(f"  mean recall    : {summary['mean_recall']:.2f}")
    if summary["mean_judge"] is not None:
        print(f"  mean judge     : {summary['mean_judge']:.2f}/5")
    if summary["mean_informativeness"] is not None:
        print(f"  informativeness: {summary['mean_informativeness']:.2f}/5")
    if summary["mean_clarity"] is not None:
        print(f"  clarity        : {summary['mean_clarity']:.2f}/5")
    totals = summary["usage_totals"]
    print(f"  input tokens   : {totals['input_tokens']:,}")
    print(f"  output tokens  : {totals['output_tokens']:,}")
    print(f"  reasoning      : {totals['reasoning']:,}")
    print(
        f"  total tokens   : {totals['total_tokens']:,} "
        f"(mean {summary['mean_tokens']:,.0f}/Q)"
    )
    if summary["mean_elapsed_s"] is not None:
        print(
            f"  response time  : {summary['mean_elapsed_s']:.1f}s mean, "
            f"{summary['max_elapsed_s']:.1f}s max"
        )


async def _amain(args: argparse.Namespace) -> int:
    model = _build_chat_model(args)
    structured_models = {
        "factoid": model.with_structured_output(FactoidOutput),
        "list": model.with_structured_output(ListOutput),
    }
    judge_model = _build_judge_model(args) if args.judge else None
    datasets = list(DATASETS) if args.dataset == "all" else [args.dataset]

    for dataset_name in datasets:
        dataset = DATASETS[dataset_name]
        items = json.loads(dataset["path"].read_text(encoding="utf-8"))
        if args.n is not None:
            items = items[: args.n]
        kind: QuestionKind = dataset["kind"]
        output_schema = FactoidOutput if kind == "factoid" else ListOutput
        structured_model = structured_models[kind]
        results: list[dict[str, Any]] = []

        print(f"\n=== base_llm: {dataset_name} ({len(items)} questions) ===")
        for index, item in enumerate(items, start=1):
            question_id = str(item["id"])
            question = item[dataset["question_field"]]
            reference = _normalize_reference(item[dataset["reference_field"]])
            if index > 1:
                await asyncio.sleep(args.pacing)
            print(f"\n[{index}/{len(items)}] ID: {question_id}")
            print(f"  Q: {question}")
            print(f"  expected ({len(reference)}): {reference[:8]}")

            result = await _run_one(
                structured_model=structured_model,
                output_schema=output_schema,
                judge_model=judge_model,
                question_id=question_id,
                question=question,
                reference=reference,
                kind=kind,
                run_judge=args.judge,
                judge_name=args.judge_model,
            )
            results.append(result)
            dataset_result, _ = _build_dataset_result(args, results)
            _write_result(
                args.output_dir,
                model_name=args.model,
                dataset_name=dataset_name,
                reasoning_enabled=args.reasoning,
                reasoning_effort=args.reasoning_effort,
                result=dataset_result,
                status=f"Checkpointed question {index}/{len(items)} to",
            )
            _print_question_detail(result, reference)

        dataset_result, summary = _build_dataset_result(args, results)
        _print_aggregate(dataset_name, summary)
        _write_result(
            args.output_dir,
            model_name=args.model,
            dataset_name=dataset_name,
            reasoning_enabled=args.reasoning,
            reasoning_effort=args.reasoning_effort,
            result=dataset_result,
            status="Wrote final result to",
        )
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_amain(parse_args())))


if __name__ == "__main__":
    main()
