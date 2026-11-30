-- Migration 006: Agent runs logging and observability
-- Logs every agent run and LLM call (goal, tools, steps, duration, success, errors) for telemetry and admin metrics.

CREATE TABLE IF NOT EXISTS public.agent_runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    student_id TEXT NOT NULL,
    goal TEXT NOT NULL,
    tools JSONB NOT NULL DEFAULT '[]'::jsonb,
    steps INTEGER NOT NULL DEFAULT 0,
    duration_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    success BOOLEAN NOT NULL DEFAULT false,
    errors JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT timezone('utc', now())
);

-- Indexes for performance and time-series metric aggregation
CREATE INDEX IF NOT EXISTS idx_agent_runs_created_at ON public.agent_runs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_agent_runs_student_id ON public.agent_runs (student_id);

-- Enable Row Level Security
ALTER TABLE public.agent_runs ENABLE ROW LEVEL SECURITY;

-- Service role has full access; authenticated users can insert telemetry for their own session
DROP POLICY IF EXISTS "Authenticated users can insert agent runs" ON public.agent_runs;
CREATE POLICY "Authenticated users can insert agent runs" ON public.agent_runs
    FOR INSERT TO authenticated
    WITH CHECK (auth.uid()::text = student_id);

DROP POLICY IF EXISTS "Service role full access on agent runs" ON public.agent_runs;
CREATE POLICY "Service role full access on agent runs" ON public.agent_runs
    FOR ALL TO service_role
    USING (true)
    WITH CHECK (true);
