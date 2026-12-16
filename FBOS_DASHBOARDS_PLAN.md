# FBOS dashboards P3–P5: department workload and time limits, department KPIs, executive view

Written 2026-12-16 for the builder (Antigravity); Claude reviews each part when it is done.
Source items: `FBOS_FTEML_GAPS.md` section 4 (P3 = tracker F9, P4 = F10, P5 = F11) and
`FBOS_OPEN_ITEMS.md` section 5. Manual: FTEML Book 5 chapter 20 ("Department Dashboard: Department Objectives,
Resource Utilisation, Productivity, Budget Status, SLA Compliance"; "Executive Dashboard: Enterprise Performance,
Revenue, Profitability, Strategic KPIs, Risk Indicators, Growth Metrics") and Book 15 chapter 11 (CEO dashboard,
enterprise scorecard).

Status words: **Not started**, **Built** (waiting for review), **Reviewed** (fixed and accepted), **Waiting on a decision**.

---

## 0. Rules for the builder (read first)

1. **Branches.** Both repos: a new branch `feat/dashboards` cut from `feat/kpis` (P4 and P5 need the KPI work, which
   is not merged yet). Rebase on `main` once `feat/kpis` is merged. One PR per repo at the end, backend first.
2. **Git is manual.** Commit only when the user asks. Never push. Never add any AI attribution or co-author line to a
   commit or PR.
3. **The databases are shared with live.** Don't run migrations, seeds, backfills or scripts against them. None of
   P3–P5 needs a new table: if you find you need one, stop and write it under section 6 (open questions).
4. **Permissions.** Don't add new Identity codes without asking: Identity must be restarted to pick them up, and that
   writes to the shared DB. The plan reuses existing codes everywhere.
5. **Follow the repo rules.** `AGENTS.md` (evidence first), `fbos_frontend/CLAUDE.md` (layout, `useQuery`, `ACCESS`,
   lazy pages, `DESCRIPTIONS`, `FRIENDLY`) and the frontend-design skill for the new screens (console brand,
   `shared/components/Charts.jsx`, `DashboardGrid` rows; every chart card has a table view).
6. **Checks before you say a part is done.**
   - Backend: each touched service's tests with the repo `.venv`, e.g. `cd src/v1/03_delivery && ../../../.venv/bin/python -m pytest -q`.
     New code needs new tests (pattern: the existing `tests/test_stats*.py`, `tests/test_performance*.py`,
     gateway `tests/test_ceo_screen.py`).
   - Frontend: `cd clientadmin && npm run lint && npm run build && npm test`. Pure helpers in a no-import `.js` file
     with a `tests/*.test.mjs`.
7. **Stop at each review point** (end of P3, P4 and P5): mark the part **Built** in section 7, list what you changed
   and what you could not check, and wait for the review before the next part.

---

## 1. What exists today (checked in the code on 2026-12-16)

**Delivery (`03_delivery`)**
- `GET /tasks/stats` (`routes/tasks.py:306`, `services/stats.py`, schema `schemas/stats.py` `TaskStats`): open,
  overdue, due in 7 days, unassigned, `by_column`, `by_priority`, `people[]` (`PersonWork`), `units[]` (`UnitWork`, per
  owning team), `weekly[]`, `by_stage[]`, `previous`. It takes every list filter (`task_filters`, `routes/tasks.py:116`),
  including `owning_unit_id` + `include_sub_units=true` (a unit and all units under it, resolved with
  `resolve_scope_path`) and `origin_unit_id`. It applies the caller's visibility (`services/views.py`).
- `GET /tasks/performance` and `/tasks/performance/team-average`: on time, time taken, rework, review rating, for one
  person or one team (`owning_unit_id`; one unit only, **no** `include_sub_units`). Someone else's need
  `delivery.performance.read`. Team averages under 3 people answer `reason: 'too_few_people'`.
