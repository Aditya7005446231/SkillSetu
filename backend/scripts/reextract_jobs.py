"""Re-extract skills for active jobs with bounded concurrency and rate-limit backoff.

Usage (do not run on full DB without confirming):
    python backend/reextract_jobs.py --limit 10 --dry-run
    python backend/reextract_jobs.py
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from backend.app.agents.opportunity_agent import extract_opportunity_requirements
from backend.app.database import get_service_client
from backend.app.schemas.opportunity import RawOpportunity


def _extract_one(job: dict, max_tries: int = 3) -> tuple[dict, list[dict]]:
    """Extract skills for one job with exponential backoff on rate limits."""
    raw_opp = RawOpportunity(
        external_id=str(job["id"]),
        source=job.get("source") or "reextract",
        company=job.get("company") or "",
        title=job.get("title") or "",
        description=job.get("description") or "",
        location=job.get("location") or "",
        job_type=job.get("job_type") or "other",
        apply_url=job.get("apply_url") or "https://example.com",
    )

    last_err: Exception | None = None
    for attempt in range(max_tries):
        try:
            extracted = extract_opportunity_requirements(raw_opp)
            return job, [s.model_dump() for s in extracted.skills]
        except Exception as exc:
            last_err = exc
            if attempt < max_tries - 1:
                time.sleep(1.5 * (2 ** attempt))
                continue
            raise last_err
    raise RuntimeError("Unreachable")


def _persist_job_skills(client, job_id: int | str, skills: list[dict]) -> None:
    """Replace job_skills rows for one job."""
    client.table("job_skills").delete().eq("job_id", job_id).execute()
    for skill in skills:
        skill_row = (
            client.table("skills")
            .upsert({"name": skill["name"], "category": "job requirement"}, on_conflict="name")
            .select("id")
            .execute()
        )
        if not skill_row.data:
            raise RuntimeError(f"Supabase did not return skill ID for {skill['name']}.")
        client.table("job_skills").upsert(
            {
                "job_id": job_id,
                "skill_id": skill_row.data[0]["id"],
                "importance": skill["importance"],
            },
            on_conflict="job_id,skill_id",
        ).execute()


def reextract_active_jobs(limit: int | None = None, max_workers: int = 2, dry_run: bool = False) -> None:
    client = get_service_client()
    query = (
        client.table("jobs")
        .select("id, source, title, company, location, job_type, description, apply_url")
        .eq("is_active", True)
        .order("id")
    )
    if limit is not None:
        query = query.limit(limit)
    jobs = query.execute().data or []

    print(f"Found {len(jobs)} active jobs (workers={max_workers}, dry_run={dry_run}).")
    updated = 0
    failed = 0

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(_extract_one, job): job for job in jobs}
        for future in as_completed(futures):
            job = futures[future]
            try:
                _, skills = future.result()
                if not dry_run:
                    _persist_job_skills(client, job["id"], skills)
                updated += 1
                print(f"[OK] Job {job['id']} ({job.get('title')}): {len(skills)} skills")
            except Exception as exc:
                failed += 1
                print(f"[FAIL] Job {job['id']} ({job.get('title')}): {exc}")

    print(f"Done. updated={updated}, failed={failed}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Re-extract skills for active jobs.")
    parser.add_argument("--limit", type=int, default=None, help="Max number of active jobs to process")
    parser.add_argument("--workers", type=int, default=2, help="Bounded concurrency (default 2)")
    parser.add_argument("--dry-run", action="store_true", help="Extract without writing to Supabase")
    args = parser.parse_args()
    reextract_active_jobs(limit=args.limit, max_workers=args.workers, dry_run=args.dry_run)
