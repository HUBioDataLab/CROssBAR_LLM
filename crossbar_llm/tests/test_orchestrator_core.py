"""The orchestrator package on its own: question adaptation, synthesis, and helpers
the service builds on. LLMs are LangChain fake chat models, so the real prompt
templates are formatted (a stray brace fails here) and the JSON fallback path
runs for real."""
import asyncio
import os

import pytest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from pydantic import SecretStr

from crossbar_llm.api.core.settings import Settings
from crossbar_llm.api.routers.streaming import stream_orchestration
from crossbar_llm.api.schemas.responses import ChatResponse
from crossbar_llm.api.schemas.requests import DbSearchRequest
from crossbar_llm.api.services.agent_catalog import unavailable_reasons
from crossbar_llm.api.services.kg_runner import stream_kg_graph
from crossbar_llm.api.services.session_store import SessionStore
from crossbar_llm.orchestrator.llm import extract_json_object
from crossbar_llm.orchestrator.registry import AgentId, resolve_agent
from crossbar_llm.orchestrator import router as router_module
from crossbar_llm.orchestrator import synthesizer as synthesizer_module
from crossbar_llm.orchestrator.router import (
    ConversationTurn,
    _adapter_prompt,
    adapt_questions,
)
from crossbar_llm.orchestrator.schemas import (
    QuestionAdaptationOutput,
    SynthesisOutput,
)
from crossbar_llm.orchestrator.synthesizer import (
    MAX_RECORD_ROWS,
    AgentReport,
    fallback_answer,
    format_report,
    synthesize_reports,
)

KG, PAPERCLIP, PUBTATOR3 = AgentId.KNOWLEDGE_GRAPH, AgentId.PAPERCLIP, AgentId.PUBTATOR3


class _NeverCalled(FakeListChatModel):
    responses: list[str] = []

    def with_structured_output(self, schema, **kwargs):
        raise AssertionError("ainvoke_structured should be monkeypatched in this test")


# ----------------------------------------------------------------- registry


@pytest.mark.parametrize(
    "reference, expected",
    [("knowledge_graph", KG), ("KG", KG), ("[KG]", KG), ("paperclip", PAPERCLIP),
     ("PubTator3", PUBTATOR3), ("Knowledge Graph", KG), ("wikipedia", None)],
)
def test_resolve_agent_accepts_ids_tags_and_names(reference, expected):
    assert resolve_agent(reference) is expected


# --------------------------------------------------------- question adapter


@pytest.mark.asyncio
async def test_adapter_cleans_a_mixed_question_for_literature(monkeypatch):
    async def invoke(**kwargs):
        return QuestionAdaptationOutput(
            standalone_question=(
                "Which drugs target EGFR? Return confidence_score and pubmed_ids."
            ),
            literature_question=(
                "Which drugs have been reported to target EGFR, and what "
                "published evidence supports these interactions?"
            ),
            literature_applicable=True,
            graph_specific_requests=["confidence_score", "pubmed_ids"],
            removed_from_literature_question=[
                "Return confidence_score and pubmed_ids."
            ],
            adaptation_reason="Stored graph fields were removed.",
            confidence="high",
        )

    monkeypatch.setattr(router_module, "ainvoke_structured", invoke)

    output, warnings = await adapt_questions(
        chat_model=_NeverCalled(),
        question="Which drugs target EGFR? Return confidence_score and pubmed_ids.",
        history=[],
    )

    assert output.standalone_question.endswith("confidence_score and pubmed_ids.")
    assert "reported to target EGFR" in output.literature_question
    assert output.graph_specific_requests == ["confidence_score", "pubmed_ids"]
    assert warnings == ()


