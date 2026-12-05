"""Build agent plans and prepare graph- and literature-specific questions."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from langchain_core.language_models import BaseChatModel
from langchain_core.prompts import (
    ChatPromptTemplate,
    HumanMessagePromptTemplate,
    SystemMessagePromptTemplate,
)

from crossbar_llm.agent_tools.logging_config import get_logger
from crossbar_llm.orchestrator.llm import ainvoke_structured
from crossbar_llm.orchestrator.prompts import (
    QUESTION_ADAPTER_HUMAN_TEMPLATE,
    QUESTION_ADAPTER_JSON_INSTRUCTION,
    QUESTION_ADAPTER_SYSTEM_TEMPLATE,
)
from crossbar_llm.orchestrator.registry import AgentId
from crossbar_llm.orchestrator.schemas import QuestionAdaptationOutput

logger = get_logger(__name__)

QUESTION_ADAPTER_NODE_NAME = "orchestrator.question_adapter"


@dataclass(frozen=True)
class ConversationTurn:
    question: str
    answer: str


@dataclass(frozen=True)
class AgentPlan:
    selected: tuple[AgentId, ...]
    rationale: str
    standalone_question: str
    literature_question: str | None = None
    literature_applicable: bool = True
    graph_specific_requests: tuple[str, ...] = field(default_factory=tuple)
    removed_from_literature_question: tuple[str, ...] = field(default_factory=tuple)
    adaptation_reason: str | None = None
    adaptation_confidence: Literal["high", "medium", "low"] = "high"
    skipped: dict[AgentId, str] = field(default_factory=dict)
    strategy: Literal["user_selected"] = "user_selected"
    reasons: dict[AgentId, str] = field(default_factory=dict)
    warnings: tuple[str, ...] = field(default_factory=tuple)


def _format_history(history: Sequence[ConversationTurn]) -> str:
    return "\n".join(
        f"User: {turn.question}\nAssistant: {turn.answer}" for turn in history
    )


def _adapter_prompt() -> ChatPromptTemplate:
    return ChatPromptTemplate.from_messages(
        [
            SystemMessagePromptTemplate.from_template(QUESTION_ADAPTER_SYSTEM_TEMPLATE),
            HumanMessagePromptTemplate.from_template(QUESTION_ADAPTER_HUMAN_TEMPLATE),
        ]
    )


def _fallback_adaptation(question: str) -> QuestionAdaptationOutput:
    """Use the original question for every agent when adaptation fails."""
    return QuestionAdaptationOutput(
        standalone_question=question,
        literature_question=question,
        literature_applicable=True,
        graph_specific_requests=[],
        removed_from_literature_question=[],
        adaptation_reason=(
            "Question adaptation failed, so all agents receive the original question."
        ),
        confidence="low",
    )


async def adapt_questions(
    *,
    chat_model: BaseChatModel,
    question: str,
    history: Sequence[ConversationTurn],
) -> tuple[QuestionAdaptationOutput, tuple[str, ...]]:
    """Prepare separate Knowledge Graph and literature questions.

    Failure and low-confidence adaptation are non-fatal. Literature agents
    receive the standalone question instead of being skipped when the adapter
    is uncertain.
    """
    history_text = _format_history(history) or "(no conversation history)"

    try:
        output = await ainvoke_structured(
            chat_model=chat_model,
            prompt=_adapter_prompt(),
            schema=QuestionAdaptationOutput,
            values={
                "history": history_text,
                "question": question,
            },
            json_instruction=QUESTION_ADAPTER_JSON_INSTRUCTION,
            node_name=QUESTION_ADAPTER_NODE_NAME,
        )

        standalone = output.standalone_question.strip()
        if not standalone:
            raise ValueError("question adapter returned an empty standalone question")

        literature = (
            output.literature_question.strip()
            if output.literature_question
            else None
        )

        if output.literature_applicable and not literature:
            raise ValueError(
                "literature_applicable is true but literature_question is empty"
            )

        if not output.literature_applicable:
            literature = None

        output = output.model_copy(
            update={
                "standalone_question": standalone,
                "literature_question": literature,
            }
        )

    except Exception as error:
        logger.error(
            "Question adaptation failed; using the original question",
            event_type="question_adaptation_failed",
            component="orchestrator.adapt_questions",
            error_type=type(error).__name__,
            error=str(error),
            exc_info=error,
        )
        return _fallback_adaptation(question), (
            "Question adaptation failed, so all agents received the original question.",
        )

    if output.confidence == "low":
        logger.warning(
            "Question adaptation had low confidence; using the standalone "
            "question for literature agents",
            event_type="question_adaptation_low_confidence",
            component="orchestrator.adapt_questions",
        )
        return output.model_copy(
            update={
                "literature_question": standalone,
                "literature_applicable": True,
            }
        ), (
            "Question adaptation was uncertain, so literature agents received "
            "the standalone question unchanged.",
        )

    logger.info(
        "Prepared agent-specific questions",
        event_type="question_adapted",
        component="orchestrator.adapt_questions",
        literature_applicable=output.literature_applicable,
        adaptation_confidence=output.confidence,
        graph_specific_request_count=len(output.graph_specific_requests),
    )
    return output, ()


__all__ = [
    "QUESTION_ADAPTER_NODE_NAME",
    "AgentPlan",
    "ConversationTurn",
    "adapt_questions",
]
