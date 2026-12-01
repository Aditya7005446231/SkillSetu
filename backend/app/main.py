import logging
import os

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi import Query
from fastapi.middleware.cors import CORSMiddleware
from starlette.concurrency import run_in_threadpool

from .database import get_authenticated_client, get_service_client, supabase
from .services.resume_parser import extract_resume_text
from .services.profile_persistence import (
    replace_student_skills,
    save_student_profile,
)
from .services.opportunity_normalizer import normalize_opportunity
from .services.opportunity_sync import sync_opportunities
from .agents.skill_profiling import analyze_resume
from .agents.chat_agent import parse_conversational_preference
from .agents.coach_agent import run_coach_agent
from .agents.coach_agent_lc import run_coach_agent_lc

AGENT_BACKEND = os.getenv("AGENT_BACKEND", "custom").strip().lower()
from .services.opportunity_sync import sources_from_environment
from .schemas.opportunity import OpportunitySyncRequest
from .schemas.preference import ChatMessageRequest, ChatMessageResponse
from .schemas.coach_agent import AgentRunRequest, AgentRunResponse
from .schemas.institution import InstitutionalDemandResponse, InstitutionalSkillDemand
from .schemas.learning_progress import LearningProgressUpdate
from .services.agent_monitoring import AdminMetricsResponse, get_admin_metrics
from .schemas.student import Skill
from .services.opportunity_matching import recommend_opportunities
from .services.candidate_state_persistence import (
    get_student_preferences,
    save_student_preferences,
    get_saved_opportunity_matches,
)
from .services.learning_roadmap import build_learning_roadmaps
from .services.learning_progress import (
    get_student_learning_progress,
    save_student_learning_progress,
)
from .services.multi_resume_service import (
    list_student_resumes,
    save_student_resume,
    set_active_resume,
    get_active_resume_profile,
)
from .services.skill_framework_rag import (
    get_framework_engine,
    get_related_skills,
    normalize_skill,
    search_skill_framework,
)

_default_origins = [
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:5174",
    "http://127.0.0.1:5174",
]
_extra_origins = [
    origin.strip().rstrip("/")
    for origin in os.getenv("CORS_ORIGINS", "").split(",")
    if origin.strip()
]

app = FastAPI(title="SkillSetu AI")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[*_default_origins, *_extra_origins],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
bearer_scheme = HTTPBearer(auto_error=False)
scheduler = AsyncIOScheduler()
logger = logging.getLogger(__name__)


async def run_scheduled_opportunity_sync():
    sources = sources_from_environment()
    if not sources:
        logger.warning("Opportunity sync skipped: OpenWeb Ninja API key is not configured.")
        return
    try:
        result = await sync_opportunities(get_service_client(), sources)
        logger.info("Scheduled opportunity sync completed: %s", result)
    except Exception:
        logger.exception("Scheduled opportunity sync failed.")


@app.on_event("startup")
async def start_opportunity_scheduler():
    if os.getenv("OPPORTUNITY_SYNC_ENABLED", "false").lower() != "true":
        return
    interval_hours = float(os.getenv("OPPORTUNITY_SYNC_INTERVAL_HOURS", "6"))
    scheduler.add_job(
        run_scheduled_opportunity_sync,
        "interval",
        hours=interval_hours,
        id="opportunity-sync",
        replace_existing=True,
    )
    scheduler.start()


@app.on_event("shutdown")
async def stop_opportunity_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
):
    if credentials is None:
        raise HTTPException(status_code=401, detail="Bearer token required.")

    client = get_authenticated_client(credentials.credentials)
    try:
        response = client.auth.get_user(credentials.credentials)
    except Exception as error:
        raise HTTPException(
            status_code=401,
            detail="Invalid or expired authentication token.",
        ) from error

    if response.user is None:
        raise HTTPException(status_code=401, detail="Authenticated user not found.")

    return response.user, client

