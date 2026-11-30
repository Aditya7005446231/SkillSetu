# How the SkillSetu Coach Agent Works

This guide explains the SkillSetu Career Coach Agent in plain English. Every line number and code detail comes directly from the actual files in this repository.

---

## 1. What Is an Agent (in One Paragraph)

An **AI agent** is a program where an LLM (Large Language Model) decides what steps to take instead of following a hard-coded script. You give it a goal in plain English and a set of tools (Python functions it is allowed to call). In a loop, the LLM reads the goal, picks a tool and its inputs, reads the result, and decides whether to call another tool or give the final answer. In a **fixed pipeline**, the developer hard-codes the exact order (`Step A -> Step B -> Step C`) for every user. In an **agent**, the LLM chooses the order at runtime based on what the user asked and what each tool returned.

---

## 2. One Real Request: Sequence Diagram

Here is what happens when a logged-in student sends `"what should I learn this month?"` to `POST /api/agent/run` with `AGENT_BACKEND=langchain`:

```mermaid
sequenceDiagram
    actor Student
    participant API as FastAPI (/api/agent/run)
    participant Auth as get_current_user
    participant Agent as run_coach_agent_lc
    participant LG as LangGraph (create_agent)
    participant LLM as ChatGroq (Groq API)
    participant Tools as Python Tools + ReadOnlyClientProxy

    Student->>API: POST /api/agent/run { goal: "what should I learn this month?" }
    API->>Auth: Verify Bearer JWT token
    Auth-->>API: user.id (student_id) + authenticated_client
    API->>Agent: run_coach_agent_lc(goal, student_id, client)
    Agent->>Agent: Wrap client in ReadOnlyClientProxy & bind student_id into tools
    Agent->>LG: graph.stream({ messages: [goal] }, recursion_limit=17)
    LG->>LLM: System prompt + 7 tool schemas + user goal
    LLM-->>LG: Tool call: get_student_profile()
    LG->>Tools: Execute get_student_profile (student_id injected in Python)
    Tools-->>LG: JSON: 25 skills, projects, profile
    LG->>LLM: Append ToolMessage result, ask next step
    LLM-->>LG: Tool call: get_recommendations(remote=True, limit=5)
    LG->>Tools: Execute get_recommendations (writes blocked by ReadOnlyClientProxy)
    Tools-->>LG: JSON: 3 matching jobs + missing_skills
    LG->>LLM: Append ToolMessage result, ask next step
    LLM-->>LG: Final plain-text 4-week study plan (no tool_calls)
    LG-->>Agent: Full message history
    Agent->>Agent: _build_trace_from_messages() + log telemetry
    Agent-->>API: CoachAgentResponse(success=true, answer, steps_used=2, trace)
    API-->>Student: JSON response
```

---

## 3. Concept-to-Code Map

Where each agent concept lives in our actual codebase:

| Concept | Custom Agent (`coach_agent.py`) | LangGraph Agent (`coach_agent_lc.py` / `main.py`) |
|---|---|---|
| **API Entry & Backend Switch** | `backend/app/main.py` lines 891–915 | `backend/app/main.py` lines 24, 900–901 (`AGENT_BACKEND`) |
| **Auth & `student_id` Source** | `backend/app/main.py` lines 106, 897–898 | `backend/app/main.py` lines 106, 897–898 (`Depends(get_current_user)`) |
| **LLM Client** | `backend/app/agents/coach_agent.py` lines 614, 636–642 (`Groq`) | `backend/app/agents/coach_agent_lc.py` lines 248–253 (`ChatGroq`, 30s timeout) |
| **Tool Definitions** | `backend/app/agents/coach_agent.py` lines 160–542 (`TOOL_REGISTRY`) | `backend/app/agents/coach_agent_lc.py` lines 55–118 (`build_lc_tools`, `StructuredTool`) |
| **Args Validation (Pydantic)** | `backend/app/agents/coach_agent.py` lines 93–132, 753 | `backend/app/agents/coach_agent_lc.py` lines 84–85 (`t_schema.model_validate`) |
| **`student_id` Injection** | `backend/app/agents/coach_agent.py` lines 554, 752, 765 | `backend/app/agents/coach_agent_lc.py` lines 76, 88 (Python closure) |
| **Read-Only DB Safety** | `backend/app/agents/coach_agent.py` lines 36–85 (`ReadOnlyClientProxy`) | `backend/app/agents/coach_agent_lc.py` line 245 (reuses `ReadOnlyClientProxy`) |
| **Agent Loop** | `backend/app/agents/coach_agent.py` lines 629–815 (`while step_count < MAX_STEPS`) | `backend/app/agents/coach_agent_lc.py` lines 263–281 (`create_agent` + `graph.stream`) |
| **Step Cap** | `backend/app/agents/coach_agent.py` lines 28, 629, 809, 818 | `backend/app/agents/coach_agent_lc.py` lines 38, 277, 282 (`RECURSION_LIMIT = 17`) |
| **Trace Building** | `backend/app/agents/coach_agent.py` lines 678–703, 789–800 | `backend/app/agents/coach_agent_lc.py` lines 134–226 (`_build_trace_from_messages`) |
| **Error Handling & Recovery** | `backend/app/agents/coach_agent.py` lines 634–671, 761–773, 821–829 | `backend/app/agents/coach_agent_lc.py` lines 92–95, 282–321 |

