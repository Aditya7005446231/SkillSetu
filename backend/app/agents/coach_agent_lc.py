"""
LangChain / LangGraph version of the SkillSetu Coach Agent.

Uses ChatGroq and LangGraph's ReAct agent (`langchain.agents.create_agent`,
which returns a LangGraph `CompiledStateGraph`), wrapping the existing read-only
tool functions from `coach_agent.py` with per-request `student_id` closure binding.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

from groq import Groq
from langchain.agents import create_agent
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_groq import ChatGroq
from langgraph.errors import GraphRecursionError
from supabase import Client

from .coach_agent import (
    DEFAULT_GROQ_MODEL,
    MAX_STEPS,
    MAX_TOOL_OUTPUT_CHARS,
    TOOL_REGISTRY,
    AgentTraceStep,
    CoachAgentResponse,
    ReadOnlyClientProxy,
    _is_model_unavailable_error,
    _is_rate_limit_error,
    _is_retryable_error,
    _retry_delay_seconds,
)

logger = logging.getLogger(__name__)

# Each tool round in a ReAct graph takes 2 graph steps (agent -> tools),
# plus 1 final agent step to produce the answer: 2 * 8 + 1 = 17.
RECURSION_LIMIT = MAX_STEPS * 2 + 1

SYSTEM_PROMPT_LC = """
You are the SkillSetu AI Career Coach Agent, an autonomous career advising assistant.
Your goal is to guide students on job opportunities, skill gap analysis, roadmaps, and interview preparation.