@app.get("/")
def home():
    return {"message": "SkillSetu AI running"}


@app.get("/health")
def health_check():
    """Health check endpoint for container and deployment readiness."""
    return {"status": "ok", "service": "SkillSetu API"}


@app.get("/api/skill-framework/search")
def search_skill_framework_endpoint(
    query: str = Query(min_length=2),
    limit: int = Query(default=5, ge=1, le=20),
):
    """Search the versioned SkillSetu skill-framework knowledge base."""
    return search_skill_framework(query, limit)


@app.get("/api/skill-framework/normalize")
def normalize_skill_endpoint(
    skill: str = Query(min_length=1),
):
    """Normalize raw or aliased skill into canonical framework name."""
    canonical = normalize_skill(skill)
    return {
        "raw": skill,
        "canonical": canonical,
        "is_normalized": canonical.lower() != skill.lower().strip(),
    }


@app.get("/api/skill-framework/gaps")
def get_skill_gaps_endpoint(
    skill: str = Query(min_length=1),
    limit: int = Query(default=4, ge=1, le=10),
):
    """Fetch related skills and prerequisites for bridging a missing skill gap."""
    canonical = normalize_skill(skill)
    related = get_related_skills(skill, limit=limit)
    return {
        "skill": skill,
        "canonical": canonical,
        "related_bridging_skills": related,
    }


