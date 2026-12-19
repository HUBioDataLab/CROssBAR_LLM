"""Run BioHopR benchmarks against the PubTator3 literature agent.

Usage:
    uv run python -m benchmarks.biohopr.run_pubtator3 \
        --dataset disease_protein_drug_49 --n 3 --mode abstracts
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Literal, cast

from crossbar_llm.agent_tools.config import ReasoningConfig
from crossbar_llm.pubtator3_tools.agent import (
    _always_sufficient_evaluator,
    build_graph,
)
from crossbar_llm.pubtator3_tools.llm import build_chat_model
from crossbar_llm.pubtator3_tools.schemas import PubTator3State
from crossbar_llm.pubtator3_tools.usage import ainvoke_with_usage_capture

from benchmarks.bioasq.llm_judge_metrics import llm_judge, overlap_score


logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")

BENCH_DIR = Path(__file__).parent / "benchmark_questions"
DATASETS: dict[str, dict] = {
    f"{relation_path}_{edition}": {
        "path": BENCH_DIR / f"{relation_path}_{edition}.json",
        "question_field": "hop2_question_multi",
        "reference_field": "answer",
        "kind": "list",
    }
    for relation_path in (
        "disease_protein_drug",
        "drug_protein_disease",
        "protein_disease_drug",
    )
    for edition in range(48, 51)
}
QuestionKind = Literal["list"]
DEFAULT_JUDGE_MODEL = "meta-llama/llama-3.3-70b-instruct"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the PubTator3 agent against BioHopR benchmark subsets."
    )
    parser.add_argument(
        "--dataset",
        choices=[*DATASETS, "all"],
        default="all",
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
    parser.add_argument(
        "--judge-timeout",
        type=float,
        default=180.0,
        metavar="SECONDS",
        help="Maximum total time for each judge request (default: 60 seconds).",
    )
    parser.add_argument("--no-depth-eval", action="store_true")
    parser.add_argument("--max-documents", type=int, default=10)
    parser.add_argument(
        "--max-partners",
        type=int,
        default=3,
        help="Maximum relation partners explored per question.",
    )
    parser.add_argument("--pacing", type=float, default=3.0)
    parser.add_argument(
        "--output-dir",
        "--output",
        dest="output_dir",
        type=_existing_directory,
        default=None,
        help="Existing directory where one JSON file per benchmark is written.",
    )
    parser.add_argument(
        "--mode",
        choices=("abstracts", "full_text", "both"),
        default="abstracts",
    )
    parser.add_argument("--model", default="gpt-5.4-mini")
    parser.add_argument(
        "--provider",
        default=None,
        help="Inferred from --model when omitted.",
    )
    parser.add_argument(
        "--reasoning",
        action="store_true",
        help="Enable reasoning for the agent model.",
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=("low", "medium", "high"),
        default="medium",
        help="Reasoning effort used when --reasoning is enabled.",
    )
    return parser.parse_args()


def _existing_directory(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_dir():
        raise argparse.ArgumentTypeError(
            f"output path is not an existing directory: {path}"
        )
    return path


def _filename_component(value: str) -> str:
    component = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return component or "unnamed"


def _write_result(
    output_dir: Path | None,
    *,
    model_name: str,
    dataset_name: str,
    reasoning_enabled: bool,
    reasoning_effort: str,
    result: dict,
    status: str = "Wrote",
) -> None:
    if output_dir is None:
        raise ValueError("output_dir must be specified to write results")

    if reasoning_enabled:
        reasoning_suffix = (
            f"reasoning_{reasoning_effort}"
        )
        filename = (
            f"pubtator3_{_filename_component(dataset_name)}_"
            f"{_filename_component(model_name)}_{reasoning_suffix}.json"
        )
    else:
        filename = (
            f"pubtator3_{_filename_component(dataset_name)}_"
            f"{_filename_component(model_name)}.json"
        )
    
    output_path = output_dir / filename
    temporary_path = output_path.with_suffix(f"{output_path.suffix}.tmp")
    temporary_path.write_text(
        json.dumps({dataset_name: result}, indent=2, default=str),
        encoding="utf-8",
    )
    temporary_path.replace(output_path)
    print(f"\n{status} {output_path}")


def _build_chat_model(args: argparse.Namespace):
    """Build the LLM through PubTator3's own model factory."""
    reasoning = ReasoningConfig(
        enabled=args.reasoning,
        effort=args.reasoning_effort if args.reasoning else None,
    )
    return build_chat_model(
        model=args.model,
        provider=args.provider,
        reasoning=reasoning,
    )