Follow these rules strictly:
1. First write a short numbered plan (for example: '1. Check profile\n2. Get recommendations\n3. Build roadmap') before or alongside your first tool call.
2. Call tools one at a time.
3. Do not call a tool whose answer you already have.
4. Skip build_roadmap if there are no skill gaps (or if the student has 0 skills).
5. If the user asks for interview questions, call generate_interview_questions after get_student_profile. If the user asks what to learn, call get_recommendations and build_roadmap. Do not answer from general knowledge when a tool can supply the answer.
6. Say plainly when data is missing (for example: 'student has 0 skills').
7. If a tool returns an error or empty result, briefly write a numbered replan and adjust your next step.
8. Stop and give your final answer in plain text once the goal is answered.
""".strip()


def build_lc_tools(
    student_id: str,
    read_only_client: ReadOnlyClientProxy | None,
    raw_groq_client: Groq | None = None,
    exec_records: dict[str, list[dict[str, Any]]] | None = None,
) -> list[StructuredTool]:
    """
    Wrap TOOL_REGISTRY functions as LangChain StructuredTools per request.
    `student_id` is bound in a Python closure and never exposed in any tool schema.
    """
    tools: list[StructuredTool] = []

    for tool_name, (schema_cls, func, doc) in TOOL_REGISTRY.items():

        def _make_runner(
            t_name: str = tool_name,
            t_schema: type = schema_cls,
            t_func: Any = func,
        ):
            def _run(**kwargs: Any) -> str:
                # Defense-in-depth: strip any student_id if a caller ever passed one.
                kwargs.pop("student_id", None)
                t0 = time.perf_counter()
                status = "success"
                err_detail: str | None = None
                validated_dict: dict[str, Any] = {}
                result_str = ""

                try:
                    validated_model = t_schema.model_validate(kwargs)
                    validated_dict = validated_model.model_dump()
                    result_str = t_func(
                        validated_model,
                        student_id=student_id,
                        client=read_only_client,
                        groq_client=raw_groq_client,
                    )
                except Exception as exc:
                    status = "failed"
                    err_detail = str(exc)
                    result_str = f"Error executing tool {t_name}: {exc}"

                elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
                if exec_records is not None:
                    exec_records.setdefault(t_name, []).append({
                        "validated_args": validated_dict,
                        "status": status,
                        "duration_ms": elapsed_ms,
                        "error": err_detail,
                        "result": result_str,
                    })
                # Truncate tool result sent back to the model (keep full result in trace)
                return result_str[:MAX_TOOL_OUTPUT_CHARS] if len(result_str) > MAX_TOOL_OUTPUT_CHARS else result_str

            return _run

        lc_tool = StructuredTool.from_function(
            func=_make_runner(),
            name=tool_name,
            description=doc,
            args_schema=schema_cls,
        )
        tools.append(lc_tool)

    return tools


def _has_error_or_empty_signal(text: str, status: str) -> bool:
    """Detect whether a tool result should trigger replan visibility."""
    lower = text.lower()
    return (
        status == "failed"
        or "0 skills" in lower
        or "0 skill gaps" in lower
        or "no recommendations" in lower
        or "no data" in lower
        or "error" in lower
    )


def _build_trace_from_messages(
    messages: list[Any],
    exec_records: dict[str, list[dict[str, Any]]],
) -> tuple[list[AgentTraceStep], int, str | None]:
    """
    Convert LangGraph message history + recorded tool timings into the exact
    AgentTraceStep format used by the custom coach_agent.py.
    """
    trace: list[AgentTraceStep] = []
    step_count = 0
    ai_turn_count = 0
    previous_had_error_or_empty = False
    final_answer: str | None = None
    record_cursors: dict[str, int] = {}

    for msg in messages:
        if isinstance(msg, AIMessage):
            content_text = (
                msg.content if isinstance(msg.content, str) else str(msg.content or "")
            ).strip()
            if not content_text and isinstance(getattr(msg, "additional_kwargs", None), dict):
                content_text = str(msg.additional_kwargs.get("reasoning_content") or "").strip()
            has_tool_calls = bool(getattr(msg, "tool_calls", None))

            if ai_turn_count == 0 and content_text:
                trace.append(
                    AgentTraceStep(
                        step=step_count,
                        tool="planner",
                        validated_args={},
                        result_summary=content_text,
                        status="success",
                        duration_ms=0.0,
                        type="plan",
                    )
                )
            elif ai_turn_count > 0 and previous_had_error_or_empty and content_text and has_tool_calls:
                trace.append(
                    AgentTraceStep(
                        step=step_count,
                        tool="replanner",
                        validated_args={},
                        result_summary=content_text,
                        status="success",
                        duration_ms=0.0,
                        type="replan",
                    )
                )

            ai_turn_count += 1
            previous_had_error_or_empty = False

            if not has_tool_calls:
                final_answer = content_text or None

        elif isinstance(msg, ToolMessage):
            step_count += 1
            tool_name = msg.name or "unknown_tool"
            idx = record_cursors.get(tool_name, 0)
            records = exec_records.get(tool_name, [])
            rec = records[idx] if idx < len(records) else None
            record_cursors[tool_name] = idx + 1

            result_str = msg.content if isinstance(msg.content, str) else str(msg.content or "")
            if rec is not None:
                validated_args = rec["validated_args"]
                status = rec["status"]
                duration_ms = rec["duration_ms"]
                err_detail = rec["error"]
                full_result_str = rec["result"]
            else:
                validated_args = {}
                status = "failed" if result_str.lower().startswith("error") else "success"
                duration_ms = 0.0
                err_detail = result_str if status == "failed" else None
                full_result_str = result_str

            if _has_error_or_empty_signal(full_result_str, status):
                previous_had_error_or_empty = True

            summary = full_result_str
            trace.append(
                AgentTraceStep(
                    step=step_count,
                    tool=tool_name,
                    validated_args=validated_args,
                    result_summary=summary,
                    status=status,
                    duration_ms=duration_ms,
                    error=err_detail,
                    type="exec",
                )
            )

    return trace, step_count, final_answer


def run_coach_agent_lc(
    goal: str,
    student_id: str,
    client: Client | None,
    chat_model: BaseChatModel | None = None,
    groq_client: Groq | None = None,
    model: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> CoachAgentResponse:
    """
    Execute the LangChain/LangGraph ReAct coach agent.
    - Uses ChatGroq (30s timeout) and LangGraph's `create_agent`.
    - Enforces step cap via `recursion_limit` (8 tool steps -> 17 graph steps).
    - Binds `student_id` per request in Python closures (never in tool schemas).
    - Returns CoachAgentResponse with the exact same trace format as `coach_agent.py`.
    """
    run_start_time = time.perf_counter()
    read_only_client = ReadOnlyClientProxy(client) if client else None
    raw_groq = groq_client or Groq(api_key=os.getenv("GROQ_API_KEY") or "missing-key")
    model_name = model or os.getenv("GROQ_MODEL") or DEFAULT_GROQ_MODEL

    llm: BaseChatModel = chat_model or ChatGroq(
        model=model_name,
        api_key=os.getenv("GROQ_API_KEY"),
        request_timeout=30.0,
        max_retries=0,
    )

    exec_records: dict[str, list[dict[str, Any]]] = {}
    lc_tools = build_lc_tools(
        student_id=student_id,
        read_only_client=read_only_client,
        raw_groq_client=raw_groq,
        exec_records=exec_records,
    )

    graph = create_agent(
        model=llm,
        tools=lc_tools,
        system_prompt=SYSTEM_PROMPT_LC,
    )

    prior_messages: list[dict[str, str]] = []
    for item in (history or [])[-6:]:
        role = item.get("role")
        content = (item.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            prior_messages.append({"role": role, "content": content})
    history_len = len(prior_messages)

    messages_out: list[Any] = []
    reached_cap = False
    llm_error: str | None = None
    rate_limited = False
    model_unavailable = False

    for attempt in range(3):
        try:
            graph_input = (
                {"messages": messages_out}
                if messages_out
                else {"messages": [*prior_messages, {"role": "user", "content": goal.strip()}]}
            )
            # Stream updates so partial messages are preserved even if GraphRecursionError or 429 fires.
            for chunk in graph.stream(
                graph_input,
                config={"recursion_limit": RECURSION_LIMIT},
                stream_mode="values",
            ):
                if isinstance(chunk, dict) and "messages" in chunk:
                    messages_out = chunk["messages"]
            llm_error = None
            rate_limited = False
            model_unavailable = False
            break
        except GraphRecursionError:
            reached_cap = True
            llm_error = None
            logger.warning("LangGraph coach agent reached recursion_limit=%d", RECURSION_LIMIT)
            break
        except Exception as exc:
            llm_error = str(exc)
            rate_limited = _is_rate_limit_error(exc)
            model_unavailable = _is_model_unavailable_error(exc)
            logger.warning("LangGraph coach agent failed (attempt %d/3): %s", attempt + 1, exc)
            if attempt < 2 and _is_retryable_error(exc):
                time.sleep(_retry_delay_seconds(exc, attempt))
                continue
            break

    current_turn_messages = messages_out[history_len:] if len(messages_out) > history_len else messages_out
    trace, step_count, final_answer = _build_trace_from_messages(current_turn_messages, exec_records)

    if llm_error:
        if model_unavailable:
            user_answer = (
                f"Configured Groq model '{model_name}' is unavailable or decommissioned. "
                f"Update GROQ_MODEL in backend/.env. Details: {llm_error}"
            )
        elif rate_limited:
            user_answer = "Agent could not complete request: Groq API rate limit (429) exceeded after 3 retries. Please try again shortly."
        else:
            user_answer = f"Agent could not complete request due to an LLM error: {llm_error}"
        trace.append(
            AgentTraceStep(
                step=step_count + 1,
                tool="llm_call",
                validated_args={},
                result_summary=f"LLM communication error: {llm_error}",
                status="failed",
                duration_ms=0.0,
                error=llm_error,
                type="exec",
            )
        )
        return CoachAgentResponse(
            success=False,
            answer=user_answer,
            steps_used=step_count,
            trace=trace,
        )

    if step_count >= MAX_STEPS and final_answer is None:
        reached_cap = True

    failed_steps = [i for i, t in enumerate(trace) if t.status == "failed"]
    if not failed_steps:
        error_unrecovered = False
    else:
        last_failed_idx = failed_steps[-1]
        error_unrecovered = not any(t.status == "success" for t in trace[last_failed_idx + 1 :])

    success = (final_answer is not None) and (not reached_cap) and (not error_unrecovered)

    if reached_cap:
        final_answer = f"Agent stopped: maximum step cap ({MAX_STEPS}) reached without resolving the goal."

    t_run_total_ms = round((time.perf_counter() - run_start_time) * 1000, 2)

    try:
        from ..services.agent_monitoring import log_agent_run_telemetry
        tools_invoked = [t.tool for t in trace if t.type == "exec"]
        error_list = [t.error for t in trace if t.error]
        log_agent_run_telemetry(
            client=client,
            student_id=student_id,
            goal=goal,
            tools=tools_invoked,
            steps=step_count,
            duration_ms=t_run_total_ms,
            success=success,
            errors=error_list,
        )
    except Exception as log_err:
        logger.warning("Could not log agent run telemetry: %s", log_err)

    return CoachAgentResponse(
        success=success,
        answer=final_answer or "No answer generated.",
        steps_used=step_count,
        trace=trace,
    )
