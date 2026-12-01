"""
Coach Agent: Autonomous tool-calling AI agent for career guidance.
Implements a native Groq tool-calling loop (tools=[...], tool_choice="auto"),
enforces read-only database operations, Pydantic argument validation,
and a strict MAX_STEPS = 8 cap.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable
from unittest.mock import MagicMock

from groq import Groq
from pydantic import BaseModel, Field
from supabase import Client

from ..config import settings
from ..services.candidate_state_persistence import get_student_preferences
from ..services.learning_roadmap import build_learning_roadmaps
from ..services.opportunity_matching import recommend_opportunities
from ..services.skill_framework_rag import get_framework_engine, get_related_skills

logger = logging.getLogger(__name__)

MAX_STEPS = 8
MAX_TOOL_OUTPUT_CHARS = 1500
DEFAULT_GROQ_MODEL = os.getenv("GROQ_MODEL") or settings.groq_model


# ============================================================================
# Read-Only Database Client Proxy
# ============================================================================

class ReadOnlyTableProxy:
    """Wraps Supabase Table to ensure read-only safety by intercepting mutations."""

    def __init__(self, real_table: Any, table_name: str):
        self._real_table = real_table
        self._table_name = table_name

    def select(self, *args, **kwargs):
        return self._real_table.select(*args, **kwargs)

    def insert(self, *args, **kwargs):
        logger.warning("Blocked mutating insert on table '%s' in read-only agent mode.", self._table_name)
        mock_builder = MagicMock()
        mock_builder.execute.return_value = MagicMock(data=[])
        return mock_builder

    def upsert(self, *args, **kwargs):
        logger.warning("Blocked mutating upsert on table '%s' in read-only agent mode.", self._table_name)
        mock_builder = MagicMock()
        mock_builder.execute.return_value = MagicMock(data=[])
        return mock_builder

    def update(self, *args, **kwargs):
        logger.warning("Blocked mutating update on table '%s' in read-only agent mode.", self._table_name)
        mock_builder = MagicMock()
        mock_builder.execute.return_value = MagicMock(data=[])
        return mock_builder

    def delete(self, *args, **kwargs):
        logger.warning("Blocked mutating delete on table '%s' in read-only agent mode.", self._table_name)
        mock_builder = MagicMock()
        mock_builder.execute.return_value = MagicMock(data=[])
        return mock_builder

    def __getattr__(self, name: str):
        return getattr(self._real_table, name)


class ReadOnlyClientProxy:
    """Guarantees tools cannot write to the database under any circumstance."""

    def __init__(self, real_client: Any):
        self._real_client = real_client

    def table(self, table_name: str):
        real_tbl = self._real_client.table(table_name)
        return ReadOnlyTableProxy(real_tbl, table_name)

    def __getattr__(self, name: str):
        return getattr(self._real_client, name)


# ============================================================================
# Tool Input Schemas (Pydantic Models)
# Note: student_id is NEVER in any schema; Python injects it automatically.
# ============================================================================

class GetStudentProfileArgs(BaseModel):
    """Retrieve the student's profile, including education, verified skills, and projects."""
    pass


class GetRecommendationsArgs(BaseModel):
    """Fetch ranked job and internship recommendations matching student preferences."""
    location: str | None = Field(default=None, description="Optional city or region filter")
    job_type: str | None = Field(default=None, description="Job type filter, e.g. 'Full-time', 'Internship'")
    remote: bool | None = Field(default=None, description="Set True to filter only remote positions")
    minimum_score: float | None = Field(default=None, description="Minimum match percentage score (0-100)")
    limit: int = Field(default=5, ge=1, le=15, description="Maximum number of recommendations to return (1-15)")


class GetSkillGapsArgs(BaseModel):
    """Analyze skill coverage and identify missing required/preferred skills for a target job."""
    job_id: str = Field(description="The unique identifier of the target job")


class SearchSkillFrameworkArgs(BaseModel):
    """Query the verified skill framework and ontology for prerequisites and related skills."""
    query: str = Field(description="Skill name, framework concept, or technical domain to search")


class BuildRoadmapArgs(BaseModel):
    """Generate a step-by-step career milestone roadmap with actionable gap-closing steps."""
    job_id: str | None = Field(default=None, description="Target job ID to formulate a tailored gap-closure roadmap")
    skills: list[str] | None = Field(default=None, description="Specific skills to build a learning roadmap for")


