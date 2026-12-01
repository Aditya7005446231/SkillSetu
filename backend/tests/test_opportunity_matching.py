"""Focused tests for resume-driven opportunity recommendations."""

import sys
from pathlib import Path
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.schemas.opportunity import RecommendedOpportunity
from app.schemas.student import Skill, StudentProfile
from app.services import opportunity_matching
from app.services.candidate_state_persistence import save_opportunity_matches
from app.services.profile_persistence import save_student_profile


class FakeResponse:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, client, table):
        self.client = client
        self.name = table
        self.operation = "select"
        self.filters = []
        self.payload = None

    def select(self, *_args):
        self.operation = "select"
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def in_(self, key, values):
        self.filters.append((key, set(values)))
        return self

    def limit(self, _value):
        return self

    def order(self, _key, desc=False):
        return self

    def range(self, _start, _end):
        return self

    def maybe_single(self):
        return self

    def upsert(self, payload, on_conflict=None):
        self.operation = "upsert"
        self.payload = payload
        self.on_conflict = on_conflict
        return self

    def delete(self):
        self.operation = "delete"
        return self

    def insert(self, payload):
        self.operation = "insert"
        self.payload = payload
        return self

    def execute(self):
        rows = self.client.tables.setdefault(self.name, [])
        matching = [
            row for row in rows
            if all(
                row.get(key) in value if isinstance(value, set)
                else row.get(key) == value
                for key, value in self.filters
            )
        ]

        if self.operation == "delete":
            self.client.tables[self.name] = [
                row for row in rows if row not in matching
            ]
            return FakeResponse(matching)
        if self.operation == "upsert":
            keys = (self.on_conflict or "").split(",")
            existing = next(
                (
                    row for row in rows
                    if keys and all(
                        row.get(key.strip()) == self.payload.get(key.strip())
                        for key in keys
                    )
                ),
                None,
            )
            if existing:
                existing.update(self.payload)
                return FakeResponse([existing])
            row = dict(self.payload)
            if self.name == "skills":
                row.setdefault("id", f"skill-{len(rows) + 1}")
            rows.append(row)
            return FakeResponse([row])
        if self.operation == "insert":
            rows.append(self.payload)
            return FakeResponse([self.payload])
        return FakeResponse(matching)


class FakeClient:
    def __init__(self, tables):
        self.tables = tables

    def table(self, name):
        return FakeQuery(self, name)


