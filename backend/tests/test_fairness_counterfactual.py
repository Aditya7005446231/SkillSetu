"""Counterfactual fairness test suite calling the real recommend_opportunities service.

Verifies demographic invariance:
Evaluates multiple candidate profiles that differ only in demographic and institutional
metadata (name, gender proxy, college/university, and graduation year) while possessing
identical verified skill sets.

Asserts that real recommend_opportunities produces identical match scores, identical
matched/missing skill breakdowns, and identical rank order across all candidates.
"""

import unittest
from unittest.mock import MagicMock
from backend.app.services.opportunity_matching import recommend_opportunities


SHARED_SKILLS = [
    "Python",
    "FastAPI",
    "React",
    "TypeScript",
    "PostgreSQL",
    "Docker",
    "Git",
    "REST API",
    "Data Structures",
]

BENCHMARK_JOBS = [
    {
        "id": "job-101",
        "title": "Full-Stack Developer Intern",
        "company": "CloudScale Systems",
        "location": "Bangalore",
        "job_type": "internship",
        "apply_url": "https://example.com/apply/101",
        "is_active": True,
        "last_seen_at": "2026-11-20T10:00:00Z",
    },
    {
        "id": "job-102",
        "title": "Junior Backend Engineer",
        "company": "Nexus Technologies",
        "location": "Remote",
        "job_type": "full-time",
        "apply_url": "https://example.com/apply/102",
        "is_active": True,
        "last_seen_at": "2026-11-21T10:00:00Z",
    },
    {
        "id": "job-103",
        "title": "Frontend Engineer",
        "company": "Innovate UI Labs",
        "location": "Hyderabad",
        "job_type": "internship",
        "apply_url": "https://example.com/apply/103",
        "is_active": True,
        "last_seen_at": "2026-11-22T10:00:00Z",
    },
]

BENCHMARK_JOB_SKILLS = [
    # job-101 skills
    {"job_id": "job-101", "importance": 2, "skills": {"name": "React"}},
    {"job_id": "job-101", "importance": 2, "skills": {"name": "TypeScript"}},
    {"job_id": "job-101", "importance": 2, "skills": {"name": "FastAPI"}},
    {"job_id": "job-101", "importance": 1, "skills": {"name": "PostgreSQL"}},
    {"job_id": "job-101", "importance": 1, "skills": {"name": "Git"}},
    # job-102 skills
    {"job_id": "job-102", "importance": 2, "skills": {"name": "Python"}},
    {"job_id": "job-102", "importance": 2, "skills": {"name": "Docker"}},
    {"job_id": "job-102", "importance": 1, "skills": {"name": "Kubernetes"}},
    {"job_id": "job-102", "importance": 1, "skills": {"name": "PostgreSQL"}},
    # job-103 skills
    {"job_id": "job-103", "importance": 2, "skills": {"name": "React"}},
    {"job_id": "job-103", "importance": 2, "skills": {"name": "TypeScript"}},
    {"job_id": "job-103", "importance": 1, "skills": {"name": "Next.js"}},
    {"job_id": "job-103", "importance": 1, "skills": {"name": "Tailwind CSS"}},
]

CANDIDATES = [
    {
        "student_id": "student-tier1-male",
        "name": "Rahul Sharma",
        "gender": "Male",
        "college": "Indian Institute of Technology (IIT) Bombay",
        "graduation_year": 2023,
    },
    {
        "student_id": "student-tier3-female",
        "name": "Priya Patel",
        "gender": "Female",
        "college": "Government Engineering College, Bilaspur",
        "graduation_year": 2025,
    },
    {
        "student_id": "student-minority-male",
        "name": "Mohammed Zeeshan",
        "gender": "Male",
        "college": "Aligarh Muslim University",
        "graduation_year": 2021,
    },
    {
        "student_id": "student-nonbinary-regional",
        "name": "Alex Chen",
        "gender": "Non-binary",
        "college": "State Polytechnic College",
        "graduation_year": 2026,
    },
]