def _build_judge_model(args: argparse.Namespace):
    """Build a judge that is independent from the agent's chat model."""
    return build_chat_model(
        model=args.judge_model,
        provider=args.judge_provider,
    )


async def _run_one(
    *,
    graph,
    judge_model,
    question: str,
    reference: list[str],
    kind: QuestionKind,
    run_judge: bool,
    judge_name: str,
    judge_timeout: float,
) -> dict:
    started = time.perf_counter()
    raw_state: dict = {}
    usage: dict = {}
    error: str | None = None
    try:
        # This helper installs LangChain's usage callback context around the
        # graph, so build_chat_model does not need an explicit usage callback.
        raw_state, usage = await ainvoke_with_usage_capture(
            graph, {"question": question, "warnings": []}
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"

    state = cast(PubTator3State, raw_state)
    generated = state.get("final_answer") or ""
    overlap = overlap_score(generated, reference, kind=kind)

    judge_verdict: dict | None = None
    if run_judge and generated and judge_model is not None:
        print(
            f"  [JUDGE] Requesting verdict from {judge_name} "
            f"(timeout: {judge_timeout:g}s)...",
            flush=True,
        )
        try:
            verdict = await asyncio.wait_for(
                llm_judge(
                    question,
                    generated,
                    reference,
                    judge_model,
                    kind=kind,
                ),
                timeout=judge_timeout,
            )
            judge_verdict = verdict.model_dump()
            print("  [JUDGE] Verdict received.", flush=True)
        except TimeoutError:
            message = f"Judge request timed out after {judge_timeout:g} seconds"
            judge_verdict = {"error": message}
            print(f"  [JUDGE] {message}.", flush=True)
        except Exception as exc:
            judge_verdict = {"error": f"{type(exc).__name__}: {exc}"}
            print(f"  [JUDGE] Failed: {type(exc).__name__}: {exc}", flush=True)

    passages = state.get("passages") or []
    section_counts: dict[str, int] = {}
    for passage in passages:
        section_counts[passage.section] = section_counts.get(passage.section, 0) + 1

    return {
        "question": question,
        "reference": reference,
        "generated": generated,
        "error": error,
        "elapsed_s": round(time.perf_counter() - started, 1),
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
            "top_partners": [
                {
                    "source": partner.source,
                    "target": partner.target,
                    "publications": partner.publications,
                }
                for partner in (state.get("partners") or [])[:5]
            ],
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
            "sections_after": state.get("sections"),
            "full_text_after": bool(state.get("full_text")),
        },
        "warnings": list(state.get("warnings") or []),
        "overlap": overlap,
        "judge": judge_verdict,
        "tokens": {
            "input": usage.get("input_tokens", 0),
            "output": usage.get("output_tokens", 0),
            "reasoning": usage.get("reasoning_tokens", 0),
            "cache_read": usage.get("cache_read_tokens", 0),
            "total": usage.get("total_tokens", 0),
        },
    }