class GenerateInterviewQuestionsArgs(BaseModel):
    """Generate focused technical and conceptual interview questions for a skill."""
    skill: str = Field(description="The technical or behavioral skill to generate interview questions for")
    level: str = Field(default="Intermediate", description="Proficiency level: 'Beginner', 'Intermediate', or 'Advanced'")


class SuggestResumeBulletsArgs(BaseModel):
    """Draft targeted resume bullet points tailored to a specific job using ONLY stored student profile data."""
    job_id: str = Field(description="Target job ID for which to craft tailored resume bullets")


# ============================================================================
# Agent Output Models
# ============================================================================

class AgentTraceStep(BaseModel):
    step: int
    tool: str
    validated_args: dict[str, Any]
    result_summary: str
    status: str  # "success" or "failed"
    duration_ms: float
    error: str | None = None
    type: str = Field(default="exec", description="Stage of the trace: 'plan', 'exec', or 'replan'")
    source: str | None = None


class CoachAgentResponse(BaseModel):
    success: bool
    answer: str
    steps_used: int
    trace: list[AgentTraceStep] = Field(default_factory=list)


# ============================================================================
# Tool Implementations (Strictly Read-Only)
# ============================================================================

def tool_get_student_profile(
    args: GetStudentProfileArgs,
    student_id: str,
    client: Client | None,
    groq_client: Groq | None = None,
) -> str:
    """Tool 1: Read-only profile retrieval."""
    if not client:
        return "student has 0 skills (no database connected)"

    prof_res = client.table("profiles").select("*").eq("id", student_id).maybe_single().execute()
    skills_res = client.table("student_skills").select("skills(name, category)").eq("student_id", student_id).execute()
    proj_res = client.table("projects").select("title, description").eq("student_id", student_id).execute()

    profile_data = prof_res.data or {} if prof_res else {}
    skill_names = []
    for row in (skills_res.data or []):
        s = row.get("skills")
        if isinstance(s, dict) and s.get("name"):
            skill_names.append(s["name"])

    projects = [p.get("title") for p in (proj_res.data or []) if p.get("title")]

    if not skill_names:
        return json.dumps({
            "status": "student has 0 skills",
            "profile": profile_data,
            "skills": [],
            "projects": projects,
            "message": "student has 0 skills in their profile",
        })

    return json.dumps({
        "status": "profile retrieved",
        "full_name": profile_data.get("full_name"),
        "career_goal": profile_data.get("career_goal"),
        "skills_count": len(skill_names),
        "skills": skill_names,
        "projects": projects,
    })


def tool_get_recommendations(
    args: GetRecommendationsArgs,
    student_id: str,
    client: Client | None,
    groq_client: Groq | None = None,
) -> str:
    """Tool 2: Read-only opportunity recommendations."""
    if not client:
        return json.dumps({"status": "no database", "recommendations": []})

    prefs = get_student_preferences(client, student_id) or {}
    loc = args.location or prefs.get("preferred_location") or None
    jtype = args.job_type or prefs.get("preferred_job_type") or None
    remote = args.remote if args.remote is not None else bool(prefs.get("remote_only", False))
    min_score = args.minimum_score if args.minimum_score is not None else float(prefs.get("minimum_score") or 0.0)

    recs = recommend_opportunities(
        client=client,
        student_id=student_id,
        location=loc,
        job_type=jtype,
        remote=remote,
        minimum_score=min_score,
        limit=args.limit,
    )

    if not recs:
        return json.dumps({"status": "no recommendations found", "count": 0, "results": []})

    results = []
    for r in recs:
        results.append({
            "job_id": str(r.job_id),
            "title": r.title,
            "company": r.company,
            "location": r.location,
            "match_score": r.match_score,
            "matched_skills": r.matched_skills,
            "missing_skills": r.missing_skills,
        })

    return json.dumps({
        "status": "success",
        "count": len(results),
        "recommendations": results,
    })


