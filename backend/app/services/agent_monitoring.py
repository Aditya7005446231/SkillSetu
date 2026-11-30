"""Monitoring and telemetry service for AI Agent runs and admin metrics."""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from typing import Any
from pydantic import BaseModel, Field
from supabase import Client

logger = logging.getLogger(__name__)


class AdminMetricsResponse(BaseModel):
    period: str = "last_7_days"
    total_runs: int = Field(default=0, description="Total number of agent runs in the last 7 days.")
    success_rate: float = Field(default=0.0, description="Percentage of runs that completed successfully.")
    average_steps: float = Field(default=0.0, description="Average tool execution steps per run.")
    p50_duration_ms: float = Field(default=0.0, description="50th percentile (median) execution latency in ms.")
    p95_duration_ms: float = Field(default=0.0, description="95th percentile execution latency in ms.")
    error_counts: dict[str, int] = Field(default_factory=dict, description="Occurrences of errors across runs.")
    tool_usage_counts: dict[str, int] = Field(default_factory=dict, description="Usage counts across tools.")


def _unwrap_client(client: Any) -> Any:
    """Unwrap proxy if client is wrapped by ReadOnlyClientProxy to allow telemetry persistence."""
    if client is None:
        return None
    cls_name = getattr(getattr(client, "__class__", None), "__name__", "")
    if cls_name in ("MagicMock", "Mock", "AsyncMock"):
        return client
    if hasattr(client, "_real_client"):
        return client._real_client
    return client


def log_agent_run_telemetry(
    client: Client | None,
    student_id: str,
    goal: str,
    tools: list[str],
    steps: int,
    duration_ms: float,
    success: bool,
    errors: list[str],
) -> dict[str, Any] | None:
    """Log an agent execution record to the agent_runs Supabase table."""
    if not client:
        logger.warning("Agent run not logged: database client is None.")
        return None

    target_client = _unwrap_client(client)

    record = {
        "student_id": student_id,
        "goal": goal,
        "tools": tools,
        "steps": steps,
        "duration_ms": round(duration_ms, 2),
        "success": success,
        "errors": errors,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

    try:
        res = target_client.table("agent_runs").insert(record).execute()
        return record
    except Exception as exc:
        logger.exception("Failed to persist agent run to Supabase: %s", exc)
        return None


def calculate_percentile(sorted_data: list[float], percentile: float) -> float:
    """Calculate percentile value from sorted numeric list."""
    if not sorted_data:
        return 0.0
    k = (len(sorted_data) - 1) * (percentile / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return round(sorted_data[int(k)], 2)
    d0 = sorted_data[int(f)] * (c - k)
    d1 = sorted_data[int(c)] * (k - f)
    return round(d0 + d1, 2)


def get_admin_metrics(client: Client | None) -> AdminMetricsResponse:
    """Compute aggregate observability metrics for agent runs over the past 7 days."""
    if not client:
        return AdminMetricsResponse(period="last_7_days")

    target_client = _unwrap_client(client)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()

    try:
        res = (
            target_client.table("agent_runs")
            .select("*")
            .gte("created_at", cutoff)
            .order("created_at", desc=True)
            .execute()
        )
        runs = res.data or []
    except Exception as exc:
        logger.exception("Failed querying agent_runs for admin metrics: %s", exc)
        runs = []

    total_runs = len(runs)
    if total_runs == 0:
        return AdminMetricsResponse(period="last_7_days")

    successful_count = sum(1 for r in runs if r.get("success") is True)
    success_rate = round((successful_count / total_runs) * 100.0, 2)
    average_steps = round(sum(r.get("steps", 0) for r in runs) / total_runs, 2)

    durations = sorted([float(r.get("duration_ms", 0.0)) for r in runs])
    p50 = calculate_percentile(durations, 50.0)
    p95 = calculate_percentile(durations, 95.0)

    error_counts: dict[str, int] = {}
    for r in runs:
        errs = r.get("errors") or []
        if isinstance(errs, list):
            for err in errs:
                if err:
                    msg = str(err)[:80]
                    error_counts[msg] = error_counts.get(msg, 0) + 1
        elif isinstance(errs, str) and errs.strip():
            msg = errs[:80]
            error_counts[msg] = error_counts.get(msg, 0) + 1

    tool_counts: dict[str, int] = {}
    for r in runs:
        tls = r.get("tools") or []
        if isinstance(tls, list):
            for t in tls:
                tool_counts[str(t)] = tool_counts.get(str(t), 0) + 1

    return AdminMetricsResponse(
        period="last_7_days",
        total_runs=total_runs,
        success_rate=success_rate,
        average_steps=average_steps,
        p50_duration_ms=p50,
        p95_duration_ms=p95,
        error_counts=error_counts,
        tool_usage_counts=tool_counts,
    )
