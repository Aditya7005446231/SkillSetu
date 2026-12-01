# SkillSetu — Full Technical & Architectural Project Report

*(Prepared for critical technical review: includes implemented architecture, exact file/endpoint inventory, data flows, test coverage, and known gaps/inconsistencies.)*

---

## 1. System Overview & Tech Stack

**SkillSetu** is an AI career readiness, skill-gap analysis, and job-matching platform for students.

- **Frontend:** React 19 + Vite 8 (`frontend/`), styled with custom CSS (`frontend/src/styles/careerbridge.css`, light + dark mode) and `lucide-react` icons.
- **Backend:** FastAPI (`backend/app/main.py`, Python 3.11) served via `uvicorn`.
- **Database & Auth:** Supabase (PostgreSQL + PostgREST + JWT Bearer auth via `get_current_user`).
- **LLM Provider:** Groq API (`groq` SDK and `langchain-groq` `ChatGroq`), model controlled by `GROQ_MODEL` env var (default `llama-3.3-70b-versatile`; currently configured in `.env` as `openai/gpt-oss-120b`).
- **Agent Framework:** Dual backend controlled by `AGENT_BACKEND=custom|langchain` (default `custom`):
  - `custom`: native Groq tool-calling loop (`backend/app/agents/coach_agent.py`)
  - `langchain`: LangGraph ReAct agent (`langchain.agents.create_agent` + `ChatGroq`, `backend/app/agents/coach_agent_lc.py`)
- **RAG Engine:** In-memory hybrid lexical + semantic search (`backend/app/services/skill_framework_rag.py`) using `all-MiniLM-L6-v2` ONNX embeddings + NumPy over `backend/app/data/skill_framework.json`.

---

## 2. Backend API Inventory (`backend/app/main.py`)

| Method & Path | Line | Auth | Purpose |
|---|---:|---|---|
| `GET /` | 126 | None | Root health/welcome message |
| `GET /health` | 131 | None | Service health check |
| `GET /api/skill-framework/search` | 137 | None | Hybrid semantic/lexical search over skill taxonomy |
| `GET /api/skill-framework/normalize` | 146 | None | Canonicalize raw skill string |
| `GET /api/skill-framework/gaps` | 159 | None | Related/bridge skills for a missing skill |
| `GET /api/institution/skills` | 174 | None | Computed demand (`job_skills`) vs supply (`student_skills`) gap |
| `POST /api/resume/analyze` | 313 | `get_current_user` | Parse PDF/text resume, extract skills via Groq, persist profile + resume |
| `GET /api/resumes` | 391 | `get_current_user` | List student's saved resumes (`student_resumes`) |
| `POST /api/resumes/manual` | 407 | `get_current_user` | Save manual profile/skills as a resume entry |
| `POST /api/resumes/{resume_id}/activate` | 480 | `get_current_user` | Switch active resume and re-sync `student_skills` |
| `POST /api/opportunities/sync` | 525 | `get_current_user` | Sync external jobs and extract skills |
| `POST /api/opportunities/sync-local` | 556 | Dev-only flag | Local dev sync route (`DEV_ROUTES_ENABLED`) |
| `GET /api/opportunities/recommended` | 582 | `get_current_user` | Ranked job recommendations for authenticated student |
| `GET /api/opportunities/recommended-local` | 618 | Dev-only flag | Local dev recommendations route (`DEV_ROUTES_ENABLED`) |
| `GET /api/opportunities/saved` | 668 | `get_current_user` | Fetch persisted `opportunity_matches` |
| `GET /api/learning-roadmap` | 703 | `get_current_user` | Build target-job + shared-core prerequisite roadmaps + load progress |
| `PUT /api/learning-progress` | 752 | `get_current_user` | Save skill completion status & evidence (`student_learning_progress`) |
| `POST /api/chat` | 767 | `get_current_user` | Conversational preference parser (`chat_agent.py`) updating search filters |
| `POST /api/chat-local` | 830 | Dev-only flag | Local dev preference chat (`DEV_ROUTES_ENABLED`) |
| `POST /api/agent/run` | 891 | `get_current_user` | Run autonomous Career Coach Agent (`custom` or `langchain`) |
| `GET /api/admin/metrics` | 918 | `get_current_user` + `ADMIN_USER_IDS` | 7-day agent telemetry metrics (success rate, avg steps, p50/p95 ms, errors) |

