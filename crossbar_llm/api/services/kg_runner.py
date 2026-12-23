"""Running the knowledge-graph (Cypher) agent as one agent among several."""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from langgraph.graph.state import CompiledStateGraph

from crossbar_llm.api.schemas.responses import AgentRunResult

INTERRUPT_KEY = "__interrupt__"

# Past tense: LangGraph reports a node once it has finished.
KG_STEP_LABELS: dict[str, str] = {
    "biological_relevance_validation": "Checked domain relevance",
    "entity_resolution": "Resolved entities in the graph",
    "generate_cypher": "Generated a Cypher query",
    "validate_cypher": "Validated the query against the schema",
    "error_correction": "Corrected the query",
    "web_search": "Searched the web for query hints",
    "human_review": "Applied your review",
    "execute_cypher": "Ran the query on CROssBARv2",
    "answer": "Interpreted the graph results",
    "follow_up_questions": "Suggested follow-up questions",
    "fail": "Could not build a working query",
}

KG_FALLBACK_FAILURE = "The Knowledge Graph agent could not answer this question."


def initial_kg_state(
    *,
    question: str,
    execution_mode: str,
    cypher_mode: str,
    vector_index: str | None = None,
    embedding: list[float] | None = None,
) -> dict[str, Any]:
    """The Cypher agent's input state for one new question."""
    return {
        "question": question,
        # Reset per question. The session checkpointer carries every key
        # forward between questions, and the relevance node skips itself
        # when a verdict is already present — so a stale verdict here would
        # silently apply the PREVIOUS question's relevance to this one.
        "biological_relevance": None,
        "resolved_entities": None,
        "cypher_mode": cypher_mode,
        "vector_index": vector_index,
        "embedding": embedding,
        "current_cypher": "",
        "retry_count": 0,
        "recent_questions": [],
        "is_ok": False,
        "cypher_attempts": [],
        "no_valid_schema_path": False,
        "execution_result": None,
        "final_answer": None,
        "web_search_used": False,
        "web_search_result": None,
        "nodes": [],
        "node_properties": [],
        "edges": [],
        "edge_properties": [],
        "execution_mode": execution_mode,
    }


async def stream_kg_graph(
    graph: CompiledStateGraph,
    graph_input: Any,
    config: dict[str, Any],
    on_step: Callable[[str], Awaitable[None]],
) -> dict[str, Any]:
    """`graph.ainvoke`, but calling `on_step` as each node finishes.

    Mirrors how `ainvoke` builds its result from the same two stream modes —
    the latest `values` snapshot, plus `__interrupt__` when the graph paused —
    so callers see exactly the state they would have got from `ainvoke`.
    """
    latest: dict[str, Any] = {}
    interrupts: list[Any] = []
    async for mode, payload in graph.astream(
        graph_input, config=config, stream_mode=["updates", "values"]
    ):
        if mode == "values":
            latest = payload
        elif mode == "updates" and isinstance(payload, dict):
            if (pending := payload.get(INTERRUPT_KEY)) is not None:
                interrupts.extend(pending)
                continue
            for node in payload:
                await on_step(node)
    if interrupts:
        return {**latest, INTERRUPT_KEY: interrupts}
    return latest


def kg_agent_result(
    state: dict[str, Any],
    *,
    usage: dict[str, Any],
    duration_seconds: float,
) -> AgentRunResult:
    answer = state.get("final_answer")
    if state.get("is_ok") is True and answer:
        return AgentRunResult(
            status="completed",
            answer=answer,
            usage=usage,
            duration_seconds=duration_seconds,
        )
    return AgentRunResult(
        status="failed",
        warnings=[answer or KG_FALLBACK_FAILURE],
        usage=usage,
        duration_seconds=duration_seconds,
    )