@pytest.mark.asyncio
async def test_follow_up_gets_standalone_and_literature_questions(monkeypatch):
    async def invoke(**kwargs):
        return QuestionAdaptationOutput(
            standalone_question="What are the side effects of gefitinib?",
            literature_question="What are the side effects of gefitinib?",
            literature_applicable=True,
            adaptation_reason="Resolved a conversational reference.",
            confidence="high",
        )

    monkeypatch.setattr(router_module, "ainvoke_structured", invoke)

    output, warnings = await adapt_questions(
        chat_model=_NeverCalled(),
        question="And its side effects?",
        history=[ConversationTurn("What targets EGFR?", "Gefitinib.")],
    )

    assert output.standalone_question == "What are the side effects of gefitinib?"
    assert output.literature_question == "What are the side effects of gefitinib?"
    assert warnings == ()


def test_adapter_prompt_includes_history():
    prompt = _adapter_prompt().format_prompt(
        history="User: What targets EGFR?\nAssistant: Gefitinib.",
        question="And its side effects?",
    )

    assert "User: What targets EGFR?\nAssistant: Gefitinib." in prompt.to_string()


@pytest.mark.asyncio
async def test_graph_only_question_is_not_literature_applicable(monkeypatch):
    async def invoke(**kwargs):
        return QuestionAdaptationOutput(
            standalone_question=(
                "Return confidence_score from the relationship between X and Y."
            ),
            literature_question=None,
            literature_applicable=False,
            graph_specific_requests=["Return confidence_score"],
            adaptation_reason="The request asks only for a stored graph property.",
            confidence="high",
        )

    monkeypatch.setattr(router_module, "ainvoke_structured", invoke)
    output, warnings = await adapt_questions(
        chat_model=_NeverCalled(),
        question="Return confidence_score from the relationship between X and Y.",
        history=[],
    )

    assert output.literature_applicable is False
    assert output.literature_question is None
    assert warnings == ()


@pytest.mark.asyncio
async def test_low_confidence_keeps_literature_enabled(monkeypatch):
    async def invoke(**kwargs):
        return QuestionAdaptationOutput(
            standalone_question="Show the evidence score for EGFR and cancer.",
            literature_question=None,
            literature_applicable=False,
            graph_specific_requests=["evidence score"],
            adaptation_reason="The intended meaning is ambiguous.",
            confidence="low",
        )

    monkeypatch.setattr(router_module, "ainvoke_structured", invoke)
    output, warnings = await adapt_questions(
        chat_model=_NeverCalled(),
        question="Show the evidence score for EGFR and cancer.",
        history=[],
    )

    assert output.literature_applicable is True
    assert output.literature_question == output.standalone_question
    assert warnings


@pytest.mark.asyncio
async def test_adaptation_failure_uses_original_question_with_warning(monkeypatch):
    async def invoke(**kwargs):
        raise ValueError("not JSON")

    monkeypatch.setattr(router_module, "ainvoke_structured", invoke)
    output, warnings = await adapt_questions(
        chat_model=_NeverCalled(),
        question="And its side effects?",
        history=[ConversationTurn("What targets EGFR?", "Gefitinib.")],
    )

    assert output.standalone_question == "And its side effects?"
    assert output.literature_question == "And its side effects?"
    assert output.literature_applicable is True
    assert warnings


# -------------------------------------------------------------- synthesizer


def test_report_carries_tag_answer_records_and_sources():
    report = AgentReport(
        agent=KG,
        status="completed",
        answer="EGFR is targeted by gefitinib.",
        records=[{"row": index} for index in range(MAX_RECORD_ROWS + 10)],
    )
    literature = AgentReport(
        agent=PUBTATOR3,
        status="completed",
        answer="Gefitinib inhibits EGFR [1].",
        citations=[
            {
                "title": "Gefitinib trial",
                "pmid": "123",
                "pmcid": "PMC456",
                "doi": "10.1/example",
                "url": "https://p/123",
            }
        ],
    )

    kg_text, literature_text = format_report(report), format_report(literature)

    assert kg_text.startswith("### [KG] Knowledge Graph (status: completed)")
    assert f"first {MAX_RECORD_ROWS} of {MAX_RECORD_ROWS + 10}" in kg_text
    assert f'"row": {MAX_RECORD_ROWS}' not in kg_text
    assert (
        "[1] Gefitinib trial | PMID:123 | PMCID:PMC456 | DOI:10.1/example "
        "https://p/123"
    ) in literature_text