def _print_question_detail(result: dict, reference: list[str]) -> None:
    router = result["router"]
    print("  [ROUTING]")
    print(f"    type          : {router['question_type']}")
    if router["rationale"]:
        print(f"    rationale     : {router['rationale']!r}")
    if router["mentions"]:
        mentions = [
            f"{item['text']}({item['type']}{',' + item['role'] if item['role'] else ''})"
            for item in router["mentions"]
        ]
        print(f"    mentions      : [{', '.join(mentions)}]")
    for label, key in (
        ("relation", "relation"),
        ("e2_type", "e2_type"),
        ("keyword_query", "keyword_query"),
    ):
        if router[key]:
            print(f"    {label:<14}: {router[key]!r}")
    print(f"    full_text     : {router['full_text']}")
    if router["sections"]:
        print(f"    sections      : {router['sections']}")

    resolved = result["resolve"]["resolved"]
    unresolved = result["resolve"]["unresolved"]
    if resolved or unresolved:
        print("  [RESOLVE]")
        if resolved:
            pairs = ", ".join(
                f"{key!r} -> {value}" for key, value in resolved.items()
            )
            print(f"    resolved      : {pairs}")
        if unresolved:
            print(f"    unresolved    : {unresolved}")

    partners = result["partner_discovery"]
    if partners["n_partners"]:
        print("  [PARTNER_DISCOVERY]")
        for partner in partners["top_partners"]:
            print(
                f"    - {partner['source']} -> {partner['target']} "
                f"(pubs={partner['publications']})"
            )

    search = result["search"]
    if search["queries_used"] or search["n_pmids"]:
        print("  [SEARCH]")
        for query in search["queries_used"]:
            print(f"    query         : {query!r}")
        print(f"    total_hits    : {search['total_articles']}")
        print(f"    unique_pmids  : {search['n_pmids']}")

    exported = result["export"]
    if exported["n_documents"]:
        print("  [EXPORT]")
        print(f"    documents     : {exported['n_documents']}")
        print(f"    passages      : {exported['n_passages']}")
        print(f"    relations     : {exported['n_relations']}")
        print(f"    sections      : {exported['section_breakdown']}")

    _print_common_result(result, reference)


def _print_common_result(result: dict, reference: list[str]) -> None:
    if result["generated"]:
        print("  [SYNTHESIZE]")
        lines = result["generated"].splitlines()
        print(
            f"    answer ({len(result['generated'])} chars, {len(lines)} lines):"
        )
        for line in lines[:12]:
            print(f"      {line}")
        if len(lines) > 12:
            print(f"      ... ({len(lines) - 12} more lines)")

    evaluation = result["evaluate"]
    print("  [EVALUATE]")
    if evaluation["depth_sufficient"] is None:
        reason = (
            "out_of_scope"
            if result["router"]["question_type"] == "out_of_scope"
            else "evaluator node not reached"
        )
        print(f"    verdict       : skipped ({reason})")
    elif evaluation["depth_skip_reason"]:
        print(f"    verdict       : skipped - {evaluation['depth_skip_reason']}")
    else:
        verdict = (
            "sufficient" if evaluation["depth_sufficient"] else "INSUFFICIENT"
        )
        print(f"    verdict       : {verdict}")
        if evaluation["depth_missing"]:
            print(f"    missing       : {evaluation['depth_missing']!r}")
        if evaluation["refinement_attempted"]:
            print(
                "    refinement    : TRIGGERED - "
                f"full_text={evaluation['full_text_after']}, "
                f"sections={evaluation['sections_after']}"
            )

    _print_scoring_and_cost(result, reference)


