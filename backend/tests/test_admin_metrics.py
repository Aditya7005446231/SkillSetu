"""Unit tests for agent monitoring, telemetry logging, and GET /api/admin/metrics."""

import os
import unittest
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone
from fastapi import HTTPException

from backend.app.services.agent_monitoring import (
    calculate_percentile,
    get_admin_metrics,
    log_agent_run_telemetry,
    AdminMetricsResponse,
)
from backend.app.main import get_admin_agent_metrics_endpoint


class TestAgentMonitoring(unittest.TestCase):
    def test_calculate_percentile_empty(self):
        self.assertEqual(calculate_percentile([], 50.0), 0.0)

    def test_calculate_percentile_values(self):
        data = [100.0, 200.0, 300.0, 400.0, 500.0]
        # p50 = 300.0
        self.assertEqual(calculate_percentile(data, 50.0), 300.0)
        # p95 = 480.0
        self.assertEqual(calculate_percentile(data, 95.0), 480.0)

    def test_log_agent_run_telemetry(self):
        mock_client = MagicMock()
        mock_table = MagicMock()
        mock_client.table.return_value = mock_table
        mock_table.insert.return_value.execute.return_value = MagicMock(data=[{"id": "rec-1"}])

        record = log_agent_run_telemetry(
            client=mock_client,
            student_id="student-123",
            goal="Prepare for interview",
            tools=["get_student_profile", "generate_interview_questions"],
            steps=2,
            duration_ms=1250.45,
            success=True,
            errors=[],
        )

        self.assertIsNotNone(record)
        self.assertEqual(record["student_id"], "student-123")
        self.assertEqual(record["steps"], 2)
        self.assertTrue(record["success"])
        mock_client.table.assert_called_with("agent_runs")

    def test_get_admin_metrics_computations(self):
        mock_runs = [
            {
                "id": "1",
                "student_id": "s1",
                "goal": "Goal 1",
                "tools": ["get_student_profile", "get_skill_gaps"],
                "steps": 2,
                "duration_ms": 1000.0,
                "success": True,
                "errors": [],
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
            {
                "id": "2",
                "student_id": "s2",
                "goal": "Goal 2",
                "tools": ["get_student_profile"],
                "steps": 1,
                "duration_ms": 2000.0,
                "success": False,
                "errors": ["Timeout occurred"],
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        ]

        mock_client = MagicMock()
        mock_query = MagicMock()
        mock_client.table.return_value.select.return_value.gte.return_value.order.return_value.execute.return_value = MagicMock(data=mock_runs)

        metrics = get_admin_metrics(mock_client)

        self.assertEqual(metrics.total_runs, 2)
        self.assertEqual(metrics.success_rate, 50.0)  # 1 of 2 successful
        self.assertEqual(metrics.average_steps, 1.5)  # (2 + 1) / 2
        self.assertEqual(metrics.p50_duration_ms, 1500.0)
        self.assertIn("Timeout occurred", metrics.error_counts)
        self.assertEqual(metrics.tool_usage_counts.get("get_student_profile"), 2)
        self.assertEqual(metrics.tool_usage_counts.get("get_skill_gaps"), 1)

    def test_admin_metrics_endpoint_forbidden_for_non_admin(self):
        mock_user = MagicMock(id="regular-user-456")
        mock_client = MagicMock()

        with patch.dict(os.environ, {"ADMIN_USER_IDS": "admin-1,admin-2"}):
            with self.assertRaises(HTTPException) as ctx:
                get_admin_agent_metrics_endpoint(auth=(mock_user, mock_client))
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertIn("Admin access required", ctx.exception.detail)

    def test_admin_metrics_endpoint_allowed_for_admin(self):
        mock_user = MagicMock(id="admin-1")
        mock_client = MagicMock()
        mock_client.table.return_value.select.return_value.gte.return_value.order.return_value.execute.return_value = MagicMock(data=[])

        with patch.dict(os.environ, {"ADMIN_USER_IDS": "admin-1,admin-2"}):
            resp = get_admin_agent_metrics_endpoint(auth=(mock_user, mock_client))
            self.assertIsInstance(resp, AdminMetricsResponse)
            self.assertEqual(resp.period, "last_7_days")
            self.assertEqual(resp.total_runs, 0)


if __name__ == "__main__":
    unittest.main()