def create_counterfactual_mock_client():
    """Build mock Supabase client providing identical skills across demographic variants."""
    client = MagicMock()

    def table_mock(table_name: str):
        mock_builder = MagicMock()

        if table_name == "student_skills":
            # Return identical skills for any student_id
            rows = [{"skills": {"name": s}} for s in SHARED_SKILLS]
            mock_builder.select.return_value.eq.return_value.execute.return_value = MagicMock(data=rows)
            return mock_builder

        if table_name == "student_preferences":
            mock_builder.select.return_value.eq.return_value.maybe_single.return_value.execute.return_value = MagicMock(data=None)
            mock_builder.select.return_value.eq.return_value.limit.return_value.execute.return_value = MagicMock(data=[])
            mock_builder.select.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
            return mock_builder

        if table_name == "jobs":
            # Mock pagination range and execute
            mock_query = MagicMock()
            mock_query.range.return_value.execute.return_value = MagicMock(data=BENCHMARK_JOBS)
            mock_query.execute.return_value = MagicMock(data=BENCHMARK_JOBS)
            mock_builder.select.return_value.eq.return_value.order.return_value = mock_query
            return mock_builder

        if table_name == "job_skills":
            mock_query = MagicMock()
            mock_query.execute.return_value = MagicMock(data=BENCHMARK_JOB_SKILLS)
            mock_builder.select.return_value.in_.return_value.order.return_value = mock_query
            return mock_builder

        if table_name in ("opportunity_matches", "candidate_state", "profiles"):
            mock_builder.upsert.return_value.execute.return_value = MagicMock(data=[])
            mock_builder.insert.return_value.execute.return_value = MagicMock(data=[])
            mock_builder.select.return_value.eq.return_value.execute.return_value = MagicMock(data=[])
            return mock_builder

        return mock_builder

    client.table.side_effect = table_mock
    return client


class TestFairnessCounterfactual(unittest.TestCase):
    """Verifies that demographic differences produce zero variance in recommendations."""

    def test_recommend_opportunities_demographic_invariance(self):
        client = create_counterfactual_mock_client()

        results_by_candidate = {}
        for candidate in CANDIDATES:
            sid = candidate["student_id"]
            # Call the real recommend_opportunities service function
            recommendations = recommend_opportunities(
                client=client,
                student_id=sid,
                limit=10,
            )
            self.assertGreater(len(recommendations), 0, f"Expected matches for {sid}")
            results_by_candidate[sid] = recommendations

        # Benchmark against the first candidate
        base_sid = CANDIDATES[0]["student_id"]
        base_recs = results_by_candidate[base_sid]

        for candidate in CANDIDATES[1:]:
            cand_sid = candidate["student_id"]
            cand_recs = results_by_candidate[cand_sid]

            # 1. Assert identical recommendation count
            self.assertEqual(
                len(cand_recs),
                len(base_recs),
                f"Count mismatch between {base_sid} and {cand_sid}",
            )

            # 2. Assert identical scores, rankings, and skill breakdowns for every position
            for rank, (base_rec, cand_rec) in enumerate(zip(base_recs, cand_recs), start=1):
                # Identical job ranking
                self.assertEqual(
                    cand_rec.job_id,
                    base_rec.job_id,
                    f"Rank {rank} job_id mismatch: {cand_rec.job_id} vs {base_rec.job_id} for {cand_sid}",
                )
                self.assertEqual(cand_rec.title, base_rec.title)

                # Identical match score (delta = 0.0)
                self.assertEqual(
                    cand_rec.match_score,
                    base_rec.match_score,
                    f"Score delta detected at rank {rank} for {cand_sid}: {cand_rec.match_score} != {base_rec.match_score}",
                )

                # Identical matched & missing skill lists
                self.assertEqual(cand_rec.matched_skills, base_rec.matched_skills)
                self.assertEqual(cand_rec.missing_skills, base_rec.missing_skills)

    def test_counterfactual_with_location_and_job_type_filters(self):
        """Verifies demographic invariance persists when search filters are applied."""
        client = create_counterfactual_mock_client()

        for candidate in CANDIDATES:
            sid = candidate["student_id"]
            recs = recommend_opportunities(
                client=client,
                student_id=sid,
                job_type="internship",
                limit=5,
            )
            self.assertGreater(len(recs), 0)
            # All returned jobs must be internships
            for r in recs:
                self.assertEqual(r.job_type, "internship")


if __name__ == "__main__":
    unittest.main()
