"""Diagnostic script to inspect job skill extraction on 5 active database jobs."""

import os
import sys
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend.app.database import get_service_client
from backend.app.schemas.opportunity import RawOpportunity
from backend.app.services.skill_framework_rag import build_framework_context
from backend.app.agents.opportunity_agent import extract_opportunity_requirements


def build_llm_prompt_for_job(title: str, location: str, description: str) -> str:
    framework_context = build_framework_context(
        f"{title} {description}",
        limit=6,
    )
    prompt = f"""Analyze this job or internship listing. Extract only requirements explicitly
supported by the listing. Do not invent skills, education, dates, or eligibility.

Use the retrieved skill-framework context only to interpret and canonicalize
skill names. Do not add a framework skill unless it is supported by the listing.
Prefer canonical skill names from the framework context.

Retrieved skill-framework context:
{framework_context}

Return JSON with this exact shape:
{{
  "skills": [
    {{"name": "Python", "importance": 0.9, "is_required": true}}
  ],
  "eligibility": {{
    "degree_requirements": [],
    "graduation_year": null,
    "experience_years": 0,
    "work_authorization": null,
    "location_requirements": []
  }}
}}

Title: {title}
Location: {location}
Description:
{description}"""
    return prompt


def diagnose_active_jobs(limit: int = 5):
    client = get_service_client()

    # Query active jobs
    res = (
        client.table("jobs")
        .select("id, title, company, location, job_type, description, apply_url")
        .eq("is_active", True)
        .order("id")
        .limit(limit)
        .execute()
    )

    jobs = res.data or []
    if not jobs:
        print("No active jobs found in database.")
        return

    print("=" * 80)
    print(f"DIAGNOSING {len(jobs)} ACTIVE JOBS FROM DATABASE")
    print("=" * 80)

    for idx, job in enumerate(jobs, 1):
        job_id = job["id"]
        title = job.get("title") or ""
        company = job.get("company") or ""
        location = job.get("location") or ""
        desc = job.get("description") or ""

        # Fetch skills stored in database for this job
        skills_res = (
            client.table("job_skills")
            .select("skills(name, category), importance")
            .eq("job_id", job_id)
            .execute()
        )
        stored_skills = []
        for row in skills_res.data or []:
            sk = row.get("skills")
            if isinstance(sk, dict):
                stored_skills.append(f"{sk.get('name')} ({row.get('importance', 'required')})")
            elif isinstance(sk, list) and sk:
                stored_skills.append(f"{sk[0].get('name')} ({row.get('importance', 'required')})")

        # Build prompt sent to LLM
        prompt_text = build_llm_prompt_for_job(title, location, desc)

        print(f"\n--- Job #{idx} (ID: {job_id}) ---")
        print(f"Title: {title}")
        print(f"Company: {company}")
        print(f"Location: {location}")
        print(f"Description Length: {len(desc)} characters")
        print(f"Stored Extracted Skills Count: {len(stored_skills)}")
        print(f"Stored Skills: {', '.join(stored_skills) if stored_skills else '[NONE]'}")
        print("\n[Prompt Sent to LLM]:")
        print("-" * 40)
        print(prompt_text[:1200] + ("..." if len(prompt_text) > 1200 else ""))
        print("-" * 40)

        # If GROQ_API_KEY is available, also test live extraction to see what LLM currently outputs
        if os.getenv("GROQ_API_KEY"):
            try:
                raw_opp = RawOpportunity(
                    external_id=str(job_id),
                    source="database_diag",
                    company=company,
                    title=title,
                    description=desc,
                    location=location,
                    job_type=job.get("job_type") or "other",
                    apply_url=job.get("apply_url") or "https://example.com",
                )
                live_ext = extract_opportunity_requirements(raw_opp)
                live_skill_names = [f"{s.name} ({s.importance})" for s in live_ext.skills]
                print(f"Live Re-extracted Skills Count: {len(live_skill_names)}")
                print(f"Live Skills: {', '.join(live_skill_names) if live_skill_names else '[NONE]'}")
            except Exception as e:
                print(f"Live extraction test skipped/failed: {e}")


if __name__ == "__main__":
    diagnose_active_jobs(5)
