"""
Service for managing multiple resumes, active resume switching, and manual profile creation.
Maintains Supabase persistence and raises on database write failures.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any
from supabase import Client

from ..schemas.student import StudentProfile

logger = logging.getLogger(__name__)


def list_student_resumes(client: Client, student_id: str) -> list[dict[str, Any]]:
    """Return all resumes for a student from Supabase."""
    try:
        response = (
            client.table("student_resumes")
            .select("*")
            .eq("student_id", student_id)
            .order("created_at", desc=False)
            .execute()
        )
        return response.data or []
    except Exception as exc:
        logger.exception(f"Could not read student_resumes from Supabase: {exc}")
        raise


def save_student_resume(
    client: Client,
    student_id: str,
    label: str,
    filename: str,
    profile: StudentProfile,
    target_role: str = "",
    career_goal: str = "",
    make_active: bool = True,
    resume_id: str | None = None,
) -> dict[str, Any]:
    """
    Save a new or updated resume profile to Supabase.
    If make_active is True, marks all other resumes for this student as inactive.
    Raises on database write failure.
    """
    res_id = resume_id or str(uuid.uuid4())
    now_iso = datetime.now(timezone.utc).isoformat()

    record = {
        "id": res_id,
        "student_id": student_id,
        "label": label or "Primary Resume",
        "filename": filename or "profile.pdf",
        "career_goal": career_goal or profile.career_goal or "",
        "target_role": target_role or profile.career_goal or "",
        "is_active": make_active,
        "parsed_profile": profile.model_dump(),
        "created_at": now_iso,
        "updated_at": now_iso,
    }

    try:
        if make_active:
            (
                client.table("student_resumes")
                .update({"is_active": False})
                .eq("student_id", student_id)
                .execute()
            )

        client.table("student_resumes").upsert(
            record,
            on_conflict="id",
        ).execute()
    except Exception as exc:
        logger.exception(f"Could not persist resume to Supabase: {exc}")
        raise

    return record


def set_active_resume(client: Client, student_id: str, resume_id: str) -> dict[str, Any] | None:
    """Set the active resume for a student and return it. Raises on failure."""
    try:
        (
            client.table("student_resumes")
            .update({"is_active": False})
            .eq("student_id", student_id)
            .execute()
        )
        resp = (
            client.table("student_resumes")
            .update({"is_active": True})
            .eq("student_id", student_id)
            .eq("id", resume_id)
            .execute()
        )
        if resp.data:
            return resp.data[0]
        return None
    except Exception as exc:
        logger.exception(f"Could not update active resume in Supabase: {exc}")
        raise


def get_active_resume_profile(client: Client, student_id: str) -> dict[str, Any] | None:
    """Retrieve the currently active resume/profile from Supabase."""
    try:
        resp = (
            client.table("student_resumes")
            .select("*")
            .eq("student_id", student_id)
            .eq("is_active", True)
            .limit(1)
            .execute()
        )
        if resp.data:
            return resp.data[0]
        return None
    except Exception as exc:
        logger.exception(f"Could not query active resume from Supabase: {exc}")
        raise