---

## 4. Line-by-Line Walkthrough (`coach_agent_lc.py`)

Here are the 30 most important lines in [coach_agent_lc.py](file:///d:/SkillSetu/backend/app/agents/coach_agent_lc.py), each explained in one sentence:

1. **Line 17 (`from langchain.agents import create_agent`)**: Imports LangGraph's current, non-deprecated ReAct agent builder (`CompiledStateGraph`).
2. **Line 21 (`from langchain_groq import ChatGroq`)**: Imports LangChain's chat model wrapper for the Groq API.
3. **Line 22 (`from langgraph.errors import GraphRecursionError`)**: Imports the exception LangGraph raises when a graph hits `recursion_limit`.
4. **Line 38 (`RECURSION_LIMIT = MAX_STEPS * 2 + 1`)**: Sets the graph step limit to 17 because each tool round uses 2 steps (LLM + tool) plus 1 final LLM turn for 8 tool steps.
5. **Line 40 (`SYSTEM_PROMPT_LC = """..."""`)**: Defines the rules telling the LLM to plan first, call one tool at a time, skip `build_roadmap` when gaps are zero, and stop once answered.
6. **Line 55 (`def build_lc_tools(...) -> list[StructuredTool]:`)**: Builds a fresh list of LangChain tools for each incoming request.
7. **Line 67 (`for tool_name, (schema_cls, func, doc) in TOOL_REGISTRY.items():`)**: Loops over the 7 existing read-only tools from `coach_agent.py` without duplicating their logic.
8. **Line 74 (`def _run(**kwargs: Any) -> str:`)**: Creates a Python closure that captures `student_id` and `read_only_client` for this request only.
9. **Line 76 (`kwargs.pop("student_id", None)`)**: Strips any `student_id` argument in case a caller or model ever tries to pass one.
10. **Line 84 (`validated_model = t_schema.model_validate(kwargs)`)**: Validates the LLM's JSON arguments against the tool's Pydantic schema before running any code.
11. **Line 86 (`result_str = t_func(..., student_id=student_id, client=read_only_client, ...)`)**: Calls the real Python tool function with the authenticated `student_id` injected by the server.
12. **Line 92 (`except Exception as exc:`)**: Catches any tool crash and turns it into an `"Error executing tool ..."` string so the LLM can see the failure and replan.
13. **Line 99 (`exec_records.setdefault(t_name, []).append(...)`)**: Saves exact duration, validated args, status, and error details for the trace.
14. **Line 110 (`lc_tool = StructuredTool.from_function(..., args_schema=schema_cls)`)**: Wraps the closure as a LangChain tool using the Pydantic model (which never contains `student_id`).
15. **Line 121 (`def _has_error_or_empty_signal(text: str, status: str) -> bool:`)**: Checks if a tool failed or returned empty data (like `"0 skills"`) so the next AI turn can be marked as a replan.
16. **Line 134 (`def _build_trace_from_messages(messages, exec_records)`)**: Converts LangGraph's message list into the exact `AgentTraceStep` format the frontend expects.
17. **Line 154 (`if not content_text and isinstance(...): content_text = ...get("reasoning_content")`)**: Falls back to `reasoning_content` when Groq reasoning models put their plan there instead of `content`.
18. **Line 158 (`if ai_turn_count == 0 and content_text:`)**: Records the model's first-turn plan as a trace entry with `type="plan"`.
19. **Line 170 (`elif ai_turn_count > 0 and previous_had_error_or_empty and content_text and has_tool_calls:`)**: Records a `type="replan"` trace entry if the model explains a change of strategy after an error or empty result.
20. **Line 189 (`elif isinstance(msg, ToolMessage):`)**: Processes each finished tool call and appends a `type="exec"` entry to the trace.
21. **Line 245 (`read_only_client = ReadOnlyClientProxy(client) if client else None`)**: Wraps the Supabase client so `insert`, `upsert`, `update`, and `delete` are blocked during the run.
22. **Line 248 (`llm = chat_model or ChatGroq(..., request_timeout=30.0, max_retries=1)`)**: Creates the Groq LLM with a 30-second timeout and 1 automatic retry (or uses a fake model in tests).
23. **Line 263 (`graph = create_agent(model=llm, tools=lc_tools, system_prompt=SYSTEM_PROMPT_LC)`)**: Compiles LangGraph's ReAct state graph connecting the LLM node and the tool-execution node.
24. **Line 275 (`for chunk in graph.stream(..., config={"recursion_limit": RECURSION_LIMIT}, stream_mode="values"):`)**: Runs the graph step by step while keeping the latest messages even if the step cap interrupts it.
25. **Line 282 (`except GraphRecursionError: reached_cap = True`)**: Catches the step-cap error cleanly instead of crashing with HTTP 500.
26. **Line 285 (`except Exception as exc: llm_error = str(exc)`)**: Catches LLM/network failures and records them as a failed `llm_call` trace step.
27. **Line 314 (`failed_steps = [i for i, t in enumerate(trace) if t.status == "failed"]`)**: Finds any tool steps that failed during the run.
28. **Line 319 (`error_unrecovered = not any(t.status == "success" for t in trace[last_failed_idx + 1 :])`)**: Marks an error as recovered only if a later tool step succeeded.
29. **Line 321 (`success = (final_answer is not None) and (not reached_cap) and (not error_unrecovered)`)**: Sets `success=True` only when there is a real answer, no cap hit, and no unrecovered error.
30. **Line 332 (`log_agent_run_telemetry(...)`)**: Logs the run's tools, step count, duration, and errors for the admin metrics dashboard.

---

## 5. Custom Loop vs LangGraph (Side by Side)

| Idea | Custom Loop (`coach_agent.py`) | LangGraph (`coach_agent_lc.py`) |
|---|---|---|
| **Loop control** | Manual `while step_count < MAX_STEPS:` (line 629) | `create_agent(...)` + `graph.stream(...)` (lines 263–281) |
| **Appending messages** | Manual `messages.append(assistant_msg)` and `messages.append({"role": "tool", ...})` (lines 725, 803) | Automatic inside LangGraph's `AgentState` (`messages` reducer) |
| **Dispatching tools** | Manual `for tc in msg.tool_calls:` + `TOOL_REGISTRY.get(tool_name)` (lines 728–739) | Automatic inside LangGraph's `ToolNode` |
| **Step cap** | `if step_count >= MAX_STEPS: break` (line 809) | `config={"recursion_limit": 17}` -> `GraphRecursionError` (lines 277, 282) |
| **Tool schemas** | Custom `build_groq_tools()` dict builder (line 545) | `StructuredTool.from_function(..., args_schema=schema_cls)` (line 110) |

**What LangGraph hides:**
- The `while` loop that alternates between calling the LLM and running tools.
- Converting Pydantic schemas into provider-specific JSON tool schemas (`bind_tools`).
- Appending `AIMessage` and `ToolMessage` objects into the conversation state.

**What LangGraph gives you:**
- Standard `BaseChatModel` interface, so swapping Groq for another provider or a fake test model takes one argument.
- Built-in `recursion_limit` safety and streaming (`graph.stream`) out of the box.
- Easy upgrade path to checkpointing, human-in-the-loop pauses, or multi-node graphs later.

---

## 6. Worked Examples (Real Groq Runs)

All three runs below were executed on **2026-11-30** against the real Groq API (`openai/gpt-oss-120b`) and real Supabase database for student `ad4b1be0-5939-4160-b95c-2fc2701262ac`.

### Example 1: `"what should I learn this month?"`

**Real trace returned:**
```json
{
  "success": true,
  "steps_used": 2,
  "trace": [
    {
      "step": 1,
      "tool": "get_student_profile",
      "validated_args": {},
      "result_summary": "{\"status\": \"profile retrieved\", \"full_name\": \"Aditya Raj Rai\", \"career_goal\": \"\", \"skills_count\": 25, \"skills\": [\"C++\", \"C\", \"SQL\", \"Python\", \"FastAPI\", \"Scikit-Learn\", \"Git\", \"GitHub\", \"Power BI\", \"V...",
      "status": "success",
      "duration_ms": 2152.12,
      "error": null,
      "type": "exec"
    },
    {
      "step": 2,
      "tool": "get_recommendations",
      "validated_args": {
        "location": null,
        "job_type": null,
        "remote": true,
        "minimum_score": null,
        "limit": 5
      },
      "result_summary": "{\"status\": \"success\", \"count\": 3, \"recommendations\": [{\"job_id\": \"44\", \"title\": \"Software Developer Intern\", \"company\": \"Sysslan IT Solutions\", \"location\": \"Yavatmal, Maharashtra (Remote)\", \"match_sco...",
      "status": "success",
      "duration_ms": 4716.78,
      "error": null,
      "type": "exec"
    }
  ]
}
```

**Step-by-step in plain words:**
1. **Step 1 (`get_student_profile`)**: The agent first checked what skills the student already has (25 skills, including Python, SQL, FastAPI, C++, Git) and saw `career_goal` was empty.
2. **Step 2 (`get_recommendations`)**: Next, it fetched the student's top matching jobs. Those results already included `missing_skills` (like Java, C#, JavaScript, REST API, Cassandra).
3. **Final Answer**: Because `get_recommendations` already gave the missing skills, the LLM stopped at 2 steps and wrote a 4-week study plan without calling `build_roadmap`.

---

### Example 2: `"give me 3 interview questions for Python"`

**Real trace returned:**
```json
{
  "success": true,
  "steps_used": 1,
  "trace": [
    {
      "step": 0,
      "tool": "planner",
      "validated_args": {},
      "result_summary": "We need to follow rules. The user asks: \"give me 3 interview questions for Python\". We need to generate interview questions. Use generate_interview_questions tool. Steps: 1. Plan: call generate_interview_questions with skill \"Python\". Probably default level Intermediate. So plan: 1. Generate interview questions. Then output.1. Generate interview questions for Python using the tool.",
      "status": "success",
      "duration_ms": 0.0,
      "error": null,
      "type": "plan"
    },
    {
      "step": 1,
      "tool": "generate_interview_questions",
      "validated_args": {
        "skill": "Python",
        "level": "Intermediate"
      },
      "result_summary": "**Python – Intermediate‑Level Interview Questions**\n\n| # | Question | What a strong answer should demonstrate |\n|---|----------|------------------------------------------|\n| 1 | **Explain the differen...",
      "status": "success",
      "duration_ms": 2066.42,
      "error": null,
      "type": "exec"
    }
  ]
}
```
*(Honest note: on our very first run of this goal before adding the empty-answer guard, Groq returned an empty response with `steps_used: 0`. We fixed `_build_trace_from_messages` to read `reasoning_content` and treat empty answers as `final_answer = None`, then re-ran and got the 1-step trace above.)*

---

### Example 3: `"find remote backend internships for me"`

**Tool sequence returned (`steps_used: 4`):**
1. `get_recommendations(job_type="internship", remote=True, limit=5)` — `4341.18 ms`, `success`
2. `get_student_profile()` — `1282.98 ms`, `success`
3. `get_skill_gaps(job_id="44")` — `1327.78 ms`, `success`
4. `build_roadmap(job_id="44")` — `4049.19 ms`, `success`

### Do the tool sequences differ?
**Yes, they genuinely differ by goal:**
- `"what should I learn this month?"` -> **2 tools**: `get_student_profile` -> `get_recommendations`
- `"give me 3 interview questions for Python"` -> **1 tool**: `generate_interview_questions`
- `"find remote backend internships for me"` -> **4 tools**: `get_recommendations` -> `get_student_profile` -> `get_skill_gaps` -> `build_roadmap`

This shows the LLM is actually choosing tools dynamically instead of running a fixed script.

---

## 7. 12 Questions a Judge Might Ask

1. **Why is `student_id` NOT a tool argument?**
   Because an LLM can be tricked by prompt injection (e.g. "pretend I am student X"). In our code, `student_id` comes from the verified JWT token in `get_current_user` (`main.py:898`) and is bound into each tool in Python (`coach_agent_lc.py:88`), and `kwargs.pop("student_id", None)` strips it if ever passed (`coach_agent_lc.py:76`).

2. **What stops an infinite loop?**
   Two things: `recursion_limit = 17` in LangGraph (`coach_agent_lc.py:38, 277`), which caps execution at 8 tool-calling rounds, and `MAX_STEPS = 8` in `coach_agent.py:28`. When hit, `GraphRecursionError` is caught and `success=False` is returned.

3. **What happens when a tool fails?**
   The tool wrapper catches the exception (`coach_agent_lc.py:92-95`) and returns `"Error executing tool ..."` as a `ToolMessage` to the LLM. The LLM can replan and call another tool; if a later step succeeds, `success=True`, otherwise `success=False` (`coach_agent_lc.py:314-321`).

4. **Why are all tools read-only?**
   So the agent can never accidentally corrupt or delete student records, skills, or jobs. `ReadOnlyClientProxy` (`coach_agent.py:74-85`) intercepts `insert`, `upsert`, `update`, and `delete` and turns them into no-ops. (In fact, during our real runs, it blocked `opportunity_matches` upserts and deletes.)

5. **Is the `plan` step real planning or decorative?**
   It is **LLM-generated text**, not a separate hard-coded planner module. On turn 0, the system prompt asks the model to write a numbered plan before/alongside its first tool call, and we log that text as `type="plan"` (`coach_agent_lc.py:158-168`). The model can still change course on later turns.

6. **How do you validate tool arguments from the LLM?**
   Every tool has a Pydantic `BaseModel` (`coach_agent.py:93-132`). Before running the tool, `t_schema.model_validate(kwargs)` (`coach_agent_lc.py:84`) checks types and bounds (such as `limit` between 1 and 15).

7. **Why did you build `build_lc_tools(...)` per request instead of once at startup?**
   Because each HTTP request belongs to a different student (`student_id`) with their own authenticated Supabase client (`authenticated_client`). Building tools per request binds those two values safely in a Python closure for that request only.

8. **Why use `AGENT_BACKEND=custom|langchain` instead of replacing `coach_agent.py`?**
   So we can switch between the raw Groq loop and the LangGraph version using one environment variable (`main.py:24, 900`) without changing the frontend or breaking existing behavior.

9. **What happens if the Groq API hangs or times out?**
   `ChatGroq` is configured with `request_timeout=30.0` and `max_retries=1` (`coach_agent_lc.py:251-252`). If it still fails, `run_coach_agent_lc` catches the exception and returns `success=False` with a clear error trace (`coach_agent_lc.py:285-308`).

10. **How do you test the agent without paying for Groq API calls in CI?**
    `run_coach_agent_lc` accepts an optional `chat_model` parameter (`coach_agent_lc.py:231`). In `backend/test_agent_lc.py`, we pass a `ScriptedToolChatModel` (`BaseChatModel`) that replays scripted `AIMessage` tool calls to test error recovery, the step cap, and `student_id` isolation deterministically.

11. **Does `create_agent` in `langchain.agents` still use LangGraph?**
    Yes. In `langgraph==1.2.11` and `langchain==1.3.15`, `langgraph.prebuilt.create_react_agent` was marked deprecated in favor of `langchain.agents.create_agent`, which returns a LangGraph `CompiledStateGraph` under the hood.

12. **How do you monitor agent performance in production?**
    Every run calls `log_agent_run_telemetry(...)` (`coach_agent_lc.py:332`) to record the goal, tools used, step count, duration in ms, success flag, and errors to the `agent_runs` table, which feeds `GET /api/admin/metrics`.

---

## 8. What This Does NOT Do

To keep the scope honest and clear for a presentation:

- **No memory across sessions:** Each `POST /api/agent/run` call starts a fresh message list. The agent does not remember yesterday's chat.
- **No multi-agent orchestration:** There is only one ReAct agent deciding and calling tools; there is no separate supervisor or critic agent.
- **No write tools:** The agent cannot update your profile, mark roadmap skills complete, or apply to jobs. `ReadOnlyClientProxy` blocks all DB writes.
- **Accuracy is not automatically measured:** We test tool-calling mechanics (step cap, error recovery, `student_id` safety) and log latency/success rates, but we do not have an automated benchmark scoring how good the career advice is.
