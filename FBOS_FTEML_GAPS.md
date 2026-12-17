# FBOS vs the FTEML manual: what is left (money excluded)

Written 2026-12-16. Sources: `FILLIP TECHNOLOGIES ENTERPRISE MANAGEMENT LIBRARY.docx` (FTEML v1.0, 15 books),
the tables and routes of `fbos_services/src/v1`, the `fbos_frontend` clientadmin screens and the Fixly data model.
The same comparison as a page: https://claude.ai/artifact/CBTiMFEPqck6KT9Z3BnmGr

Status words: **Not started**, **Backend only** (API exists, no screen), **Waiting on a decision**, **Later**.
Size: S (a day or two), M (about a week), L (several weeks).

---

## 0. Scope

**Left out on purpose: everything in `FBOS_MONEY_PLAN.md`.** That covers accounting (chart of accounts, journals,
trial balance, P&L, balance sheet), banking and reconciliation, vendor bills and payables, treasury and cash flow,
one supplier list (S-6), procurement (E-6: purchase requests, RFQs, POs, goods receipt, three-way match, decision D4
there), recurring bills and the client invoice portal (D7 there).

**Also left out:** the parts of the manual that are policy text only (values, culture, committee charters,
engineering habits such as CI/CD and SRE). Software cannot build those.

**Not repeated here:** deploys, live scripts and decisions already listed in `FBOS_OPEN_ITEMS.md`. They should still
be done first (section 9 below points to them).

---

## 1. KPIs and goals at every level (Book 4, Book 15) — do this first

Today goals can be set from **Planning** (`/planning`) for the whole company or any unit (branch, department, team),
with a parent goal, owner, period and check-ins. **KPIs cannot be set from any screen.** The Management service
already has all the backend (`07_management`), so this is mostly frontend work.

| # | Item | What exists | What to build | Status | Size |
|---|---|---|---|---|---|
| K1 | KPI library | `POST/PATCH /kpi-definitions`, `/kpi-definitions/{code}/sources` | Screen to list, add and edit KPIs (name, unit, direction, aggregation, frequency, owner, source) | Built 2026-12-16 (sources: see K5) | M |
| K2 | KPIs on a goal | `PUT /goals/{id}/kpis` (with weight) | KPI tab on a goal: pick KPIs and weights | Built 2026-12-16 | S |
| K3 | Targets per level | `/kpi-targets` with `scope_unit_id`, `scope_vertical_id`, `scope_user_id`, submit for approval, revisions | Targets screen: one KPI, one period, a target for the company, each unit and each person; send for approval | Built 2026-12-16 | M |
| K4 | Red/amber/green levels | `kpi_thresholds` (per KPI, per unit) | Fields on the KPI screen | Built 2026-12-16 | S |
| K5 | Enter actuals | `POST /measurements` (unit, vertical, user, client, offering) | Screen or CSV import to record values; auto sources where a KPI has one | Screen built 2026-12-16; CSV import and auto sources not started (see notes) | M |
| K6 | Calculate results | `POST /kpi-results/calculations` | A "Calculate" button per period, or a scheduled job | Button built 2026-12-16 | S |
| K7 | Scorecard by level | `GET /scorecard` (company); `kpi_results.scope_key` per scope | Filter the Scorecard (Insights → Scorecard) by department, team and person | Built 2026-12-16 (small backend change) | M |
| K8 | Edit a goal | `PATCH /goals/{id}` | Edit form in Planning (only "New goal" exists) | Built 2026-12-16 | S |
| K9 | Goals for one person | none (`strategic_goals` has unit and vertical scope only; a person is only the owner) | Add `scope_user_id` to goals + "For: a person" in the form | Decided: not now (Q-K9 = B) | S |
| K10 | Scenarios | `scenarios`, `scenario_values` | Screen for what-if plans | Later (decided 2026-12-17) | M |

### Section 1 notes (2026-12-16)

- New page **KPIs & targets** (`/kpis`, Strategic Planning) with three tabs: KPIs (K1, K4), Targets (K3, K6) and
  Recorded values (K5). Planning's goal rows have **Edit** (K8), and the goal form picks KPIs and weights (K2).
  The Scorecard has a "For" filter: one unit's goals, or one person's KPI results (K7).