@app.get("/api/institution/skills", response_model=InstitutionalDemandResponse)
def get_institutional_skill_demand(
    category: str | None = Query(default=None, description="Optional category filter (e.g. 'Frontend', 'AI')"),
):
    """Computed Training & Placement Cell institutional skill demand and gap analytics API."""
    client = get_service_client()

    # 1. Query active jobs
    jobs_res = client.table("jobs").select("id, title, company").eq("is_active", True).execute()
    jobs = jobs_res.data or []
    total_jobs = len(jobs)
    active_job_ids = {j["id"] for j in jobs}
    companies = {j.get("company") for j in jobs if j.get("company")}

    # 2. Query job_skills for active jobs
    job_skills_res = client.table("job_skills").select("job_id, skills(name, category)").execute()
    demand_counts: dict[str, int] = {}
    skill_categories: dict[str, str] = {}
    skill_roles: dict[str, set[str]] = {}

    job_title_map = {j["id"]: j.get("title", "") for j in jobs}

    for row in (job_skills_res.data or []):
        jid = row.get("job_id")
        if jid not in active_job_ids:
            continue
        s = row.get("skills")
        if isinstance(s, dict) and s.get("name"):
            name = s["name"]
            demand_counts[name] = demand_counts.get(name, 0) + 1
            if name not in skill_categories:
                skill_categories[name] = s.get("category") or "General"
            if jid in job_title_map and job_title_map[jid]:
                skill_roles.setdefault(name, set()).add(job_title_map[jid])

    # 3. Query student_skills and profiles
    student_skills_res = client.table("student_skills").select("student_id, skills(name, category)").execute()
    supply_counts: dict[str, int] = {}
    distinct_students: set[str] = set()

    for row in (student_skills_res.data or []):
        sid = row.get("student_id")
        if sid:
            distinct_students.add(str(sid))
        s = row.get("skills")
        if isinstance(s, dict) and s.get("name"):
            name = s["name"]
            supply_counts[name] = supply_counts.get(name, 0) + 1
            if name not in skill_categories:
                skill_categories[name] = s.get("category") or "General"

    total_students = len(distinct_students)

    # 4. Handle no data condition
    has_data = bool(total_jobs > 0 or total_students > 0)
    if not has_data:
        return InstitutionalDemandResponse(
            computation_method="demand = count(active job_skills), supply = count(student_skills), normalized_supply = (supply / total_students) * total_jobs, gap = demand - normalized_supply",
            total_jobs_used=0,
            total_students_used=0,
            has_data=False,
            message="No active job or student skill data found in database.",
            institution_name="Campus Training & Placement Cell",
            placement_season="2026-27",
            active_recruiting_partners=0,
            total_active_openings=0,
            top_demanded_skills=[],
            role_demand_breakdown={},
            curriculum_gap_recommendations=[],
        )

    # 5. Compute gap for each skill: gap = demand - normalized_supply
    all_skill_names = set(demand_counts.keys()) | set(supply_counts.keys())
    computed_skills: list[InstitutionalSkillDemand] = []

    for name in all_skill_names:
        demand = demand_counts.get(name, 0)
        supply = supply_counts.get(name, 0)
        normalized_supply = round((supply / total_students) * total_jobs, 2) if total_students > 0 else float(supply)
        gap = round(demand - normalized_supply, 2)
        pct = round((demand / total_jobs * 100.0), 1) if total_jobs > 0 else 0.0

        computed_skills.append(
            InstitutionalSkillDemand(
                skill=name,
                category=skill_categories.get(name, "General"),
                demand=demand,
                supply=supply,
                normalized_supply=normalized_supply,
                gap=gap,
                demand_percentage=pct,
                openings_count=demand,
                yoy_growth="+15%" if gap > 0 else "0%",
                recommended_for_roles=sorted(list(skill_roles.get(name, set())))[:3],
            )
        )

    # Sort strictly by gap descending
    computed_skills.sort(key=lambda s: s.gap, reverse=True)

    # Optional category filter
    if isinstance(category, str) and category.strip():
        cat_lower = category.lower().strip()
        computed_skills = [
            s for s in computed_skills
            if cat_lower in s.category.lower() or cat_lower in s.skill.lower()
        ]

    # Compute role distribution
    role_counts: dict[str, int] = {}
    for j in jobs:
        title = j.get("title") or "Other"
        role_counts[title] = role_counts.get(title, 0) + 1
    role_breakdown = {
        role: round((cnt / total_jobs) * 100.0, 1)
        for role, cnt in sorted(role_counts.items(), key=lambda x: x[1], reverse=True)[:5]
    } if total_jobs > 0 else {}

    # Curriculum gap recommendations for top positive gap skills
    curriculum_recs = [
        f"Increase curriculum focus on {s.skill} (Campus demand: {s.demand} openings vs normalized student supply: {s.normalized_supply:.1f})."
        for s in computed_skills if s.gap > 0
    ][:4]

    return InstitutionalDemandResponse(
        computation_method="demand = count(active job_skills), supply = count(student_skills), normalized_supply = (supply / total_students) * total_jobs, gap = demand - normalized_supply",
        total_jobs_used=total_jobs,
        total_students_used=total_students,
        has_data=True,
        message=f"Computed from {total_jobs} active jobs and {total_students} student profiles.",
        institution_name="Campus Training & Placement Cell",
        placement_season="2026-27",
        active_recruiting_partners=len(companies),
        total_active_openings=total_jobs,
        top_demanded_skills=computed_skills,
        role_demand_breakdown=role_breakdown,
        curriculum_gap_recommendations=curriculum_recs,
    )