*(Note: `/api/agent/run-local` was deleted.)*

---

## 3. Core Subsystems & Design Decisions

### A. Opportunity Matching & Fairness (`backend/app/services/opportunity_matching.py`)
- **Scoring version:** `coverage-location-type-v5`
- **Shrinkage formula:** `coverage = (matched + 1) / (required + 2)` (prevents 1-of-1 skill jobs from scoring 100%).
- **Low-confidence handling:** Jobs with `required_count < 3` are flagged `low_confidence=True` and ranked below non-low-confidence jobs of similar score.
- **Fairness:** Scoring uses only normalized skills + explicit location/job_type/remote preferences. `backend/test_fairness_counterfactual.py` verifies identical scores/rankings when `name`, `gender`, `college`, and `graduation_year` vary (documented in `docs/fairness_report.md`).

### B. Autonomous Career Coach Agent (`coach_agent.py` & `coach_agent_lc.py`)
Both backends share the exact same 7 read-only tools in `TOOL_REGISTRY` (`coach_agent.py:506-542`):
1. `get_student_profile` — reads `profiles`, `student_skills`, `projects`
2. `get_recommendations` — calls `get_student_preferences` + `recommend_opportunities`
3. `get_skill_gaps` — compares `job_skills` vs `student_skills` for a `job_id`
4. `search_skill_framework` — queries RAG taxonomy (`get_framework_engine`, `get_related_skills`)
5. `build_roadmap` — builds prerequisite-ordered learning roadmap (`build_learning_roadmaps`)
6. `generate_interview_questions` — single Groq call for 3 technical questions + criteria
7. `suggest_resume_bullets` — reads stored profile/skills/projects/job, calls Groq with strict no-hallucination prompt

**Safety & Reliability Controls:**
- **Auth / `student_id` isolation:** `student_id` comes from `Depends(get_current_user)` (`main.py:898`), is absent from all Pydantic tool schemas, is stripped if passed (`kwargs.pop("student_id", None)`), and is injected by Python (closure in `coach_agent_lc.py`, explicit kwarg in `coach_agent.py`).
- **Read-only DB proxy:** `ReadOnlyClientProxy` / `ReadOnlyTableProxy` (`coach_agent.py:36-85`) intercepts `insert`, `upsert`, `update`, `delete` and returns empty mock results.
- **Step cap:** `MAX_STEPS = 8` in `coach_agent.py`; `RECURSION_LIMIT = 17` (`2 * 8 + 1`) catching `GraphRecursionError` in `coach_agent_lc.py`.
- **Retries & truncation:** 3-try exponential backoff respecting `Retry-After` on Groq `429`/network errors; tool results sent back to the LLM are truncated to `1500` chars while full results are preserved in `trace`.
- **Trace schema:** Returns `AgentTraceStep` with `type="plan" | "exec" | "replan"`, `tool`, `validated_args`, `result_summary`, `status`, `duration_ms`, `error`, `source`.

### C. Institutional Analytics & Telemetry
- `GET /api/institution/skills`: Computes real skill demand (`job_skills`) minus normalized supply (`student_skills`), sorted by gap (no `is_mock` flag).
- `backend/app/services/agent_monitoring.py`: Logs every agent run to `public.agent_runs` (goal, tools, steps, duration, success, errors); `GET /api/admin/metrics` restricts access to `ADMIN_USER_IDS`.

### D. Frontend (`frontend/src/`)
- **Career Assistant (`ProfileAssistantAndStates.jsx`):** Wired to `POST /api/agent/run` via `runCoachAgent()`, renders answer + collapsible `Agent Trace` (`plan`/`exec`/`replan` badges, args, latency) + `<AgentThinkingLoader />`.
- **Opportunities (`MainAndOpportunities.jsx`):** Shows job title, `"Matched X of Y skills"`, `"Limited info"` badge when `low_confidence`, and `<CardSkeletonGrid />` during fetch.
- **Learning Roadmap (`ApplicationsAndAnalysis.jsx`):** Uses `<RoadmapSkeleton />` and displays target-job + shared-core roadmaps with progress tracking.
- **Theme (`styles/careerbridge.css` + `ThemeSwitcher.jsx`):** Obsidian (`#0f111a`) & Electric Indigo (`#4f46e5`) palette with `body.dark-mode` CSS variable support.