- `GET /work-units/stats` (`ProjectStats`): projects by status and health, late, `needs_attention`, `units[]`.
- **Time limits (the "SLA" of a task).** A task type's profile sets `response_sla_minutes` and
  `resolution_sla_minutes` per priority (`models/task_type_profile.py`). `services/task_profiles.py`
  `response_sla(task, profile, now, calendar)` and `resolution_sla(...)` return
  `{ kind, state, due_at, consumed_pct, target_minutes, paused_minutes, working_hours }` where `state` is one of
  `running`/`at_risk`/`breached` (open, from `_running_state`, `task_profiles.py:643`: at risk from `AT_RISK_PCT`, breached from 100 %), `paused`, `met` or `breached_closed` (finished).
  Workflow stages may have their own clock (`stage_sla`). `services/sla_alerts.py` runs them in the worker
  (`LEVELS` at_risk 75 %, breached 100 %, escalated 150 %), and records each level once in `sla_alerts`
  (`task_id`, `kind`, `level`, `notified`, `created_at`). With the `working_hours` setting the clocks use the team's
  calendar (`services/calendars.py` `working_calendars`). **Nothing counts them across tasks yet.**
- The task responses carry `sla` and `response_sla` (`schemas/tasks.py:376`).

**Management (`07_management`)**
- `GET /kpi-results?period_id&kpi_code&unit_id&vertical_id&user_id&status` (`routes/kpis.py:234`). `unit_id`
  matches the target's `scope_unit_id` exactly (no roll-up); targets have `scope_unit_id` and `scope_user_id`
  (`models/performance.py:83`). **Check** whether a person's target also carries their unit before relying on it.
- `GET /scorecard?period_id&unit_id` (goals of one unit, K7).
- `GET /budgets/summary?fiscal_year_id` (per scope unit), `GET /utilization?from&to&unit_id` (capacity).

**People (`10_people`)**: `GET /workers/summary` (`by_unit`, headcount, attendance today, leave),
`GET /appraisal-cycles/{id}/summary` (per unit; on `feat/kpis`).

**Gateway (`00_gateway`)**: `GET /screens/ceo` (`routes/screens.py:32`, `services/ceo_sources.py`,
`ceo_screen.py`) reads one summary per service and company in parallel, forwarding the caller's token; each section
carries `available` + `reason` (`no_access` / `unavailable` / `not_set_up`). Opening it needs
`insight.ceo_dashboard.read`; money parts need `insight.ceo_dashboard.financials`.

**Website (`fbos_frontend/clientadmin`)**
- `/team-dashboard` (`delivery/pages/TeamDashboard.jsx`, rules `delivery/teamDashboard.js`, `ACCESS.teamDashboard`):
  a unit and its sub-units, built **in the browser** from every open and done task of each unit
  (`tasksApi.allFor` per unit, lines 58–72). It is slow for big departments and shows no time limits.
- `/insights` (`insights/pages/Insights.jsx`, `insights/panels.jsx`): per branch / department / team rows from
  `/tasks/stats`, `/work-units/stats`, `/time-entries/summary`, `/budgets/summary`, `/kpi-results`,
  `/workers/summary`, rolled up in the browser with `unitTree` + `rollupByLevel` (`insights/data.js`).
- `/ceo` (`ceo/pages/CommandCenter.jsx`).
- `/kpis`, `/scorecard` (K1–K8, on `feat/kpis`).

**What is missing, in short:** time-limit counts per unit, a department page that doesn't load every task, KPI
results for a department and the people in it on one screen, and one executive row per department.

---

## 2. Decisions (recommended answers; the builder goes with these unless the user changes them)