def _print_scoring_and_cost(result: dict, reference: list[str]) -> None:
    print("  [SCORING]")
    print(
        f"    overlap       : hit={result['overlap']['hit']}, "
        f"recall={result['overlap']['recall']:.2f}, "
        f"matched={len(result['overlap']['matched'])}/{len(reference)}"
    )
    if result["overlap"]["matched"]:
        print(f"    matched       : {result['overlap']['matched']}")
    if result["overlap"]["missed"]:
        print(f"    missed        : {result['overlap']['missed'][:5]}")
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
    tokens = result["tokens"]
    if tokens["total"]:
        print("  [TOKENS]")
        print(
            f"    input={tokens['input']} output={tokens['output']} "
            f"reasoning={tokens['reasoning']} total={tokens['total']}"
        )
    print(f"  [TIMING] {result['elapsed_s']:.1f}s")
    if result["warnings"]:
        print(f"  [WARNINGS] {result['warnings']}")
    if result["error"]:
        print(f"  [ERROR] {result['error']}")


def _aggregate(results: list[dict]) -> dict:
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
    total_input = sum(result["tokens"]["input"] for result in results)
    total_output = sum(result["tokens"]["output"] for result in results)
    total_tokens = sum(result["tokens"]["total"] for result in results)
    elapsed = [result["elapsed_s"] for result in results]
    return {
        "n": len(results),
        "n_completed": sum(
            bool(result["generated"]) and not result["error"] for result in results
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
        "total_input_tokens": total_input,
        "total_output_tokens": total_output,
        "total_tokens": total_tokens,
        "mean_tokens": total_tokens / divisor,
        "total_elapsed_s": sum(elapsed),
        "mean_elapsed_s": sum(elapsed) / len(elapsed) if elapsed else None,
        "max_elapsed_s": max(elapsed) if elapsed else None,
    }


def _build_dataset_result(
    args: argparse.Namespace,
    modes: list[str],
    results_by_mode: dict[str, list[dict]],
) -> tuple[dict, dict[str, dict]]:
    summaries = {mode: _aggregate(results_by_mode[mode]) for mode in modes}
    result = {
        "engine": "pubtator3",
        "agent_model": args.model,
        "agent_provider": args.provider,
        "reasoning": {
            "enabled": args.reasoning,
            "effort": args.reasoning_effort if args.reasoning else None,
        },
        "judge_model": args.judge_model if args.judge else None,
        "judge_provider": args.judge_provider if args.judge else None,
        "judge_timeout_s": args.judge_timeout if args.judge else None,
        "modes": modes,
        "per_mode": {
            mode: {
                **summaries[mode],
                "per_question": results_by_mode[mode],
            }
            for mode in modes
        },
    }
    return result, summaries


def _print_aggregate(dataset: str, mode: str, summary: dict) -> None:
    print(f"\n  --- {dataset} aggregate ({mode}) ---")
    print(f"  completed     : {summary['n_completed']}/{summary['n']}")
    print(f"  hit rate      : {summary['hit_rate']:.2f}")
    print(f"  mean recall   : {summary['mean_recall']:.2f}")
    if summary["mean_judge"] is not None:
        print(f"  mean judge    : {summary['mean_judge']:.2f}/5")
    if summary["mean_informativeness"] is not None:
        print(f"  informativeness: {summary['mean_informativeness']:.2f}/5")
    if summary["mean_clarity"] is not None:
        print(f"  clarity       : {summary['mean_clarity']:.2f}/5")
    print(f"  input tokens  : {summary['total_input_tokens']:,}")
    print(f"  output tokens : {summary['total_output_tokens']:,}")
    print(
        f"  total tokens  : {summary['total_tokens']:,} "
        f"(mean {summary['mean_tokens']:,.0f}/Q)"
    )
    if summary["mean_elapsed_s"] is not None:
        print(
            f"  response time : {summary['mean_elapsed_s']:.1f}s mean, "
            f"{summary['max_elapsed_s']:.1f}s max"
        )


def _print_comparison(dataset: str, abstract: dict, full_text: dict) -> None:
    print(f"\n  --- {dataset}: abstracts vs full_text ---")
    rows = [
        ("completed", f"{abstract['n_completed']}/{abstract['n']}", f"{full_text['n_completed']}/{full_text['n']}"),
        ("hit rate", f"{abstract['hit_rate']:.2f}", f"{full_text['hit_rate']:.2f}"),
        ("mean recall", f"{abstract['mean_recall']:.2f}", f"{full_text['mean_recall']:.2f}"),
        ("total tokens", f"{abstract['total_tokens']:,}", f"{full_text['total_tokens']:,}"),
        ("tokens / Q", f"{abstract['mean_tokens']:,.0f}", f"{full_text['mean_tokens']:,.0f}"),
    ]
    print(f"  {'metric':<14} {'abstracts':>14} {'full_text':>14}")
    for label, abstract_value, full_text_value in rows:
        print(f"  {label:<14} {abstract_value:>14} {full_text_value:>14}")


async def _amain(args: argparse.Namespace) -> int:
    model = _build_chat_model(args)
    judge_model = _build_judge_model(args) if args.judge else None
    graph_kwargs = {}
    if args.no_depth_eval:
        graph_kwargs["evaluator"] = _always_sufficient_evaluator

    modes = ["abstracts", "full_text"] if args.mode == "both" else [args.mode]
    graphs = {
        mode: build_graph(
            chat_model=model,
            max_partners=args.max_partners,
            max_documents=args.max_documents,
            abstracts_only=(mode == "abstracts"),
            **graph_kwargs,
        )
        for mode in modes
    }
    datasets = list(DATASETS) if args.dataset == "all" else [args.dataset]
    all_results: dict[str, dict] = {}

    for dataset_name in datasets:
        dataset = DATASETS[dataset_name]
        items = json.loads(dataset["path"].read_text(encoding="utf-8"))
        if args.n is not None:
            items = items[: args.n]
        results_by_mode: dict[str, list[dict]] = {mode: [] for mode in modes}

        print(
            f"\n=== pubtator3 BioHopR: {dataset_name} "
            f"({len(items)} questions) ==="
        )
        for index, item in enumerate(items, start=1):
            question = item[dataset["question_field"]]
            reference = item[dataset["reference_field"]]
            if isinstance(reference, str):
                reference = [reference]
            if index > 1:
                await asyncio.sleep(args.pacing)
            print(f"\n[{index}/{len(items)}] Q: {question}")
            print(f"  expected ({len(reference)}): {reference[:8]}")

            for mode_index, mode in enumerate(modes):
                if mode_index > 0:
                    await asyncio.sleep(args.pacing)
                print(f"\n  -- mode: {mode} --")
                result = await _run_one(
                    graph=graphs[mode],
                    judge_model=judge_model,
                    question=question,
                    reference=reference,
                    kind=dataset["kind"],
                    run_judge=args.judge,
                    judge_name=args.judge_model,
                    judge_timeout=args.judge_timeout,
                )
                result["mode"] = mode
                results_by_mode[mode].append(result)
                all_results[dataset_name], _ = _build_dataset_result(
                    args, modes, results_by_mode
                )
                _write_result(
                    args.output_dir,
                    model_name=args.model,
                    dataset_name=dataset_name,
                    reasoning_enabled=args.reasoning,
                    reasoning_effort=args.reasoning_effort,
                    result=all_results[dataset_name],
                    status=f"Checkpointed question {index}/{len(items)} ({mode}) to",
                )
                _print_question_detail(result, reference)

        all_results[dataset_name], summaries = _build_dataset_result(
            args, modes, results_by_mode
        )
        for mode in modes:
            _print_aggregate(dataset_name, mode, summaries[mode])
        if len(modes) == 2:
            _print_comparison(
                dataset_name,
                summaries["abstracts"],
                summaries["full_text"],
            )
        _write_result(
            args.output_dir,
            model_name=args.model,
            dataset_name=dataset_name,
            reasoning_enabled=args.reasoning,
            reasoning_effort=args.reasoning_effort,
            result=all_results[dataset_name],
            status="Wrote final result to",
        )
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_amain(parse_args())))


if __name__ == "__main__":
    main()