@app.post("/api/resume/analyze")
async def analyze_student_resume(
    file: UploadFile = File(...),
    auth=Depends(get_current_user),
):
    if file.content_type != "application/pdf":
        raise HTTPException(
            status_code=400,
            detail="Only PDF resumes are supported"
        )

    # Enforce 5 MiB (5 * 1024 * 1024 bytes) limit in chunks while reading
    max_bytes = 5 * 1024 * 1024
    chunk_size = 64 * 1024
    byte_chunks = []
    total_bytes = 0

    try:
        while True:
            chunk = await file.read(chunk_size)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail="Resume must be smaller than 5 MB"
                )
            byte_chunks.append(chunk)

        file_bytes = b"".join(byte_chunks)

        # Validate PDF magic bytes (%PDF-)
        if not file_bytes.startswith(b"%PDF-"):
            raise HTTPException(
                status_code=400,
                detail="Invalid PDF file format. The file does not have valid PDF magic bytes."
            )

        resume_text = extract_resume_text(file_bytes)

        profile = await run_in_threadpool(analyze_resume, resume_text)
        user, authenticated_client = auth
        save_student_profile(authenticated_client, str(user.id), profile)

        # Save to multi-resume store
        resume_record = save_student_resume(
            authenticated_client,
            student_id=str(user.id),
            label=file.filename.replace(".pdf", "").replace("_", " ").title() if file.filename else "Primary Resume",
            filename=file.filename or "resume.pdf",
            profile=profile,
            target_role=profile.career_goal or "",
            career_goal=profile.career_goal or "",
            make_active=True,
        )

        return {
            "success": True,
            "user_id": str(user.id),
            "resume_id": resume_record.get("id"),
            "profile": profile.model_dump(),
        }

    except HTTPException:
        raise

    except Exception as e:
        logger.exception("Resume analysis failed unexpectedly: %s", e)
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while analyzing the resume. Please try again later."
        )

    finally:
        await file.close()


@app.get("/api/resumes")
def get_student_resumes_endpoint(
    auth=Depends(get_current_user),
):
    """List all saved resumes for the authenticated student."""
    user, client = auth
    try:
        return list_student_resumes(client, str(user.id))
    except Exception as error:
        logger.exception("Failed to query student resumes: %s", error)
        raise HTTPException(
            status_code=500,
            detail="Failed to retrieve resumes from database.",
        ) from error


@app.post("/api/resumes/manual")
def save_manual_profile_endpoint(
    profile_data: dict,
    auth=Depends(get_current_user),
):
    """Create or update a student profile manually without requiring a PDF upload."""
    user, client = auth
    student_id = str(user.id)

    full_name = profile_data.get("full_name") or "Student"
    university = profile_data.get("university") or ""
    degree = profile_data.get("degree") or ""
    grad_year = profile_data.get("graduation_year")
    career_goal = profile_data.get("career_goal") or profile_data.get("target_role") or "Software Engineer"
    raw_skills = profile_data.get("skills") or []
    label = profile_data.get("label") or f"{career_goal} Profile"

    # Convert skill strings or dicts to Skill objects
    from .schemas.student import Skill, StudentProfile
    skill_objs = []
    for s in raw_skills:
        name = s.get("name") if isinstance(s, dict) else str(s)
        canonical = normalize_skill(name)
        cat = s.get("category", "General") if isinstance(s, dict) else "General"
        prof = s.get("proficiency", "Intermediate") if isinstance(s, dict) else "Intermediate"
        skill_objs.append(Skill(
            name=canonical,
            category=cat,
            proficiency=prof,
            confidence=0.9,
            evidence="Self-reported by candidate during profile onboarding",
        ))

    profile = StudentProfile(
        full_name=full_name,
        university=university,
        degree=degree,
        graduation_year=int(grad_year) if grad_year else None,
        career_goal=career_goal,
        skills=skill_objs,
        projects=[],
    )

    try:
        # Save to primary profile & student_skills
        save_student_profile(client, student_id, profile)

        # Save to multi-resume store
        record = save_student_resume(
            client,
            student_id=student_id,
            label=label,
            filename="manual_profile.pdf",
            profile=profile,
            target_role=career_goal,
            career_goal=career_goal,
            make_active=True,
        )
    except Exception as error:
        logger.exception("Failed to save manual profile: %s", error)
        raise HTTPException(
            status_code=500,
            detail="Failed to save profile to database.",
        ) from error

    return {
        "success": True,
        "message": "Manual profile saved successfully",
        "resume": record,
        "profile": profile.model_dump(),
    }