def test_report_exposes_doi_when_no_pubmed_identifier_is_available():
    report = AgentReport(
        agent=PAPERCLIP,
        status="completed",
        answer="A preprint reports the finding [1].",
        citations=[{"title": "Preprint", "doi": "10.1/preprint"}],
    )

    assert "[1] Preprint | DOI:10.1/preprint" in format_report(report)


@pytest.mark.asyncio
async def test_synthesis_maps_contradiction_sources_to_agent_ids(monkeypatch):
    async def invoke(**kwargs):
        return SynthesisOutput.model_validate(
            {
                "answer": "Merged [KG] [PubTator3].",
                "contradictions": [
                    {
                        "topic": "EGFR in glioma",
                        "agents": ["KG", "PubTator3", "a blog"],
                        "resolution": "The graph has no record; the literature reports one.",
                    }
                ],
            }
        )

    monkeypatch.setattr(synthesizer_module, "ainvoke_structured", invoke)
    model = _NeverCalled()

    synthesis = await synthesize_reports(
        chat_model=model,
        question="q",
        reports=[
            AgentReport(agent=KG, status="completed", answer="a"),
            AgentReport(agent=PUBTATOR3, status="completed", answer="b"),
        ],
    )

    assert synthesis.answer == "Merged [KG] [PubTator3]."
    assert synthesis.contradictions[0].agents == (KG, PUBTATOR3)


@pytest.mark.asyncio
async def test_empty_synthesis_is_an_error_not_a_blank_answer(monkeypatch):
    async def invoke(**kwargs):
        return SynthesisOutput(answer="  ")

    monkeypatch.setattr(synthesizer_module, "ainvoke_structured", invoke)
    model = _NeverCalled()

    with pytest.raises(ValueError):
        await synthesize_reports(
            chat_model=model,
            question="q",
            reports=[AgentReport(agent=KG, status="completed", answer="a")] * 2,
        )


def test_fallback_answer_keeps_each_report_under_its_agent():
    text = fallback_answer(
        [
            AgentReport(agent=KG, status="completed", answer="graph says"),
            AgentReport(agent=PAPERCLIP, status="completed", answer="papers say"),
        ]
    )

    assert text == "**Knowledge Graph**\n\ngraph says\n\n**Paperclip**\n\npapers say"


def test_json_extraction_tolerates_fences_and_preamble():
    assert extract_json_object('Here:\n```json\n{"a": {"b": 1}}\n```') == {"a": {"b": 1}}
    with pytest.raises(ValueError):
        extract_json_object("no json here")


# ---------------------------------------------------------------- kg runner


@pytest.mark.asyncio
async def test_stream_kg_graph_matches_ainvoke_including_interrupts():
    """The streamed run must hand back exactly what `ainvoke` would have, or a
    paused graph would silently look finished."""
    from typing import TypedDict

    from langgraph.checkpoint.memory import MemorySaver
    from langgraph.graph import END, START, StateGraph
    from langgraph.types import Command, interrupt

    class State(TypedDict, total=False):
        question: str
        cypher: str
        answer: str

    def generate(state):
        return {"cypher": "MATCH (n) RETURN n"}

    def review(state):
        decision = interrupt({"current_cypher": state["cypher"]})
        return {"cypher": decision}

    def answer(state):
        return {"answer": f"ran {state['cypher']}"}

    builder = StateGraph(State)
    builder.add_node("generate", generate)
    builder.add_node("review", review)
    builder.add_node("answer", answer)
    builder.add_edge(START, "generate")
    builder.add_edge("generate", "review")
    builder.add_edge("review", "answer")
    builder.add_edge("answer", END)

    def graph_and_config(thread):
        return builder.compile(checkpointer=MemorySaver()), {"configurable": {"thread_id": thread}}

    steps = []

    async def on_step(node):
        steps.append(node)

    streamed_graph, streamed_config = graph_and_config("a")
    invoked_graph, invoked_config = graph_and_config("b")

    paused = await stream_kg_graph(streamed_graph, {"question": "q"}, streamed_config, on_step)
    expected = await invoked_graph.ainvoke({"question": "q"}, invoked_config)

    assert paused["__interrupt__"][0].value == expected["__interrupt__"][0].value
    assert {k: v for k, v in paused.items() if k != "__interrupt__"} == {
        k: v for k, v in expected.items() if k != "__interrupt__"
    }
    assert steps == ["generate"]

    resumed = await stream_kg_graph(
        streamed_graph, Command(resume="MATCH (m) RETURN m"), streamed_config, on_step
    )

    assert resumed["answer"] == "ran MATCH (m) RETURN m"
    assert "__interrupt__" not in resumed
    assert steps == ["generate", "review", "answer"]


