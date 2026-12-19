"""Run BioASQ benchmark subsets through the unified CROSSBAR agent.

Example:
    uv run python -u -m benchmarks.bioasq.run_unified_agent \
        --dataset factoid_subset_49 \
        --model gpt-5.4-mini --provider openai \
        --limit 10 --judge \
        --output-dir benchmarks/bioasq/benchmark_results/unified_agent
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

from crossbar_llm.agent_tools.callback_handler import UsageMetricsCallback
from crossbar_llm.agent_tools.config import ModelsConfig
from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.schemas.common import ExecutionControl
from crossbar_llm.api.schemas.requests import AgentsConfig, DbSearchRequest
from crossbar_llm.api.services.agent_service import AgentService
from crossbar_llm.api.services.session_store import SessionStore
from crossbar_llm.orchestrator.llm import build_chat_model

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
    for edition in range(48, 51)
}

QuestionKind = Literal["factoid", "list"]
DEFAULT_JUDGE_MODEL = "meta-llama/llama-3.3-70b-instruct"
QUESTION_TIMEZONE = ZoneInfo("Europe/Istanbul")
AGENT_NAMES = ("knowledge_graph", "paperclip", "pubtator3")
TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cache_read",
    "cache_write",
    "reasoning",
)


def _existing_directory(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_dir():
        raise argparse.ArgumentTypeError(
            f"output path is not an existing directory: {path}"
        )
    return path


def _positive_int(value: str) -> int:
    parsed = int(value)
    if not 1 <= parsed <= 100:
        raise argparse.ArgumentTypeError("value must be between 1 and 100")
    return parsed


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run the unified agent against BioASQ benchmark subsets."
    )
    parser.add_argument("--dataset", choices=[*DATASETS, "all"], default="all")
    parser.add_argument("--n", type=int, default=None)
    parser.add_argument("--judge", action="store_true")
    parser.add_argument("--judge-model", default=DEFAULT_JUDGE_MODEL)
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
        help="Maximum time for each judge request (default: 180 seconds).",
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
        "--reasoning", action="store_true", help="Enable reasoning for all agents."
    )
    parser.add_argument(
        "--reasoning-effort",
        choices=("low", "medium", "high"),
        default="medium",
    )
    parser.add_argument(
        "--limit",
        type=_positive_int,
        default=10,
        help="Maximum rows returned by the Cypher agent (default: 10).",
    )
    parser.add_argument(
        "--max-documents",
        type=_positive_int,
        default=10,
        help="Maximum documents retrieved by each literature agent (default: 10).",
    )
    return parser.parse_args()


def _filename_component(value: str) -> str:
    component = re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("._")
    return component or "unnamed"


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


def _resolved_provider(model: str, provider: str | None) -> str:
    return provider or ModelsConfig().get_provider_by_model(model)


def _json_safe(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def _usage_totals(usage: dict[str, Any] | None) -> dict[str, int]:
    totals = (usage or {}).get("aggregated_usage", {}).get("totals", {})
    return {field: int(totals.get(field, 0) or 0) for field in TOKEN_FIELDS}


def _sum_usage(usages: list[dict[str, Any] | None]) -> dict[str, int]:
    return {
        field: sum(_usage_totals(usage)[field] for usage in usages)
        for field in TOKEN_FIELDS
    }


def _models_from_usage(usage: dict[str, Any] | None) -> list[str]:
    models_by_node = (usage or {}).get("aggregated_usage", {}).get(
        "models_by_node", {}
    )
    return list(
        dict.fromkeys(
            model
            for models in models_by_node.values()
            for model in (models if isinstance(models, list) else [])
        )
    )


def _agent_failures(response: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not response:
        return {}

    orchestration = response.get("orchestration") or {}
    agents = orchestration.get("agents") or {}
    routing = orchestration.get("routing") or {}
    skipped = routing.get("skipped") or {}
    failures: dict[str, dict[str, Any]] = {}

    for agent_name in AGENT_NAMES:
        agent_result = agents.get(agent_name)
        if agent_result and agent_result.get("status") != "completed":
            failures[agent_name] = {
                "status": agent_result.get("status"),
                "reasons": agent_result.get("warnings") or ["No reason reported."],
            }
        elif agent_name in skipped:
            failures[agent_name] = {
                "status": "skipped",
                "reasons": [str(skipped[agent_name])],
            }
        elif agent_result is None:
            failures[agent_name] = {
                "status": "missing",
                "reasons": [
                    "The API returned neither an agent result nor a skip reason."
                ],
            }
    return failures


def _usage_views(response: dict[str, Any] | None) -> dict[str, Any]:
    if not response:
        return {
            "unified": {},
            "agents": {agent_name: {} for agent_name in AGENT_NAMES},
            "orchestrator": {},
        }
    orchestration = response.get("orchestration") or {}
    agents = orchestration.get("agents") or {}
    return {
        "unified": response.get("usage") or {},
        "agents": {
            agent_name: (agents.get(agent_name) or {}).get("usage") or {}
            for agent_name in AGENT_NAMES
        },
        "orchestrator": orchestration.get("usage") or {},
    }


async def _judge_answer(
    *,
    args: argparse.Namespace,
    question_id: str,
    question: str,
    generated: str,
    reference: list[str],
    kind: QuestionKind,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    if not args.judge or not generated:
        return None, {}

    callback = UsageMetricsCallback(session_id=f"{question_id}:judge", strict=False)
    judge_model = build_chat_model(
        model=args.judge_model,
        provider=args.judge_provider,
        callbacks=[callback],
    )
    print(
        f"  [JUDGE] Requesting verdict from {args.judge_model} "
        f"(timeout: {args.judge_timeout:g}s)...",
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
            timeout=args.judge_timeout,
        )
        print("  [JUDGE] Verdict received.", flush=True)
        return verdict.model_dump(), callback.get_summary()
    except TimeoutError:
        message = f"Judge request timed out after {args.judge_timeout:g} seconds"
        print(f"  [JUDGE] {message}.", flush=True)
        return {"error": message}, callback.get_summary()
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        print(f"  [JUDGE] Failed: {message}", flush=True)
        return {"error": message}, callback.get_summary()


async def _run_one(
    *,
    args: argparse.Namespace,
    service: AgentService,
    session_store: SessionStore,
    browser_id: str,
    provider: str,
    question_id: str,
    question: str,
    reference: list[str],
    kind: QuestionKind,
) -> dict[str, Any]:
    started = time.perf_counter()
    session = session_store.create_session(browser_id)
    events: list[dict[str, Any]] = []
    response_data: dict[str, Any] | None = None
    error: str | None = None

    async def capture_event(event: str, data: dict[str, Any]) -> None:
        events.append(
            {
                "timestamp": datetime.now(QUESTION_TIMEZONE).isoformat(
                    timespec="seconds"
                ),
                "elapsed_s": round(time.perf_counter() - started, 3),
                "event": event,
                "data": _json_safe(data),
            }
        )

    payload = DbSearchRequest(
        question=question,
        execution_mode=ExecutionControl.GENERATE_AND_RUN,
        provider=provider,
        model=args.model,
        top_k=args.limit,
        reasoning_enabled=args.reasoning,
        reasoning_effort=args.reasoning_effort if args.reasoning else None,
        agents=AgentsConfig(
            knowledge_graph=True,
            paperclip=True,
            pubtator3=True,
        ),
    )

    try:
        response = await service.run_db(
            session_id=session.session_id,
            browser_id=browser_id,
            payload=payload,
            emit=capture_event,
        )
        response_data = response.model_dump(mode="json")
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        session_store.delete_session(session.session_id, browser_id)

    generated = (response_data or {}).get("final_answer") or ""
    overlap = overlap_score(generated, reference, kind=kind)
    judge_verdict, judge_usage = await _judge_answer(
        args=args,
        question_id=question_id,
        question=question,
        generated=generated,
        reference=reference,
        kind=kind,
    )
    usage = _usage_views(response_data)
    failures = _agent_failures(response_data)
    if error:
        failures["unified_agent"] = {"status": "failed", "reasons": [error]}

    return {
        "id": question_id,
        "timestamp": datetime.now(QUESTION_TIMEZONE).isoformat(timespec="seconds"),
        "question": question,
        "reference": reference,
        "generated": generated,
        "status": (response_data or {}).get("status", "failed"),
        "error": error,
        "agent_failures": failures,
        "elapsed_s": round(time.perf_counter() - started, 1),
        "overlap": overlap,
        "judge": judge_verdict,
        "usage": usage["unified"],
        "agent_usage": usage["agents"],
        "orchestrator_usage": usage["orchestrator"],
        "judge_usage": judge_usage,
        "intermediate_steps": events,
        "api_response": response_data,
    }


def _aggregate(results: list[dict[str, Any]]) -> dict[str, Any]:
    divisor = len(results) or 1
    judge_verdicts = [
        result["judge"]
        for result in results
        if result.get("judge") and "score" in result["judge"]
    ]
    elapsed = [result["elapsed_s"] for result in results]
    unified_usage = _sum_usage([result.get("usage") for result in results])
    agent_usage = {
        agent_name: _sum_usage(
            [result.get("agent_usage", {}).get(agent_name) for result in results]
        )
        for agent_name in AGENT_NAMES
    }
    orchestrator_usage = _sum_usage(
        [result.get("orchestrator_usage") for result in results]
    )
    judge_usage = _sum_usage([result.get("judge_usage") for result in results])

    def mean_judge_field(field: str) -> float | None:
        values = [verdict[field] for verdict in judge_verdicts if field in verdict]
        return sum(values) / len(values) if values else None

    return {
        "n": len(results),
        "n_completed": sum(
            result.get("status") == "completed" and bool(result.get("generated"))
            for result in results
        ),
        "n_with_agent_failures": sum(
            bool(result.get("agent_failures")) for result in results
        ),
        "hit_rate": sum(result["overlap"]["hit"] for result in results) / divisor,
        "mean_recall": (
            sum(result["overlap"]["recall"] for result in results) / divisor
        ),
        "mean_judge": mean_judge_field("score"),
        "mean_informativeness": mean_judge_field("informativeness"),
        "mean_clarity": mean_judge_field("clarity"),
        "usage_totals": unified_usage,
        "agent_usage_totals": agent_usage,
        "orchestrator_usage_totals": orchestrator_usage,
        "judge_usage_totals": judge_usage,
        "mean_tokens": unified_usage["total_tokens"] / divisor,
        "total_elapsed_s": round(sum(elapsed), 1),
        "mean_elapsed_s": sum(elapsed) / len(elapsed) if elapsed else None,
        "max_elapsed_s": max(elapsed) if elapsed else None,
    }


def _build_dataset_result(
    args: argparse.Namespace,
    provider: str,
    results: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    summary = _aggregate(results)
    actual_models = list(
        dict.fromkeys(
            model
            for result in results
            for model in _models_from_usage(result.get("usage"))
        )
    )
    dataset_result = {
        "engine": "unified_agent",
        "requested_model": args.model,
        "provider": provider,
        "actual_models": actual_models,
        "agents": list(AGENT_NAMES),
        "cypher_limit": args.limit,
        "literature": {
            "max_documents_per_agent": args.max_documents,
            "abstracts_only": True,
            "paperclip_use_map": False,
        },
        "reasoning": {
            "enabled": args.reasoning,
            "effort": args.reasoning_effort if args.reasoning else None,
        },
        "judge": {
            "enabled": args.judge,
            "model": args.judge_model if args.judge else None,
            "provider": args.judge_provider if args.judge else None,
            "timeout_seconds": args.judge_timeout if args.judge else None,
        },
        **summary,
        "per_question": results,
    }
    return dataset_result, summary


def _write_result(
    output_dir: Path,
    *,
    args: argparse.Namespace,
    dataset_name: str,
    result: dict[str, Any],
    status: str,
) -> None:
    reasoning_suffix = (
        f"_reasoning_{args.reasoning_effort}" if args.reasoning else ""
    )
    filename = (
        f"unified_agent_{_filename_component(dataset_name)}_"
        f"{_filename_component(args.model)}{reasoning_suffix}.json"
    )
    output_path = output_dir / filename
    temporary_path = output_path.with_suffix(f"{output_path.suffix}.tmp")
    temporary_path.write_text(
        json.dumps({dataset_name: result}, indent=2, default=str),
        encoding="utf-8",
    )
    temporary_path.replace(output_path)
    print(f"\n{status} {output_path}", flush=True)


def _print_question_detail(result: dict[str, Any]) -> None:
    print(f"  status         : {result['status']}")
    print(f"  answer         : {result['generated']}")
    print(
        f"  overlap        : hit={result['overlap']['hit']}, "
        f"recall={result['overlap']['recall']:.2f}"
    )
    if result["agent_failures"]:
        print(f"  agent failures : {result['agent_failures']}")
    totals = _usage_totals(result["usage"])
    print(
        f"  usage          : input={totals['input_tokens']} "
        f"output={totals['output_tokens']} reasoning={totals['reasoning']} "
        f"total={totals['total_tokens']}"
    )
    print(f"  elapsed        : {result['elapsed_s']:.1f}s")
    if result["error"]:
        print(f"  error          : {result['error']}")


def _print_aggregate(dataset_name: str, summary: dict[str, Any]) -> None:
    print(f"\n--- {dataset_name} aggregate ---")
    print(f"completed          : {summary['n_completed']}/{summary['n']}")
    print(f"agent failures     : {summary['n_with_agent_failures']}/{summary['n']}")
    print(f"hit rate           : {summary['hit_rate']:.2f}")
    print(f"mean recall        : {summary['mean_recall']:.2f}")
    if summary["mean_judge"] is not None:
        print(f"mean judge         : {summary['mean_judge']:.2f}/5")
    totals = summary["usage_totals"]
    print(f"unified tokens     : {totals['total_tokens']:,}")
    for agent_name, agent_totals in summary["agent_usage_totals"].items():
        print(f"{agent_name:18}: {agent_totals['total_tokens']:,} tokens")
    print(
        f"orchestrator tokens: "
        f"{summary['orchestrator_usage_totals']['total_tokens']:,}"
    )
    if summary["judge_usage_totals"]["total_tokens"]:
        print(f"judge tokens       : {summary['judge_usage_totals']['total_tokens']:,}")


async def _amain(args: argparse.Namespace) -> int:
    provider = _resolved_provider(args.model, args.provider)
    if args.judge:
        args.judge_provider = _resolved_provider(
            args.judge_model, args.judge_provider
        )
    settings = Settings().model_copy(
        update={
            "paperclip_max_documents": args.max_documents,
            "pubtator3_max_documents": args.max_documents,
            "paperclip_abstracts_only": True,
            "pubtator3_abstracts_only": True,
            "paperclip_use_map": False,
            "orchestrator_history_turns": 0,
        }
    )
    session_store = SessionStore(
        ttl_minutes=settings.session_ttl_minutes,
        max_sessions_per_user=1,
    )
    service = AgentService(settings=settings, session_store=session_store)
    browser_id = "bioasq-unified-benchmark"
    datasets = list(DATASETS) if args.dataset == "all" else [args.dataset]

    try:
        for dataset_name in datasets:
            dataset = DATASETS[dataset_name]
            items = json.loads(dataset["path"].read_text(encoding="utf-8"))
            if args.n is not None:
                items = items[: args.n]
            kind: QuestionKind = dataset["kind"]
            results: list[dict[str, Any]] = []

            print(
                f"\n=== unified_agent: {dataset_name} "
                f"({len(items)} questions) ===",
                flush=True,
            )
            for index, item in enumerate(items, start=1):
                if index > 1:
                    await asyncio.sleep(args.pacing)
                question_id = str(item["id"])
                question = item[dataset["question_field"]]
                reference = _normalize_reference(item[dataset["reference_field"]])
                print(f"\n[{index}/{len(items)}] ID: {question_id}", flush=True)
                print(f"  Q: {question}", flush=True)
                print(f"  expected ({len(reference)}): {reference[:8]}", flush=True)

                result = await _run_one(
                    args=args,
                    service=service,
                    session_store=session_store,
                    browser_id=browser_id,
                    provider=provider,
                    question_id=question_id,
                    question=question,
                    reference=reference,
                    kind=kind,
                )
                results.append(result)
                dataset_result, _ = _build_dataset_result(args, provider, results)
                _write_result(
                    args.output_dir,
                    args=args,
                    dataset_name=dataset_name,
                    result=dataset_result,
                    status=f"Checkpointed question {index}/{len(items)} to",
                )
                _print_question_detail(result)

            dataset_result, summary = _build_dataset_result(args, provider, results)
            _print_aggregate(dataset_name, summary)
            _write_result(
                args.output_dir,
                args=args,
                dataset_name=dataset_name,
                result=dataset_result,
                status="Wrote final result to",
            )
    finally:
        await service.aclose()
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(_amain(parse_args())))


if __name__ == "__main__":
    main()