| # | Question | Recommended |
|---|---|---|
| D-1 | New pages or extend old ones? | **Extend `/team-dashboard`** into the department dashboard (P3 + P4 as tabs) rather than add a third dashboard next to Team dashboard and Insights. P5 is a new tab on `/ceo`. |
| D-2 | What is a "department"? | Any org unit picked, with every unit under it (`include_sub_units`), as Team dashboard does today. Rows below it are its direct child units. |
| D-3 | Which clock counts for "time limit met"? | The **resolution** clock (finished in time) is the headline; the response clock (picked up in time) is a second figure. Workflow-stage clocks are left out of P3 (say so on the screen). |
| D-4 | Tasks without a time limit | Not counted in the rates; shown as "No time limit: N" so a 100 % rate over 3 tasks is not mistaken for the whole team. |
| D-5 | Period | One period picker (this month, last month, this quarter, last 90 days, custom), sent as `from` / `to` dates in the company's time zone, as `/tasks/performance` does. Open work is "now". |
| D-6 | KPI roll-up (P4) | No roll-up maths. Show the department's own targets, each child unit's own, and its people's, side by side, each with the scorecard's green/amber/red rating. Management matches units exactly; the screen says so. |
| D-7 | Who sees P5 | Only holders of `insight.ceo_dashboard.read`, like the rest of `/ceo`; budgets only with `.financials`. |

---

## 3. P3 — Department workload and time limits (F9)

### P3.1 Backend: `GET /tasks/time-limits/summary` (Delivery)