# ---------------------------------------------------------------- streaming


@pytest.mark.asyncio
async def test_stream_sends_keepalives_while_an_agent_is_slow():
    async def slow(emit):
        await emit("agent.started", {"agent": "paperclip"})
        await asyncio.sleep(0.05)
        return ChatResponse(
            session_id="s", status="completed", question="q", mode="db_search", final_answer="a"
        )

    response = stream_orchestration(slow, keepalive_seconds=0.01)
    chunks = [chunk async for chunk in response.body_iterator]

    assert chunks[0].startswith("event: agent.started\n")
    assert ": keep-alive\n\n" in chunks
    assert chunks[-1].startswith("event: result\n")


@pytest.mark.asyncio
async def test_closing_the_stream_cancels_the_run():
    cancelled = asyncio.Event()

    async def endless(emit):
        await emit("agent.started", {"agent": "paperclip"})
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    body = stream_orchestration(endless, keepalive_seconds=5).body_iterator
    first = await body.__anext__()
    await body.aclose()

    assert first.startswith("event: agent.started")
    assert cancelled.is_set()


# ------------------------------------------------------- sessions, catalog


def test_session_history_keeps_only_the_latest_turns():
    store = SessionStore(ttl_minutes=45, max_sessions_per_user=5)
    session_id = store.create_session(browser_id="b").session_id

    for index in range(5):
        store.record_turn(session_id, "b", ConversationTurn(f"q{index}", "a"), max_turns=3)

    history = store.get_session(session_id, "b").history
    assert [turn.question for turn in history] == ["q2", "q3", "q4"]


def test_paperclip_is_available_when_a_key_is_configured_either_way(monkeypatch):
    settings = Settings()
    monkeypatch.delenv("PAPERCLIP_API_KEY", raising=False)
    monkeypatch.setattr(settings.env_settings, "paperclip_api_key", None)
    assert PAPERCLIP in unavailable_reasons(settings)

    monkeypatch.setattr(settings.env_settings, "paperclip_api_key", SecretStr("key"))
    assert PAPERCLIP not in unavailable_reasons(settings)

    monkeypatch.setattr(settings.env_settings, "paperclip_api_key", None)
    monkeypatch.setitem(os.environ, "PAPERCLIP_API_KEY", "key")
    assert PAPERCLIP not in unavailable_reasons(settings)


def test_production_requires_the_users_own_paperclip_key(monkeypatch):
    settings = Settings()
    monkeypatch.setattr(settings.env_settings, "app_env", "production")
    monkeypatch.setattr(settings.env_settings, "paperclip_api_key", SecretStr("server-key"))
    assert PAPERCLIP in unavailable_reasons(settings)

    payload = DbSearchRequest(
        provider="openai",
        model="gpt-4o-mini",
        question="What is EGFR?",
        execution_mode="generate_and_run",
        paperclip_api_key="user-key",
    )
    assert PAPERCLIP not in unavailable_reasons(settings, payload)


def test_blank_paperclip_key_counts_as_none():
    payload = DbSearchRequest(
        provider="openai",
        model="gpt-4o-mini",
        question="What is EGFR?",
        execution_mode="generate_and_run",
        paperclip_api_key="   ",
    )
    assert payload.paperclip_api_key is None