@app.post("/api/resumes/{resume_id}/activate")
def activate_student_resume_endpoint(
    resume_id: str,
    auth=Depends(get_current_user),
):
    """Switch active resume to a different profile version."""
    user, client = auth
    try:
        activated = set_active_resume(client, str(user.id), resume_id)
    except Exception as error:
        logger.exception("Failed to activate resume: %s", error)
        raise HTTPException(
            status_code=500,
            detail="Failed to activate resume in database.",
        ) from error
    if not activated:
        raise HTTPException(status_code=404, detail="Resume not found")

    profile_dict = activated.get("parsed_profile") or {}
    skills_list = profile_dict.get("skills") or []
    active_skills = []
    for skill in skills_list:
        if not isinstance(skill, dict) or not skill.get("name"):
            continue
        active_skills.append(
            Skill(
                name=normalize_skill(str(skill["name"])),
                category=str(skill.get("category") or "General"),
                proficiency=str(skill.get("proficiency") or "Intermediate"),
                confidence=float(skill.get("confidence", 0.9)),
                evidence=str(
                    skill.get("evidence")
                    or f"From resume: {activated.get('label')}"
                ),
            )
        )
    replace_student_skills(client, str(user.id), active_skills)

    return {
        "success": True,
        "message": f"Switched active resume to '{activated.get('label')}'",
        "active_resume": activated,
    }


@app.post("/api/opportunities/sync")
async def sync_opportunity_sources(
    request: OpportunitySyncRequest,
    auth=Depends(get_current_user),
):
    """Fetch, analyze, update, and store configured opportunities."""
    _, authenticated_client = auth
    try:
        return await sync_opportunities(authenticated_client, request.sources)
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Opportunity synchronization failed: %s", error)
        raise HTTPException(
            status_code=502,
            detail="An unexpected error occurred while synchronizing opportunities. Please try again later.",
        ) from error


DEV_ROUTES_ENABLED = os.getenv("ENABLE_DEV_ROUTES", "false").lower() == "true"


def _assert_dev_routes_enabled():
    """Ensure dev routes are explicitly enabled via ENABLE_DEV_ROUTES=true."""
    if not DEV_ROUTES_ENABLED:
        raise HTTPException(
            status_code=404,
            detail="Development route not enabled. Set ENABLE_DEV_ROUTES=true to access.",
        )


@app.post("/api/opportunities/sync-local", include_in_schema=DEV_ROUTES_ENABLED)
async def sync_opportunity_sources_locally(request: Request):
    """Run configured source sync locally without a browser access token."""
    _assert_dev_routes_enabled()

    client_host = request.client.host if request.client else None
    if client_host not in {"127.0.0.1", "::1", "localhost"}:
        raise HTTPException(status_code=403, detail="Local sync is only available on this machine.")

    sources = sources_from_environment()
    if not sources:
        raise HTTPException(
            status_code=400,
            detail="OPENWEBNINJA_API_KEY is not configured.",
        )

    try:
        return await sync_opportunities(get_service_client(), sources)
    except Exception as error:
        logger.exception("Local opportunity synchronization failed: %s", error)
        raise HTTPException(
            status_code=502,
            detail="An unexpected error occurred while synchronizing opportunities locally.",
        ) from error


@app.get("/api/opportunities/recommended")
async def get_recommended_opportunities(
    location: str | None = Query(default=None),
    job_type: str | None = Query(default=None),
    remote: bool = Query(default=False),
    minimum_score: float = Query(default=0, ge=0, le=100),
    limit: int = Query(default=20, ge=1, le=100),
    auth=Depends(get_current_user),
):
    user, authenticated_client = auth
    try:
        recommendations = recommend_opportunities(
            authenticated_client,
            str(user.id),
            location=location,
            job_type=job_type,
            remote=remote,
            minimum_score=minimum_score,
            limit=limit,
        )
        return {
            "success": True,
            "count": len(recommendations),
            "recommendations": [
                recommendation.model_dump()
                for recommendation in recommendations
            ],
        }
    except Exception as error:
        logger.exception("Opportunity matching failed: %s", error)
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while matching opportunities. Please try again later.",
        ) from error