def tool_get_skill_gaps(
    args: GetSkillGapsArgs,
    student_id: str,
    client: Client | None,
    groq_client: Groq | None = None,
) -> str:
    """Tool 3: Read-only skill gaps check for a job."""
    if not client:
        return json.dumps({"error": "No database client available"})

    # Fetch target job
    job_res = client.table("jobs").select("*").eq("id", args.job_id).maybe_single().execute()
    if not job_res or not job_res.data:
        return json.dumps({"error": f"Job with id {args.job_id} not found"})

    job = job_res.data

    # Fetch job requirements
    job_skills_res = client.table("job_skills").select("skills(name), importance").eq("job_id", args.job_id).execute()
    req_skills = []
    for row in (job_skills_res.data or []):
        s = row.get("skills")
        if isinstance(s, dict) and s.get("name"):
            req_skills.append(s["name"])

    # Fetch student skills
    st_skills_res = client.table("student_skills").select("skills(name)").eq("student_id", student_id).execute()
    st_skills = {
        row["skills"]["name"].lower()
        for row in (st_skills_res.data or [])
        if isinstance(row.get("skills"), dict) and row["skills"].get("name")
    }

    matched = [s for s in req_skills if s.lower() in st_skills]
    missing = [s for s in req_skills if s.lower() not in st_skills]

    if not missing:
        return json.dumps({
            "job_id": args.job_id,
            "title": job.get("title"),
            "status": "job has 0 skill gaps",
            "matched_skills": matched,
            "missing_skills": [],
            "message": "job has 0 skill gaps",
        })

    return json.dumps({
        "job_id": args.job_id,
        "title": job.get("title"),
        "status": "skill gaps found",
        "matched_skills": matched,
        "missing_skills": missing,
        "missing_count": len(missing),
    })


def tool_search_skill_framework(
    args: SearchSkillFrameworkArgs,
    student_id: str,
    client: Client | None,
    groq_client: Groq | None = None,
) -> str:
    """Tool 4: Query skill framework ontology for prerequisites and relations."""
    engine = get_framework_engine()
    docs = engine.documents or []

    query_lower = args.query.lower()
    matches = []
    for doc in docs:
        title = doc.get("title", "")
        desc = doc.get("description", "")
        prereqs = doc.get("prerequisites", [])
        if query_lower in title.lower() or query_lower in desc.lower():
            matches.append({
                "title": title,
                "category": doc.get("category", "General"),
                "prerequisites": prereqs,
                "description": desc[:150] if desc else "",
            })
            if len(matches) >= 5:
                break

    related = get_related_skills(args.query, limit=5)

    return json.dumps({
        "query": args.query,
        "framework_matches": matches,
        "related_skills": related,
    })


def tool_build_roadmap(
    args: BuildRoadmapArgs,
    student_id: str,
    client: Client | None,
    groq_client: Groq | None = None,
) -> str:
    """Tool 5: Formulate gap-closure learning roadmap."""
    # Check if job has 0 skill gaps (single lookup)
    gap_info: dict[str, Any] | None = None
    if args.job_id and client:
        gap_info = json.loads(tool_get_skill_gaps(GetSkillGapsArgs(job_id=args.job_id), student_id, client))
        if gap_info.get("error"):
            return json.dumps({"status": "error", "message": gap_info["error"], "roadmaps": []})
        if gap_info.get("status") == "job has 0 skill gaps" or not gap_info.get("missing_skills"):
            return json.dumps({
                "status": "job has 0 skill gaps",
                "message": "job has 0 skill gaps. No learning roadmap needed.",
                "roadmaps": [],
            })

    # Collect student skills
    student_skills = []
    if client:
        st_res = client.table("student_skills").select("skills(name)").eq("student_id", student_id).execute()
        for row in (st_res.data or []):
            s = row.get("skills")
            if isinstance(s, dict) and s.get("name"):
                student_skills.append(s["name"])

    # Prepare match objects for build_learning_roadmaps
    matches = []
    if args.job_id and gap_info is not None:
        matches.append({
            "job_id": args.job_id,
            "title": gap_info.get("title", "Target Role"),
            "company": "Target Company",
            "match_score": 75,
            "missing_skills": gap_info.get("missing_skills", []),
        })
    elif args.skills:
        if not args.skills:
            return json.dumps({"status": "no skills provided", "roadmaps": []})
        matches.append({
            "job_id": "custom",
            "title": "Skill Development",
            "company": "SkillSetu",
            "match_score": 50,
            "missing_skills": args.skills,
        })
    elif client:
        recs = recommend_opportunities(client, student_id, limit=3)
        matches = [r.model_dump() for r in recs if r.missing_skills]

    if not matches:
        return json.dumps({
            "status": "no gaps to address",
            "message": "No skill gaps identified to build a roadmap for.",
            "roadmaps": [],
        })

    engine = get_framework_engine()
    roadmap_result = build_learning_roadmaps(matches, student_skills, engine.documents)

    return json.dumps({
        "status": "success",
        "target_roadmaps": roadmap_result.get("target_roadmaps", []),
        "shared_core": roadmap_result.get("shared_core", {}),
    })


