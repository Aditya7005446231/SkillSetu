import logging
from typing import Any
from urllib.parse import urlsplit

from supabase import Client

from ..schemas.opportunity import RecommendedOpportunity
from .candidate_state_persistence import (
    get_student_preferences,
    save_opportunity_matches,
)
from .skill_framework_rag import get_related_skills, normalize_skill

logger = logging.getLogger(__name__)

FORMULA_VERSION = "coverage-location-type-v5"


def _importance_weight(raw_importance: Any) -> float:
    """Map raw skill importance string or float to a numeric weight."""
    if isinstance(raw_importance, (int, float)):
        val = float(raw_importance)
        return val if val > 0 else 0.5
    if isinstance(raw_importance, str):
        s = raw_importance.strip().lower()
        if "require" in s or "must" in s:
            return 1.0
        if "prefer" in s:
            return 0.6
        if "nice" in s:
            return 0.3
    return 1.0


def calculate_skill_match(
    student_skills: set[str],
    required_skills: set[str] | dict[str, Any],
) -> tuple[list[str], list[str], float]:
    """Calculate matched skills, missing skills, and importance-weighted coverage with shrinkage."""
    if isinstance(required_skills, dict):
        req_set = set(required_skills.keys())
        matched = sorted(student_skills & req_set)
        missing = sorted(req_set - student_skills)
        if not req_set or not matched:
            return matched, missing, 0.0

        total_weight = sum(_importance_weight(required_skills.get(s)) for s in req_set)
        matched_weight = sum(_importance_weight(required_skills.get(s)) for s in matched)
        # Apply shrinkage so jobs with few extracted skills cannot reach 100%:
        # coverage = (matched + 1) / (required + 2)
        coverage = (matched_weight + 1.0) / (total_weight + 2.0)
        return matched, missing, coverage
    else:
        req_set = set(required_skills)
        matched = sorted(student_skills & req_set)
        missing = sorted(req_set - student_skills)
        if not req_set or not matched:
            return matched, missing, 0.0
        coverage = (len(matched) + 1.0) / (len(req_set) + 2.0)
        return matched, missing, coverage


def location_score(location: str, preferred_location: str | None) -> float:
    """Score location match: 1.0 for match/remote, 0.3 for unknown, 0.0 for mismatch."""
    if not preferred_location:
        return 1.0
    location_lower = (location or "").lower().strip()
    preference_lower = preferred_location.lower().strip()
    if "remote" in location_lower:
        return 1.0
    if preference_lower in location_lower:
        return 1.0
    if location_lower in {"", "unknown", "n/a", "not specified", "unspecified"}:
        return 0.3
    return 0.0


def job_type_score(job_type: str, preferred_job_type: str | None) -> float:
    if not preferred_job_type:
        return 1.0
    if (job_type or "").lower() == preferred_job_type.lower().strip():
        return 1.0
    return 0.0