---

## 4. Database Schema & Migrations (`backend/sql/`)

Migrations present:
- `000_base_schema.sql`, `001_opportunity_tracking.sql`, `002_opportunity_rls.sql`, `003_candidate_state.sql`
- `004_multi_resume.sql` (`student_resumes`)
- `005_learning_progress.sql` (`student_learning_progress`)
- `006_agent_runs.sql` (`agent_runs`)

---

## 5. Automated Test Coverage (Verified Passing)

Latest run after final backend edits:
- **Unit suite (`python -m unittest ...`):** **44 tests ran, OK (1 skipped)** across:
  `test_agent_lc` (3 tests, fake `BaseChatModel`), `test_agent_behavior` (6 tests; 1 skipped without `GROQ_API_KEY` in sandbox, all 6 pass with key), `test_opportunity_matching` (16), `test_fairness_counterfactual` (2), `test_admin_metrics` (6), `test_institution_demand` (2), `test_learning_roadmap`, `test_conversational_refinement`, `test_fairness`, `test_learning_progress`, `test_rag`.
- **API suite (`TestClient`):** **7 tests ran, OK** (`test_learning_roadmap_api`, `test_recommendation_api`).
- **Frontend build (`pnpm run build`):** `vite build` passes in `1.94s`.

---

## 6. Known Issues, Inconsistencies & Gaps (For Critical Review)

These are real issues currently observed in the project:

1. **Unapplied Supabase migrations in live DB:** `student_resumes`, `student_learning_progress`, and `agent_runs` have SQL files in `backend/sql/`, but live Supabase still returns `PGRST205` (table not in schema cache) for `agent_runs` (and previously for the other two), causing failed telemetry inserts and degraded persistence.
2. **Groq model instability (`openai/gpt-oss-120b`):**
   - `llama-3.3-70b-versatile` (still the hardcoded fallback default in `coach_agent.py:30`) is shut down on Groq.
   - The currently configured `openai/gpt-oss-120b` hits an **8,000 TPM rate limit (`429`)** on multi-step runs and occasionally throws **`400 tool_use_failed`** by trying to call a non-existent `"json"` tool for its plan.
   - `coach_agent.py` (custom backend) still did not emit `type="plan"` on live `openai/gpt-oss-120b` runs because the raw `groq` SDK response did not expose `reasoning_content` the way `langchain-groq` does.
3. **Job skill extraction gap (`backend/debug_extraction.py`):** Stored `job_skills` in Supabase have significantly fewer skills than live re-extraction (e.g., 2 stored vs. 11 live for a Flutter role), hurting match accuracy and triggering `low_confidence` flags.
4. **Stateless Career Assistant & raw Markdown:** `POST /api/agent/run` has no conversation history across turns (follow-ups like *"roadmap for #2"* lack prior context), and the frontend chat bubble renders Markdown (`**bold**`, `| tables |`) as `pre-wrap` plain text instead of formatted HTML.
5. **Unauthenticated & local/dev endpoints:** `GET /api/institution/skills`, `GET /api/skill-framework/*`, and `*-local` dev endpoints exist without user auth (`*-local` gated only by `DEV_ROUTES_ENABLED`); meanwhile `My Applications` in the UI (`ApplicationsAndAnalysis.jsx`) still displays hardcoded demo data (`"Demo"` badge).
6. **Duplicate recommendation work inside agent runs:** `get_recommendations` takes ~4.3–4.7s per call, and `build_roadmap` re-runs `recommend_opportunities` if invoked without `job_id`.
7. **Evaluation gap:** Tests verify mechanics (step cap, schema validation, counterfactual fairness, error handling), but there is **no automated eval** measuring answer quality, retrieval precision, or roadmap usefulness.
8. **Cluttered root/backend layout:** Audit markdown files (`AGENT_CHECK*.md`, `PROJECT_AUDIT.md`) and 13 `test_*.py` files sit directly in root / `backend/` rather than `docs/` and `backend/tests/`.