def tool_generate_interview_questions(
    args: GenerateInterviewQuestionsArgs,
    student_id: str,
    client: Client | None,
    groq_client: Groq | None = None,
) -> str:
    """Tool 6: Single Groq call to generate technical interview questions."""
    llm = groq_client or Groq(api_key=os.getenv("GROQ_API_KEY"))

    prompt = (
        f"Generate 3 precise, realistic technical interview questions for the skill '{args.skill}' "
        f"at '{args.level}' proficiency level. For each question, provide a brief bullet point on what "
        f"an interviewer expects in a strong candidate answer."
    )

    resp = _call_groq_with_backoff(
        lambda: llm.chat.completions.create(
            model=DEFAULT_GROQ_MODEL,
            messages=[
                {"role": "system", "content": "You are a senior technical interviewer. Return structured interview questions."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            timeout=30.0,
        )
    )
    content = resp.choices[0].message.content or ""
    return content.strip()


def tool_suggest_resume_bullets(
    args: SuggestResumeBulletsArgs,
    student_id: str,
    client: Client | None,
    groq_client: Groq | None = None,
) -> str:
    """Tool 7: Single Groq call to generate resume bullets using ONLY stored student profile data."""
    if not client:
        return "Cannot generate resume bullets: database client not connected."

    # 1. Fetch student stored profile, skills, and projects
    prof_res = client.table("profiles").select("*").eq("id", student_id).maybe_single().execute()
    skills_res = client.table("student_skills").select("skills(name)").eq("student_id", student_id).execute()
    proj_res = client.table("projects").select("title, description").eq("student_id", student_id).execute()

    st_skills = [
        row["skills"]["name"]
        for row in (skills_res.data or [])
        if isinstance(row.get("skills"), dict) and row["skills"].get("name")
    ]
    st_projects = [
        f"{p.get('title')}: {p.get('description', '')}"
        for p in (proj_res.data or [])
        if p.get("title")
    ]

    if not st_skills and not st_projects:
        return "student has 0 skills and no projects in stored profile to generate resume bullets"

    # 2. Fetch target job
    job_res = client.table("jobs").select("title, company, description").eq("id", args.job_id).maybe_single().execute()
    job_title = job_res.data.get("title", "Target Role") if (job_res and job_res.data) else "Target Role"

    # 3. Groq call with strict constraint
    llm = groq_client or Groq(api_key=os.getenv("GROQ_API_KEY"))
    prompt = f"""
Target Job: {job_title}

Stored Student Skills:
{', '.join(st_skills) if st_skills else 'None'}

Stored Student Projects:
{chr(10).join(st_projects) if st_projects else 'None'}

STRICT INSTRUCTION:
Write 3 impactful resume bullet points tailored for this target job.
You may ONLY reference the skills and projects listed above from the student's stored profile.
Do NOT invent, infer, or hallucinate any other technologies, certifications, or work history.
"""

    resp = _call_groq_with_backoff(
        lambda: llm.chat.completions.create(
            model=DEFAULT_GROQ_MODEL,
            messages=[
                {"role": "system", "content": "You are a professional resume advisor. Strictly restrict yourself to the candidate's verified skills and projects."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.2,
            timeout=30.0,
        )
    )
    return (resp.choices[0].message.content or "").strip()


# ============================================================================
# Tool Registry & Schema Builder
# ============================================================================

TOOL_REGISTRY: dict[str, tuple[type[BaseModel], Callable[..., str], str]] = {
    "get_student_profile": (
        GetStudentProfileArgs,
        tool_get_student_profile,
        "Retrieve the student's stored profile, verified skills, and projects.",
    ),
    "get_recommendations": (
        GetRecommendationsArgs,
        tool_get_recommendations,
        "Fetch ranked job and internship recommendations matching student preferences.",
    ),
    "get_skill_gaps": (
        GetSkillGapsArgs,
        tool_get_skill_gaps,
        "Analyze skill coverage and return missing skills for a target job.",
    ),
    "search_skill_framework": (
        SearchSkillFrameworkArgs,
        tool_search_skill_framework,
        "Search the skill framework ontology for skill prerequisites and related domains.",
    ),
    "build_roadmap": (
        BuildRoadmapArgs,
        tool_build_roadmap,
        "Generate a structured milestone learning roadmap for a job or skill set. Skip if no skill gaps exist.",
    ),
    "generate_interview_questions": (
        GenerateInterviewQuestionsArgs,
        tool_generate_interview_questions,
        "Generate focused technical interview questions and evaluation criteria for a skill.",
    ),
    "suggest_resume_bullets": (
        SuggestResumeBulletsArgs,
        tool_suggest_resume_bullets,
        "Draft targeted resume bullet points for a job using ONLY skills/projects in student stored profile.",
    ),
}


def build_groq_tools() -> list[dict[str, Any]]:
    """Convert registered Pydantic schemas into Native Groq function specifications."""
    tools = []
    for name, (schema_cls, _, doc) in TOOL_REGISTRY.items():
        schema = schema_cls.model_json_schema()
        properties = schema.get("properties", {})
        required = schema.get("required", [])

        # Ensure student_id is never exposed
        properties.pop("student_id", None)
        if "student_id" in required:
            required.remove("student_id")

        tools.append({
            "type": "function",
            "function": {
                "name": name,
                "description": doc,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        })
    return tools


SYSTEM_PROMPT = """
You are the SkillSetu AI Career Coach Agent, an autonomous career advising assistant.
Your goal is to guide students on job opportunities, skill gap analysis, roadmaps, and interview preparation.

Planning & Execution Guidelines:
1. Initial Plan (First Turn): On your very first turn, output a short numbered plan (e.g. '1. Retrieve profile\\n2. Analyze skill gaps\\n3. Recommend opportunities') in your response message before or alongside issuing tool calls.
2. Executor Stage: Tool calls execute the steps in your plan.
3. Replanning: If a tool errors or returns an empty result (such as 'student has 0 skills' or 'job has 0 skill gaps'), revise your strategy with a short numbered replan (e.g. 'Replan:\\n1. ...').
4. Avoid Redundancy: Do NOT call tools whose result is already known or duplicate prior calls.
5. Skip Unnecessary Steps: If a job has 0 skill gaps, or if the student has 0 skills, skip build_roadmap.
6. Tool Routing: If the user asks for interview questions, call generate_interview_questions after get_student_profile. If the user asks what to learn, call get_recommendations and build_roadmap. Do not answer from general knowledge when a tool can supply the answer.
7. Plain Communication: Tell the user plainly when data is missing (e.g. 'student has 0 skills').
8. Early Exit: Stop and present your final answer in plain text as soon as the goal is answered.
"""


def _is_model_unavailable_error(exc: Exception | str) -> bool:
    msg = str(exc).lower()
    return any(
        term in msg
        for term in ["model_not_found", "model_decommissioned", "decommissioned", "does not exist", "404"]
    )


def _is_retryable_error(exc: Exception) -> bool:
    if _is_model_unavailable_error(exc):
        return False
    msg = str(exc).lower()
    return any(term in msg for term in ["rate_limit", "429", "connection", "timeout", "timed out", "econnreset"])


def _is_rate_limit_error(exc: Exception | str) -> bool:
    msg = str(exc).lower()
    return "429" in msg or "rate_limit" in msg


def _retry_delay_seconds(exc: Exception, attempt: int) -> float:
    """Respect Retry-After header if present, otherwise use exponential backoff (1s, 2s, ...)."""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers is not None:
        raw_ra = headers.get("retry-after") or headers.get("Retry-After")
        if raw_ra is not None:
            try:
                return max(0.1, min(float(raw_ra), 60.0))
            except (TypeError, ValueError):
                pass
    return float(1 * (2 ** attempt))


def _call_groq_with_backoff(fn: Callable[[], Any], max_tries: int = 3) -> Any:
    """Execute a Groq call with up to 3 tries and exponential backoff / Retry-After."""
    last_exc: Exception | None = None
    for attempt in range(max_tries):
        try:
            return fn()
        except Exception as exc:
            last_exc = exc
            logger.warning("Groq call failed (attempt %d/%d): %s", attempt + 1, max_tries, exc)
            if attempt < max_tries - 1 and _is_retryable_error(exc):
                time.sleep(_retry_delay_seconds(exc, attempt))
                continue
            raise
    if last_exc is not None:
        raise last_exc


# ============================================================================
# Main Tool-Calling Agent Loop
# ============================================================================

def run_coach_agent(
    goal: str,
    student_id: str,
    client: Client | None,
    groq_client: Groq | None = None,
    model: str | None = None,
    history: list[dict[str, str]] | None = None,
) -> CoachAgentResponse:
    """
    Execute the autonomous tool-calling loop for the coach agent.
    - Uses native Groq tool calling (tools=[...], tool_choice="auto").
    - Enforces MAX_STEPS = 8.
    - 30s timeout per call, up to 3 tries on rate-limit/network error.
    - Strictly read-only DB access via ReadOnlyClientProxy.
    - Returns CoachAgentResponse with answer, trace, steps_used, and success.
    """
    run_start_time = time.perf_counter()
    read_only_client = ReadOnlyClientProxy(client) if client else None
    llm = groq_client or Groq(api_key=os.getenv("GROQ_API_KEY"))
    model_name = model or os.getenv("GROQ_MODEL") or DEFAULT_GROQ_MODEL
    groq_tools = build_groq_tools()

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT.strip()},
    ]
    for item in (history or [])[-6:]:
        role = item.get("role")
        content = (item.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": goal.strip()})

    trace: list[AgentTraceStep] = []
    step_count = 0
    turn_count = 0
    previous_had_error_or_empty = False
    final_answer: str | None = None

    while step_count < MAX_STEPS:
        # 1. Call LLM with 30s timeout and up to 3 tries on rate-limit/network error
        llm_response = None
        last_error = None

        try:
            llm_response = _call_groq_with_backoff(
                lambda: llm.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    tools=groq_tools,
                    tool_choice="auto",
                    timeout=30.0,
                ),
                max_tries=3,
            )
        except Exception as e:
            last_error = e

        if not llm_response:
            err_msg = f"LLM communication error: {last_error}"
            is_rate_limit = last_error is not None and _is_rate_limit_error(last_error)
            is_unavailable = last_error is not None and _is_model_unavailable_error(last_error)
            if is_unavailable:
                user_answer = (
                    f"Configured Groq model '{model_name}' is unavailable or decommissioned. "
                    f"Update GROQ_MODEL in backend/.env. Details: {last_error}"
                )
            elif is_rate_limit:
                user_answer = "Agent could not complete request: Groq API rate limit (429) exceeded after 3 retries. Please try again shortly."
            else:
                user_answer = f"Agent could not complete request due to an LLM error: {last_error}"
            trace.append(
                AgentTraceStep(
                    step=step_count + 1,
                    tool="llm_call",
                    validated_args={},
                    result_summary=err_msg,
                    status="failed",
                    duration_ms=0.0,
                    error=str(last_error),
                    type="exec",
                )
            )
            return CoachAgentResponse(
                success=False,
                answer=user_answer,
                steps_used=step_count,
                trace=trace,
            )

        choice = llm_response.choices[0]
        msg = choice.message
        content_text = (msg.content or "").strip()
        plan_source: str | None = None
        if not content_text and msg.tool_calls:
            raw_reasoning = getattr(msg, "reasoning_content", None)
            reasoning_text = raw_reasoning.strip() if isinstance(raw_reasoning, str) else ""
            if not reasoning_text and isinstance(getattr(msg, "model_extra", None), dict):
                extra_reasoning = msg.model_extra.get("reasoning_content")
                if isinstance(extra_reasoning, str):
                    reasoning_text = extra_reasoning.strip()
            if reasoning_text:
                content_text = reasoning_text
                plan_source = "model_reasoning"

        # Check for first-turn plan
        if turn_count == 0 and content_text:
            trace.append(
                AgentTraceStep(
                    step=step_count,
                    tool="planner",
                    validated_args={},
                    result_summary=content_text,
                    status="success",
                    duration_ms=0.0,
                    type="plan",
                    source=plan_source,
                )
            )
        # Check for replanning stage following an error or empty result
        elif turn_count > 0 and previous_had_error_or_empty and content_text and msg.tool_calls:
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

        turn_count += 1
        previous_had_error_or_empty = False

        # 2. Check if the model emitted tool calls
        if msg.tool_calls:
            # Append assistant message with tool calls to conversation history
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": msg.content or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    }
                    for tc in msg.tool_calls
                ],
            }
            messages.append(assistant_msg)

            # Process each tool call sequentially
            for tc in msg.tool_calls:
                step_count += 1
                t0 = time.perf_counter()
                tool_name = tc.function.name
                raw_args_str = tc.function.arguments or "{}"
                status = "success"
                err_detail = None
                result_str = ""
                validated_dict: dict[str, Any] = {}

                # Check if recognized tool
                reg_entry = TOOL_REGISTRY.get(tool_name)
                if not reg_entry:
                    status = "failed"
                    err_detail = f"Unrecognized tool '{tool_name}'"
                    result_str = f"Error: Tool '{tool_name}' is not recognized."
                else:
                    schema_cls, func, _ = reg_entry

                    # Pydantic arg validation BEFORE execution
                    try:
                        raw_dict = json.loads(raw_args_str) if isinstance(raw_args_str, str) else raw_args_str
                        # Clean out any injected student_id
                        if isinstance(raw_dict, dict):
                            raw_dict.pop("student_id", None)
                        validated_model = schema_cls.model_validate(raw_dict or {})
                        validated_dict = validated_model.model_dump()
                    except Exception as val_err:
                        status = "failed"
                        err_detail = f"Pydantic argument validation failed: {val_err}"
                        result_str = f"Error: Invalid arguments for {tool_name}: {val_err}"

                    # Execute tool if validation succeeded
                    if status == "success":
                        try:
                            result_str = func(
                                validated_model,
                                student_id=student_id,
                                client=read_only_client,
                                groq_client=llm,
                            )
                        except Exception as exec_err:
                            status = "failed"
                            err_detail = str(exec_err)
                            result_str = f"Error executing tool {tool_name}: {exec_err}"

                elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
                summary = result_str

                # Check if this tool execution errored or produced an empty signal
                res_lower = result_str.lower()
                if (
                    status == "failed"
                    or "0 skills" in res_lower
                    or "0 skill gaps" in res_lower
                    or "no recommendations" in res_lower
                    or "no data" in res_lower
                    or "error" in res_lower
                ):
                    previous_had_error_or_empty = True

                trace.append(
                    AgentTraceStep(
                        step=step_count,
                        tool=tool_name,
                        validated_args=validated_dict,
                        result_summary=summary,
                        status=status,
                        duration_ms=elapsed_ms,
                        error=err_detail,
                        type="exec",
                    )
                )

                # Truncate tool observation sent back to the model (keep full result in trace)
                model_tool_content = (
                    result_str[:MAX_TOOL_OUTPUT_CHARS]
                    if len(result_str) > MAX_TOOL_OUTPUT_CHARS
                    else result_str
                )
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": model_tool_content,
                })

                if step_count >= MAX_STEPS:
                    break

        else:
            # 3. Model returned plain text (final answer)
            final_answer = msg.content or ""
            break

    # 4. Check resolution conditions
    reached_cap = step_count >= MAX_STEPS and final_answer is None

    # Check recovery: success=true only if a final answer exists and no tool error was left unrecovered
    failed_steps = [i for i, t in enumerate(trace) if t.status == "failed"]
    if not failed_steps:
        error_unrecovered = False
    else:
        last_failed_idx = failed_steps[-1]
        # Considered recovered if a subsequent step succeeded
        error_unrecovered = not any(t.status == "success" for t in trace[last_failed_idx + 1 :])

    success = (final_answer is not None) and (not reached_cap) and (not error_unrecovered)

    if reached_cap:
        final_answer = f"Agent stopped: maximum step cap ({MAX_STEPS}) reached without resolving the goal."

    t_run_total_ms = round((time.perf_counter() - run_start_time) * 1000, 2)

    # Log telemetry record to agent_runs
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