class OpportunityMatchingTests(unittest.TestCase):
    def setUp(self):
        self.client = FakeClient({
            "student_skills": [],
            "jobs": [],
            "job_skills": [],
            "opportunity_matches": [
                {"student_id": "student-1", "job_id": "old-job"}
            ],
        })
        self.normalize_patch = patch.object(
            opportunity_matching,
            "normalize_skill",
            side_effect=lambda value: value.strip().lower(),
        )
        self.related_patch = patch.object(
            opportunity_matching, "get_related_skills", return_value=[]
        )
        self.save_patch = patch.object(
            opportunity_matching, "save_opportunity_matches"
        )
        self.normalize_patch.start()
        self.related_patch.start()
        self.save_mock = self.save_patch.start()
        self.addCleanup(self.normalize_patch.stop)
        self.addCleanup(self.related_patch.stop)
        self.addCleanup(self.save_patch.stop)

    def _add_job(
        self,
        job_id,
        requirements,
        apply_url="https://jobs.example/apply",
        location="Remote",
        job_type="internship",
        is_active=True,
    ):
        self.client.tables["jobs"].append({
            "id": job_id,
            "title": f"Role {job_id}",
            "company": "Example",
            "location": location,
            "job_type": job_type,
            "apply_url": apply_url,
            "is_active": is_active,
            "last_seen_at": "2026-01-01T00:00:00+00:00",
        })
        for skill in requirements:
            self.client.tables["job_skills"].append({
                "job_id": job_id,
                "importance": 1,
                "skills": {"name": skill},
            })

    def _add_student_skills(self, *skills):
        self.client.tables["student_skills"] = [
            {"student_id": "student-1", "skills": {"name": skill}}
            for skill in skills
        ]

    def test_no_student_skills_returns_no_recommendations_and_clears_old_matches(self):
        self._add_job("job-1", ["Python"])
        matches = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )

        self.assertEqual(matches, [])
        self.save_mock.assert_called_once_with(
            self.client, "student-1", []
        )

    def test_requires_matching_skill_requirements_and_valid_apply_url(self):
        self._add_student_skills("Python")
        self._add_job("no-requirements", [])
        self._add_job("invalid-url", ["Python"], "javascript:alert(1)")
        self._add_job("no-overlap", ["Rust"])
        self._add_job("valid", ["Python", "SQL"])

        matches = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )

        self.assertEqual([match.job_id for match in matches], ["valid"])
        self.assertEqual(matches[0].matched_skills, ["python"])
        self.assertEqual(matches[0].missing_skills, ["sql"])
        self.assertEqual(matches[0].match_score, 50.0)
        self.assertEqual(matches[0].apply_url, "https://jobs.example/apply")

    def test_active_location_and_job_type_filters_are_applied(self):
        self._add_student_skills("Python")
        self._add_job("remote-internship", ["Python"])
        self._add_job(
            "city-full-time",
            ["Python"],
            location="Bengaluru",
            job_type="full-time",
        )
        self._add_job(
            "inactive-remote",
            ["Python"],
            is_active=False,
        )

        matches = opportunity_matching.recommend_opportunities(
            self.client,
            "student-1",
            location="Remote",
            job_type="internship",
            remote=True,
        )

        self.assertEqual([match.job_id for match in matches], ["remote-internship"])

    def test_ranking_and_scores_are_reproducible(self):
        self._add_student_skills("Python", "SQL")
        self._add_job(
            "partial",
            ["Python", "SQL", "Docker"],
            apply_url="https://jobs.example/partial",
        )
        self._add_job(
            "complete",
            ["Python", "SQL"],
            apply_url="https://jobs.example/complete",
        )

        first_run = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )
        second_run = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )

        self.assertEqual(
            [(match.job_id, match.match_score) for match in first_run],
            [("complete", 75.0), ("partial", 60.0)],
        )
        self.assertEqual(
            [(match.job_id, match.match_score) for match in first_run],
            [(match.job_id, match.match_score) for match in second_run],
        )

    def test_preferences_only_affect_score_when_provided(self):
        self._add_student_skills("Python")
        self._add_job("job-1", ["Python"])

        no_preferences = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )
        preferred = opportunity_matching.recommend_opportunities(
            self.client,
            "student-1",
            location="Remote",
            job_type="internship",
        )

        self.assertEqual(no_preferences[0].match_score, 66.7)
        self.assertEqual(preferred[0].match_score, 73.3)
        self.assertEqual(
            preferred[0].formula_version,
            opportunity_matching.FORMULA_VERSION,
        )

    def test_one_of_one_matched_scores_below_100_percent(self):
        self._add_student_skills("Python")
        self._add_job("single-skill-job", ["Python"])
        matches = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )
        self.assertEqual(len(matches), 1)
        self.assertLess(matches[0].match_score, 100.0)
        self.assertEqual(matches[0].match_score, 66.7)
        self.assertEqual(matches[0].required_count, 1)
        self.assertTrue(matches[0].low_confidence)

    def test_four_of_four_scores_higher_than_one_of_one(self):
        self._add_student_skills("Python", "SQL", "Docker", "FastAPI")
        self._add_job("one-of-one", ["Python"])
        self._add_job("four-of-four", ["Python", "SQL", "Docker", "FastAPI"])
        matches = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )
        by_id = {m.job_id: m for m in matches}
        self.assertGreater(by_id["four-of-four"].match_score, by_id["one-of-one"].match_score)
        self.assertEqual(by_id["four-of-four"].match_score, 83.3)
        self.assertEqual(by_id["one-of-one"].match_score, 66.7)

    def test_low_confidence_ranking_ranks_below_high_confidence_of_similar_score(self):
        self._add_student_skills("Python", "SQL", "Docker")
        # job-low: 1 of 1 skill matched -> required_count=1 < 3 -> low_confidence=True (score 66.7%)
        self._add_job("job-low-conf", ["Python"])
        # job-high: 3 of 4 skills matched -> required_count=4 >= 3 -> low_confidence=False (score 66.7%)
        self._add_job("job-high-conf", ["Python", "SQL", "Docker", "Redis"])
        matches = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )
        by_id = {m.job_id: m for m in matches}
        self.assertEqual(by_id["job-high-conf"].match_score, by_id["job-low-conf"].match_score)
        self.assertFalse(by_id["job-high-conf"].low_confidence)
        self.assertTrue(by_id["job-low-conf"].low_confidence)
        # Non-low-confidence job must rank above low-confidence job of identical/similar score
        self.assertEqual(matches[0].job_id, "job-high-conf")
        self.assertEqual(matches[1].job_id, "job-low-conf")

    def test_preferred_skills_bonus_increases_match_score(self):
        self._add_student_skills("Python")
        self._add_job("job-docker", ["Python", "Docker"])
        self._add_job("job-rust", ["Python", "Rust"])

        # Without preferred skills: both jobs have equal 50% score
        baseline = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )
        scores_by_id = {m.job_id: m.match_score for m in baseline}
        self.assertEqual(scores_by_id["job-docker"], 50.0)
        self.assertEqual(scores_by_id["job-rust"], 50.0)

        # With preferred_skills=["Docker"]: job-docker receives up to 5% bonus
        with_preferred = opportunity_matching.recommend_opportunities(
            self.client, "student-1", preferred_skills=["Docker"]
        )
        self.assertEqual(with_preferred[0].job_id, "job-docker")
        self.assertEqual(with_preferred[0].match_score, 55.0)
        self.assertEqual(with_preferred[1].match_score, 50.0)

    def test_importance_weighting_favors_required_over_nice_to_have(self):
        self._add_student_skills("Python")
        # Job A: Python is required (weight 1.0), Rust is nice_to_have (weight 0.3)
        self.client.tables["jobs"].append({
            "id": "job-req-python",
            "title": "Role A",
            "company": "Example",
            "location": "Remote",
            "job_type": "internship",
            "apply_url": "https://jobs.example/apply",
            "is_active": True,
            "last_seen_at": "2026-01-01T00:00:00+00:00",
        })
        self.client.tables["job_skills"].extend([
            {"job_id": "job-req-python", "importance": "required", "skills": {"name": "Python"}},
            {"job_id": "job-req-python", "importance": "nice_to_have", "skills": {"name": "Rust"}},
        ])

        # Job B: Rust is required (weight 1.0), Python is nice_to_have (weight 0.3)
        self.client.tables["jobs"].append({
            "id": "job-nice-python",
            "title": "Role B",
            "company": "Example",
            "location": "Remote",
            "job_type": "internship",
            "apply_url": "https://jobs.example/apply",
            "is_active": True,
            "last_seen_at": "2026-01-01T00:00:00+00:00",
        })
        self.client.tables["job_skills"].extend([
            {"job_id": "job-nice-python", "importance": "nice_to_have", "skills": {"name": "Python"}},
            {"job_id": "job-nice-python", "importance": "required", "skills": {"name": "Rust"}},
        ])

        matches = opportunity_matching.recommend_opportunities(
            self.client, "student-1"
        )
        match_scores = {m.job_id: m.match_score for m in matches}
        # Matching required skill (Python in Job A) gives 1.0 / 1.3 = 76.9% coverage
        # Matching nice-to-have skill (Python in Job B) gives 0.3 / 1.3 = 23.1% coverage
        self.assertGreater(match_scores["job-req-python"], match_scores["job-nice-python"])
        self.assertEqual(matches[0].job_id, "job-req-python")

    def test_unknown_location_ranked_lower_instead_of_hard_excluded(self):
        self._add_student_skills("Python")
        self._add_job("known-matched", ["Python"], location="Bengaluru")
        self._add_job("unknown-loc", ["Python"], location="")
        self._add_job("known-mismatched", ["Python"], location="Delhi")

        matches = opportunity_matching.recommend_opportunities(
            self.client, "student-1", location="Bengaluru"
        )
        matched_ids = [m.job_id for m in matches]

        # known-mismatched (Delhi) must be excluded
        self.assertNotIn("known-mismatched", matched_ids)
        # unknown location must NOT be excluded
        self.assertIn("unknown-loc", matched_ids)
        self.assertIn("known-matched", matched_ids)
        # known-matched (Bengaluru) ranks higher than unknown-loc
        self.assertEqual(matched_ids[0], "known-matched")
        self.assertEqual(matched_ids[1], "unknown-loc")
        self.assertGreater(matches[0].match_score, matches[1].match_score)