- Backend change for K7 only: `GET /scorecard?unit_id=` and `scope` on each goal (Management, no migration).
- **K5 auto sources:** nothing in FBOS feeds event or query sources yet (no endpoint takes the events), so the
  screen treats every KPI as entered by hand and does not offer to add a source. A source added through the API
  would block manual values (`KPI_NOT_MANUAL`) and fill nothing.
- **K5 CSV import:** not built. The API takes one value per call; an import must check every row first and then
  write all of them in one transaction, so it needs a bulk endpoint (`POST /measurement-imports` with `apply`).
- **Targets need an approval rule:** "Send for approval" raises a Control request, and there is still no screen
  for approval rules (`FBOS_OPEN_ITEMS.md`). Until one exists, sending answers "Nobody has been set to approve
  this yet", and targets stay drafts that do not count.
- **Person and team values:** a value counts for a unit only when the unit is picked, and for a person only when
  the person is picked (Management matches exactly, no roll-up). The form says so.

**Q-K9. Goals for one person?** Today a goal is for the company or a unit; a person can only own it.
- A: add `scope_user_id` to goals (migration) and "For: a person" in the goal form. Personal goals show on the
  Scorecard under that person.
- B: no personal goals; people get KPI targets only (K3), which the Scorecard's person view already shows.
- Recommendation: **B for now**, A when appraisals (section 2) need personal goals as appraisal lines.

Answer: B (the recommendation, 2026-12-16).

**Decided:** no personal goals for now; people get KPI targets.

**Q-K5. Build the bulk import of values (CSV)?** Options: build now (backend endpoint + screen, M), or later.
Recommendation: later, after appraisals, unless values are many per month.

Answer: later (the recommendation, 2026-12-16).

---

## 2. Appraisals (Book 6 part 2)

No appraisal exists at any level. The pieces are there: job description responsibilities carry `area`, `weight_pct`,
`measure` and `target` (`10_people/models/job_description.py:34`); KPI targets per person (K3); task performance per
person (`/performance/:userId`); raises and bonuses (`compensation_revisions`, `bonus_disbursements`). Note:
People's `scorecard_submissions` are **interview** scores, not employee reviews.

| # | Item | What to build | Status | Size |
|---|---|---|---|---|
| A1 | Appraisal cycle | `appraisal_cycles` (name, period, who is in it, dates for self / manager / final stages) | Not started | M |
| A2 | Appraisal form per employee | `appraisals` + `appraisal_lines`: one line per JD responsibility (KRA, weight, measure, target) and per KPI target of that person (K3); self rating, manager rating, comments | Not started | L |
| A3 | Review steps | Self → manager → second level (head of unit) → HR final, through Control approvals; maker cannot approve own | Not started | M |
| A4 | Facts beside the form | Show KPI results (K6), task performance and attendance for the period next to each line | Not started | M |
| A5 | Final score and band | Weighted score, rating band, calibration view per department | Not started | M |
| A6 | Link to pay | Approved appraisal can create a `compensation_revision` or a performance bonus | Not started | S |
| A7 | Team and department view | Manager sees their team's progress; department roll-up | Not started | M |

Decisions needed: which service owns appraisals (recommend `10_people`); rating scale (1–5?); one cycle per year or
also mid-year; does the JD weight or the KPI weight win when both exist.

**Decided (2026-12-16, "go with rec"):**
- **D-A1 Owner:** People (`10_people`).
- **D-A2 Scale:** 1–5 on every line: 1 Unsatisfactory, 2 Needs improvement, 3 Meets expectations, 4 Exceeds
  expectations, 5 Outstanding. The final band is the weighted score rounded to the nearest whole rating.
- **D-A3 Cycles:** a cycle is any named period with its own dates, so a company runs one a year and may add a
  mid-year one. Nothing ties a cycle to a calendar year.