def recommend_opportunities(
    client: Client,
    student_id: str,
    location: str | None = None,
    job_type: str | None = None,
    remote: bool = False,
    minimum_score: float = 0,
    limit: int = 20,
    target_role: str | None = None,
    preferred_skills: list[str] | set[str] | None = None,
) -> list[RecommendedOpportunity]:
    student_rows = (
        client.table("student_skills")
        .select("skills(name)")
        .eq("student_id", student_id)
        .execute()
    )
    student_skills = {
        normalized
        for row in (student_rows.data or [])
        if (normalized := normalize_skill(_nested_skill_name(row)))
    }
    if not student_skills:
        save_opportunity_matches(client, student_id, [])
        return []

    # Load saved candidate preferences if target_role or preferred_skills not explicitly provided
    saved_prefs: dict[str, Any] = {}
    if target_role is None or preferred_skills is None:
        try:
            saved_prefs = get_student_preferences(client, student_id) or {}
        except Exception as e:
            logger.warning("Could not read student preferences for matching: %s", e)
            saved_prefs = {}

    effective_target_role = (
        target_role if target_role is not None else saved_prefs.get("target_role")
    )
    effective_preferred_skills = (
        preferred_skills
        if preferred_skills is not None
        else (saved_prefs.get("preferred_skills") or [])
    )
    pref_skills_set = {
        normalized
        for s in effective_preferred_skills
        if (normalized := normalize_skill(s))
    }

    # Deterministic query with pagination for active jobs
    jobs: list[dict[str, Any]] = []
    page_size = 200
    start = 0
    while True:
        query = (
            client.table("jobs")
            .select(
                "id,external_id,company,title,location,job_type,apply_url,source,"
                "is_active,last_seen_at"
            )
            .eq("is_active", True)
            .order("id")
        )
        try:
            res = query.range(start, start + page_size - 1).execute()
        except (AttributeError, TypeError):
            res = query.limit(page_size).execute()
            jobs.extend(res.data or [])
            break

        batch = res.data or []
        jobs.extend(batch)
        if len(batch) < page_size or len(jobs) >= 2000:
            break
        start += page_size

    if not jobs:
        save_opportunity_matches(client, student_id, [])
        return []

    # Fetch job skills in deterministic chunks ordered by job_id
    requirements: dict[str, dict[str, Any]] = {
        str(job["id"]): {} for job in jobs
    }
    job_ids = [str(job["id"]) for job in jobs]
    chunk_size = 100
    for i in range(0, len(job_ids), chunk_size):
        chunk = job_ids[i:i + chunk_size]
        query = (
            client.table("job_skills")
            .select("job_id,importance,skills(name)")
            .in_("job_id", chunk)
            .order("job_id")
        )
        try:
            res = query.execute()
        except Exception:
            continue

        for row in (res.data or []):
            job_id = str(row.get("job_id", ""))
            skill_name = _nested_skill_name(row)
            if job_id in requirements and skill_name:
                norm = normalize_skill(skill_name)
                requirements[job_id][norm] = row.get("importance", 1)

    recommendations = []
    recency: dict[str, str] = {}
    for job in jobs:
        job_location = str(job.get("location") or "")
        job_job_type = str(job.get("job_type") or "other")
        job_location_lower = job_location.lower().strip()
        apply_url = str(job.get("apply_url") or "").strip()

        if not _is_valid_apply_url(apply_url):
            continue
        if remote and "remote" not in job_location_lower:
            continue

        # Unknown location handling: do not hard-exclude when location filter is present; rank lower instead
        if location:
            loc_pref = location.lower().strip()
            is_unknown = job_location_lower in {"", "unknown", "n/a", "not specified", "unspecified"}
            if not is_unknown and "remote" not in job_location_lower and loc_pref not in job_location_lower:
                continue

        if job_type and job_job_type.lower() != job_type.lower().strip():
            continue

        required_skills_dict = requirements.get(str(job["id"]), {})
        if not required_skills_dict:
            continue

        matched, missing, coverage = calculate_skill_match(
            student_skills,
            required_skills_dict,
        )
        if not matched:
            continue

        loc_score = location_score(job_location, location)
        type_score = job_type_score(job_job_type, job_type)
        weighted_scores = [(0.80, coverage)]
        if location:
            weighted_scores.append((0.10, loc_score))
        if job_type:
            weighted_scores.append((0.10, type_score))
        active_weight = sum(weight for weight, _ in weighted_scores)
        raw_match_score = (
            sum(weight * score for weight, score in weighted_scores)
            / active_weight
            * 100
        )

        # 1. Preferred skills bonus (max 5%) when they appear in a job's skills
        pref_bonus = 0.0
        if pref_skills_set:
            job_skill_set = set(required_skills_dict.keys())
            pref_overlap = pref_skills_set & job_skill_set
            if pref_overlap:
                pref_bonus = min(5.0, 5.0 * (len(pref_overlap) / len(pref_skills_set)))

        # 2. Target role boost when job title/role matches
        role_boost = 0.0
        if effective_target_role:
            tr_clean = effective_target_role.strip().lower()
            title_clean = str(job.get("title") or "").strip().lower()
            if tr_clean and (tr_clean in title_clean or title_clean in tr_clean):
                role_boost = 5.0

        match_score = min(100.0, round(raw_match_score + pref_bonus + role_boost, 1))

        if match_score < minimum_score:
            continue

        gap_bridges = {}
        for missing_s in missing[:3]:
            bridges = get_related_skills(missing_s, limit=3)
            if bridges:
                gap_bridges[missing_s] = bridges

        if matched:
            reason = f"Matched {', '.join(matched)}."
            if missing:
                reason += f" Missing {', '.join(missing)}."
        elif missing:
            reason = f"Missing {', '.join(missing)}."
        else:
            reason = "No extracted job requirements are available."

        required_count = len(required_skills_dict)
        low_confidence = required_count < 3

        recommendations.append(
            RecommendedOpportunity(
                job_id=str(job["id"]),
                title=str(job.get("title") or ""),
                company=str(job.get("company") or ""),
                location=job_location,
                job_type=job_job_type,
                apply_url=apply_url,
                match_score=match_score,
                matched_skills=matched,
                missing_skills=missing,
                related_gap_skills=gap_bridges,
                reason=reason,
                formula_version=FORMULA_VERSION,
                required_count=required_count,
                low_confidence=low_confidence,
            )
        )
        recency[str(job["id"])] = str(job.get("last_seen_at") or "")

    recommendations.sort(
        key=lambda item: (
            item.match_score,
            not item.low_confidence,
            job_type_score(item.job_type, job_type),
            location_score(item.location, location),
            recency.get(item.job_id, ""),
        ),
        reverse=True,
    )
    final_matches = recommendations[:limit]

    # Candidate State: Persist matches so results are saved after each run
    save_opportunity_matches(client, student_id, final_matches)

    return final_matches


def _nested_skill_name(row: dict[str, Any]) -> str:
    skill = row.get("skills")
    if isinstance(skill, dict):
        return str(skill.get("name") or "")
    if isinstance(skill, list) and skill:
        return str(skill[0].get("name") or "")
    return ""


def _is_valid_apply_url(value: str) -> bool:
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(hostname)