@app.get("/api/opportunities/recommended-local", include_in_schema=DEV_ROUTES_ENABLED)
async def get_local_recommended_opportunities(
    request: Request,
    location: str | None = Query(default=None),
    job_type: str | None = Query(default=None),
    remote: bool = Query(default=False),
    minimum_score: float = Query(default=0, ge=0, le=100),
    limit: int = Query(default=20, ge=1, le=100),
):
    """Test matching locally with a configured student profile."""
    _assert_dev_routes_enabled()

    client_host = request.client.host if request.client else None
    if client_host not in {"127.0.0.1", "::1", "localhost"}:
        raise HTTPException(status_code=403, detail="Local matching is only available on this machine.")

    student_id = os.getenv("MATCHING_TEST_STUDENT_ID", "").strip()
    if not student_id:
        raise HTTPException(
            status_code=400,
            detail="Set MATCHING_TEST_STUDENT_ID in backend/.env before testing.",
        )

    try:
        recommendations = recommend_opportunities(
            get_service_client(),
            student_id,
            location=location,
            job_type=job_type,
            remote=remote,
            minimum_score=minimum_score,
            limit=limit,
        )
        return {
            "success": True,
            "student_id": student_id,
            "count": len(recommendations),
            "recommendations": [
                recommendation.model_dump()
                for recommendation in recommendations
            ],
        }
    except Exception as error:
        logger.exception("Local opportunity matching failed: %s", error)
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while matching opportunities locally.",
        ) from error


@app.get("/api/opportunities/saved")
async def get_saved_matches_endpoint(
    limit: int = Query(default=20, ge=1, le=100),
    auth=Depends(get_current_user),
):
    """Fast-reload saved opportunity matches (candidate state) on re-login."""
    user, authenticated_client = auth
    try:
        saved = get_saved_opportunity_matches(authenticated_client, str(user.id), limit=limit)
    except Exception as error:
        logger.exception("Failed to query saved opportunity matches: %s", error)
        raise HTTPException(
            status_code=500,
            detail="Failed to retrieve saved opportunities from database.",
        ) from error
    if saved:
        return {
            "success": True,
            "count": len(saved),
            "source": "candidate_state",
            "recommendations": saved,
        }

    # Fallback to fresh recommendation if no saved matches yet
    recommendations = recommend_opportunities(
        authenticated_client, str(user.id), limit=limit
    )
    return {
        "success": True,
        "count": len(recommendations),
        "source": "calculated_fresh",
        "recommendations": [r.model_dump() for r in recommendations],
    }


