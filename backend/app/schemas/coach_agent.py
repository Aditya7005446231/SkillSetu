"""Pydantic schemas for the Coach Agent and /api/agent/run."""

from typing import Any, Literal
from pydantic import BaseModel, Field


class AgentHistoryMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class AgentTraceStep(BaseModel):
    step: int
    tool: str
    validated_args: dict[str, Any]
    result_summary: str
    status: str
    duration_ms: float
    error: str | None = None
    type: str = Field(default="exec", description="Stage of the trace: 'plan', 'exec', or 'replan'")
    source: str | None = None


class AgentRunRequest(BaseModel):
    goal: str = Field(
        default="Analyze my profile, match me to top opportunities, and generate my skill gap roadmap.",
        description="Natural language instruction for the coach agent.",
    )
    resume_text: str | None = None
    preferences: dict[str, Any] | None = None
    history: list[AgentHistoryMessage] | None = None


class AgentRunResponse(BaseModel):
    success: bool
    answer: str
    steps_used: int
    trace: list[AgentTraceStep] = Field(default_factory=list)