class ProfileSkillSyncTests(unittest.TestCase):
    def test_saving_profile_removes_skills_from_previous_resume(self):
        client = FakeClient({
            "profiles": [],
            "skills": [
                {"id": "skill-python", "name": "Python"},
                {"id": "skill-rust", "name": "Rust"},
            ],
            "student_skills": [
                {"student_id": "student-1", "skill_id": "skill-python"},
                {"student_id": "student-1", "skill_id": "skill-rust"},
                {"student_id": "student-2", "skill_id": "skill-rust"},
            ],
            "projects": [],
        })
        profile = StudentProfile(
            full_name="Candidate",
            skills=[
                Skill(
                    name="Python",
                    category="Technical",
                    proficiency="Intermediate",
                    confidence=0.9,
                    evidence="Resume project",
                )
            ],
            projects=[],
        )

        save_student_profile(client, "student-1", profile)

        self.assertEqual(
            {
                (row["student_id"], row["skill_id"])
                for row in client.tables["student_skills"]
            },
            {("student-1", "skill-python"), ("student-2", "skill-rust")},
        )


class CandidateMatchInvalidationTests(unittest.TestCase):
    def test_saving_no_matches_removes_persisted_recommendations(self):
        client = FakeClient({
            "opportunity_matches": [
                {"student_id": "student-1", "job_id": "old-job"},
                {"student_id": "student-2", "job_id": "other-student-job"},
            ]
        })

        saved = save_opportunity_matches(client, "student-1", [])

        self.assertEqual(saved, 0)
        self.assertEqual(
            client.tables["opportunity_matches"],
            [{"student_id": "student-2", "job_id": "other-student-job"}],
        )

    def test_saving_new_results_removes_stale_recommendations(self):
        client = FakeClient({
            "opportunity_matches": [
                {"student_id": "student-1", "job_id": "stale-job"},
                {"student_id": "student-2", "job_id": "other-student-job"},
            ]
        })
        recommendation = RecommendedOpportunity(
            job_id="current-job",
            title="Python Developer",
            company="Example",
            apply_url="https://jobs.example/apply",
            match_score=100,
            matched_skills=["Python"],
            missing_skills=[],
            reason="Matched Python.",
            formula_version="coverage-location-type-v3",
        )

        saved = save_opportunity_matches(
            client, "student-1", [recommendation]
        )

        self.assertEqual(saved, 1)
        student_matches = [
            row for row in client.tables["opportunity_matches"]
            if row["student_id"] == "student-1"
        ]
        self.assertEqual(
            [row["job_id"] for row in student_matches],
            ["current-job"],
        )
        self.assertTrue(
            any(
                row["student_id"] == "student-2"
                for row in client.tables["opportunity_matches"]
            )
        )


class DatabaseWriteFailureTests(unittest.TestCase):
    def test_failed_save_preferences_raises_exception(self):
        from app.services.candidate_state_persistence import save_student_preferences

        class BrokenClient:
            def table(self, _name):
                raise RuntimeError("Database connection refused")

        with self.assertRaises(RuntimeError):
            save_student_preferences(BrokenClient(), "student-1", {"preferred_location": "Bangalore"})

    def test_failed_save_opportunity_matches_raises_exception(self):
        from app.services.candidate_state_persistence import save_opportunity_matches

        class BrokenQuery:
            def upsert(self, *_args, **_kwargs):
                raise RuntimeError("Database write failure")

        class BrokenClient:
            def table(self, _name):
                return BrokenQuery()

        recommendation = RecommendedOpportunity(
            job_id="current-job",
            title="Python Developer",
            company="Example",
            apply_url="https://jobs.example/apply",
            match_score=100,
            matched_skills=["Python"],
            missing_skills=[],
            reason="Matched Python.",
            formula_version="coverage-location-type-v4",
        )
        with self.assertRaises(RuntimeError):
            save_opportunity_matches(BrokenClient(), "student-1", [recommendation])


if __name__ == "__main__":
    unittest.main()