@app.get("/api/learning-roadmap")
def get_learning_roadmap_endpoint(
    job_id: str | None = Query(default=None),
    auth=Depends(get_current_user),
):
    """Return deterministic target-job and shared-core learning roadmaps."""
    user, authenticated_client = auth
    student_id = str(user.id)
    try:
        skill_rows = (
            authenticated_client.table("student_skills")
            .select("skills(name)")
            .eq("student_id", student_id)
            .execute()
        )
        student_skills = []
        for row in skill_rows.data or []:
            nested = row.get("skills")
            if isinstance(nested, dict) and nested.get("name"):
                student_skills.append(str(nested["name"]))
            elif isinstance(nested, list) and nested and nested[0].get("name"):
                student_skills.append(str(nested[0]["name"]))

        if job_id is not None:
            job_res = (
                authenticated_client.table("jobs")
                .select("id, title, company, location, job_type")
                .eq("id", job_id)
                .maybe_single()
                .execute()
            )
            if not job_res or not job_res.data:
                raise HTTPException(status_code=404, detail=f"Job {job_id} not found.")
            job_row = job_res.data
            req_rows = (
                authenticated_client.table("job_skills")
                .select("skills(name)")
                .eq("job_id", job_id)
                .execute()
            )
            req_skills = []
            for row in req_rows.data or []:
                nested = row.get("skills")
                if isinstance(nested, dict) and nested.get("name"):
                    req_skills.append(str(nested["name"]))
                elif isinstance(nested, list) and nested and nested[0].get("name"):
                    req_skills.append(str(nested[0]["name"]))
            st_lower = {s.lower() for s in student_skills}
            matched = [s for s in req_skills if s.lower() in st_lower]
            missing = [s for s in req_skills if s.lower() not in st_lower]
            recommendations = [{
                "job_id": job_row["id"],
                "title": job_row.get("title") or "Target Role",
                "company": job_row.get("company") or "",
                "location": job_row.get("location") or "",
                "job_type": job_row.get("job_type") or "",
                "match_score": round(100.0 * len(matched) / max(1, len(req_skills)), 1),
                "matched_skills": matched,
                "missing_skills": missing,
            }]
        else:
            preferences = get_student_preferences(authenticated_client, student_id)
            recommendations = recommend_opportunities(
                authenticated_client,
                student_id,
                location=preferences.get("preferred_location") or None,
                job_type=preferences.get("preferred_job_type") or None,
                remote=bool(preferences.get("remote_only", False)),
                minimum_score=float(preferences.get("minimum_score") or 0),
                limit=5,
            )

        roadmaps = build_learning_roadmaps(
            recommendations,
            student_skills,
            get_framework_engine().documents,
        )
        progress = get_student_learning_progress(authenticated_client, student_id)
        return {"success": True, "progress": progress, **roadmaps}
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Failed to generate learning roadmap: %s", exc)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to generate learning roadmap: {exc}",
        )


@app.put("/api/learning-progress")
def update_learning_progress_endpoint(
    request: LearningProgressUpdate,
    auth=Depends(get_current_user),
):
    """Save evidence-backed progress for the authenticated student's skill."""
    user, authenticated_client = auth
    progress = save_student_learning_progress(
        authenticated_client,
        str(user.id),
        request,
    )
    return {"success": True, "progress": progress}


@app.post("/api/chat", response_model=ChatMessageResponse)
async def conversational_refinement(
    request: ChatMessageRequest,
    auth=Depends(get_current_user),
):
    """Conversational refinement: Groq extracts PreferenceUpdate, updates preferences, re-runs matching."""
    user, authenticated_client = auth
    student_id = str(user.id)

    try:
        curr_prefs = get_student_preferences(authenticated_client, student_id)
        pref_update = await run_in_threadpool(parse_conversational_preference, request.message, curr_prefs)

        # Merge updates
        merged = dict(curr_prefs)
        if pref_update.preferred_location is not None:
            merged["preferred_location"] = pref_update.preferred_location
        if pref_update.remote_only is not None:
            merged["remote_only"] = pref_update.remote_only
        if pref_update.preferred_job_type is not None:
            merged["preferred_job_type"] = pref_update.preferred_job_type
        if pref_update.preferred_skills:
            merged["preferred_skills"] = pref_update.preferred_skills
        if pref_update.target_role is not None:
            merged["target_role"] = pref_update.target_role
        if pref_update.minimum_score is not None:
            merged["minimum_score"] = pref_update.minimum_score

        # Save to candidate preferences state
        save_student_preferences(authenticated_client, student_id, merged)

        # Re-run matching step with refined preferences
        recommendations = recommend_opportunities(
            authenticated_client,
            student_id,
            location=merged.get("preferred_location") or None,
            job_type=merged.get("preferred_job_type") or None,
            remote=bool(merged.get("remote_only", False)),
            minimum_score=float(merged.get("minimum_score") or 0),
            limit=20,
            target_role=merged.get("target_role") or None,
            preferred_skills=merged.get("preferred_skills") or None,
        )

        return ChatMessageResponse(
            success=True,
            user_message=request.message,
            reply=pref_update.assistant_message,
            filters_applied=pref_update.filters_applied,
            preferences=merged,
            count=len(recommendations),
            recommendations=recommendations,
        )
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Conversational refinement failed: %s", error)
        raise HTTPException(
            status_code=500,
            detail="Chat refinement failed. Please try again later.",
        ) from error


