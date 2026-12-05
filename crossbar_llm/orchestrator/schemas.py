"""Structured outputs the orchestrator's own LLM calls must return."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class QuestionAdaptationOutput(BaseModel):
    standalone_question: str = Field(
        description=(
            "The complete user question made understandable without conversation "
            "history. Preserve all biomedical constraints and graph-specific requests."
        )
    )
    literature_question: str | None = Field(
        description=(
            "The question to send to literature agents. Preserve the biomedical "
            "meaning, entities, relationship direction, and constraints, but remove "
            "requests that only concern stored graph properties or Cypher output. "
            "Use null only when the request is entirely graph-specific."
        )
    )
    literature_applicable: bool = Field(
        description=(
            "Whether literature search can answer any meaningful part of the request."
        )
    )
    graph_specific_requests: list[str] = Field(
        default_factory=list,
        description=(
            "Original user requests that specifically concern graph properties, "
            "schema, Cypher, stored scores, identifiers, or graph output formatting."
        ),
    )
    removed_from_literature_question: list[str] = Field(
        default_factory=list,
        description=(
            "Parts of the standalone question removed when creating the literature "
            "question."
        ),
    )
    adaptation_reason: str = Field(
        description="A short explanation of why the literature question was adapted."
    )
    confidence: Literal["high", "medium", "low"] = Field(
        description=(
            "Confidence that the question was adapted without changing its meaning."
        )
    )


class ContradictionOutput(BaseModel):
    topic: str = Field(description="What the agents disagree about.")
    agents: list[str] = Field(
        description="Source tags of the agents involved, e.g. ['KG', 'Paperclip']."
    )
    resolution: str = Field(
        description="How the conflict was resolved, or why it could not be."
    )


class SynthesisOutput(BaseModel):
    answer: str = Field(description="The final Markdown answer for the user.")
    contradictions: list[ContradictionOutput] = Field(
        default_factory=list,
        description="Every conflict found between the reports. Empty if none.",
    )


__all__ = [
    "ContradictionOutput",
    "QuestionAdaptationOutput",
    "SynthesisOutput",
]
