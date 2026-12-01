"""Unit tests for the computed institutional skill demand and gap API."""

import sys
from pathlib import Path
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import get_institutional_skill_demand


class InstitutionalDemandComputeTests(unittest.TestCase):

    def test_computed_demand_and_gap_sorting(self):
        """Verify demand, supply, normalized supply, gap computation and sorting."""
        mock_client = MagicMock()

        # 2 active jobs
        mock_client.table().select().eq().execute.return_value = MagicMock(
            data=[
                {"id": 1, "title": "Backend Dev", "company": "Company A"},
                {"id": 2, "title": "Frontend Dev", "company": "Company B"},
            ]
        )

        # Job 1 requires Python & Docker; Job 2 requires React & Docker
        # Demand: Docker=2, Python=1, React=1
        job_skills_data = [
            {"job_id": 1, "skills": {"name": "Python", "category": "Backend"}},
            {"job_id": 1, "skills": {"name": "Docker", "category": "DevOps"}},
            {"job_id": 2, "skills": {"name": "React", "category": "Frontend"}},
            {"job_id": 2, "skills": {"name": "Docker", "category": "DevOps"}},
        ]

        # 4 students: 4 know Python, 2 know React, 0 know Docker
        # Supply: Python=4, React=2, Docker=0
        student_skills_data = [
            {"student_id": "s1", "skills": {"name": "Python", "category": "Backend"}},
            {"student_id": "s2", "skills": {"name": "Python", "category": "Backend"}},
            {"student_id": "s3", "skills": {"name": "Python", "category": "Backend"}},
            {"student_id": "s4", "skills": {"name": "Python", "category": "Backend"}},
            {"student_id": "s1", "skills": {"name": "React", "category": "Frontend"}},
            {"student_id": "s2", "skills": {"name": "React", "category": "Frontend"}},
        ]

        mock_client.table().select().execute.side_effect = [
            MagicMock(data=job_skills_data),
            MagicMock(data=student_skills_data),
        ]

        with patch("app.main.get_service_client", return_value=mock_client):
            res = get_institutional_skill_demand(category=None)

        self.assertTrue(res.has_data)
        self.assertEqual(res.total_jobs_used, 2)
        self.assertEqual(res.total_students_used, 4)
        self.assertIn("demand - normalized_supply", res.computation_method)

        # Normalized supply calculation: (supply / 4) * 2 = supply * 0.5
        # Docker: demand=2, supply=0, norm_supply=0, gap = 2 - 0 = 2.0
        # React:  demand=1, supply=2, norm_supply=1.0, gap = 1 - 1 = 0.0
        # Python: demand=1, supply=4, norm_supply=2.0, gap = 1 - 2 = -1.0
        skills = res.top_demanded_skills
        self.assertEqual(skills[0].skill, "Docker")
        self.assertEqual(skills[0].gap, 2.0)
        self.assertEqual(skills[1].skill, "React")
        self.assertEqual(skills[1].gap, 0.0)
        self.assertEqual(skills[2].skill, "Python")
        self.assertEqual(skills[2].gap, -1.0)

    def test_no_data_returns_clear_signal(self):
        """Verify endpoint returns empty message and has_data=False when tables are empty."""
        mock_client = MagicMock()
        mock_client.table().select().eq().execute.return_value = MagicMock(data=[])
        mock_client.table().select().execute.side_effect = [
            MagicMock(data=[]),
            MagicMock(data=[]),
        ]

        with patch("app.main.get_service_client", return_value=mock_client):
            res = get_institutional_skill_demand()

        self.assertFalse(res.has_data)
        self.assertEqual(res.total_jobs_used, 0)
        self.assertEqual(res.total_students_used, 0)
        self.assertIn("No active job or student skill data found", res.message)


if __name__ == "__main__":
    unittest.main()