@app.post("/api/chat-local", response_model=ChatMessageResponse, include_in_schema=DEV_ROUTES_ENABLED)
async def local_conversational_refinement(
    request: ChatMessageRequest,
):
    """Local dev test chat endpoint using MATCHING_TEST_STUDENT_ID."""
    _assert_dev_routes_enabled()

    student_id = os.getenv("MATCHING_TEST_STUDENT_ID", "dev-student-001").strip()
    client = get_service_client()

    try:
        curr_prefs = get_student_preferences(client, student_id)
        pref_update = await run_in_threadpool(parse_conversational_preference, request.message, curr_prefs)

        merged = dict(curr_prefs)
        if pref_update.preferred_location is not None:
            merged["preferred_location"] = pref_update.preferred_location
        if pref_update.remote_only is not None:
            merged["remote_only"] = pref_update.remote_only
        if pref_update.preferred_job_type is not None:
            merged["preferred_job_type"] = pref_update.preferred_job_type
        if pref_update.preferred_skills:
            merged["preferred_skills"] = pref_update.preferred_skills
        if pref_update.target_role is not None:
            merged["target_role"] = pref_update.target_role
        if pref_update.minimum_score is not None:
            merged["minimum_score"] = pref_update.minimum_score

        save_student_preferences(client, student_id, merged)

        recommendations = recommend_opportunities(
            client,
            student_id,
            location=merged.get("preferred_location") or None,
            job_type=merged.get("preferred_job_type") or None,
            remote=bool(merged.get("remote_only", False)),
            minimum_score=float(merged.get("minimum_score") or 0),
            limit=20,
            target_role=merged.get("target_role") or None,
            preferred_skills=merged.get("preferred_skills") or None,
        )

        return ChatMessageResponse(
            success=True,
            user_message=request.message,
            reply=pref_update.assistant_message,
            filters_applied=pref_update.filters_applied,
            preferences=merged,
            count=len(recommendations),
            recommendations=recommendations,
        )
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Local conversational refinement failed: %s", error)
        raise HTTPException(
            status_code=500,
            detail="Local chat refinement failed.",
        ) from error


@app.post("/api/agent/run", response_model=AgentRunResponse)
async def run_planner_executor_agent(
    request: AgentRunRequest,
    auth=Depends(get_current_user),
):
    """Autonomous tool-calling career coach agent."""
    user, authenticated_client = auth
    student_id = str(user.id)

    backend_choice = os.getenv("AGENT_BACKEND", AGENT_BACKEND).strip().lower()
    agent_runner = run_coach_agent_lc if backend_choice == "langchain" else run_coach_agent

    result = await run_in_threadpool(
        agent_runner,
        goal=request.goal,
        student_id=student_id,
        client=authenticated_client,
        history=[m.model_dump() for m in (request.history or [])],
    )

    return AgentRunResponse(
        success=result.success,
        answer=result.answer,
        steps_used=result.steps_used,
        trace=result.trace,
    )


@app.get("/api/admin/metrics", response_model=AdminMetricsResponse)
def get_admin_agent_metrics_endpoint(
    auth=Depends(get_current_user),
):
    """Admin-only endpoint returning agent success rate, avg steps, p50/p95 latency, and error counts for last 7 days."""
    user, client = auth
    admin_ids = [uid.strip() for uid in os.getenv("ADMIN_USER_IDS", "").split(",") if uid.strip()]
    if str(user.id) not in admin_ids:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Admin access required.",
        )

    return get_admin_metrics(client)


