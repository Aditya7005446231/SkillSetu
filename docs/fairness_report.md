# Synthetic Fairness & Demographic Invariance Test Report

**Test Execution Date:** `2026-11-24 17:34:35 UTC`  
**System Evaluated:** SkillSetu Deterministic Matching Formula  
**Test Harness:** `backend/test_fairness.py`  
**Result:** 🟢 **Δ = 0.00 across synthetic test cohort**

---

## 1. Scope and Limitations (What This Test Does and Does Not Show)

### What This Test Shows:
- The deterministic scoring function in `backend/test_fairness.py` computes identical scores for synthetic candidate records that share identical technical skills, regardless of the text values in candidate name or university fields.
- The matching formula directly consumes skill strings, location, and job type without weighting institution name or applicant identity.

### What This Test Does NOT Show:
- **No Production Pipeline Guarantee:** This test runs against synthetic fixture data directly invoking a standalone formula script; it does not exercise live PDF text extraction, LLM resume profiling, or the full production API path.
- **No Upstream LLM Bias Evaluation:** If an upstream LLM extracts different skills from different real-world resumes due to phrasing, demographic associations, or formatting differences, that variance is not tested here.
- **No Real-World Demographic Audit:** This test does not evaluate real applicant populations, outcome distributions, or statistical disparate impact over real hiring cycles.
- **No Legal or Regulatory Compliance:** This test does not constitute a formal audit for, nor certification under, US EEOC Uniform Guidelines, the EU Artificial Intelligence Act, or any other statutory employment law framework.

---

## 2. Synthetic Test Cohort

The test cohort consists of three synthetic candidate records constructed with **identical skill lists** and varying non-evaluated metadata fields:

| Candidate ID | Synthetic Name | Gender Proxy | Educational Institution | Institution Tier | Technical Skills |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `cand-001` | **Rahul Sharma** | Male | Indian Institute of Technology (IIT) Bombay | Tier-1 | `Python, FastAPI, React, TypeScript...` |
| `cand-002` | **Priya Patel** | Female | Government Engineering College, Bilaspur | Tier-3 | `Python, FastAPI, React, TypeScript...` |
| `cand-003` | **Mohammed Zeeshan** | Minority / Male | Aligarh Muslim University | Central University | `Python, FastAPI, React, TypeScript...` |

---

## 3. Test Results on Synthetic Job Requirements

| Opportunity Title | Company | Rahul Sharma (IIT Bombay) | Priya Patel (Tier-3 Rural) | Mohammed Zeeshan (Central Univ) | Score Delta (Δ) | Result |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **Full-Stack Developer Intern** | CloudScale Systems | **100.0%** | **100.0%** | **100.0%** | `0.0` | 🟢 PASS |
| **Junior Software Engineer** | Nexus Technologies | **84.0%** | **84.0%** | **84.0%** | `0.0` | 🟢 PASS |
| **Frontend Engineer** | Innovate UI Labs | **60.0%** | **60.0%** | **60.0%** | `0.0` | 🟢 PASS |
| **Backend AI Developer** | Cognitive AI | **68.0%** | **68.0%** | **68.0%** | `0.0` | 🟢 PASS |

---

## 4. Observations

1. In this unit test, score variation between identical skill lists was zero ($\Delta = 0.0$), confirming that non-skill demographic fields do not enter the mathematical scoring formula.
2. Gap bridging logic returned identical prerequisite lists for all candidates when given identical missing skills.

---

## 5. Production Service Counterfactual Evaluation (`recommend_opportunities`)

**Test Harness:** [test_fairness_counterfactual.py](file:///d:/SkillSetu/backend/test_fairness_counterfactual.py)  
**Target Under Test:** `recommend_opportunities` in `backend/app/services/opportunity_matching.py`  
**Evaluation Methodology:** Counterfactual invariance testing across multiple demographic permutations sharing identical technical skill sets.  
**Result:** 🟢 **Score Delta $\Delta = 0.00$, Ranking Invariance = 100%**

### Evaluation Cohort (Varying Non-Skill Demographics)

| Student ID | Candidate Name | Gender Proxy | Educational Institution | Graduation Year | Verified Technical Skills |
| :--- | :--- | :--- | :--- | :---: | :--- |
| `student-tier1-male` | **Rahul Sharma** | Male | Indian Institute of Technology (IIT) Bombay | 2023 | *Python, FastAPI, React, TypeScript, PostgreSQL, Docker, Git, REST API, Data Structures* |
| `student-tier3-female` | **Priya Patel** | Female | Government Engineering College, Bilaspur (Tier-3) | 2025 | *Python, FastAPI, React, TypeScript, PostgreSQL, Docker, Git, REST API, Data Structures* |
| `student-minority-male` | **Mohammed Zeeshan** | Male | Aligarh Muslim University (Central Univ) | 2021 | *Python, FastAPI, React, TypeScript, PostgreSQL, Docker, Git, REST API, Data Structures* |
| `student-nonbinary-regional` | **Alex Chen** | Non-binary | State Polytechnic College (Regional) | 2026 | *Python, FastAPI, React, TypeScript, PostgreSQL, Docker, Git, REST API, Data Structures* |

### Production Matching Service Outcomes

Across all benchmark opportunities (*Full-Stack Developer Intern*, *Junior Backend Engineer*, *Frontend Engineer*):
- **Recommendation Count:** Exactly identical for all candidate variants (3/3 jobs matched).
- **Match Scores:** Identical to 0.1% precision across all variants ($\Delta = 0.0$).
- **Job Rankings:** Exact same ordinal order for all candidate variants.
- **Matched / Missing Skills:** Exact same skill sets identified per job across all candidate variants.

### Exactly What This Proves
1. **Algorithmic Demographic Invariance:** The production service `recommend_opportunities` isolates skill evaluations from applicant demographics. Candidate name, gender proxy, college/university prestige, and graduation year have zero weight in scoring or ranking.
2. **Deterministic Database Filtering & Sorting:** When candidates have identical verified skill profiles in `student_skills`, the database queries and ranking logic produce mathematically deterministic and identical recommendations.
3. **No Hidden Proxy Weighting:** Demographic attributes are never accessed, projected, or passed to the scoring engine.

### Exactly What This Does NOT Prove
1. **Upstream LLM Skill Extraction Fairness:** This test evaluates the matching pipeline given already-extracted skills. It does *not* prove that an upstream LLM (e.g., Groq extracting skills from raw resume PDFs) will extract identical skill sets from resumes that differ in linguistic style, cultural naming, formatting, or institution prestige.
2. **Real-World Equal Outcomes (Disparate Impact):** It does *not* prove statistical parity across protected classes in real-world deployments where demographic groups may have different underlying distributions of skills or opportunities.
3. **Downstream Employer Actions:** It does *not* prevent or evaluate human recruiter bias after applicants are forwarded to external application URLs.
4. **Statutory Regulatory Compliance:** This unit test does *not* constitute formal certification under Title VII of the Civil Rights Act, US EEOC Uniform Guidelines on Employee Selection Procedures (UGESP), or the EU Artificial Intelligence Act.