- **D-A4 Weights:** they never compete. A form has two parts, **duties** (lines from the job description, weighted
  by the JD's `weight_pct`) and **KPIs** (lines from the person's approved KPI targets, equal weights). The cycle
  says how the two parts share the score (`duties_weight_pct`, default 60; KPIs get the rest). A part with no lines
  gives its share to the other.
- **D-A5 Steps run inside People, not Control:** Control still has no screen for approval rules and only the
  requester could approve a step (`FBOS_OPEN_ITEMS.md`), so a Control route would block every appraisal. People
  already routes role changes itself. Steps: self (the employee) → manager (the worker's manager) → second level
  (head of the employee's unit; skipped when there is none or it is the manager) → HR (a holder of
  `people.appraisal.manage`, never the employee). A person without a login skips the self step.
- **D-A6 Access:** `people.appraisal.read` is held by everyone for their own records (Identity's `EVERYONE_HOLDS`):
  the employee, the manager and the second-level reviewer see that appraisal. A full grant (HR) sees all; it is a
  sensitive read, not in the member preset. `people.appraisal.manage`: cycles, the HR step, calibration, link to
  pay. Both are given to whoever already holds `people.employee.manage` (`GRANTED_WITH`).
- **D-A7 Facts beside the form (A4)** are read by the page from the existing endpoints (KPI results, task
  performance, attendance) with the viewer's own access; nothing is copied into the appraisal.

**AP2 note (2026-12-16):** a KPI with targets in several periods of one cycle (say twelve monthly targets in a
yearly cycle) becomes **one** line whose target lists each period, not one line per target. With equal KPI
weights (D-A4), one line per target would make a monthly KPI weigh twelve times a yearly one. The line keeps the
latest period's target id.

**AP4–AP6 notes (2026-12-16):**
- `GET /appraisal-cycles/{id}/summary` (`people.appraisal.read`): `{ cycle_id, complete, overall, units: [{ unit_id, total,
  stages: { self, manager, review, hr, done, cancelled }, ratings: { "1".."5" }, rated, average_score, calibrated }] }`.
  HR (`complete: true`) gets every appraisal; anyone else only those they rate or review, never their own; a person
  with none gets 404. A rating counts as the final one once done, else the computed one; cancelled ones are left out.
- `POST /appraisals/{id}/salary-revision` (`people.appraisal.manage`, and `people.compensation.manage` over the person,
  never one's own): `{ revision_type = "annual_hike", one of increment_pct | increment_flat_amount | new_annual_ctc,
  effective_date, notes? }`. It asks for the usual salary revision (a role change others approve); the existing
  route and this one share `role_changes.request_salary_revision`. `POST /appraisals/{id}/bonus` (same codes):
  `{ amount, payout_month: "YYYY-MM", currency?, reason? }`, a pending performance bonus. Both answer the appraisal;
  only a finished one (409 otherwise); `APPRAISAL_PAY_LINKED` (409) while one is pending, approved, applied or paid;
  a rejected or withdrawn one can be asked again. The default reason is "<cycle> appraisal: <rating label>".
- The appraisal response's `compensation_revision_id` became `salary_change_id` (the role change's id; the column
  keeps its name because the table already exists in the shared database), with `salary_change_status` and
  `bonus_status` on the single read.
- Website: see `fbos_frontend/CLAUDE.md` "Appraisals (2026-12-16)". Facts beside the form are read live with the
  viewer's own access (D-A7). Checked with lint, build and the Node tests only, not in a browser: opening a cycle
  writes to the shared database.

**Build steps (one reviewable step each):**

| Step | What | Repo |
|---|---|---|
| AP1 | Tables, migration, permission codes (People + Identity catalog), cycles: create, edit, open (one form per person, duty lines from their JD), list, read | backend |
| AP2 | KPI lines: Management `GET /internal/kpi-targets` (approved, one person, the cycle's dates) and People's client; added when a cycle opens | backend |
| AP3 | The steps: self, manager, second level, HR; ratings and comments per line; who may act at each step; send back one step | backend |
| AP4 | Score and band, HR calibration (final rating with a reason), department summary | backend |
| AP5 | Link to pay: a finished appraisal proposes a pay revision or a performance bonus through the existing endpoints | backend |
| AP6 | Website: cycles (HR), "My appraisal", my team's appraisals, the form with facts beside each line, the department view | frontend |

---

## 3. Rest of human capital (Book 6)

| # | Item | What exists | What to build | Status | Size |
|---|---|---|---|---|---|
| H1 | Training and courses | nothing | Courses, sessions, attendance, completion, certificates; training needs from appraisals (A2) | Done 2026-12-17 (TS1–TS4); not deployed | L |
| H2 | Skills on employees | `07_management` `skills`, `resource_skills` (no screen) | Skill list + skill levels on the employee page; decide if People or Management owns it | Done 2026-12-17 (SK1–SK2; Management owns skills); not deployed | M |
| H3 | Succession planning | nothing | Key posts, ready-now / ready-later successors per post | Not started | M |
| H4 | Engagement surveys | nothing | Survey builder, anonymous answers, results per department | Not started | M |
| H5 | Grievances and disciplinary cases | nothing | Case, category, confidential handling, steps, outcome | Not started | M |
| H6 | Workforce analytics | `post-report`, summaries | Headcount, attrition, hiring time, leave trends per department | Not started | M |
| H7 | J-11 job description duties → recurring tasks | see `FBOS_OPEN_ITEMS.md` section 4 | — | Not started | M |

---

## 4. Processes and dashboards (Book 5, Book 15)

| # | Item | What to build | Status | Size |
|---|---|---|---|---|
| P1 | SOPs and work instructions | SOP record (owner, version, steps, linked task type / workflow), staff acknowledgement (reuse Insight policy acknowledgement) | Done 2026-12-17 (SP1–SP2, SOPs are Insight policies with `kind = sop`); not deployed | M |
| P2 | Workflow rollout | Run the tests, install the pilots, set up the 30 department operations (`FBOS_OPEN_ITEMS.md` section 5) | Not started | L |
| P3 | F9 department workload and SLA dashboard | plan in `FBOS_DASHBOARDS_PLAN.md` (2026-12-16) | Built and reviewed 2026-12-16 (backend `3d9e3b3`, frontend `50f1f25`) | M |
| P4 | F10 department KPI dashboard | plan in `FBOS_DASHBOARDS_PLAN.md`; needs K1–K6 (on `feat/kpis`) | Built and reviewed 2026-12-16 (frontend `e42202d`, website only) | M |
| P5 | F11 executive consolidated dashboard | plan in `FBOS_DASHBOARDS_PLAN.md`; needs K7 and P3 | Built and reviewed 2026-12-16 (backend `02822ce`, frontend `30cfa79`) | M |
| P6 | Company-wide scorecard (balanced view) | Goals grouped by theme (customer, people, process, growth) on the CEO screen | Not started | S |

---

## 5. Sales and projects (Book 8, Book 9)

| # | Item | What to build | Status | Size |
|---|---|---|---|---|
| S1 | Partners | Partner record (reseller, OEM, referral), deals and leads linked to a partner | Not started | M |
| S2 | Key accounts | Mark key accounts, account owner, account plan, review dates | Not started | S |
| S3 | Sales targets per person | Use K3 targets with a sales KPI (no new tables), plus a "my target vs actual" card | Not started | S |
| S4 | Market segments | Segment field on customers and leads, reports by segment | Not started | S |
| J1 | Programmes | A programme above several projects, roll-up of progress, budget and risk | Not started | M |
| J2 | Stakeholder list on a project | Name, role, influence, how to keep informed | Not started | S |
| J3 | Lessons learned | Captured at closure (`closures` exists), searchable later | Not started | S |
| J4 | PMO portfolio dashboard | All projects: health, dates, budget used, risks | Not started | M |

---

## 6. Customer service (Book 11)

CSAT rating on support tickets already exists (Delivery `support_tickets`, Support desk screen).

| # | Item | What to build | Status | Size |
|---|---|---|---|---|
| C1 | Knowledge base | Articles (internal and customer-facing), categories, link articles to tickets | Done 2026-12-17 (KB1–KB3, in Delivery); not deployed | M |
| C2 | NPS / customer surveys | Periodic survey per customer, score trend per account | Not started | M |
| C3 | Incident and problem records | Separate a problem (root cause) from the tickets it caused | Not started | M |
| C4 | Service catalogue | Which services each customer can raise requests for, with SLA per service (offerings and SLA policies exist) | Not started | S |
| C5 | Customer support portal | Customer logs in to raise and follow tickets (the invoice side is in the money plan, D7) | Not started | L |

---

## 7. Security, risk and continuity (Book 13)

Risk register, compliance evidence, internal audits, policies and the vault already exist.

| # | Item | What to build | Status | Size |
|---|---|---|---|---|
| R1 | Security incidents | Incident record, severity, timeline, actions, closure review | Not started | M |
| R2 | Vulnerability tracking | Finding, asset, severity, due date, fix proof | Not started | M |
| R3 | Business continuity and DR plans | Plan per service or site, business impact, recovery targets, test dates and results | Not started | M |
| R4 | Privacy | Personal-data register, consent, data requests | Not started | M |
| R5 | Security training records | Use H1 courses with a "security" category | Not started | S |

---

## 8. Insight service leftovers and innovation (Book 14)

| # | Item | What to do | Status | Size |
|---|---|---|---|---|
| I1 | Audit export | `POST /exports` returns a made-up job id; no `audit_exports` table | Decided 2026-12-17: Documents service-only upload (A3 in `FBOS_OPEN_ITEMS.md`); not started | M |
| I2 | Background report files | Reports cannot store CSVs (A3) | Decided 2026-12-17: same Documents upload as I1; not started | M |
| I3 | Unused tables | `fact_revenue`, `fact_tasks`, `dim_date`, `dim_org_unit`, `audit_anchors` are never filled or read: use them or drop them | Decided 2026-12-17: drop all five (one Insight migration); not started | S |
| N1 | Ideas | Idea, votes, review, becomes an initiative | Not started | M |
| N2 | R&D portfolio and IP | Research projects, patents and trademarks with dates | Later | M |
| N3 | ESG | Later | Later | — |
| N4 | Committees | Committee, members, mandate, its meetings (meetings exist) | Not started | S |
| N5 | Approval limits matrix | Who may approve how much, by type (Control approval policies are close) | Not started | S |

---

## 9. Before any of this

Do the items in `FBOS_OPEN_ITEMS.md` sections 0–2 first: the Identity DB pool fix, deploying the work merged on
2026-12-15, the live backfills and settings, and the open decisions.

## 10. Suggested order

1. ✅ Section 1 (K1–K8): small, the backend is ready, and it unlocks appraisals and dashboards. Done 2026-12-16 (K5's CSV import and automatic sources left for later, Q-K5).
2. ✅ Section 2 (appraisals A1–A7). Done 2026-12-16 as AP1–AP6 (website not browser-tested yet).
3. ✅ P3–P5 dashboards (`FBOS_DASHBOARDS_PLAN.md`). Built and reviewed 2026-12-16; not deployed.
4. ✅ H1 training, H2 skills: plan in `../FBOS_TRAINING_SKILLS_PLAN.md` (workspace root). Built and reviewed 2026-12-17 (TS1–TS4, SK1–SK2); not browser-tested, not deployed. Decisions D-1–D-13 confirmed 2026-12-17.
5. ✅ C1 knowledge base, P1 SOPs: plan in `../FBOS_KNOWLEDGE_SOPS_PLAN.md` (workspace root, 2026-12-17; SP1–SP2 SOPs in Insight, KB1–KB3 knowledge base in Delivery). ✅ Built, reviewed and committed 2026-12-17; not browser-tested, not deployed. Decisions D-1–D-12 confirmed 2026-12-17.
6. Next build (decided 2026-12-17): one batch of the small items: P6 company scorecard, S2 key accounts, S3 sales
   targets per person, S4 market segments, J2 project stakeholders, J3 lessons learned, N4 committees. Plan in
   `../FBOS_SMALL_ITEMS_PLAN.md` (workspace root, 2026-12-17; SB1–SB3 backend, SB4–SB5 website), for Antigravity,
   reviewed by Claude. SB1–SB5 built by Antigravity and reviewed 2026-12-17 (not committed, not browser-tested, not
   deployed); decisions D-1–D-12 there are unconfirmed.
7. Also decided 2026-12-17, not built: I1/I2 Documents service-only upload, I3 drop the five unused tables, and in
   `FBOS_OPEN_ITEMS.md` 0c (meeting button), W-S4 (keep), S6-5 (with J-11), E-12 (`09_assets`). Workflow questions
   1–3 there are still open (need a code read first).
8. The user tests the website in a browser and deploys `FBOS_FTML` (decided 2026-12-17; moved after 6 and 7 at the
   user's request, 2026-12-17). All this work stays on `FBOS_FTML` until the user merges it.
9. The rest, by need (K10 scenarios: later).

## 11. Progress

| Item | Status | Branch / PR | Notes |
|---|---|---|---|
| K1, K4 | Built, committed 2026-12-16 | `feat/kpis` (frontend `ef289e0`) | KPIs tab on `/kpis` |
| K2, K8 | Built, committed 2026-12-16 | `feat/kpis` (frontend `ef289e0`) | Edit goal + its KPIs and weights in Planning |
| K3, K6 | Built, committed 2026-12-16 | `feat/kpis` (frontend `ef289e0`) | Targets tab: grid per company / unit / person, send for approval, Calculate results |
| K5 | Screen built, committed 2026-12-16 | `feat/kpis` (frontend `ef289e0`) | Record and correct values; CSV import and auto sources open (Q-K5) |
| K7 | Built, committed 2026-12-16 | `feat/kpis` (backend `a0b65b4`, frontend `ef289e0`) | Backend `GET /scorecard?unit_id=`; deploy Management before the website |
| K9 | Waiting on Q-K9 | — | — |
| K10 | Later (decided 2026-12-17) | — | Scenarios screen |
| AP1 | Done 2026-12-16 | `feat/kpis` (backend `03211a7`) | Migration `j5d6e7f8a9b2`; codes `people.appraisal.read` (everyone, own records; sensitive) and `people.appraisal.manage`. Identity restarted 2026-12-16; the codes are in the catalog. The tables already exist in the shared DB (People made them on auto-reload). |
| AP3 | Done 2026-12-16 | `feat/kpis` (backend `03211a7`) | Built with AP1: save, submit, send back, HR names manager/reviewer, cancel, close cycle |
| AP4 | Done 2026-12-16 (score, band, calibration in `03211a7`; department summary `229df8c`) | `feat/kpis` | `GET /appraisal-cycles/{id}/summary` |
| AP2 | Done 2026-12-16 | `feat/kpis` (backend `82d39e0` Management, `03211a7` People) | Management `GET /internal/kpi-targets?organization_id&from&to[&user_id]` (approved targets with a person in scope, period overlapping the dates); People reads it once per cycle open. One line per KPI (several periods listed in its target text), equal weights. Management down: the cycle opens with duties only, `kpis_available: false`. Deploy Management before People. |
| AP5 | Done 2026-12-16 | `feat/kpis` (backend `229df8c`) | `POST /appraisals/{id}/salary-revision`, `POST /appraisals/{id}/bonus`; no migration |
| AP6 | Done 2026-12-16; not browser-tested | `feat/kpis` (frontend `cba6b1c`) | `/people/my-appraisal`, `/people/appraisals`, `/people/appraisals/:id` |
| H1 (TS1–TS4) | Done 2026-12-17; not browser-tested | `FBOS_FTML` (backend `647183f`, `ea8feeb`, `f52daec`; frontend `8cb8734`) | Training in People; migration `k6e7f8a9b0c3`; codes `people.training.read` (everyone, own records) and `people.training.manage` need an Identity restart. Steps and reviews in `../FBOS_TRAINING_SKILLS_PLAN.md` |
| P1 SOPs (SP1–SP2) | Done 2026-12-17; not browser-tested | `FBOS_FTML` (backend `457a1a9`; frontend `4c1ed14`) | Insight migration `a2b3c4d5e6f7`; no new codes. Steps and reviews in `../FBOS_KNOWLEDGE_SOPS_PLAN.md` |
| C1 knowledge base (KB1–KB3) | Done 2026-12-17; not browser-tested | `FBOS_FTML` (backend `325113f`, `b2b5240`; frontend `0ded95c`) | Delivery migration `e1f2a3b4c5d1`; codes `delivery.knowledge.read` / `.write` / `.manage` need an Identity restart |
| H2 (SK1–SK2) | Done 2026-12-17; not browser-tested | `FBOS_FTML` (backend `d0a8b45` Management, `e1b7ec9` People; frontend `4cced76`, `aaf32e2`) | `/people/skills` and the employee Skills tab; skills a job needs on job descriptions, gaps, needs from gaps |

## 12. Branch `FBOS_FTML` (both repos, 2026-12-16)

All the work above is on one branch, `FBOS_FTML`, in both `fbos_services` and `fbos_frontend` (made from
`feat/dashboards`, which already held all of `feat/kpis` and `main`; nothing pushed). Checked on 2026-12-16
that every commit named in this file is in it, and that each built item's code is there:

| Item | In `FBOS_FTML` (backend) | In `FBOS_FTML` (website) |
|---|---|---|
| K1–K6, K8 | no backend change (Management already had it) | `ef289e0`: `/kpis` (`Kpis.jsx`, `KpiLibrary`, `KpiTargets`, `KpiActuals`, `kpis.js`), goal edit and KPIs in Planning |
| K7 | `a0b65b4`: `GET /scorecard?unit_id=` | `ef289e0`: Scorecard "For" filter |
| AP1, AP3, AP4 | `03211a7` (People appraisals, migration `j5d6e7f8a9b2`, Identity codes `people.appraisal.read` / `.manage`), `229df8c` (department summary) | `cba6b1c` |
| AP2 | `82d39e0`: Management `GET /internal/kpi-targets`; People's `management_client.py` | — |
| AP5 | `229df8c`: `POST /appraisals/{id}/salary-revision`, `/bonus` | `cba6b1c` |
| AP6 | — | `cba6b1c`: `/people/my-appraisal`, `/people/appraisals`, `/people/appraisals/:id` |
| P3 | `3d9e3b3`: `GET /tasks/time-limits/summary`, `include_sub_units` on `/tasks/performance` | `50f1f25`: Department dashboard, Workload and Time limits tabs |
| P4 | `e783b76` (plan only) | `e42202d`: KPIs tab (`DepartmentKpis.jsx`) |
| P5 | `02822ce`: Delivery `?departments=true`, gateway `GET /screens/departments` | `30cfa79`: `/ceo?tab=departments` |
| H1 training | `647183f`, `ea8feeb`, `f52daec` (migration `k6e7f8a9b0c3`) | `8cb8734` |
| H2 skills | `d0a8b45` (Management), `e1b7ec9` (People) | `4cced76`, `aaf32e2` |
| P1 SOPs | `457a1a9` (Insight, migration `a2b3c4d5e6f7`) | `4c1ed14` |
| C1 knowledge base | `325113f`, `b2b5240` (Delivery, migration `e1f2a3b4c5d1`) | `0ded95c` |
| This plan | `7434971`, then each step's commit | `0a412a1` (CLAUDE.md points here) |

Not built, so not in the branch: K9 (decided B: no personal goals), K10, K5's CSV import and automatic
sources, and sections 3–8 except H1, H2, P1, P3–P5 and C1 (built 2026-12-16 and 2026-12-17).

**Deploy order from this branch:** Identity (restarted for the appraisal codes on 2026-12-16; restart again for
the training and `delivery.knowledge.*` codes), Management, People, Insight, Delivery, then the gateway, then the website.
Migrations: People `j5d6e7f8a9b2` (its tables already exist in the shared database), then `k6e7f8a9b0c3` (training);
Insight `a2b3c4d5e6f7` (SOPs); Delivery `e1f2a3b4c5d1` (knowledge base).