- **Route:** `routes/tasks.py`, `dependencies=[CAN_READ]`, takes `Filters` (so `owning_unit_id`, `include_sub_units`,
  `task_type`, `priority`, `origin_unit_id` and the caller's visibility work exactly as on `/tasks/stats`), plus
  `from` / `to` dates (at most 366 days apart, as `/tasks/performance`; `VALIDATION_ERROR` otherwise).
  Declare it **before** `/tasks/{task_id}` so the path isn't read as an id.
- **Service:** new `services/time_limit_stats.py`. Load the open tasks plus the tasks finished (`completed_at`) in the
  period that match the filters, load their profiles once (`load_profiles`), and the calendars once per organization
  if `working_hours` is on (as `sla_alerts.check_time_limits` does, read **before** any transaction work). Run
  `response_sla` / `resolution_sla` per task. Cap the scan (e.g. 5000 tasks, oldest open first) and answer
  `truncated: true` when the cap is hit.
- **Response** (new schema in `schemas/stats.py`):
  ```
  TimeLimitSummary {
    as_of: datetime, from: date, to: date, truncated: bool, working_hours: bool,
    resolution: ClockCounts, response: ClockCounts,
    units: [ { unit_id | null, resolution: ClockCounts, response: ClockCounts } ],   // per owning team, worst first
    task_types: [ { task_type_id, code, name, resolution: ClockCounts } ],          // worst first
    breached_open: [ { id, code, title, owning_unit_id, assignee_user_id, due_at, consumed_pct } ]  // top 20, most over first
  }
  ClockCounts {
    open_running, open_at_risk, open_breached, open_paused,       // open now (state running / at_risk / breached / paused)
    met, missed,                                                  // finished in the period (state met / breached_closed)
    met_pct | null,                                               // met / (met + missed); null when none
    no_limit                                                      // tasks in scope whose type sets no clock
  }
  ```
- **Tests** (`tests/test_time_limit_stats.py`): states counted per clock; a finished task outside the period left out;
  `include_sub_units`; a caller with own-records-only sees only theirs; no-limit tasks counted apart; `met_pct` null
  with nothing finished; cap → `truncated`; with `working_hours` on, a calendar is used (fake it as the existing
  SLA tests do).

### P3.2 Backend: team performance over sub-units

`/tasks/performance` takes one team only. Add `include_sub_units: bool = false` (used only with `owning_unit_id`),
resolved with the same `resolve_scope_path`. Keep the default behaviour unchanged; test both. The team average
(`/team-average`) stays as it is.

### P3.3 Website: the department dashboard (Team dashboard, tab "Workload")

- Rename the page **Department dashboard** in `navigation.jsx` (label, `DESCRIPTIONS`); keep the route
  `/team-dashboard` and `ACCESS.teamDashboard`. Tabs in `?tab=`: `workload` (default), `time-limits`, `kpis` (P4).
- **Workload** reads `tasksApi.stats(orgId, weeks, { unitId, includeSubUnits: true, doneDays })` (it already takes these) instead
  of loading every task: open by column, overdue, unassigned, per person (`people[]`, with their task in progress),
  per child unit (`units[]`, grouped up to the direct children of the picked unit with the unit tree), weekly
  created vs done. Performance from `tasksApi.performance(..., { owning_unit_id, include_sub_units: true, from, to })`.
  Keep `TeamDrawer` working: it may still load one person's or one unit's tasks when opened.
- Remove the per-unit `allFor` loops from `TeamDashboard.jsx` once the stats replace them, and the helpers in
  `teamDashboard.js` nothing uses any more (check every importer first with grep).

### P3.4 Website: tab "Time limits"

- From `GET /tasks/time-limits/summary` (`tasksApi.timeLimits` in `delivery/api.js`, with `{ signal }`).
- Headline: "Finished in time" `met_pct` for resolution, and for response, each with met / missed counts and
  "No time limit: N". Open now: in time / at risk / over the limit / paused as a `SegmentedBar`.
- Tables: per child unit, per kind of work (task type), and "Over the limit now" (links to `/tasks/:id`).
- `truncated` → a note that only the oldest 5000 were counted. `working_hours` → "Counted in working hours".
- An empty department (no task has a time limit) says how to set one (Task types page) instead of 0 %.
- Rules in `delivery/departmentDashboard.js` (no imports) with `tests/department_dashboard.test.mjs`.

**Review point P3.**

---

## 4. P4 — Department KPIs (F10)

Website only, from endpoints that exist (no backend change expected; if one is needed, stop and ask).

- Tab **KPIs** on the department dashboard, behind `ACCESS.kpiResults` (the tab is hidden without it).
- A KPI period picker (the planning periods list, `periods` in `management/api.js`; the one covering today first).
- **The department's own:** `kpisApi.results(orgId, { period_id, unit_id })` and its goals
  (`/scorecard?period_id&unit_id`), with the scorecard's thresholds (green from 90 %, amber from 70 %; use the same
  helper as Scorecard, don't copy the numbers).
- **Each direct child unit:** one row per unit: number of KPIs, average achievement, how many green / amber / red;
  open a unit to see its results. One request per child unit; run them through `useQuery` keys per unit so they
  cache.
- **Its people:** results for each person in the department (`user_id`), if Management can be asked by unit for
  person targets (check D-6's note in section 1); otherwise list the people from the unit's members and ask
  per person only when one is opened. Say in section 7 which way you went and why.
- **Department objectives** (Book 5): the unit's goals with their progress, from the scorecard.
- **Budget status** (Book 5): `GET /budgets/summary` for the unit (only with `ACCESS.budgets`; hidden otherwise).
- **Resource utilisation** (Book 5): `GET /utilization?from&to&unit_id` (only with `ACCESS.capacity`).
- Each card that can't be read says why ("You can't see budgets", "Not available just now"), never 0.
- Rules (grouping, ratings, the "no targets yet" case) in `management/departmentKpis.js` + test.

**Review point P4.**

---

## 5. P5 — Executive consolidated view (F11)

### P5.1 Backend: Delivery summary per department

The gateway reads company-wide summaries (`DELIVERY_PATH = /api/delivery/v1/summaries/delivery`,
`delivery.summary.read`; route `03_delivery/routes/summaries.py`, which also has `/internal/summaries/delivery`: change both through the one service function). Add to that summary's response an optional `departments` list, one row per **top-level
department** (units of type `department` with no department above them; read the unit tree from Identity as
Delivery already does for scopes): open, overdue, finished in the period, resolution `met_pct`, open over the limit.
Reuse P3.1's service. Keep every existing field; tests in the summary's existing test file.

### P5.2 Backend: gateway screen `GET /screens/departments?from&to`

- `routes/screens.py`, same guard as `/screens/ceo` (`insight.ceo_dashboard.read`), same company set (a client admin
  gets every active company of the client).
- Reads in parallel, forwarding the caller's token (`ceo_sources.py` pattern, `SourceResult`):
  Delivery summary (`departments`), Management `/kpi-results` per department unit for the period covering `to`, and
  `/budgets/summary` only with `.financials`, People `/workers/summary` (`by_unit`: headcount).
- **Response:** `{ period, organizations, departments: [ { organization_id, unit_id, name, headcount, open_tasks,
  overdue, finished, time_limit_met_pct, kpi_average_pct, kpis_red, budget_spent_pct | null } ], sources: { delivery,
  management, people, budget: { available, reason } } }`. A source that fails greys out its columns only.
- Tests in `tests/test_departments_screen.py` with the existing fakes (`conftest.py`): all ok; one source 403; one
  timeout; financials off hides budget.

### P5.3 Website: `/ceo` tab "Departments"

- A tab on the Command Center (it has none today: add `?tab=overview|departments`, overview the default and
  unchanged). One table row per department, sortable, worst first by default (most overdue + lowest time-limit
  rate); a department name opens `/team-dashboard?unit=<id>` (make the dashboard read `?unit=`).
- Columns the caller can't see say why in the header tooltip and show "—".
- The Book 15 enterprise scorecard (P6) is **not** part of this; leave it for later.

**Review point P5.**

---

## 6. Open questions (the builder adds here; don't guess)

- (none yet)

---

## 7. Progress

| Step | Status | Branch / commit | Notes for the reviewer |
|---|---|---|---|
| P3.1 time-limit summary | Reviewed | `feat/dashboards` | `GET /tasks/time-limits/summary` + `services/time_limit_stats.py` + `tests/test_time_limit_stats.py` |
| P3.2 performance over sub-units | Reviewed | `feat/dashboards` | `include_sub_units` on `GET /tasks/performance` + tests in `tests/test_performance.py` |
| P3.3 workload tab | Reviewed | `feat/dashboards` (frontend) | `Department dashboard` + `?unit=`/`?tab=` + period picker + stats-driven Workload tab + `TeamDrawer` on-demand query |
| P3.4 time limits tab | Reviewed | `feat/dashboards` (frontend) | `DepartmentTimeLimits.jsx` + `departmentDashboard.js` + `tests/department_dashboard.test.mjs` |
| P4 department KPIs | Reviewed | `feat/dashboards` (frontend) | `DepartmentKpis.jsx` + `management/departmentKpis.js` + `tests/department_kpis.test.mjs`; people list from `teamApi.members` and fetch `kpisApi.results(period_id, user_id)` on row open because Management sets person targets with `scope_user_id` only (`scope_unit_id` null) and `/kpi-results?unit_id=` filters `scope_key` by `u<unit_id>`. |
| P5.1 delivery departments | Reviewed | `feat/dashboards` | |
| P5.2 departments screen | Reviewed | `feat/dashboards` | |
| P5.3 CEO departments tab | Reviewed | `feat/dashboards` (frontend) | |

**Review of P3 (Claude, 2026-12-16).** Checked: Delivery tests (702 pass), website lint, build and Node
tests (470 pass). Not checked in a browser (the databases are shared with live). Fixed in the review:
- **Response clock counted outside the period.** An open task picked up months ago counted as a "met" response
  in every period. Now a response counts as met or missed only when it happened in the period. If it happened
  earlier, the task is left out of the response clock (it is not counted under "no time limit" either).
  `task_profiles.responded_at_of` is now the one place that says when a task was picked up (`response_sla`
  uses it too). New test `test_response_counts_in_the_period_it_happened`.
- **"Completed" on the Workload tab.** `/tasks/stats` counts work done in the last N days up to now. The page
  sent the length of the period as N, so "Last month" and a past custom range counted the wrong days, and a
  366-day range got a 422 (`done_within_days` takes at most 365). `periodRange` now gives `doneDays` (the
  first day of the period up to today, at most 365) and `endsToday`. When the period ended before today, the
  card says "<first day> to today". Tests updated.
- Left as it is: the dates are the browser's local days, read as UTC days by Delivery, as `/tasks/performance`
  already does (D-5 says the company's time zone: not exact for a company far from UTC). Recent activity is
  for the picked unit only (`/tasks/activity` has no `include_sub_units`). (Correction at the P4 review: the
  "Members" card does count the units under it; Identity's `GET /users?unit_id=` includes sub-units.)

**Review of P4 (Claude, 2026-12-16).** Checked against Management's schemas (`KpiResultResponse`,
`ScorecardGoal`, `BudgetSummaryResponse`, `UtilizationResponse`): the fields the page reads all exist.
Website lint, build and Node tests (476) pass; not checked in a browser. The builder's choice for people
(list them from Identity's unit members, ask `/kpi-results?user_id=` only when a person is opened) stands:
the Targets screen files a person's target with `scope_user_id` only. Fixed in the review:
- **A person's target could show as the department's own.** Management's `unit_id` filter is "the scope
  names this unit" (`scope_key` contains `u<id>`), not "the scope is this unit", so a target for one person
  filed under the unit (possible through the API) came back in the department's and the child units' rows.
  `ownUnitResults` keeps only results whose scope has the unit and no person. Test added.
- **Budgets in two currencies were added up.** The Budget status card now shows "—" with "Budgets in more
  than one currency: see the table" instead of one sum; the table keeps each budget in its own currency.
- `fbos_frontend/CLAUDE.md` has a "Department dashboard" section, including the two-way import between
  `delivery` and `management` (no cycle).
- Left as it is: the child-unit rows read "Loading…" as text while their request runs (one row each, a
  skeleton per row would be noisier); a unit+vertical target counts as the unit's own.

**Review of P5 (Claude, 2026-12-16).** Checked: Delivery tests (705 pass), gateway tests (80 pass), website lint,
build and Node tests (483 pass). Identity's `/internal/org-units` does return `unit_type`. Not checked in a
browser. Fixed in the review:
- **Departments only when asked.** Every Delivery summary call (the CEO screen on each load, Insight's nightly
  snapshots) had started scanning up to 5000 tasks with their time-limit clocks and asking Identity for units.
  Now only `?departments=true` does (both the public and the internal route), and only the departments screen
  sends it.
- **Long periods broke the whole summary.** The department rows used the time-limit summary's period check (at
  most 366 days) while the summary takes three years, so a long CEO period answered 422. The rows now build
  their own window. Test added.
- **Counts cut off by the scan's cap.** Open, overdue and finished came from the 5000-task scan (open first),
  so in a big company finished work was the first to drop out. They are now exact SQL counts per owning team.
  Only the time-limit rate and "open over the limit" use the scan; `departments_truncated` (Delivery) and
  `time_limits_truncated` (gateway) say when it was capped, and the tab says so. Test added.
- **A person's KPI target counted for the department** (same as P4: Management's `unit_id` filter matches any
  scope naming the unit). The gateway keeps only results whose scope is the unit with no person. Test fake
  updated to carry `scope`.
- **Budget % across currencies.** A department with budgets in two currencies now gets no budget % instead of
  a sum of both. The budget summary is read for the fiscal year the period ends in (Management's default is
  today's year). Tests added.
- **Website:** the KPI average used its own 60/80 levels; it now uses the Scorecard's (`DEFAULT_GREEN` /
  `DEFAULT_AMBER` from `management/kpis.js`). A department of another company (client admin) is not a link,
  because the department dashboard shows the company picked in the top bar; its tooltip says to switch.
- Left as it is: departments with no tasks come only from Identity's unit list, read with the caller's token
  (without `identity.org_unit.read` only departments with tasks show). Time-limit % per cell is coloured at
  70/90 with no icon.

**Deploy order when merged:** Delivery, then the gateway, then the website. No migrations, no new permission codes.
