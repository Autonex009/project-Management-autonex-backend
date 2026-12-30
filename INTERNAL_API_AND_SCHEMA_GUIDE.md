# Internal API, Database Schema & Data Snapshot Guide

> **Scope:** Reference documentation for the internal team to understand all read-only (`GET`) APIs, the full PostgreSQL/SQLAlchemy schema (models + Alembic migrations), and sanitized real data snapshots so they can generate realistic dummy data.

---

## 1. All `GET` APIs

Total `GET` endpoints discovered: **164**

- **Auth:** Most `/api/*` endpoints require `Authorization: Bearer <jwt>` (obtained via `POST /api/auth/login`).
- **OpenAPI Spec:** When the server is running, `/openapi.json` and `/docs` expose full request/response schemas.

### `System (app/main.py)`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/health` | `public` | Liveness probe (DB-free) |

### `app/api/allocations.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/allocations/page` | `get_current_user` | Senior Principal Optimized Allocations Page: |
| `GET` | `/api/allocations/project/{project_id}/row` | `get_current_user` | Surgical single-row endpoint for Cache Surgery (~15ms). |
| `GET` | `/api/allocations/project/{project_id}/detail` | `get_current_user` | Full per-employee allocation list for ONE project. Fetched on demand |
| `GET` | `/api/allocations/employee-projects` | `get_current_user` | employee_id -> [{project_id, project_name, hours}] for every active |
| `GET` | `/api/allocations/slim` | `get_current_user` | Ultra-lightweight endpoint for popovers and UI counting. |
| `GET` | `/api/allocations` | `require_role('admin', 'pm'` | Get all allocations with enriched data (optimized to avoid N+1 queries). |
| `GET` | `/api/allocations/employee-status` | `require_role('admin', 'pm'` | Get allocation status for all employees, grouped by status. |
| `GET` | `/api/allocations/by-project/{project_id}` | `require_role('admin', 'pm'` | Get all allocations for a specific project. |
| `GET` | `/api/allocations/by-employee/{employee_id}` | `get_current_user` | Get all allocations for a specific employee. |

### `app/api/analytics.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/analytics/pm/{pm_id}/team-summary` | `require_role('admin', 'pm', 'hr'` | Returns a slimmed-down list of employees allocated to any project managed by this PM. |
| `GET` | `/api/analytics/dashboard-kpis` | `require_role('admin', 'pm', 'hr'` |  |
| `GET` | `/api/analytics/project/{sub_project_id}` | `require_role('admin', 'pm', 'hr'` |  |
| `GET` | `/api/analytics/summary` | `require_role('admin', 'pm', 'hr'` |  |
| `GET` | `/api/analytics/autonex/project/{sub_project_id}` | `require_role('admin', 'pm', 'hr'` | 6 Autonex-only KPIs + daily time graph for one project, over the given range. |
| `GET` | `/api/analytics/autonex/kpis` | `require_role('admin', 'pm', 'hr'` | 6 Autonex-only KPIs + daily time graph across ALL mapped projects, over the range. |
| `GET` | `/api/analytics/autonex/overview` | `require_role('admin', 'pm', 'hr'` | Dashboard: most active Autonex user and most active project (by time), this month. |
| `GET` | `/api/analytics/me/encord-activity` | `check route params` | The signed-in user's OWN Encord platform hours per day (last `days` days or date range). |
| `GET` | `/api/analytics/leaderboard` | `check route params` | Admin leaderboard: rank Autonex team members by platform hours over preset windows or custom dates. |
| `GET` | `/api/analytics/my-ranks` | `check route params` | Ultra-lightweight endpoint returning only the logged-in user's daily, weekly, and monthly ranks. |

### `app/api/assessments.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/assessments` | `check route params` | Admin/HR only: Lists assessment blueprints; the heavy test_config is opt-in via include_config. |
| `GET` | `/api/assessments/my/enrollments` | `check route params` | Candidate endpoint: Lists all assessments assigned to the current employee (answer keys & flags stripped). |
| `GET` | `/api/assessments/scorecards` | `check route params` | Evaluator endpoint: Lists scorecards & proctoring summaries. |
| `GET` | `/api/assessments/admin/enrollments` | `check route params` | Scoped Progress & Logs register (paginated + summary KPIs). |
| `GET` | `/api/assessments/admin/enrollments/{enrollment_id}/row` | `check route params` | Surgical Cache-Surgery row refresh endpoint for a single enrollment. |
| `GET` | `/api/assessments/admin/filters` | `check route params` | Lightweight filter dropdown data for the evaluator register, limited to the assessments and |
| `GET` | `/api/assessments/{assessment_id}/scorecards` | `check route params` | Scoped evaluator endpoint returning scorecards for a specific assessment. |
| `GET` | `/api/assessments/{assessment_id}` | `check route params` | Admin/HR only: Returns complete blueprint including answers, category pools, and explanations. |
| `GET` | `/api/assessments/{assessment_id}/overview` | `check route params` | Assessment overview without questions or answer keys. |
| `GET` | `/api/assessments/attempts/{attempt_id}/recording/local` | `check route params` | Scoped evaluator local dev storage playback fallback. |
| `GET` | `/api/assessments/results/{attempt_id}/recording/play-url` | `check route params` | Scoped Evaluator only: Returns signed playback URL if recording is ready and not expired/purged. |
| `GET` | `/api/assessments/results/{attempt_id}/logs` | `check route params` | Scoped Evaluator only: Returns chronological proctoring events for an attempt. |
| `GET` | `/api/assessments/enrollments/{enrollment_id}/scorecard` | `check route params` | Scorecard view: |

### `app/api/assignments.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/assignments` | `check route params` | Admin/HR only: Lists assignments with completion analytics, excluding cancelled/archived/inactive. |

### `app/api/audit_logs.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/audit-logs` | `check route params` | Paginated, filtered listing — newest first. |
| `GET` | `/api/audit-logs/stats` | `check route params` | Headline counts for the dashboard cards. |
| `GET` | `/api/audit-logs/filters` | `check route params` | Distinct values for the filter controls, so the UI offers only real options. |
| `GET` | `/api/audit-logs/entity/{entity_type}/{entity_id}` | `check route params` | Full timeline for one record — oldest first, so it reads as a story. |

### `app/api/auth.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/auth/me` | `check route params` | Return the currently authenticated user profile. |
| `GET` | `/api/auth/verify` | `check route params` | Quick check: is the bearer token still valid? |

### `app/api/badges.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/badges/catalog` | `get_current_user` |  |
| `GET` | `/api/employee-badges/by-employee/{employee_id}` | `get_current_user` |  |
| `GET` | `/api/employee-badge-logs` | `get_current_user` |  |

### `app/api/chat.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/chat/history/{conversation_id}` | `check route params` | Retrieve messages for a conversation. |
| `GET` | `/api/chat/conversations` | `check route params` | List all conversations for the current user. |

### `app/api/checkins.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/checkins/pulse/overview` | `get_current_user` |  |
| `GET` | `/api/checkins/pulse/timing` | `get_current_user` |  |
| `GET` | `/api/checkins/pulse/attention` | `get_current_user` |  |
| `GET` | `/api/checkins/today` | `get_current_user` |  |
| `GET` | `/api/checkins/my-month` | `get_current_user` | The caller's own check-in dates for one month (`month_year=YYYY-MM`) |
| `GET` | `/api/checkins/team-today` | `get_current_user` |  |
| `GET` | `/api/checkins/admin/paginated` | `get_current_user` |  |
| `GET` | `/api/checkins/team/matrix` | `get_current_user` |  |
| `GET` | `/api/checkins/admin/matrix` | `get_current_user` |  |
| `GET` | `/api/checkins/admin/sentiment-analytics` | `get_current_user` | Detailed Mood/Sentiment analytics for Admin and PM across Daily, Weekly, and Monthly views, |

### `app/api/clusters.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/clusters` | `check route params` | Admin/HR only: Lists clusters with active member counts and active assignment counts. |
| `GET` | `/api/clusters/member-picker-options` | `check route params` | Single pooled endpoint returning lightweight employee metadata + active DailySheet rosters |
| `GET` | `/api/clusters/{cluster_id}` | `check route params` | Admin/HR only: Retrieves single cluster details. |
| `GET` | `/api/clusters/{cluster_id}/members` | `check route params` | Admin/HR only: Lists current roster members of a cluster. |

### `app/api/company_settings.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/company-settings/canteen-menu` | `get_current_user` | Fetch current daily canteen lunch menu using Dual-Tier L1 (RAM) + L2 (Redis Global) cache. |
| `GET` | `/api/company-settings/my-ip` | `require_role('admin'` | Return the admin's detected public IP for one-click whitelisting. |
| `GET` | `/api/company-settings` | `require_role('admin'` | Return all company settings. |
| `GET` | `/api/company-settings/{key}` | `require_role('admin'` | Return a single setting by its key. |

### `app/api/employee_documents.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/employees/documents/local/{file_path:path}` | `` | Serve a document from the local disk when Supabase is not configured. |
| `GET` | `/api/employees/{employee_id}/documents` | `require_role('hr', 'admin'` | List all documents for an employee (active versions only by default). |
| `GET` | `/api/employees/{employee_id}/documents/{doc_id}/download` | `require_role('hr', 'admin'` | Return a time-limited signed URL to download a document. |
| `GET` | `/api/employees/{employee_id}/documents/summary` | `require_role('hr', 'admin'` | Return a compact completeness summary for the employee (for the table badge). |
| `GET` | `/api/employees/{employee_id}/documents/{doc_type}/history` | `require_role('hr', 'admin'` | Return all versions (active and inactive) of a single doc type for an employee. |

### `app/api/employee_notes.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/employee-notes` | `get_current_user` |  |
| `GET` | `/api/employee-notes/by-employee/{employee_id}` | `get_current_user` |  |
| `GET` | `/api/employee-notes/{note_id}` | `get_current_user` |  |

### `app/api/employees.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/employees/slim` | `get_current_user` | Ultra-lightweight endpoint for dropdowns. |
| `GET` | `/api/employees/{employee_id}/active-projects` | `get_current_user` | Fetches the active projects a specific employee (Team Lead or PM) leads or manages. |
| `GET` | `/api/employees` | `require_role('admin', 'pm', 'team_lead'` |  |
| `GET` | `/api/employees/paginated` | `require_role('admin', 'pm'` |  |
| `GET` | `/api/employees/{employee_id}/list-page` | `require_role('admin', 'pm'` | Page of the unfiltered list a person is on |
| `GET` | `/api/employees/status/active` | `require_role('admin', 'pm'` |  |
| `GET` | `/api/employees/status/inactive` | `require_role('admin', 'pm'` |  |
| `GET` | `/api/employees/status/idle` | `require_role('admin', 'pm'` |  |
| `GET` | `/api/employees/stats` | `require_role('admin', 'pm'` |  |
| `GET` | `/api/employees/team-kpi` | `require_role('pm', 'team_lead'` |  |
| `GET` | `/api/employees/team-data` | `require_role('pm', 'team_lead'` |  |
| `GET` | `/api/employees/{employee_id}` | `get_current_user` |  |
| `GET` | `/api/employees/{employee_id}/availability` | `require_role('admin', 'pm'` |  |
| `GET` | `/api/employees/{employee_id}/slack-link` | `require_role('admin', 'pm'` | Return a browser deep-link that opens a Slack DM with the employee. |
| `GET` | `/api/employees/{employee_id}/encord-sync/status/{job_id}` | `get_current_user` |  |
| `GET` | `/api/employees/{employee_id}/encord-sync-logs` | `get_current_user` |  |

### `app/api/encord_sync.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/encord/preview` | `require_role('admin'` | Read-only: which projects would be synced and the default window. No Encord call. |
| `GET` | `/api/encord/sync/status/{job_id}` | `require_role('admin'` | Check the status of a background ARQ job. |

### `app/api/guidelines.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/guidelines/page` | `get_current_user` | Server-side paginated, joined, and searched Guidelines listing. |
| `GET` | `/api/guidelines/for-me` | `get_current_user` | Guidelines for projects the logged-in employee is allocated to. |
| `GET` | `/api/guidelines` | `get_current_user` |  |
| `GET` | `/api/guidelines/{guideline_id}` | `get_current_user` |  |

### `app/api/hiring_sync.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/hiring/preview` | `require_role('admin'` | Show which hired candidates would be imported — no DB writes. |

### `app/api/internships.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/internships` | `require_role('admin', 'pm'` | Active interns with end date, state and open decision. PMs and leads get their own interns only. |
| `GET` | `/api/internships/summary` | `require_role('admin', 'pm'` | Counts for the tabs and cards of the Internships page. |
| `GET` | `/api/internships/export` | `require_role('admin', 'pm'` | The same list as an Excel file. |
| `GET` | `/api/internships/reminders` | `require_role('admin', 'hr'` | When, to whom and how internship reminders are sent. |

### `app/api/leaves.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/leaves/today-ids` | `get_current_user` | Ultra-lightweight endpoint returning only employee IDs on leave today. |
| `GET` | `/api/leaves/balances` | `get_current_user` | Get authoritative leave quota, used, and remaining balances for an employee. |
| `GET` | `/api/leaves/team-summary` | `get_current_user` | Returns only upcoming/active leaves for a specific PM's team members. |
| `GET` | `/api/leaves` | `get_current_user` | Get all leaves, optionally filtered by employee_id, start_date, or end_date |
| `GET` | `/api/leaves/calendar` | `get_current_user` | Returns all leaves and WFH requests for a given month with privacy controls: |
| `GET` | `/api/leaves/page` | `get_current_user` | Paginated leaves list with the same filters the frontend currently applies |
| `GET` | `/api/leaves/kpi` | `get_current_user` | Aggregate KPIs used by the dashboard / Employee KPI panel. |
| `GET` | `/api/leaves/{leave_id}` | `get_current_user` |  |

### `app/api/notifications.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/notifications/unread-summary` | `get_current_user` | Return the unread count and the 5 most recent notifications for the bell dropdown. |
| `GET` | `/api/notifications` | `get_current_user` | Return the caller's own 50 most recent notifications. |

### `app/api/onboarding.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/onboarding/modules` | `get_current_user` | Get all onboarding modules sorted by order. Quiz answers are never included in the list. |
| `GET` | `/api/onboarding/modules/quiz-sample-excel` | `get_current_user` | Generate and return a sample Excel template for quiz import. |
| `GET` | `/api/onboarding/modules/{module_id}` | `get_current_user` | Retrieve a single module with its sections, documents, and questions. |
| `GET` | `/api/onboarding/progress/{user_id}` | `get_current_user` | Retrieve all completed sections for a candidate. |
| `GET` | `/api/onboarding/candidates/{user_id}/dashboard` | `get_current_user` | Retrieve full onboarding progress metrics for a candidate. |
| `GET` | `/api/onboarding/analytics/dashboard` | `get_current_user` | Retrieve high-level onboarding KPIs and recent registrations. |
| `GET` | `/api/onboarding/analytics/full` | `get_current_user` | Retrieve full analytics data distributions and weekly metrics. |
| `GET` | `/api/onboarding/reports` | `get_current_user` | Retrieve full detailed reports on candidate onboarding progress. |
| `GET` | `/api/onboarding/newly-onboarded` | `get_current_user` | Annotation employees who have never worked on a project, with their onboarding progress. `include_idle=true` adds people whose projects have ended. |
| `GET` | `/api/onboarding/reports/export` | `get_current_user` | Export onboarding progress report as a CSV file download. |
| `GET` | `/api/onboarding/mentors/{mentor_id}/mentees` | `get_current_user` | Retrieve all candidate employees assigned to a PM (mentor) as mentees or allocated to their annotation projects. |

### `app/api/onboarding_pipeline.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/onboarding/pipeline` | `get_current_user` | Returns the live pipeline roster for the dashboard. |
| `GET` | `/api/onboarding/pipeline/my-status` | `get_current_user` | Candidate checks if they have a pending confirmation. |
| `GET` | `/api/onboarding/pipeline/my-mentees` | `get_current_user` | TL/Buddy fetches candidates currently assigned to them in the pipeline. |

### `app/api/parent_projects.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/projects` | `get_current_user` | Get all parent projects with sub-project counts (optimized). |
| `GET` | `/api/projects/{parent_project_id}` | `get_current_user` | Get a parent project with its sub-projects. |
| `GET` | `/api/projects/{parent_project_id}/context` | `require_role('admin', 'pm'` | Get context for inheriting into a new sub-project. |
| `GET` | `/api/projects/{parent_project_id}/clone-suggestions` | `require_role('admin', 'pm'` | Get allocation suggestions from the most recent sibling project (optimized). |

### `app/api/payroll.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/payroll/preview` | `require_role('admin', require_payroll_passcode` | Compute salary for the month from the `salary` table (the Pay tab), for every |
| `GET` | `/api/payroll/runs` | `require_role('admin', require_payroll_passcode` | List all historical payroll runs. |
| `GET` | `/api/payroll/saved` | `require_role('admin', require_payroll_passcode` | Retrieve a saved/finalized payroll run with full calculations. |
| `GET` | `/api/payroll/export.csv` | `require_role('admin', require_payroll_passcode` | Download the payroll summary as a CSV file. |
| `GET` | `/api/payroll/salaries` | `require_role('admin', require_payroll_passcode` | List active employees with their ground-truth monthly base salary. |
| `GET` | `/api/payroll/salary-records` | `require_role('admin', require_payroll_passcode` | List every active employee, matched to their salary row where one exists. |

### `app/api/perf_evals.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/perf-evals` | `get_current_user` |  |
| `GET` | `/api/perf-evals/admin-kpi` | `get_current_user` |  |
| `GET` | `/api/perf-evals/dashboard` | `get_current_user` | Pre-scoped, pre-aggregated data for the Performance Reviews page. |

### `app/api/performance_reviews.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/performance-reviews` | `require_role('admin', 'pm'` |  |
| `GET` | `/api/performance-reviews/{review_id}` | `require_role('admin', 'pm'` |  |

### `app/api/projects.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/sub-projects/my-projects` | `get_current_user` | Employee Portal 'My Projects' endpoint. |
| `GET` | `/api/sub-projects/dropdown` | `get_current_user` | Ultra-fast (~10ms) column-only project list for modal dropdowns. |
| `GET` | `/api/sub-projects` | `get_current_user` |  |
| `GET` | `/api/sub-projects/paginated` | `get_current_user` |  |
| `GET` | `/api/sub-projects/kpi` | `get_current_user` |  |
| `GET` | `/api/sub-projects/{project_id}` | `get_current_user` |  |

### `app/api/recommendations.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/recommendations/project/{project_id}` | `require_role('admin', 'pm'` | Get detailed capacity analysis and recommendations for a specific project. |
| `GET` | `/api/recommendations/dashboard` | `require_role('admin', 'pm'` | Get capacity overview for all active projects. |
| `GET` | `/api/recommendations/project/{project_id}/timeline` | `require_role('admin', 'pm'` | Get detailed timeline analysis for a project. |

### `app/api/referrals.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/referrals` | `check route params` | Admin: all referrals (optionally filtered). |
| `GET` | `/api/referrals/{referral_id}` | `check route params` |  |
| `GET` | `/api/external/referrals` | `check route params` |  |

### `app/api/side_projects_api.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/side-projects` | `get_current_user` | List scope: |

### `app/api/signup_requests.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/signup-requests/verify-email/check` | `check route params` | Validate a signup link and hand back the address it proves — public. |
| `GET` | `/api/signup-requests/counts` | `require_role('admin', 'hr'` | Return pending/approved/rejected/total counts for tab badges. |
| `GET` | `/api/signup-requests` | `require_role('admin', 'hr'` | List signup requests with server-side pagination and search. |

### `app/api/skills.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/skills` | `get_current_user` | Get all skills |
| `GET` | `/api/skills/summary` | `get_current_user` | Get manpower summary by skill |

### `app/api/sub_projects.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/sub-projects-new` | `get_current_user` | List all sub-projects, optionally filtered by main project. |
| `GET` | `/api/sub-projects-new/{sub_project_id}` | `get_current_user` |  |

### `app/api/vendors.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/vendors` | `get_current_user` |  |

### `app/api/weekly_compensation.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/weekly-compensation` | `get_current_user` | List weekly compensation records for a month with eager preloading, filters, and summary aggregates. |
| `GET` | `/api/weekly-compensation/{id}` | `get_current_user` | Surgical single-row fetch for React Query Cache Surgery fallback (< 4ms). |

### `app/api/wfh.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/wfh/today-ids` | `get_current_user` | Ultra-lightweight endpoint returning only employee IDs WFH today. |
| `GET` | `/api/wfh/page` | `get_current_user` | Paginated WFH list. Same filters + privacy rules the frontend applies today. |
| `GET` | `/api/wfh` | `get_current_user` | Get WFH requests. Filter by employee_id and/or month (YYYY-MM). |

### `app/api/wifi_networks.py`

| Method | Path | Auth / Role Dependency | Summary |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/wifi-networks` | `require_role('admin'` | Return all WiFi networks. |
| `GET` | `/api/wifi-networks/{wifi_id}` | `require_role('admin'` | Return a single WiFi network by ID. |

---

## 2. Database Schema (`app/models` + Alembic Migrations)

- **SQLAlchemy Model Tables:** 54
- **Live PostgreSQL Tables:** 69
- **Current Alembic Head in DB:** `m6n7o8p9q0r1`
- **Models missing from DB:** `[]`
- **Extra/Partition Tables in DB (not in `Base.metadata`):** `admins, alembic_version, apscheduler_jobs, daily_checkins_2026_08, daily_checkins_2026_09, daily_checkins_2026_10, daily_checkins_2026_11, daily_checkins_2026_12, office_ips, onboarding_team_members, product_managers, stage_allocations, workflow_events, workflow_stages, workflows`
  *(Includes monthly partitions `daily_checkins_2026_08`..`12` created by Alembic, `apscheduler_jobs`, `alembic_version`, and legacy tables.)*

### 2.1 SQLAlchemy Table Definitions (`app/models/`)

#### `allocations` (rows: `895`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | - |
| `sub_project_id` | `INTEGER` | YES | FK -> `daily_sheets.id` |
| `total_daily_hours` | `INTEGER` | YES | - |
| `active_start_date` | `DATE` | YES | - |
| `active_end_date` | `DATE` | YES | - |
| `role_tags` | `JSON` | YES | - |
| `time_distribution` | `JSON` | YES | - |
| `override_flag` | `BOOLEAN` | YES | - |
| `override_reason` | `TEXT` | YES | - |
| `is_active` | `BOOLEAN` | NO | - |
| `deactivated_at` | `TIMESTAMP` | YES | - |
| `deactivated_reason` | `VARCHAR(50)` | YES | - |
| `weekly_hours_allocated` | `FLOAT` | YES | - |
| `weekly_tasks_allocated` | `INTEGER` | YES | - |
| `productivity_override` | `FLOAT` | YES | - |
| `effective_week` | `DATE` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `assessment_attempts` (rows: `18`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `enrollment_id` | `INTEGER` | NO | FK -> `assessment_enrollments.id` |
| `attempt_number` | `INTEGER` | NO | - |
| `assessment_version` | `INTEGER` | NO | - |
| `status` | `VARCHAR(32)` | NO | - |
| `question_snapshot` | `JSON` | NO | - |
| `started_at` | `TIMESTAMP` | NO | - |
| `expires_at` | `TIMESTAMP` | NO | - |
| `submitted_at` | `TIMESTAMP` | YES | - |
| `answers` | `JSON` | NO | - |
| `answers_seq` | `INTEGER` | NO | - |
| `score` | `NUMERIC(5, 2)` | YES | - |
| `passed` | `BOOLEAN` | YES | - |
| `camera_verified` | `BOOLEAN` | NO | - |
| `is_flagged` | `BOOLEAN` | NO | - |
| `flag_reason` | `TEXT` | YES | - |
| `result_summary` | `JSON` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `assessment_enrollments` (rows: `475`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `assignment_id` | `INTEGER` | YES | FK -> `assignments.id` |
| `assessment_id` | `INTEGER` | NO | FK -> `assessments.id` |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `status` | `VARCHAR(32)` | NO | - |
| `deadline` | `TIMESTAMP` | YES | - |
| `extra_attempts` | `INTEGER` | NO | - |
| `max_attempts_snapshot` | `INTEGER` | YES | - |
| `last_reminded_at` | `TIMESTAMP` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `assessment_logs` (rows: `184`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `attempt_id` | `INTEGER` | NO | FK -> `assessment_attempts.id` |
| `event_type` | `VARCHAR(32)` | NO | - |
| `event_time` | `TIMESTAMP` | YES | - |
| `details` | `JSON` | YES | - |

#### `assessment_recordings` (rows: `18`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `attempt_id` | `INTEGER` | NO | FK -> `assessment_attempts.id` |
| `video_storage_path` | `TEXT` | NO | - |
| `file_size_bytes` | `BIGINT` | YES | - |
| `status` | `VARCHAR(32)` | NO | - |
| `expires_at` | `TIMESTAMP` | NO | - |
| `purged_at` | `TIMESTAMP` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `assessments` (rows: `3`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `title` | `VARCHAR(255)` | NO | - |
| `description` | `TEXT` | YES | - |
| `test_type` | `VARCHAR(32)` | NO | - |
| `status` | `VARCHAR(32)` | NO | - |
| `version` | `INTEGER` | NO | - |
| `duration_minutes` | `INTEGER` | NO | - |
| `passing_score` | `NUMERIC(5, 2)` | YES | - |
| `max_attempts` | `INTEGER` | NO | - |
| `test_config` | `JSON` | NO | - |
| `proctoring_config` | `JSON` | NO | - |
| `created_by` | `INTEGER` | YES | FK -> `users.id` |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `assignments` (rows: `2`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `cluster_id` | `INTEGER` | NO | FK -> `clusters.id` |
| `assessment_id` | `INTEGER` | NO | FK -> `assessments.id` |
| `deadline` | `TIMESTAMP` | YES | - |
| `relative_due_days` | `INTEGER` | YES | - |
| `is_active` | `BOOLEAN` | NO | - |
| `created_by` | `INTEGER` | YES | FK -> `users.id` |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `audit_logs` (rows: `1854`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `actor_id` | `INTEGER` | YES | FK -> `users.id` |
| `actor_name` | `VARCHAR(255)` | YES | - |
| `actor_email` | `VARCHAR(255)` | YES | - |
| `actor_role` | `VARCHAR(30)` | YES | - |
| `action` | `VARCHAR(60)` | NO | - |
| `action_type` | `VARCHAR(20)` | NO | - |
| `category` | `VARCHAR(30)` | NO | - |
| `entity_type` | `VARCHAR(50)` | NO | - |
| `entity_id` | `INTEGER` | YES | - |
| `entity_name` | `VARCHAR(255)` | YES | - |
| `subject_employee_id` | `INTEGER` | YES | FK -> `employees.id` |
| `subject_name` | `VARCHAR(255)` | YES | - |
| `details` | `JSON` | YES | - |
| `summary` | `TEXT` | YES | - |
| `ip` | `VARCHAR(45)` | YES | - |
| `user_agent` | `VARCHAR(255)` | YES | - |
| `created_at` | `TIMESTAMP` | NO | - |

#### `chat_conversations` (rows: `18`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `VARCHAR(50)` | NO | PK |
| `user_id` | `INTEGER` | NO | FK -> `users.id` |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `chat_messages` (rows: `45`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `conversation_id` | `VARCHAR(50)` | NO | FK -> `chat_conversations.id` |
| `role` | `VARCHAR(20)` | NO | - |
| `content` | `TEXT` | YES | - |
| `tool_calls` | `JSON` | YES | - |
| `tool_results` | `JSON` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `cluster_members` (rows: `474`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `cluster_id` | `INTEGER` | NO | PK, FK -> `clusters.id` |
| `employee_id` | `INTEGER` | NO | PK, FK -> `employees.id` |
| `added_at` | `TIMESTAMP` | YES | - |

#### `clusters` (rows: `2`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `name` | `VARCHAR(255)` | NO | - |
| `description` | `TEXT` | YES | - |
| `dynamic_scope` | `VARCHAR(64)` | NO | - |
| `dynamic_scopes` | `JSON` | YES | - |
| `joined_on_or_after` | `DATE` | YES | - |
| `purpose` | `VARCHAR(16)` | NO | - |
| `is_archived` | `BOOLEAN` | NO | - |
| `created_by` | `INTEGER` | YES | FK -> `users.id` |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `company_settings` (rows: `7`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `key` | `TEXT` | NO | - |
| `value` | `TEXT` | YES | - |
| `updated_by` | `INTEGER` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `daily_checkins` (rows: `19086`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | - |
| `checkin_date` | `DATE` | NO | PK |
| `work_mode` | `TEXT` | NO | - |
| `project_ids` | `JSONB` | YES | - |
| `mood` | `TEXT` | YES | - |
| `office_floor` | `TEXT` | YES | - |
| `lunch_preference` | `TEXT` | YES | - |
| `tiffin_type` | `TEXT` | YES | - |
| `checked_in_at` | `TIMESTAMP` | YES | - |
| `checked_out_at` | `TIMESTAMP` | YES | - |
| `pm_confirmed_at` | `TIMESTAMP` | YES | - |
| `pm_confirmed_by` | `INTEGER` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `daily_sheets` (rows: `130`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `sub_project_id` | `INTEGER` | YES | FK -> `sub_projects.id` |
| `main_project_id` | `INTEGER` | YES | FK -> `main_projects.id` |
| `batch_name` | `TEXT` | YES | - |
| `is_sub_project` | `BOOLEAN` | YES | - |
| `previous_daily_sheet_id` | `INTEGER` | YES | - |
| `name` | `TEXT` | NO | - |
| `client` | `TEXT` | NO | - |
| `project_type` | `TEXT` | NO | - |
| `total_tasks` | `INTEGER` | NO | - |
| `estimated_time_per_task` | `FLOAT` | NO | - |
| `review_time_per_task` | `FLOAT` | YES | - |
| `gearing_ratio` | `FLOAT` | YES | - |
| `required_expertise` | `JSON` | YES | - |
| `assigned_employee_ids` | `JSON` | YES | - |
| `start_date` | `DATE` | NO | - |
| `end_date` | `DATE` | YES | - |
| `daily_target` | `INTEGER` | YES | - |
| `project_duration_weeks` | `INTEGER` | YES | - |
| `project_duration_days` | `INTEGER` | YES | - |
| `required_manpower` | `INTEGER` | YES | - |
| `allocated_employees` | `INTEGER` | YES | - |
| `is_annotation` | `BOOLEAN` | YES | - |
| `project_types` | `JSON` | YES | - |
| `priority` | `TEXT` | YES | - |
| `project_status` | `TEXT` | YES | - |
| `encord_project_hash` | `TEXT` | YES | - |
| `sentiment` | `TEXT` | YES | - |
| `annotators_total` | `INTEGER` | YES | - |
| `workforce_annotators` | `INTEGER` | YES | - |
| `workforce_vendors` | `JSON` | YES | - |
| `autonex_annotators` | `INTEGER` | YES | - |
| `autonex_reviewers` | `INTEGER` | YES | - |
| `developers_count` | `INTEGER` | YES | - |
| `team_lead_count` | `INTEGER` | YES | - |
| `team_manager_count` | `INTEGER` | YES | - |
| `others_count` | `INTEGER` | YES | - |
| `workforce_reviewers` | `INTEGER` | YES | - |
| `qc_count` | `INTEGER` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `email_otp_verifications` (rows: `3`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `VARCHAR(36)` | NO | PK |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `new_email` | `TEXT` | NO | - |
| `encrypted_otp` | `TEXT` | NO | - |
| `expires_at` | `TIMESTAMP` | NO | - |
| `attempts` | `INTEGER` | NO | - |
| `created_at` | `TIMESTAMP` | NO | - |

#### `employee_badge_logs` (rows: `806`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_badge_id` | `INTEGER` | YES | FK -> `employee_badges.id` |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `badge_code` | `VARCHAR(40)` | NO | - |
| `action` | `VARCHAR(20)` | NO | - |
| `period_start` | `DATE` | YES | - |
| `period_end` | `DATE` | YES | - |
| `details` | `JSON` | YES | - |
| `actor_id` | `INTEGER` | YES | FK -> `users.id` |
| `created_at` | `TIMESTAMP` | NO | - |

#### `employee_badges` (rows: `330`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `badge_code` | `VARCHAR(40)` | NO | - |
| `period_start` | `DATE` | YES | - |
| `period_end` | `DATE` | YES | - |
| `expires_at` | `TIMESTAMP` | YES | - |
| `status` | `VARCHAR(20)` | NO | - |
| `awarded_at` | `TIMESTAMP` | NO | - |
| `awarded_by` | `INTEGER` | YES | FK -> `users.id` |
| `meta` | `JSON` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `employee_documents` (rows: `172`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `doc_type` | `VARCHAR(33)` | NO | - |
| `file_url` | `TEXT` | YES | - |
| `file_name` | `TEXT` | YES | - |
| `version` | `INTEGER` | NO | - |
| `source` | `VARCHAR(32)` | NO | - |
| `uploaded_by` | `INTEGER` | YES | FK -> `users.id` |
| `is_active` | `BOOLEAN` | NO | - |
| `generated_at` | `TIMESTAMP` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `employee_notes` (rows: `11`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `type` | `VARCHAR(20)` | NO | - |
| `title` | `TEXT` | NO | - |
| `content` | `TEXT` | NO | - |
| `severity` | `VARCHAR(20)` | YES | - |
| `status` | `VARCHAR(20)` | NO | - |
| `issued_by` | `INTEGER` | YES | FK -> `users.id` |
| `issued_at` | `TIMESTAMP` | NO | - |
| `resolved_at` | `TIMESTAMP` | YES | - |
| `resolved_by` | `INTEGER` | YES | FK -> `users.id` |
| `resolution_note` | `TEXT` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `employees` (rows: `536`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `name` | `TEXT` | NO | - |
| `email` | `TEXT` | NO | - |
| `razorpay_email` | `TEXT` | YES | - |
| `phone` | `VARCHAR(32)` | YES | - |
| `employee_type` | `TEXT` | NO | - |
| `work_model` | `VARCHAR(16)` | YES | - |
| `work_description` | `TEXT` | YES | - |
| `designation` | `TEXT` | YES | - |
| `working_hours_per_day` | `FLOAT` | NO | - |
| `weekly_availability` | `FLOAT` | NO | - |
| `skills` | `JSON` | YES | - |
| `slack_user_id` | `VARCHAR(64)` | YES | - |
| `encord_id` | `TEXT` | YES | - |
| `avatar_url` | `TEXT` | YES | - |
| `productivity_baseline` | `FLOAT` | NO | - |
| `base_salary` | `FLOAT` | YES | - |
| `base_salary_enc` | `TEXT` | YES | - |
| `status` | `TEXT` | YES | - |
| `mentor_id` | `INTEGER` | YES | FK -> `employees.id` |
| `previous_employee_type` | `TEXT` | YES | - |
| `converted_to_fulltime_at` | `TIMESTAMP` | YES | - |
| `converted_by` | `INTEGER` | YES | - |
| `internship_end_date` | `DATE` | YES | - |
| `date_of_joining` | `DATE` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `encord_daily_activity` (rows: `1113`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `sub_project_id` | `INTEGER` | YES | FK -> `daily_sheets.id` |
| `encord_project_hash` | `TEXT` | NO | - |
| `metric_date` | `DATE` | NO | - |
| `user_email` | `TEXT` | NO | - |
| `tasks_submitted` | `INTEGER` | NO | - |
| `labels_created` | `INTEGER` | NO | - |
| `review_actions` | `INTEGER` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `encord_daily_time_spent` (rows: `69847`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `sub_project_id` | `INTEGER` | YES | FK -> `daily_sheets.id` |
| `encord_project_hash` | `TEXT` | NO | - |
| `metric_date` | `DATE` | NO | - |
| `user_email` | `TEXT` | NO | - |
| `project_user_role` | `VARCHAR(32)` | YES | - |
| `workflow_stage` | `TEXT` | YES | - |
| `time_spent_seconds` | `INTEGER` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `encord_sync_logs` (rows: `11`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `VARCHAR(36)` | NO | PK |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `synced_by_id` | `INTEGER` | NO | FK -> `employees.id` |
| `status` | `VARCHAR(32)` | NO | - |
| `date_range` | `TEXT` | YES | - |
| `records_upserted` | `INTEGER` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `completed_at` | `TIMESTAMP` | YES | - |

#### `guidelines` (rows: `93`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `main_project_id` | `INTEGER` | YES | FK -> `main_projects.id` |
| `sub_project_id` | `INTEGER` | YES | - |
| `title` | `TEXT` | NO | - |
| `content` | `TEXT` | YES | - |
| `file_name` | `TEXT` | YES | - |
| `file_url` | `TEXT` | YES | - |
| `uploaded_by` | `INTEGER` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `internships`

`employees.internship_end_date` holds the date in force; this table holds the dates first agreed.
Written only by `app/services/internship_service.py`.

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id`, unique |
| `start_date` | `DATE` | YES | - |
| `end_date` | `DATE` | YES | - |
| `note` | `TEXT` | YES | - |
| `last_reminded_on` | `DATE` | YES | - |
| `created_at` | `TIMESTAMP` | NO | - |
| `updated_at` | `TIMESTAMP` | NO | - |

#### `internship_decisions`

One extension, full-time offer or exit. At most one `open` row per internship.

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `internship_id` | `INTEGER` | NO | FK -> `internships.id` |
| `kind` | `VARCHAR(16)` | NO | `extend`, `full_time`, `end` |
| `old_end_date` | `DATE` | YES | - |
| `new_date` | `DATE` | NO | - |
| `step1_done_at` | `TIMESTAMP` | YES | - |
| `step2_done_at` | `TIMESTAMP` | YES | - |
| `step3_done_at` | `TIMESTAMP` | YES | - |
| `status` | `VARCHAR(16)` | NO | `open`, `done`, `cancelled` |
| `decided_by` | `INTEGER` | YES | FK -> `users.id` |
| `created_at` | `TIMESTAMP` | NO | - |
| `updated_at` | `TIMESTAMP` | NO | - |

#### `leaves` (rows: `1605`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | - |
| `leave_type` | `VARCHAR` | YES | - |
| `start_date` | `DATE` | YES | - |
| `end_date` | `DATE` | YES | - |
| `reason` | `TEXT` | YES | - |
| `status` | `VARCHAR` | YES | - |
| `approved_by` | `INTEGER` | YES | - |
| `razorpay_applied` | `BOOLEAN` | YES | - |
| `flagged` | `BOOLEAN` | NO | - |
| `is_emergency` | `BOOLEAN` | NO | - |
| `is_special_case` | `BOOLEAN` | YES | - |
| `approval_remark` | `TEXT` | YES | - |
| `is_half_day` | `BOOLEAN` | YES | - |
| `half_day_slot` | `VARCHAR` | YES | - |
| `slack_pm_message_ts` | `VARCHAR` | YES | - |
| `slack_pm_channel_id` | `VARCHAR` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `main_projects` (rows: `62`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `name` | `TEXT` | NO | - |
| `program_manager_id` | `INTEGER` | YES | - |
| `program_manager_ids` | `JSON` | YES | - |
| `description` | `TEXT` | YES | - |
| `client` | `TEXT` | YES | - |
| `project_type` | `TEXT` | NO | - |
| `is_annotation` | `BOOLEAN` | YES | - |
| `global_start_date` | `DATE` | YES | - |
| `tentative_duration_months` | `INTEGER` | YES | - |
| `status` | `TEXT` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `notifications` (rows: `20138`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `user_id` | `INTEGER` | NO | FK -> `users.id` |
| `title` | `VARCHAR(255)` | NO | - |
| `message` | `TEXT` | NO | - |
| `type` | `VARCHAR(50)` | NO | - |
| `is_read` | `BOOLEAN` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `onboarding_documents` (rows: `0`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `section_id` | `INTEGER` | NO | FK -> `onboarding_sections.id` |
| `title` | `TEXT` | NO | - |
| `type` | `VARCHAR(50)` | NO | - |
| `url` | `TEXT` | NO | - |

#### `onboarding_modules` (rows: `12`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `title` | `TEXT` | NO | - |
| `description` | `TEXT` | NO | - |
| `status` | `VARCHAR(20)` | YES | - |
| `assessment_url` | `TEXT` | YES | - |
| `order` | `INTEGER` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `onboarding_pipeline` (rows: `102`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `candidate_id` | `INTEGER` | NO | FK -> `users.id` |
| `project_id` | `INTEGER` | YES | FK -> `main_projects.id` |
| `sub_project_id` | `INTEGER` | YES | FK -> `daily_sheets.id` |
| `buddy_id` | `INTEGER` | YES | FK -> `employees.id` |
| `status` | `VARCHAR(30)` | NO | - |
| `started_at` | `TIMESTAMP` | YES | - |
| `expected_eval_date` | `DATE` | YES | - |
| `evaluated_at` | `TIMESTAMP` | YES | - |
| `eval_score` | `INTEGER` | YES | - |
| `eval_notes` | `TEXT` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `onboarding_progress` (rows: `3159`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `user_id` | `INTEGER` | NO | FK -> `users.id` |
| `module_id` | `INTEGER` | NO | FK -> `onboarding_modules.id` |
| `section_id` | `INTEGER` | NO | FK -> `onboarding_sections.id` |
| `completed_at` | `TIMESTAMP` | YES | - |

#### `onboarding_quiz_attempts` (rows: `3943`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `user_id` | `INTEGER` | NO | FK -> `users.id` |
| `question_id` | `INTEGER` | NO | FK -> `onboarding_quiz_questions.id` |
| `section_id` | `INTEGER` | NO | FK -> `onboarding_sections.id` |
| `chosen_index` | `INTEGER` | NO | - |
| `is_correct` | `BOOLEAN` | NO | - |
| `attempted_at` | `TIMESTAMP` | YES | - |

#### `onboarding_quiz_questions` (rows: `16`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `section_id` | `INTEGER` | NO | FK -> `onboarding_sections.id` |
| `question` | `TEXT` | NO | - |
| `options` | `JSON` | NO | - |
| `correct_option_index` | `INTEGER` | NO | - |

#### `onboarding_sections` (rows: `13`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `module_id` | `INTEGER` | NO | FK -> `onboarding_modules.id` |
| `title` | `TEXT` | NO | - |
| `description` | `TEXT` | NO | - |
| `video_url` | `TEXT` | YES | - |
| `video_duration` | `VARCHAR(50)` | YES | - |
| `quiz_passing_score` | `INTEGER` | YES | - |
| `order` | `INTEGER` | YES | - |

#### `payroll_additional_payments` (rows: `242`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `payroll_run_id` | `INTEGER` | NO | FK -> `payroll_runs.id` |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `amount` | `FLOAT` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `payroll_bonuses` (rows: `7`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `payroll_run_id` | `INTEGER` | NO | FK -> `payroll_runs.id` |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `amount` | `FLOAT` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `payroll_leave_adjustments` (rows: `1136`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `payroll_run_id` | `INTEGER` | NO | FK -> `payroll_runs.id` |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `leave_id` | `INTEGER` | NO | FK -> `leaves.id` |
| `deduct` | `BOOLEAN` | NO | - |
| `unpaid_days` | `FLOAT` | YES | - |
| `unpaid_dates` | `TEXT` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `payroll_runs` (rows: `8`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `month` | `VARCHAR(7)` | NO | - |
| `status` | `VARCHAR(20)` | NO | - |
| `working_days` | `INTEGER` | NO | - |
| `notes` | `TEXT` | YES | - |
| `processed_by` | `INTEGER` | YES | FK -> `users.id` |
| `finalized_at` | `TIMESTAMP` | YES | - |
| `finalized_by` | `INTEGER` | YES | FK -> `users.id` |
| `reopened_at` | `TIMESTAMP` | YES | - |
| `reopened_by` | `INTEGER` | YES | FK -> `users.id` |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `perf_evaluations` (rows: `1146`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `project_id` | `INTEGER` | NO | - |
| `employee_id` | `INTEGER` | NO | - |
| `period` | `VARCHAR(7)` | NO | - |
| `parameter_values` | `JSON` | NO | - |
| `overall_comment` | `TEXT` | YES | - |
| `employee_overall_rating` | `FLOAT` | YES | - |
| `overall_rating` | `FLOAT` | YES | - |
| `bonus_suggested` | `BOOLEAN` | NO | - |
| `bonus_note` | `TEXT` | YES | - |
| `status` | `VARCHAR(16)` | NO | - |
| `submitted_by` | `INTEGER` | YES | - |
| `reviewed_by` | `INTEGER` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `perf_project_params` (rows: `1`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `project_id` | `INTEGER` | NO | - |
| `params` | `JSON` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `performance_reviews` (rows: `1`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `reviewer_id` | `INTEGER` | YES | - |
| `review_type` | `TEXT` | NO | - |
| `title` | `TEXT` | NO | - |
| `content` | `TEXT` | NO | - |
| `rating` | `FLOAT` | YES | - |
| `period` | `TEXT` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `referrals` (rows: `38`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `referrer_id` | `INTEGER` | YES | FK -> `employees.id` |
| `candidate_name` | `TEXT` | NO | - |
| `candidate_email` | `TEXT` | NO | - |
| `candidate_phone` | `VARCHAR(32)` | YES | - |
| `candidate_linkedin` | `TEXT` | YES | - |
| `position_applied` | `TEXT` | NO | - |
| `department` | `TEXT` | YES | - |
| `relationship` | `TEXT` | NO | - |
| `note` | `TEXT` | YES | - |
| `status` | `VARCHAR(30)` | NO | - |
| `status_note` | `TEXT` | YES | - |
| `created_at` | `TIMESTAMP` | NO | - |
| `updated_at` | `TIMESTAMP` | NO | - |

#### `refresh_tokens` (rows: `829`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `user_id` | `INTEGER` | NO | FK -> `users.id` |
| `token` | `VARCHAR(255)` | NO | - |
| `expires_at` | `TIMESTAMP` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `salary` (rows: `533`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `BIGINT` | NO | PK |
| `employee_id` | `INTEGER` | YES | FK -> `employees.id` |
| `full_name` | `TEXT` | YES | - |
| `status` | `TEXT` | YES | - |
| `employment_type` | `TEXT` | YES | - |
| `base_pay_annual` | `TEXT` | YES | - |
| `optional_bonus_annual` | `TEXT` | YES | - |
| `base_pay_monthly` | `TEXT` | YES | - |
| `opt_bonus_monthly` | `TEXT` | YES | - |

#### `side_projects` (rows: `0`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | - |
| `name` | `TEXT` | NO | - |
| `description` | `TEXT` | YES | - |
| `status` | `TEXT` | YES | - |
| `start_date` | `DATE` | YES | - |
| `end_date` | `DATE` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `signup_requests` (rows: `477`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `name` | `TEXT` | NO | - |
| `email` | `TEXT` | NO | - |
| `phone` | `VARCHAR(20)` | YES | - |
| `designation` | `TEXT` | YES | - |
| `employee_type` | `TEXT` | NO | - |
| `skills` | `JSON` | YES | - |
| `reason` | `TEXT` | YES | - |
| `status` | `VARCHAR(20)` | NO | - |
| `reviewed_by` | `INTEGER` | YES | - |
| `reviewed_at` | `TIMESTAMP` | YES | - |
| `rejection_reason` | `TEXT` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `skills` (rows: `8`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `name` | `VARCHAR(255)` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `sub_projects` (rows: `0`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `main_project_id` | `INTEGER` | NO | FK -> `main_projects.id` |
| `name` | `TEXT` | NO | - |
| `client` | `TEXT` | YES | - |
| `pm_id` | `INTEGER` | YES | - |
| `description` | `TEXT` | YES | - |
| `start_date` | `DATE` | YES | - |
| `duration_days` | `INTEGER` | YES | - |
| `status` | `TEXT` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `users` (rows: `534`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `email` | `VARCHAR(255)` | NO | - |
| `password_hash` | `TEXT` | NO | - |
| `name` | `TEXT` | NO | - |
| `role` | `VARCHAR(20)` | NO | - |
| `employee_id` | `INTEGER` | YES | FK -> `employees.id` |
| `razorpay_email` | `TEXT` | YES | - |
| `skills` | `JSON` | YES | - |
| `is_active` | `BOOLEAN` | YES | - |
| `must_change_password` | `BOOLEAN` | NO | - |
| `employment_type` | `VARCHAR(50)` | YES | - |
| `work_description` | `TEXT` | YES | - |
| `password_reset_token_hash` | `VARCHAR(64)` | YES | - |
| `password_reset_expires_at` | `TIMESTAMP` | YES | - |
| `token_version` | `INTEGER` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `vendors` (rows: `14`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `name` | `VARCHAR(255)` | NO | - |
| `created_at` | `TIMESTAMP` | YES | - |

#### `weekly_compensation_records` (rows: `311`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | FK -> `employees.id` |
| `project_id` | `INTEGER` | YES | FK -> `daily_sheets.id` |
| `pm_id` | `INTEGER` | YES | FK -> `employees.id` |
| `daily_checkin_id` | `INTEGER` | YES | - |
| `work_date` | `DATE` | NO | - |
| `payroll_month` | `VARCHAR(7)` | NO | - |
| `week_number` | `INTEGER` | NO | - |
| `is_weekend` | `BOOLEAN` | NO | - |
| `portal_duration_seconds` | `INTEGER` | YES | - |
| `encord_duration_seconds` | `INTEGER` | NO | - |
| `final_duration_seconds` | `INTEGER` | NO | - |
| `is_final_time_overridden` | `BOOLEAN` | NO | - |
| `hourly_rate` | `NUMERIC(10, 2)` | NO | - |
| `calculated_payout` | `NUMERIC(10, 2)` | NO | - |
| `override_payout` | `NUMERIC(10, 2)` | YES | - |
| `edit_note` | `TEXT` | YES | - |
| `last_edited_by` | `INTEGER` | YES | FK -> `users.id` |
| `last_edited_at` | `TIMESTAMP` | YES | - |
| `status` | `VARCHAR(20)` | NO | - |
| `approved_by` | `INTEGER` | YES | FK -> `users.id` |
| `approved_at` | `TIMESTAMP` | YES | - |
| `is_locked` | `BOOLEAN` | NO | - |
| `payroll_run_id` | `INTEGER` | YES | FK -> `payroll_runs.id` |
| `created_at` | `TIMESTAMP` | NO | - |
| `updated_at` | `TIMESTAMP` | NO | - |

#### `wfh_requests` (rows: `1228`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `employee_id` | `INTEGER` | NO | - |
| `wfh_date` | `DATE` | NO | - |
| `end_date` | `DATE` | YES | - |
| `reason` | `TEXT` | YES | - |
| `status` | `VARCHAR(20)` | NO | - |
| `approved_by` | `INTEGER` | YES | - |
| `remark` | `TEXT` | YES | - |
| `flagged` | `BOOLEAN` | NO | - |
| `slack_pm_message_ts` | `VARCHAR` | YES | - |
| `slack_pm_channel_id` | `VARCHAR` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

#### `wifi_networks` (rows: `1`)

| Column | Type | Nullable | Key / FK |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | NO | PK |
| `name` | `TEXT` | NO | - |
| `password` | `TEXT` | YES | - |
| `updated_by` | `INTEGER` | YES | - |
| `created_at` | `TIMESTAMP` | YES | - |
| `updated_at` | `TIMESTAMP` | YES | - |

### 2.2 Alembic Migrations (`alembic/versions/`)

Total migration files: **39**

| Revision | Down Revision | Migration File |
| :--- | :--- | :--- |
| `160d80cf84d8` | `'99aa2daabb5c'` | `160d80cf84d8_add_assigned_employee_ids_to_projects.py` |
| `211c945a3d0d` | `'40380c7246f7'` | `211c945a3d0d_add_email_otp_verifications_table.py` |
| `2db68da99901` | `'5b6be00b91f8'` | `2db68da99901_add_daily_checkins_table.py` |
| `40380c7246f7` | `'d4e5f6a7b8c9'` | `40380c7246f7_add_is_emergency_to_leaves.py` |
| `4383c2e2adb8` | `'ce26ed0bd222'` | `4383c2e2adb8_partition_daily_checkins_and_.py` |
| `44e91a5715fa` | `'8e31f44c01e0'` | `44e91a5715fa_sync_all_changes.py` |
| `50a9500f3fc9` | `'211c945a3d0d'` | `50a9500f3fc9_add_allocation_is_active_soft_hide.py` |
| `5b6be00b91f8` | `'f2a3b4c5d6e7'` | `5b6be00b91f8_add_refresh_tokens_table.py` |
| `699119f340dc` | `'4383c2e2adb8'` | `699119f340dc_add_wfo_fields_to_daily_checkin.py` |
| `79c196e248db` | `'44e91a5715fa'` | `79c196e248db_add_onboarding_tables.py` |
| `8e31f44c01e0` | `'160d80cf84d8'` | `8e31f44c01e0_create_projects_table.py` |
| `99aa2daabb5c` | `'bbb0fdaf6c34'` | `99aa2daabb5c_add_assigned_employee_ids_to_projects.py` |
| `a1b2c3d4e5f6` | `"e978b9f284fc"` | `a1b2c3d4e5f6_add_employee_documents_table.py` |
| `a6a2a3a4a5a6` | `'bb5fa3b8221c'` | `a6a2a3a4a5a6_sync_production_schema.py` |
| `b539269dd6af` | `'dac6e132f4d1'` | `b539269dd6af_add_encord_sync_logs_table.py` |
| `b7c8d9e0f1a2` | `("699119f340dc", "a1b2c3d4e5f6")` | `b7c8d9e0f1a2_add_date_of_joining_to_employees.py` |
| `bb5fa3b8221c` | `'79c196e248db'` | `bb5fa3b8221c_add_half_day_leave.py` |
| `bbb0fdaf6c34` | `None` | `bbb0fdaf6c34_add_skills_table.py` |
| `c1d2e3f4a5b6` | `'a6a2a3a4a5a6'` | `c1d2e3f4a5b6_add_encord_id_to_employees.py` |
| `c8d9e0f1a2b3` | `"b7c8d9e0f1a2"` | `c8d9e0f1a2b3_add_is_special_case_to_leaves.py` |
| `ce26ed0bd222` | `('2db68da99901', 'b539269dd6af', 'eebc29bcfbc9')` | `ce26ed0bd222_merge_heads.py` |
| `d1e2f3a4b5c6` | `"c8d9e0f1a2b3"` | `d1e2f3a4b5c6_sync_razorpay_email_between_users_and_employees.py` |
| `d4e5f6a7b8c9` | `'c1d2e3f4a5b6'` | `d4e5f6a7b8c9_add_audit_logs_table.py` |
| `dac6e132f4d1` | `'5b6be00b91f8'` | `dac6e132f4d1_add_indexes_for_allocations_and_leaves.py` |
| `e1f2a3b4c5d6` | `"50a9500f3fc9"` | `e1f2a3b4c5d6_add_employee_notes.py` |
| `e2f3a4b5c6d7` | `"d1e2f3a4b5c6"` | `e2f3a4b5c6d7_add_weekly_compensation_records_table.py` |
| `e978b9f284fc` | `"4383c2e2adb8"` | `e978b9f284fc_add_internship_end_date_to_employees.py` |
| `eebc29bcfbc9` | `'5b6be00b91f8'` | `eebc29bcfbc9_add_onboarding_pipeline.py` |
| `f2a3b4c5d6e7` | `"e1f2a3b4c5d6"` | `f2a3b4c5d6e7_add_employee_badges.py` |
| `f3a4b5c6d7e8` | `"e2f3a4b5c6d7"` | `f3a4b5c6d7e8_add_token_version_and_refresh_token_indexes.py` |
| `g1h2i3j4k5l6` | `"f3a4b5c6d7e8"` | `g1h2i3j4k5l6_add_employee_id_to_salary.py` |
| `h1i2j3k4l5m6` | `"g1h2i3j4k5l6"` | `h1i2j3k4l5m6_add_clusters_assignments_and_assessments.py` |
| `i2j3k4l5m6n7` | `"h1i2j3k4l5m6"` | `i2j3k4l5m6n7_add_cluster_dynamic_scopes.py` |
| `j3k4l5m6n7o8` | `"i2j3k4l5m6n7"` | `j3k4l5m6n7o8_add_enrollment_last_reminded_at.py` |
| `k4l5m6n7o8p9` | `"j3k4l5m6n7o8"` | `k4l5m6n7o8p9_ensure_feature04_schema_parity.py` |
| `l5m6n7o8p9q0` | `"k4l5m6n7o8p9"` | `l5m6n7o8p9q0_drop_assignment_reminder_logs.py` |
| `m6n7o8p9q0r1` | `"l5m6n7o8p9q0"` | `m6n7o8p9q0r1_add_cluster_purpose.py` |
| `n7o8p9q0r1s2` | `"m6n7o8p9q0r1"` | `n7o8p9q0r1s2_notification_indexes.py` |
| `o8p9q0r1s2t3` | `"n7o8p9q0r1s2"` | `o8p9q0r1s2t3_add_internships.py` |

---

## 3. Real Data Snapshot (Sanitized Sample Rows)

> Sensitive fields (`password_hash`, `token_hash`, `otp`, `secret`, encrypted salary columns, etc.) are redacted as `<REDACTED>`. Use these exact field names, data types, enum values, and foreign key shapes when generating dummy data.

### `admins` (total rows: `4`)

```json
{
  "id": 2,
  "user_id": 15,
  "name": "Reefa Kacchi",
  "email": "reefa.kachhi@autonexai360.com",
  "status": "active",
  "created_at": "2026-04-03T13:44:26.751601",
  "updated_at": "2026-04-03T13:44:26.751601",
  "employment_type": "Full Time",
  "project_experience": "People and Culture lead",
  "work_description": "End to End Recruitment, Payroll, Exit formalities."
}
```

### `alembic_version` (total rows: `1`)

```json
{
  "version_num": "m6n7o8p9q0r1"
}
```

### `allocations` (total rows: `895`)

```json
{
  "id": 1109,
  "employee_id": 394,
  "sub_project_id": 222,
  "total_daily_hours": 8,
  "active_start_date": null,
  "active_end_date": null,
  "role_tags": [],
  "time_distribution": {},
  "override_flag": true,
  "override_reason": "PM Override - Dual allocation",
  "weekly_hours_allocated": 40.0,
  "weekly_tasks_allocated": 0,
  "productivity_override": 1.0,
  "effective_week": "2026-09-28",
  "created_at": "2026-09-28T14:13:27.946666",
  "updated_at": "2026-09-28T14:13:27.946666",
  "is_active": true,
  "deactivated_at": null,
  "deactivated_reason": null
}
```

### `apscheduler_jobs` (total rows: `22`)

```json
{
  "id": "assessment_expired_attempts_reaper",
  "next_run_time": 1796197686.28506,
  "job_state": "<bytes:622>"
}
```

### `assessment_attempts` (total rows: `18`)

```json
{
  "id": 12,
  "enrollment_id": 796,
  "attempt_number": 1,
  "assessment_version": 1,
  "status": "completed",
  "question_snapshot": {
    "mode": "category_pooled",
    "questions": [
      {
        "marks": 1.0,
        "options": [
          "Select only name cells and sort them independently",
          "Select the full dataset and ensure headers are recognised",
          "Delete all blank cells",
          "Convert the table into a picture"
        ],
        "question": "Before sorting a table by employee name, what should you do?",
        "category_id": "cat_microsoft_excel",
        "explanation": "Sorting the full dataset keeps each employee’s data together.",
        "question_id": "XL5",
        "category_name": "Microsoft Excel",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Only reduce their allocation",
          "Ignore it if delivery is on time",
          "Review the error pattern, clarify the guideline, coach the employee and monitor improvement",
          "Publicly criticise the employee"
        ],
        "question": "A team member repeatedly makes the same quality error. What is the best first response?",
        "category_id": "cat_role_specific_lead_pm",
        "explanation": "A structured response combines evidence, coaching and follow-up.",
        "question_id": "RL1",
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Post it as your status",
          "Send it to every channel",
          "Start an unrelated channel-wide message",
          "Reply in the existing thread"
        ],
        "question": "A discussion is already taking place in a Slack thread. Where should you add a relevant update?",
        "category_id": "cat_slack_communication",
        "explanation": "Threads keep related discussions together.",
        "question_id": "SL1",
        "category_name": "Slack & Workplace Communication Tools",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Wait until someone asks",
          "Blame another team",
          "Mark the task complete",
          "Inform the relevant person early, explain why and propose a revised timeline"
        ],
        "question": "You realise you may miss a deadline. What should you do?",
        "category_id": "cat_english_communication",
        "explanation": "Early escalation allows the team to plan.",
        "question_id": "EN5",
        "category_name": "English & Professional Communication",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "The team have completed its task yesterday.",
          "The team has completed its task.",
          "The team completing its task.",
          "The team were complete its task."
        ],
        "question": "Choose the grammatically correct sentence.",
        "category_id": "cat_english_communication",
        "explanation": "The singular collective noun “team” takes “has” here.",
        "question_id": "EN1",
        "category_name": "English & Professional Communication",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Create a new sheet without telling anyone",
          "Change other employees’ entries",
          "Delete the entire row",
          "Use undo or version history where appropriate and inform the owner if needed"
        ],
        "question": "You accidentally overwrite a value in a shared sheet. What should you do?",
        "category_id": "cat_google_sheets",
        "explanation": "Recover accurate information and communicate the issue.",
        "question_id": "GS6",
        "category_name": "Google Sheets",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Number of blank cells",
          "Arithmetic mean of numeric values",
          "Largest value",
          "First value"
        ],
        "question": "What does =AVERAGE(D2:D11) calculate?",
        "category_id": "cat_microsoft_excel",
        "explanation": "AVERAGE calculates the mean.",
        "question_id": "XL3",
        "category_name": "Microsoft Excel",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Submit leave requests",
          "Acknowledge the revised guidelines before starting the next task",
          "Change their project",
          "Wait until Friday"
        ],
        "question": "Read: “The revised project guidelines were shared on Monday. Employees were asked to acknowledge them before starting the next task.” What were employees asked to do?",
        "category_id": "cat_english_communication",
        "explanation": "This is directly stated in the passage.",
        "question_id": "EN7",
        "category_name": "English & Professional Communication",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Wait until the manager follows up",
          "Proceed by guessing",
          "Ask a clear, respectful question to confirm the expected outcome",
          "Ignore it"
        ],
        "question": "Your manager gives an instruction you do not understand. What is best?",
        "category_id": "cat_english_communication",
        "explanation": "Clarifying early prevents avoidable errors.",
        "question_id": "EN4",
        "category_name": "English & Professional Communication",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Inform relevant colleagues, update your status if appropriate and hand over urgent items",
          "Say nothing",
          "Ask a colleague to guess your tasks",
          "Leave all messages unread"
        ],
        "question": "You will be unavailable when your team may need an update. What should you do?",
        "category_id": "cat_slack_communication",
        "explanation": "Proactive availability updates support continuity.",
        "question_id": "SL3",
        "category_name": "Slack & Workplace Communication Tools",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Whichever is easiest",
          "Formatting change",
          "Tracker update regardless of urgency",
          "Client deliverable, after confirming priorities and dependencies"
        ],
        "question": "A client deliverable is due in one hour, a tracker update tomorrow and a non-urgent formatting change has no deadline. What should you generally prioritise?",
        "category_id": "cat_productivity_data",
        "explanation": "Prioritise by urgency, impact and dependencies.",
        "question_id": "PD2",
        "category_name": "Productivity & Data Management",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "=COUNT(C2:C15)",
          "=SUM(C2:C15)",
          "=TOTAL(C2:C15)",
          "=JOIN(C2:C15)"
        ],
        "question": "Which formula adds values in C2 through C15?",
        "category_id": "cat_microsoft_excel",
        "explanation": "SUM adds values in a range.",
        "question_id": "XL1",
        "category_name": "Microsoft Excel",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Creating a presentation",
          "Changing font colour",
          "Deleting duplicate rows automatically",
          "Restricting entries to approved options such as status values"
        ],
        "question": "What is data validation useful for in a shared tracker?",
        "category_id": "cat_google_sheets",
        "explanation": "Validation controls entries and reduces inconsistent data.",
        "question_id": "GS5",
        "category_name": "Google Sheets",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Listen, document relevant facts appropriately and escalate through the proper channel",
          "Promise an outcome before reviewing it",
          "Dismiss it as personal opinion",
          "Discuss it openly with the whole team"
        ],
        "question": "A team member raises a concern about unfair treatment. What should you do?",
        "category_id": "cat_role_specific_lead_pm",
        "explanation": "Handle concerns respectfully, confidentially and through the appropriate process.",
        "question_id": "RL4",
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "=TOTAL(B2:B20)",
          "=SUM(B2:B20)",
          "=COUNT(B2:B20)",
          "=ADD(B2:B20)"
        ],
        "question": "Which formula adds values from B2 to B20?",
        "category_id": "cat_google_sheets",
        "explanation": "SUM adds numeric values.",
        "question_id": "GS4",
        "category_name": "Google Sheets",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Bcc",
          "Cc",
          "To",
          "Reply"
        ],
        "question": "You need to email several recipients without revealing their addresses to one another. Which field should you use?",
        "category_id": "cat_gmail_calendar",
        "explanation": "Bcc hides recipients from other recipients.",
        "question_id": "GC2",
        "category_name": "Gmail & Google Calendar",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Convert headings into images",
          "Format every heading differently",
          "Use spaces to position headings",
          "Use built-in heading styles"
        ],
        "question": "How can you keep headings consistent in a long document?",
        "category_id": "cat_google_docs_slides",
        "explanation": "Styles provide consistency and navigation.",
        "question_id": "GD3",
        "category_name": "Google Docs & Slides",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Every detail from speaker notes",
          "Several long paragraphs in tiny font",
          "One clear message supported by concise points or visuals",
          "Multiple unrelated topics"
        ],
        "question": "What should a clear presentation slide generally contain?",
        "category_id": "cat_google_docs_slides",
        "explanation": "Slides should make key messages easy to understand.",
        "question_id": "GD4",
        "category_name": "Google Docs & Slides",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "The first review is complete; I found two discrepancies and will share the corrected file by 4 PM.",
          "Why is nobody replying?",
          "Working on it",
          "Done"
        ],
        "question": "Which is the clearest workplace update?",
        "category_id": "cat_slack_communication",
        "explanation": "A useful update communicates status, issue and next step.",
        "question_id": "SL4",
        "category_name": "Slack & Workplace Communication Tools",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "review",
          "reviewed",
          "reviews",
          "reviewing"
        ],
        "question": "Choose the correct word: “Please _____ the updated report before the meeting.”",
        "category_id": "cat_english_communication",
        "explanation": "The base verb follows “please”.",
        "question_id": "EN2",
        "category_name": "English & Professional Communication",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Rely on memory",
          "Enter quickly without checking",
          "Copy values from unrelated records",
          "Use a consistent source, follow the required format and verify entries"
        ],
        "question": "Which practice best reduces data-entry errors?",
        "category_id": "cat_productivity_data",
        "explanation": "Consistency and verification improve accuracy.",
        "question_id": "PD5",
        "category_name": "Productivity & Data Management",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Forward it to everyone",
          "Send it immediately",
          "Verify sender identity and authorisation through an approved channel",
          "Reply with the information but remove the subject"
        ],
        "question": "An unfamiliar sender requests confidential employee information. What should you do?",
        "category_id": "cat_gmail_calendar",
        "explanation": "Verify identity and authority before sharing sensitive data.",
        "question_id": "GC4",
        "category_name": "Gmail & Google Calendar",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Editing",
          "Presenting",
          "Offline",
          "Suggesting"
        ],
        "question": "Which Docs mode lets colleagues suggest changes without directly editing the original text?",
        "category_id": "cat_google_docs_slides",
        "explanation": "Suggesting mode records proposed changes for review.",
        "question_id": "GD1",
        "category_name": "Google Docs & Slides",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Delete one record",
          "Assume they are duplicates",
          "Verify against the source before making changes",
          "Ignore the difference"
        ],
        "question": "Two records have the same employee name but different employee IDs. What should you do?",
        "category_id": "cat_productivity_data",
        "explanation": "Names alone do not establish that records are duplicates.",
        "question_id": "PD1",
        "category_name": "Productivity & Data Management",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Wrap text",
          "Protect range",
          "Insert chart",
          "Freeze row"
        ],
        "question": "How do you keep the header row visible while scrolling?",
        "category_id": "cat_google_sheets",
        "explanation": "Freezing keeps selected rows visible.",
        "question_id": "GS3",
        "category_name": "Google Sheets",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "=COUNT(A2:A50)",
          "=SUM(A2:A50)",
          "=COUNTA(A2:A50)",
          "=AVERAGE(A2:A50)"
        ],
        "question": "Names are listed in A2:A50. Which formula counts populated name cells?",
        "category_id": "cat_google_sheets",
        "explanation": "Names are text; COUNTA counts non-empty cells.",
        "question_id": "GS8",
        "category_name": "Google Sheets",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Merge cells",
          "Conditional formatting",
          "Filter",
          "Version history"
        ],
        "question": "Which feature displays only rows where status is “In Progress”?",
        "category_id": "cat_google_sheets",
        "explanation": "A filter displays rows matching criteria.",
        "question_id": "GS2",
        "category_name": "Google Sheets",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Your email signature",
          "Only your calendar colour",
          "Correct date, time zone and attendee availability",
          "Attachment size"
        ],
        "question": "A meeting includes colleagues in different time zones. What should you check before sending the invite?",
        "category_id": "cat_gmail_calendar",
        "explanation": "Checking time zones avoids scheduling errors.",
        "question_id": "GC3",
        "category_name": "Gmail & Google Calendar",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Editor by default",
          "Owner",
          "Editor",
          "Viewer"
        ],
        "question": "An external recipient only needs to read a document. Which permission is most appropriate?",
        "category_id": "cat_google_docs_slides",
        "explanation": "Grant only the access required.",
        "question_id": "GD5",
        "category_name": "Google Docs & Slides",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Do this.",
          "Reply fast.",
          "Thank you for your help. Please let me know if any clarification is required.",
          "That's all."
        ],
        "question": "Choose the best closing line for a professional email requesting information.",
        "category_id": "cat_english_communication",
        "explanation": "It is courteous and invites clarification.",
        "question_id": "EN8",
        "category_name": "English & Professional Communication",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Whether it contains confidential or personal data and whether the recipient is authorised",
          "Only font size",
          "Whether the filename is short",
          "Whether every cell has colour"
        ],
        "question": "Before sharing a spreadsheet externally, what should you check?",
        "category_id": "cat_productivity_data",
        "explanation": "Check sensitivity, permissions and recipient authorisation.",
        "question_id": "PD3",
        "category_name": "Productivity & Data Management",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Change another employee’s work",
          "Start an unrelated task without informing anyone",
          "Check pending priorities or whether the team needs support",
          "Stop communicating"
        ],
        "question": "You finish a task earlier than expected. What is the most productive next step?",
        "category_id": "cat_productivity_data",
        "explanation": "Check priorities and communicate availability.",
        "question_id": "PD6",
        "category_name": "Productivity & Data Management",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Wrap Text",
          "Find and Replace",
          "Text to Columns",
          "Freeze Panes"
        ],
        "question": "How do you keep the top row visible while scrolling?",
        "category_id": "cat_microsoft_excel",
        "explanation": "Freeze Panes keeps selected rows or columns visible.",
        "question_id": "XL4",
        "category_name": "Microsoft Excel",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Avoid communicating the constraint",
          "Review priority, skill fit, capacity and deadlines, then align with stakeholders",
          "Promise both teams full capacity",
          "Allocate people randomly"
        ],
        "question": "Two urgent projects need the same limited resources. What is best?",
        "category_id": "cat_role_specific_lead_pm",
        "explanation": "Resource decisions should consider delivery priorities and capacity.",
        "question_id": "RL3",
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "=COUNTA(A2:A50)",
          "=COUNTBLANK(A2:A50)",
          "=SUM(A2:A50)",
          "=COUNT(A2:A50)"
        ],
        "question": "Which formula counts non-empty cells in A2:A50, including text?",
        "category_id": "cat_google_sheets",
        "explanation": "COUNTA counts non-empty cells; COUNT counts numbers.",
        "question_id": "GS1",
        "category_name": "Google Sheets",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Page Layout",
          "Remove Duplicates or Conditional Formatting to highlight duplicates",
          "Freeze Panes only",
          "Spell Check"
        ],
        "question": "Which feature can help identify repeated employee IDs?",
        "category_id": "cat_microsoft_excel",
        "explanation": "These tools help detect duplicates; review before deleting.",
        "question_id": "XL2",
        "category_name": "Microsoft Excel",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Follow-up: Project Allocation Update – 16 Nov",
          "Please read",
          "Urgent!!!",
          "Hello"
        ],
        "question": "Which subject line is clearest for requesting an update?",
        "category_id": "cat_gmail_calendar",
        "explanation": "A descriptive subject gives context.",
        "question_id": "GC1",
        "category_name": "Gmail & Google Calendar",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Please share the revised tracker by 3 PM so I can consolidate the updates.",
          "You didn't send it.",
          "Send it now.",
          "I need that thing ASAP."
        ],
        "question": "Which sentence is clearest and most professional?",
        "category_id": "cat_english_communication",
        "explanation": "It is specific, courteous and explains the purpose.",
        "question_id": "EN3",
        "category_name": "English & Professional Communication",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "=JOIN(C2,\"Pending\")",
          "=COUNTIF(C2,100%)",
          "=IF(C2=100%,\"Complete\",\"Pending\")",
          "=SUM(C2,\"Complete\")"
        ],
        "question": "Which formula returns “Complete” if C2 is 100%, otherwise “Pending”?",
        "category_id": "cat_google_sheets",
        "explanation": "IF evaluates a condition and returns a result for true or false.",
        "question_id": "GS7",
        "category_name": "Google Sheets",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Send repeated messages until they reply",
          "Mention the entire company",
          "Post their personal details",
          "Use a relevant channel or thread, mention them and provide context"
        ],
        "question": "You need to notify a colleague about an action assigned to them. What is appropriate?",
        "category_id": "cat_slack_communication",
        "explanation": "Targeted, contextual communication avoids unnecessary notifications.",
        "question_id": "SL2",
        "category_name": "Slack & Workplace Communication Tools",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Page setup",
          "Explore",
          "Word count",
          "Version history"
        ],
        "question": "Which feature lets you view or restore an earlier document version?",
        "category_id": "cat_google_docs_slides",
        "explanation": "Version history stores earlier versions.",
        "question_id": "GD2",
        "category_name": "Google Docs & Slides",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Combine both yourself",
          "Choose the shorter one",
          "Use whichever you saw first",
          "Ask the project owner to confirm the current approved version"
        ],
        "question": "You receive two conflicting versions of a project guideline. What is best?",
        "category_id": "cat_productivity_data",
        "explanation": "Confirm the authoritative version before proceeding.",
        "question_id": "PD4",
        "category_name": "Productivity & Data Management",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "That makes no sense.",
          "You're always wrong.",
          "I won't do it.",
          "I see your point. Could we also consider this alternative because…"
        ],
        "question": "How should you disagree with a colleague?",
        "category_id": "cat_english_communication",
        "explanation": "Respectful disagreement focuses on the idea and reasoning.",
        "question_id": "EN6",
        "category_name": "English & Professional Communication",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Confirm the updated requirement, communicate it to affected team members and clarify when it takes effect",
          "Assume everyone will notice",
          "Continue with the old guideline without checking",
          "Wait for errors to appear"
        ],
        "question": "A project requirement changes after work has started. What should the lead do?",
        "category_id": "cat_role_specific_lead_pm",
        "explanation": "Changes should be communicated clearly and promptly.",
        "question_id": "RL2",
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_index": 0
      }
    ],
    "test_type": "mcq",
    "categories": [
      {
        "name": "Google Sheets",
        "category_id": "cat_google_sheets",
        "picked_count": 8
      },
      {
        "name": "Google Docs & Slides",
        "category_id": "cat_google_docs_slides",
        "picked_count": 5
      },
      {
        "name": "Gmail & Google Calendar",
        "category_id": "cat_gmail_calendar",
        "picked_count": 4
      },
      {
        "name": "Slack & Workplace Communication Tools",
        "category_id": "cat_slack_communication",
        "picked_count": 4
      },
      {
        "name": "Microsoft Excel",
        "category_id": "cat_microsoft_excel",
        "picked_count": 5
      },
      {
        "name": "English & Professional Communication",
        "category_id": "cat_english_communication",
        "picked_count": 8
      },
      {
        "name": "Productivity & Data Management",
        "category_id": "cat_productivity_data",
        "picked_count": 6
      },
      {
        "name": "Role-Specific: Team Leads, Reviewers & PMs",
        "category_id": "cat_role_specific_lead_pm",
        "picked_count": 4
      }
    ],
    "total_marks": 44.0,
    "generated_at": "2026-11-30T19:40:33.735969+00:00",
    "passing_score": 70.0,
    "total_questions": 44,
    "proctoring_config": {
      "require_camera": true,
      "max_tab_switches": 3
    }
  },
  "started_at": "2026-11-30T19:40:33.692198+00:00",
  "expires_at": "2026-11-30T20:26:33.692198+00:00",
  "submitted_at": "2026-11-30T19:51:26.553493+00:00",
  "answers": {
    "EN1": 1,
    "EN2": 0,
    "EN3": 0,
    "EN4": 2,
    "EN5": 3,
    "EN6": 3,
    "EN7": 1,
    "EN8": 2,
    "GC1": 0,
    "GC2": 1,
    "GC3": 2,
    "GC4": 2,
    "GD1": 3,
    "GD2": 3,
    "GD3": 3,
    "GD4": 2,
    "GD5": 3,
    "GS1": 3,
    "GS2": 2,
    "GS3": 3,
    "GS4": 1,
    "GS5": 3,
    "GS6": 3,
    "GS7": 2,
    "GS8": 2,
    "PD1": 2,
    "PD2": 3,
    "PD3": 0,
    "PD4": 3,
    "PD5": 3,
    "PD6": 2,
    "RL1": 2,
    "RL2": 0,
    "RL3": 1,
    "RL4": 0,
    "SL1": 3,
    "SL2": 3,
    "SL3": 0,
    "SL4": 0,
    "XL1": 1,
    "XL2": 1,
    "XL3": 1,
    "XL4": 3,
    "XL5": 1
  },
  "answers_seq": 87,
  "score": 95.45,
  "passed": true,
  "camera_verified": true,
  "is_flagged": false,
  "flag_reason": null,
  "result_summary": {
    "reason": "candidate_submit",
    "test_type": "mcq",
    "passing_score": 70.0,
    "auto_submitted": false,
    "item_diagnostics": [
      {
        "marks": 1.0,
        "options": [
          "Select only name cells and sort them independently",
          "Select the full dataset and ensure headers are recognised",
          "Delete all blank cells",
          "Convert the table into a picture"
        ],
        "question": "Before sorting a table by employee name, what should you do?",
        "is_correct": true,
        "category_id": "cat_microsoft_excel",
        "question_id": "XL5",
        "user_choice": 1,
        "category_name": "Microsoft Excel",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Only reduce their allocation",
          "Ignore it if delivery is on time",
          "Review the error pattern, clarify the guideline, coach the employee and monitor improvement",
          "Publicly criticise the employee"
        ],
        "question": "A team member repeatedly makes the same quality error. What is the best first response?",
        "is_correct": true,
        "category_id": "cat_role_specific_lead_pm",
        "question_id": "RL1",
        "user_choice": 2,
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Post it as your status",
          "Send it to every channel",
          "Start an unrelated channel-wide message",
          "Reply in the existing thread"
        ],
        "question": "A discussion is already taking place in a Slack thread. Where should you add a relevant update?",
        "is_correct": true,
        "category_id": "cat_slack_communication",
        "question_id": "SL1",
        "user_choice": 3,
        "category_name": "Slack & Workplace Communication Tools",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Wait until someone asks",
          "Blame another team",
          "Mark the task complete",
          "Inform the relevant person early, explain why and propose a revised timeline"
        ],
        "question": "You realise you may miss a deadline. What should you do?",
        "is_correct": true,
        "category_id": "cat_english_communication",
        "question_id": "EN5",
        "user_choice": 3,
        "category_name": "English & Professional Communication",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "The team have completed its task yesterday.",
          "The team has completed its task.",
          "The team completing its task.",
          "The team were complete its task."
        ],
        "question": "Choose the grammatically correct sentence.",
        "is_correct": true,
        "category_id": "cat_english_communication",
        "question_id": "EN1",
        "user_choice": 1,
        "category_name": "English & Professional Communication",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Create a new sheet without telling anyone",
          "Change other employees’ entries",
          "Delete the entire row",
          "Use undo or version history where appropriate and inform the owner if needed"
        ],
        "question": "You accidentally overwrite a value in a shared sheet. What should you do?",
        "is_correct": true,
        "category_id": "cat_google_sheets",
        "question_id": "GS6",
        "user_choice": 3,
        "category_name": "Google Sheets",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Number of blank cells",
          "Arithmetic mean of numeric values",
          "Largest value",
          "First value"
        ],
        "question": "What does =AVERAGE(D2:D11) calculate?",
        "is_correct": true,
        "category_id": "cat_microsoft_excel",
        "question_id": "XL3",
        "user_choice": 1,
        "category_name": "Microsoft Excel",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Submit leave requests",
          "Acknowledge the revised guidelines before starting the next task",
          "Change their project",
          "Wait until Friday"
        ],
        "question": "Read: “The revised project guidelines were shared on Monday. Employees were asked to acknowledge them before starting the next task.” What were employees asked to do?",
        "is_correct": true,
        "category_id": "cat_english_communication",
        "question_id": "EN7",
        "user_choice": 1,
        "category_name": "English & Professional Communication",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Wait until the manager follows up",
          "Proceed by guessing",
          "Ask a clear, respectful question to confirm the expected outcome",
          "Ignore it"
        ],
        "question": "Your manager gives an instruction you do not understand. What is best?",
        "is_correct": true,
        "category_id": "cat_english_communication",
        "question_id": "EN4",
        "user_choice": 2,
        "category_name": "English & Professional Communication",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Inform relevant colleagues, update your status if appropriate and hand over urgent items",
          "Say nothing",
          "Ask a colleague to guess your tasks",
          "Leave all messages unread"
        ],
        "question": "You will be unavailable when your team may need an update. What should you do?",
        "is_correct": true,
        "category_id": "cat_slack_communication",
        "question_id": "SL3",
        "user_choice": 0,
        "category_name": "Slack & Workplace Communication Tools",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Whichever is easiest",
          "Formatting change",
          "Tracker update regardless of urgency",
          "Client deliverable, after confirming priorities and dependencies"
        ],
        "question": "A client deliverable is due in one hour, a tracker update tomorrow and a non-urgent formatting change has no deadline. What should you generally prioritise?",
        "is_correct": true,
        "category_id": "cat_productivity_data",
        "question_id": "PD2",
        "user_choice": 3,
        "category_name": "Productivity & Data Management",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "=COUNT(C2:C15)",
          "=SUM(C2:C15)",
          "=TOTAL(C2:C15)",
          "=JOIN(C2:C15)"
        ],
        "question": "Which formula adds values in C2 through C15?",
        "is_correct": true,
        "category_id": "cat_microsoft_excel",
        "question_id": "XL1",
        "user_choice": 1,
        "category_name": "Microsoft Excel",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Creating a presentation",
          "Changing font colour",
          "Deleting duplicate rows automatically",
          "Restricting entries to approved options such as status values"
        ],
        "question": "What is data validation useful for in a shared tracker?",
        "is_correct": true,
        "category_id": "cat_google_sheets",
        "question_id": "GS5",
        "user_choice": 3,
        "category_name": "Google Sheets",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Listen, document relevant facts appropriately and escalate through the proper channel",
          "Promise an outcome before reviewing it",
          "Dismiss it as personal opinion",
          "Discuss it openly with the whole team"
        ],
        "question": "A team member raises a concern about unfair treatment. What should you do?",
        "is_correct": true,
        "category_id": "cat_role_specific_lead_pm",
        "question_id": "RL4",
        "user_choice": 0,
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "=TOTAL(B2:B20)",
          "=SUM(B2:B20)",
          "=COUNT(B2:B20)",
          "=ADD(B2:B20)"
        ],
        "question": "Which formula adds values from B2 to B20?",
        "is_correct": true,
        "category_id": "cat_google_sheets",
        "question_id": "GS4",
        "user_choice": 1,
        "category_name": "Google Sheets",
        "correct_index": 1
      },
      {
        "marks": 0.0,
        "options": [
          "Bcc",
          "Cc",
          "To",
          "Reply"
        ],
        "question": "You need to email several recipients without revealing their addresses to one another. Which field should you use?",
        "is_correct": false,
        "category_id": "cat_gmail_calendar",
        "question_id": "GC2",
        "user_choice": 1,
        "category_name": "Gmail & Google Calendar",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Convert headings into images",
          "Format every heading differently",
          "Use spaces to position headings",
          "Use built-in heading styles"
        ],
        "question": "How can you keep headings consistent in a long document?",
        "is_correct": true,
        "category_id": "cat_google_docs_slides",
        "question_id": "GD3",
        "user_choice": 3,
        "category_name": "Google Docs & Slides",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Every detail from speaker notes",
          "Several long paragraphs in tiny font",
          "One clear message supported by concise points or visuals",
          "Multiple unrelated topics"
        ],
        "question": "What should a clear presentation slide generally contain?",
        "is_correct": true,
        "category_id": "cat_google_docs_slides",
        "question_id": "GD4",
        "user_choice": 2,
        "category_name": "Google Docs & Slides",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "The first review is complete; I found two discrepancies and will share the corrected file by 4 PM.",
          "Why is nobody replying?",
          "Working on it",
          "Done"
        ],
        "question": "Which is the clearest workplace update?",
        "is_correct": true,
        "category_id": "cat_slack_communication",
        "question_id": "SL4",
        "user_choice": 0,
        "category_name": "Slack & Workplace Communication Tools",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "review",
          "reviewed",
          "reviews",
          "reviewing"
        ],
        "question": "Choose the correct word: “Please _____ the updated report before the meeting.”",
        "is_correct": true,
        "category_id": "cat_english_communication",
        "question_id": "EN2",
        "user_choice": 0,
        "category_name": "English & Professional Communication",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Rely on memory",
          "Enter quickly without checking",
          "Copy values from unrelated records",
          "Use a consistent source, follow the required format and verify entries"
        ],
        "question": "Which practice best reduces data-entry errors?",
        "is_correct": true,
        "category_id": "cat_productivity_data",
        "question_id": "PD5",
        "user_choice": 3,
        "category_name": "Productivity & Data Management",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Forward it to everyone",
          "Send it immediately",
          "Verify sender identity and authorisation through an approved channel",
          "Reply with the information but remove the subject"
        ],
        "question": "An unfamiliar sender requests confidential employee information. What should you do?",
        "is_correct": true,
        "category_id": "cat_gmail_calendar",
        "question_id": "GC4",
        "user_choice": 2,
        "category_name": "Gmail & Google Calendar",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Editing",
          "Presenting",
          "Offline",
          "Suggesting"
        ],
        "question": "Which Docs mode lets colleagues suggest changes without directly editing the original text?",
        "is_correct": true,
        "category_id": "cat_google_docs_slides",
        "question_id": "GD1",
        "user_choice": 3,
        "category_name": "Google Docs & Slides",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Delete one record",
          "Assume they are duplicates",
          "Verify against the source before making changes",
          "Ignore the difference"
        ],
        "question": "Two records have the same employee name but different employee IDs. What should you do?",
        "is_correct": true,
        "category_id": "cat_productivity_data",
        "question_id": "PD1",
        "user_choice": 2,
        "category_name": "Productivity & Data Management",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Wrap text",
          "Protect range",
          "Insert chart",
          "Freeze row"
        ],
        "question": "How do you keep the header row visible while scrolling?",
        "is_correct": true,
        "category_id": "cat_google_sheets",
        "question_id": "GS3",
        "user_choice": 3,
        "category_name": "Google Sheets",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "=COUNT(A2:A50)",
          "=SUM(A2:A50)",
          "=COUNTA(A2:A50)",
          "=AVERAGE(A2:A50)"
        ],
        "question": "Names are listed in A2:A50. Which formula counts populated name cells?",
        "is_correct": true,
        "category_id": "cat_google_sheets",
        "question_id": "GS8",
        "user_choice": 2,
        "category_name": "Google Sheets",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Merge cells",
          "Conditional formatting",
          "Filter",
          "Version history"
        ],
        "question": "Which feature displays only rows where status is “In Progress”?",
        "is_correct": true,
        "category_id": "cat_google_sheets",
        "question_id": "GS2",
        "user_choice": 2,
        "category_name": "Google Sheets",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Your email signature",
          "Only your calendar colour",
          "Correct date, time zone and attendee availability",
          "Attachment size"
        ],
        "question": "A meeting includes colleagues in different time zones. What should you check before sending the invite?",
        "is_correct": true,
        "category_id": "cat_gmail_calendar",
        "question_id": "GC3",
        "user_choice": 2,
        "category_name": "Gmail & Google Calendar",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Editor by default",
          "Owner",
          "Editor",
          "Viewer"
        ],
        "question": "An external recipient only needs to read a document. Which permission is most appropriate?",
        "is_correct": true,
        "category_id": "cat_google_docs_slides",
        "question_id": "GD5",
        "user_choice": 3,
        "category_name": "Google Docs & Slides",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Do this.",
          "Reply fast.",
          "Thank you for your help. Please let me know if any clarification is required.",
          "That's all."
        ],
        "question": "Choose the best closing line for a professional email requesting information.",
        "is_correct": true,
        "category_id": "cat_english_communication",
        "question_id": "EN8",
        "user_choice": 2,
        "category_name": "English & Professional Communication",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Whether it contains confidential or personal data and whether the recipient is authorised",
          "Only font size",
          "Whether the filename is short",
          "Whether every cell has colour"
        ],
        "question": "Before sharing a spreadsheet externally, what should you check?",
        "is_correct": true,
        "category_id": "cat_productivity_data",
        "question_id": "PD3",
        "user_choice": 0,
        "category_name": "Productivity & Data Management",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Change another employee’s work",
          "Start an unrelated task without informing anyone",
          "Check pending priorities or whether the team needs support",
          "Stop communicating"
        ],
        "question": "You finish a task earlier than expected. What is the most productive next step?",
        "is_correct": true,
        "category_id": "cat_productivity_data",
        "question_id": "PD6",
        "user_choice": 2,
        "category_name": "Productivity & Data Management",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Wrap Text",
          "Find and Replace",
          "Text to Columns",
          "Freeze Panes"
        ],
        "question": "How do you keep the top row visible while scrolling?",
        "is_correct": true,
        "category_id": "cat_microsoft_excel",
        "question_id": "XL4",
        "user_choice": 3,
        "category_name": "Microsoft Excel",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Avoid communicating the constraint",
          "Review priority, skill fit, capacity and deadlines, then align with stakeholders",
          "Promise both teams full capacity",
          "Allocate people randomly"
        ],
        "question": "Two urgent projects need the same limited resources. What is best?",
        "is_correct": true,
        "category_id": "cat_role_specific_lead_pm",
        "question_id": "RL3",
        "user_choice": 1,
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_index": 1
      },
      {
        "marks": 0.0,
        "options": [
          "=COUNTA(A2:A50)",
          "=COUNTBLANK(A2:A50)",
          "=SUM(A2:A50)",
          "=COUNT(A2:A50)"
        ],
        "question": "Which formula counts non-empty cells in A2:A50, including text?",
        "is_correct": false,
        "category_id": "cat_google_sheets",
        "question_id": "GS1",
        "user_choice": 3,
        "category_name": "Google Sheets",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Page Layout",
          "Remove Duplicates or Conditional Formatting to highlight duplicates",
          "Freeze Panes only",
          "Spell Check"
        ],
        "question": "Which feature can help identify repeated employee IDs?",
        "is_correct": true,
        "category_id": "cat_microsoft_excel",
        "question_id": "XL2",
        "user_choice": 1,
        "category_name": "Microsoft Excel",
        "correct_index": 1
      },
      {
        "marks": 1.0,
        "options": [
          "Follow-up: Project Allocation Update – 16 Nov",
          "Please read",
          "Urgent!!!",
          "Hello"
        ],
        "question": "Which subject line is clearest for requesting an update?",
        "is_correct": true,
        "category_id": "cat_gmail_calendar",
        "question_id": "GC1",
        "user_choice": 0,
        "category_name": "Gmail & Google Calendar",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "Please share the revised tracker by 3 PM so I can consolidate the updates.",
          "You didn't send it.",
          "Send it now.",
          "I need that thing ASAP."
        ],
        "question": "Which sentence is clearest and most professional?",
        "is_correct": true,
        "category_id": "cat_english_communication",
        "question_id": "EN3",
        "user_choice": 0,
        "category_name": "English & Professional Communication",
        "correct_index": 0
      },
      {
        "marks": 1.0,
        "options": [
          "=JOIN(C2,\"Pending\")",
          "=COUNTIF(C2,100%)",
          "=IF(C2=100%,\"Complete\",\"Pending\")",
          "=SUM(C2,\"Complete\")"
        ],
        "question": "Which formula returns “Complete” if C2 is 100%, otherwise “Pending”?",
        "is_correct": true,
        "category_id": "cat_google_sheets",
        "question_id": "GS7",
        "user_choice": 2,
        "category_name": "Google Sheets",
        "correct_index": 2
      },
      {
        "marks": 1.0,
        "options": [
          "Send repeated messages until they reply",
          "Mention the entire company",
          "Post their personal details",
          "Use a relevant channel or thread, mention them and provide context"
        ],
        "question": "You need to notify a colleague about an action assigned to them. What is appropriate?",
        "is_correct": true,
        "category_id": "cat_slack_communication",
        "question_id": "SL2",
        "user_choice": 3,
        "category_name": "Slack & Workplace Communication Tools",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Page setup",
          "Explore",
          "Word count",
          "Version history"
        ],
        "question": "Which feature lets you view or restore an earlier document version?",
        "is_correct": true,
        "category_id": "cat_google_docs_slides",
        "question_id": "GD2",
        "user_choice": 3,
        "category_name": "Google Docs & Slides",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Combine both yourself",
          "Choose the shorter one",
          "Use whichever you saw first",
          "Ask the project owner to confirm the current approved version"
        ],
        "question": "You receive two conflicting versions of a project guideline. What is best?",
        "is_correct": true,
        "category_id": "cat_productivity_data",
        "question_id": "PD4",
        "user_choice": 3,
        "category_name": "Productivity & Data Management",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "That makes no sense.",
          "You're always wrong.",
          "I won't do it.",
          "I see your point. Could we also consider this alternative because…"
        ],
        "question": "How should you disagree with a colleague?",
        "is_correct": true,
        "category_id": "cat_english_communication",
        "question_id": "EN6",
        "user_choice": 3,
        "category_name": "English & Professional Communication",
        "correct_index": 3
      },
      {
        "marks": 1.0,
        "options": [
          "Confirm the updated requirement, communicate it to affected team members and clarify when it takes effect",
          "Assume everyone will notice",
          "Continue with the old guideline without checking",
          "Wait for errors to appear"
        ],
        "question": "A project requirement changes after work has started. What should the lead do?",
        "is_correct": true,
        "category_id": "cat_role_specific_lead_pm",
        "question_id": "RL2",
        "user_choice": 0,
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_index": 0
      }
    ],
    "category_breakdown": {
      "cat_google_sheets": {
        "score": 7.0,
        "max_score": 8.0,
        "category_name": "Google Sheets",
        "correct_count": 7,
        "total_questions": 8,
        "accuracy_percent": 87.5
      },
      "cat_gmail_calendar": {
        "score": 3.0,
        "max_score": 4.0,
        "category_name": "Gmail & Google Calendar",
        "correct_count": 3,
        "total_questions": 4,
        "accuracy_percent": 75.0
      },
      "cat_microsoft_excel": {
        "score": 5.0,
        "max_score": 5.0,
        "category_name": "Microsoft Excel",
        "correct_count": 5,
        "total_questions": 5,
        "accuracy_percent": 100.0
      },
      "cat_productivity_data": {
        "score": 6.0,
        "max_score": 6.0,
        "category_name": "Productivity & Data Management",
        "correct_count": 6,
        "total_questions": 6,
        "accuracy_percent": 100.0
      },
      "cat_google_docs_slides": {
        "score": 5.0,
        "max_score": 5.0,
        "category_name": "Google Docs & Slides",
        "correct_count": 5,
        "total_questions": 5,
        "accuracy_percent": 100.0
      },
      "cat_slack_communication": {
        "score": 4.0,
        "max_score": 4.0,
        "category_name": "Slack & Workplace Communication Tools",
        "correct_count": 4,
        "total_questions": 4,
        "accuracy_percent": 100.0
      },
      "cat_english_communication": {
        "score": 8.0,
        "max_score": 8.0,
        "category_name": "English & Professional Communication",
        "correct_count": 8,
        "total_questions": 8,
        "accuracy_percent": 100.0
      },
      "cat_role_specific_lead_pm": {
        "score": 4.0,
        "max_score": 4.0,
        "category_name": "Role-Specific: Team Leads, Reviewers & PMs",
        "correct_count": 4,
        "total_questions": 4,
        "accuracy_percent": 100.0
      }
    },
    "total_marks_obtained": 42.0,
    "total_marks_possible": 44.0
  },
  "created_at": "2026-11-30T19:40:33.693234+00:00",
  "updated_at": "2026-11-30T19:51:26.528156+00:00"
}
```

### `assessment_enrollments` (total rows: `475`)

```json
{
  "id": 653,
  "assignment_id": 2,
  "assessment_id": 4,
  "employee_id": 70,
  "status": "passed",
  "deadline": null,
  "extra_attempts": 0,
  "max_attempts_snapshot": 1,
  "created_at": "2026-11-30T10:03:13.164299+00:00",
  "updated_at": "2026-11-30T11:40:23.452474+00:00",
  "last_reminded_at": "2026-11-30T10:21:34.435996+00:00"
}
```

### `assessment_logs` (total rows: `184`)

```json
{
  "id": 1,
  "attempt_id": 1,
  "event_type": "window_blur",
  "event_time": "2026-11-26T13:01:25.329757+00:00",
  "details": {
    "timestamp": "2026-11-26T13:01:25.265Z"
  }
}
```

### `assessment_recordings` (total rows: `18`)

```json
{
  "id": 4,
  "attempt_id": 4,
  "video_storage_path": "assessments/4/proctoring.webm",
  "file_size_bytes": null,
  "status": "ready",
  "expires_at": "2026-12-03T13:55:48.274401+00:00",
  "purged_at": null,
  "created_at": "2026-11-26T13:55:45.496579+00:00",
  "updated_at": "2026-11-26T13:55:48.274401+00:00"
}
```

### `assessments` (total rows: `3`)

```json
{
  "id": 2,
  "title": "Aptitude & English Sample Test",
  "description": "Sample screening test: 10 aptitude + 10 English questions. Safe to archive after testing.",
  "test_type": "mcq",
  "status": "archived",
  "version": 3,
  "duration_minutes": 20,
  "passing_score": 50.0,
  "max_attempts": 2,
  "test_config": {
    "mode": "category_pooled",
    "categories": [
      {
        "name": "Apptitude",
        "questions": [
          {
            "marks": 1,
            "options": [
              "6 seconds",
              "8 seconds",
              "9 seconds",
              "10 seconds"
            ],
            "question": "A train 120 m long runs at 54 km/h. How long does it take to cross a pole?",
            "explanation": "54 km/h = 15 m/s, so time = 120 / 15 = 8 seconds.",
            "question_id": "apt_01",
            "correct_index": 1
          },
          {
            "marks": 1,
            "options": [
              "150",
              "200",
              "250",
              "300"
            ],
            "question": "If 20% of a number is 50, what is the number?",
            "explanation": "Number = 50 / 0.20 = 250.",
            "question_id": "apt_02",
            "correct_index": 2
          },
          {
            "marks": 1,
            "options": [
              "42",
              "40",
              "44",
              "48"
            ],
            "question": "Find the next number: 2, 6, 12, 20, 30, ?",
            "explanation": "Differences are 4, 6, 8, 10, so the next difference is 12 and 30 + 12 = 42.",
            "question_id": "apt_03",
            "correct_index": 0
          },
          {
            "marks": 1,
            "options": [
              "15",
              "16",
              "18",
              "17"
            ],
            "question": "The average of four numbers is 15. A fifth number, 25, is added. What is the new average?",
            "explanation": "Total = 60 + 25 = 85, and 85 / 5 = 17.",
            "question_id": "apt_04",
            "correct_index": 3
          },
          {
            "marks": 1,
            "options": [
              "5",
              "6",
              "7.5",
              "12"
            ],
            "question": "A can finish a job in 10 days and B in 15 days. Working together, how many days do they need?",
            "explanation": "Combined rate = 1/10 + 1/15 = 1/6 per day, so 6 days.",
            "question_id": "apt_05",
            "correct_index": 1
          },
          {
            "marks": 1,
            "options": [
              "Rs 240",
              "Rs 360",
              "Rs 300",
              "Rs 180"
            ],
            "question": "Rs 720 is divided among three people in the ratio 5 : 4 : 3. What is the largest share?",
            "explanation": "One part = 720 / 12 = 60, so the largest share is 5 x 60 = Rs 300.",
            "question_id": "apt_06",
            "correct_index": 2
          },
          {
            "marks": 1,
            "options": [
              "Rs 1,200",
              "Rs 1,000",
              "Rs 1,500",
              "Rs 1,600"
            ],
            "question": "What is the simple interest on Rs 5,000 at 8% per annum for 3 years?",
            "explanation": "SI = 5000 x 8 x 3 / 100 = Rs 1,200.",
            "question_id": "apt_07",
            "correct_index": 0
          },
          {
            "marks": 1,
            "options": [
              "4-14-7",
              "4-15-6",
              "5-15-7",
              "4-15-7"
            ],
            "question": "If CAT is coded as 3-1-20 (position of each letter), how is DOG coded?",
            "explanation": "D = 4, O = 15, G = 7.",
            "question_id": "apt_08",
            "correct_index": 3
          },
          {
            "marks": 1,
            "options": [
              "27",
              "64",
              "100",
              "125"
            ],
            "question": "Which number does not belong in this list: 8, 27, 64, 100, 125?",
            "explanation": "All others are perfect cubes (2^3, 3^3, 4^3, 5^3); 100 is not.",
            "question_id": "apt_09",
            "correct_index": 2
          },
          {
            "marks": 1,
            "options": [
              "1/2",
              "1/3",
              "2/3",
              "1/6"
            ],
            "question": "A fair die is rolled once. What is the probability of getting a prime number?",
            "explanation": "Primes on a die are 2, 3 and 5, so the probability is 3/6 = 1/2.",
            "question_id": "apt_10",
            "correct_index": 0
          }
        ],
        "pick_count": 5,
        "category_id": "cat_aptitude",
        "description": "Quantitative and logical reasoning"
      },
      {
        "name": "English",
        "questions": [
          {
            "marks": 1,
            "options": [
              "She is working here since 2020.",
              "She has been working here since 2020.",
              "She was working here since 2020.",
              "She have been working here since 2020."
            ],
            "question": "Choose the correct sentence.",
            "explanation": "'Since' with a continuing action needs the present perfect continuous.",
            "question_id": "eng_01",
            "correct_index": 1
          },
          {
            "marks": 1,
            "options": [
              "are",
              "is",
              "were",
              "be"
            ],
            "question": "Neither of the two answers ___ correct.",
            "explanation": "'Neither' takes a singular verb.",
            "question_id": "eng_02",
            "correct_index": 1
          },
          {
            "marks": 1,
            "options": [
              "Slow",
              "Weak",
              "Quick",
              "Heavy"
            ],
            "question": "Choose the word closest in meaning to 'RAPID'.",
            "explanation": "Rapid means fast or quick.",
            "question_id": "eng_03",
            "correct_index": 2
          },
          {
            "marks": 1,
            "options": [
              "Rare",
              "Limited",
              "Meagre",
              "Abundant"
            ],
            "question": "Choose the word opposite in meaning to 'SCARCE'.",
            "explanation": "Scarce means in short supply; the opposite is abundant.",
            "question_id": "eng_04",
            "correct_index": 3
          },
          {
            "marks": 1,
            "options": [
              "The project was completed by the team.",
              "The project is completed by the team.",
              "The project had completed by the team.",
              "The team was completed by the project."
            ],
            "question": "Change to passive voice: 'The team completed the project.'",
            "explanation": "Simple past active becomes 'was + past participle' in the passive.",
            "question_id": "eng_05",
            "correct_index": 0
          },
          {
            "marks": 1,
            "options": [
              "He said that I am tired.",
              "He said that he is tired.",
              "He said that he was tired.",
              "He said that I was tired."
            ],
            "question": "Change to indirect speech: He said, \"I am tired.\"",
            "explanation": "Present tense shifts to past and the pronoun changes in reported speech.",
            "question_id": "eng_06",
            "correct_index": 2
          },
          {
            "marks": 1,
            "options": [
              "in",
              "at",
              "of",
              "on"
            ],
            "question": "She is very good ___ mathematics.",
            "explanation": "The correct collocation is 'good at'.",
            "question_id": "eng_07",
            "correct_index": 1
          },
          {
            "marks": 1,
            "options": [
              "Receive",
              "Recieve",
              "Receeve",
              "Receve"
            ],
            "question": "Choose the correct spelling.",
            "explanation": "Remember: 'i' before 'e' except after 'c'.",
            "question_id": "eng_08",
            "correct_index": 0
          },
          {
            "marks": 1,
            "options": [
              "a",
              "the",
              "no article",
              "an"
            ],
            "question": "He is ___ honest man.",
            "explanation": "'Honest' starts with a vowel sound, so 'an' is used.",
            "question_id": "eng_09",
            "correct_index": 3
          },
          {
            "marks": 1,
            "options": [
              "am",
              "was",
              "were",
              "will be"
            ],
            "question": "If I ___ you, I would accept the offer.",
            "explanation": "Second conditional uses 'were' for all subjects in formal grammar.",
            "question_id": "eng_10",
            "correct_index": 2
          }
        ],
        "pick_count": 5,
        "category_id": "cat_english",
        "description": "Grammar, vocabulary and usage"
      }
    ],
    "shuffle_options": true,
    "shuffle_questions": true
  },
  "proctoring_config": {
    "require_camera": true,
    "max_tab_switches": 3
  },
  "created_by": null,
  "created_at": "2026-11-26T12:40:59.337121+00:00",
  "updated_at": "2026-12-01T05:56:59.163594+00:00"
}
```

### `assignments` (total rows: `2`)

```json
{
  "id": 2,
  "cluster_id": 2,
  "assessment_id": 4,
  "deadline": "2026-12-07T18:29:59+00:00",
  "relative_due_days": null,
  "is_active": true,
  "created_by": 389,
  "created_at": "2026-11-30T10:03:13.164299+00:00",
  "updated_at": "2026-11-30T10:03:13.164299+00:00"
}
```

### `audit_logs` (total rows: `1854`)

```json
{
  "id": 9879,
  "actor_id": 1,
  "actor_name": "Admin User",
  "actor_email": "admin@autonex.com",
  "actor_role": "admin",
  "action": "salary_record.status_updated",
  "action_type": "Updated",
  "category": "Payroll",
  "entity_type": "salary",
  "entity_id": 367,
  "entity_name": "Aadit Suryawanshi ",
  "subject_employee_id": null,
  "subject_name": null,
  "details": null,
  "summary": "Changed salary record status to Inactive for Aadit Suryawanshi ",
  "ip": null,
  "user_agent": null,
  "created_at": "2026-11-24T10:02:03.659641"
}
```

### `chat_conversations` (total rows: `18`)

```json
{
  "id": "f496e6f5-154a-4dd4-aaad-4ddb4cc61310",
  "user_id": 50,
  "created_at": "2026-06-24T13:39:04.055614",
  "updated_at": "2026-06-24T13:39:04.055614"
}
```

### `chat_messages` (total rows: `45`)

```json
{
  "id": 1,
  "conversation_id": "f496e6f5-154a-4dd4-aaad-4ddb4cc61310",
  "role": "user",
  "content": "How many leaves do I have?",
  "tool_calls": null,
  "tool_results": null,
  "created_at": "2026-06-24T13:39:04.055614"
}
```

### `cluster_members` (total rows: `474`)

```json
{
  "cluster_id": 1,
  "employee_id": 586,
  "added_at": "2026-11-26T11:36:44.199636+00:00"
}
```

### `clusters` (total rows: `2`)

```json
{
  "id": 2,
  "name": "Pre-Test (General Skills & Competencies)",
  "description": null,
  "dynamic_scope": "everyone",
  "dynamic_scopes": [
    "everyone"
  ],
  "joined_on_or_after": null,
  "is_archived": false,
  "created_by": 389,
  "created_at": "2026-11-30T09:17:11.128463+00:00",
  "updated_at": "2026-11-30T09:17:11.128463+00:00",
  "purpose": "assessment"
}
```

### `company_settings` (total rows: `7`)

```json
{
  "id": 3,
  "key": "company_perks",
  "value": "Our office amenities include complimentary lunch to support a comfortable daily work environment.\nWe host monthly team dinners and social outings to foster strong collaboration and team cohesion.\nWe o...(truncated)",
  "updated_by": 1,
  "updated_at": "2026-06-18T05:45:24.200556"
}
```

### `daily_checkins` (total rows: `19086`)

```json
{
  "id": 60,
  "employee_id": 92,
  "checkin_date": "2026-09-01",
  "work_mode": "WFO",
  "project_ids": [
    68,
    190
  ],
  "mood": "okay",
  "checked_in_at": "2026-09-01T08:58:31.426199+00:00",
  "checked_out_at": null,
  "pm_confirmed_at": null,
  "pm_confirmed_by": null,
  "created_at": "2026-09-01T08:58:31.373271+00:00",
  "updated_at": "2026-09-01T08:58:31.373271+00:00",
  "office_floor": null,
  "lunch_preference": null,
  "tiffin_type": null,
  "device_type": null
}
```

### `daily_checkins_2026_09` (total rows: `5498`)

```json
{
  "id": 60,
  "employee_id": 92,
  "checkin_date": "2026-09-01",
  "work_mode": "WFO",
  "project_ids": [
    68,
    190
  ],
  "mood": "okay",
  "checked_in_at": "2026-09-01T08:58:31.426199+00:00",
  "checked_out_at": null,
  "pm_confirmed_at": null,
  "pm_confirmed_by": null,
  "created_at": "2026-09-01T08:58:31.373271+00:00",
  "updated_at": "2026-09-01T08:58:31.373271+00:00",
  "office_floor": null,
  "lunch_preference": null,
  "tiffin_type": null,
  "device_type": null
}
```

### `daily_checkins_2026_10` (total rows: `6207`)

```json
{
  "id": 5612,
  "employee_id": 225,
  "checkin_date": "2026-10-01",
  "work_mode": "WFH",
  "project_ids": [
    68
  ],
  "mood": "great",
  "checked_in_at": "2026-10-01T02:34:46.870073+00:00",
  "checked_out_at": null,
  "pm_confirmed_at": null,
  "pm_confirmed_by": null,
  "created_at": "2026-10-01T02:34:46.861773+00:00",
  "updated_at": "2026-10-01T02:34:46.861773+00:00",
  "office_floor": null,
  "lunch_preference": null,
  "tiffin_type": null,
  "device_type": null
}
```

### `daily_checkins_2026_11` (total rows: `6651`)

```json
{
  "id": 11817,
  "employee_id": 80,
  "checkin_date": "2026-11-01",
  "work_mode": "WFH",
  "project_ids": [
    212
  ],
  "mood": "great",
  "checked_in_at": "2026-11-01T05:54:24.098804+00:00",
  "checked_out_at": null,
  "pm_confirmed_at": null,
  "pm_confirmed_by": null,
  "created_at": "2026-11-01T05:54:24.100713+00:00",
  "updated_at": "2026-11-01T05:54:24.100713+00:00",
  "office_floor": null,
  "lunch_preference": null,
  "tiffin_type": null,
  "device_type": null
}
```

### `daily_checkins_2026_12` (total rows: `730`)

```json
{
  "id": 18476,
  "employee_id": 330,
  "checkin_date": "2026-12-01",
  "work_mode": "WFH",
  "project_ids": [
    58,
    273
  ],
  "mood": "great",
  "checked_in_at": "2026-11-30T18:30:09.240488+00:00",
  "checked_out_at": null,
  "pm_confirmed_at": null,
  "pm_confirmed_by": null,
  "created_at": "2026-11-30T18:30:09.249483+00:00",
  "updated_at": "2026-11-30T18:30:09.249483+00:00",
  "office_floor": null,
  "lunch_preference": null,
  "tiffin_type": null,
  "device_type": null
}
```

### `daily_sheets` (total rows: `130`)

```json
{
  "id": 194,
  "sub_project_id": null,
  "main_project_id": 125,
  "batch_name": null,
  "is_sub_project": false,
  "previous_daily_sheet_id": null,
  "name": "Bearing Pick and Place V3",
  "client": "Agility",
  "project_type": "Full",
  "total_tasks": 0,
  "estimated_time_per_task": 0.0233333333333333,
  "required_expertise": [],
  "assigned_employee_ids": [
    202
  ],
  "start_date": "2026-08-10",
  "end_date": null,
  "daily_target": 0,
  "project_duration_weeks": 0,
  "project_duration_days": 0,
  "required_manpower": 1,
  "allocated_employees": 2,
  "priority": "P2",
  "project_status": "active",
  "created_at": "2026-08-26T14:02:18.381765",
  "updated_at": "2026-09-07T09:15:42.633955",
  "is_annotation": false,
  "encord_project_hash": "<REDACTED>",
  "sentiment": null,
  "annotators_total": 7,
  "workforce_annotators": 0,
  "autonex_annotators": 0,
  "autonex_reviewers": 0,
  "workforce_reviewers": 0,
  "qc_count": 0,
  "review_time_per_task": 0.0166666666666667,
  "gearing_ratio": 0.0,
  "workforce_vendors": [
    "qualitas"
  ],
  "project_types": {
    "Annotation Types (By Data)": "Video Segmentation"
  },
  "developers_count": 0,
  "team_lead_count": 0,
  "team_manager_count": 1,
  "others_count": 0
}
```

### `email_otp_verifications` (total rows: `3`)

```json
{
  "id": "c73bb5df-7296-4a03-8808-8c2738df0ee7",
  "employee_id": 150,
  "new_email": "jayantijena2023@gmail.com",
  "encrypted_otp": "<REDACTED>",
  "expires_at": "2026-10-07T06:41:42.844503+00:00",
  "attempts": 0,
  "created_at": "2026-10-07T06:31:41.371741+00:00"
}
```

### `employee_badge_logs` (total rows: `806`)

```json
{
  "id": 1,
  "employee_badge_id": 1,
  "employee_id": 95,
  "badge_code": "tenure_3_months",
  "action": "awarded",
  "period_start": null,
  "period_end": null,
  "details": {
    "based_on": "created_at",
    "created_at": "2026-04-14",
    "months": 3
  },
  "actor_id": null,
  "created_at": "2026-08-13T08:37:48.786680"
}
```

### `employee_badges` (total rows: `330`)

```json
{
  "id": 1,
  "employee_id": 95,
  "badge_code": "tenure_3_months",
  "period_start": null,
  "period_end": null,
  "expires_at": null,
  "status": "active",
  "awarded_at": "2026-08-13T08:37:48.786680",
  "awarded_by": null,
  "meta": {
    "based_on": "created_at",
    "created_at": "2026-04-14",
    "months": 3
  },
  "created_at": "2026-08-13T08:37:48.786680",
  "updated_at": "2026-08-13T08:37:48.786680"
}
```

### `employee_documents` (total rows: `172`)

```json
{
  "id": 1,
  "employee_id": 95,
  "doc_type": "internship_offer_letter",
  "file_url": null,
  "file_name": "internship_offer_letter_v1.pdf",
  "version": 1,
  "source": "generated",
  "uploaded_by": null,
  "is_active": true,
  "generated_at": "2026-09-08T07:43:17.908016",
  "created_at": "2026-09-08T07:43:17.421737"
}
```

### `employee_notes` (total rows: `11`)

```json
{
  "id": 10,
  "employee_id": 220,
  "type": "complaint",
  "title": "Testing",
  "content": "Testing",
  "severity": "medium",
  "status": "resolved",
  "issued_by": 1,
  "issued_at": "2026-08-13T11:56:15.012605",
  "resolved_at": "2026-08-13T11:56:22.257412",
  "resolved_by": 1,
  "resolution_note": null,
  "created_at": "2026-08-13T11:56:15.012605",
  "updated_at": "2026-08-13T11:56:24.029476"
}
```

### `employees` (total rows: `536`)

```json
{
  "id": 578,
  "name": "Pallavi Chunletia",
  "email": "pallavi.chunletia1@gmail.com",
  "razorpay_email": null,
  "phone": "+91 9653259208",
  "employee_type": "Intern",
  "designation": "Annotator/ Reviewer",
  "working_hours_per_day": 8.0,
  "weekly_availability": 40.0,
  "skills": [
    "Robotics Annotation"
  ],
  "slack_user_id": "U0CK8K276CF",
  "productivity_baseline": 1.0,
  "status": "active",
  "created_at": "2026-11-20T18:20:13.713541",
  "updated_at": "2026-11-25T13:09:41.068443",
  "slack_email": null,
  "project_experience": null,
  "work_description": null,
  "base_salary": null,
  "previous_employee_type": null,
  "converted_to_fulltime_at": null,
  "converted_by": null,
  "base_salary_enc": null,
  "mentor_id": null,
  "avatar_url": null,
  "encord_id": "annotator687_theta@encord.ai",
  "work_model": "WFO",
  "internship_end_date": null,
  "date_of_joining": null
}
```

### `encord_daily_activity` (total rows: `1113`)

```json
{
  "id": 1,
  "sub_project_id": 219,
  "encord_project_hash": "<REDACTED>",
  "metric_date": "2026-11-11",
  "user_email": "annotator163_phi@encord.ai",
  "tasks_submitted": 2,
  "labels_created": 0,
  "review_actions": 0,
  "created_at": "2026-11-12T18:00:21.798564",
  "updated_at": "2026-11-12T18:00:21.798564"
}
```

### `encord_daily_time_spent` (total rows: `69847`)

```json
{
  "id": 1264,
  "sub_project_id": 126,
  "encord_project_hash": "<REDACTED>",
  "metric_date": "2026-07-01",
  "user_email": "teammanager75_beta@encord.ai",
  "project_user_role": "TEAM_MANAGER",
  "workflow_stage": "Annotate 2",
  "time_spent_seconds": 12178,
  "created_at": "2026-07-24T15:47:48.241119",
  "updated_at": "2026-07-24T15:47:48.241119"
}
```

### `encord_sync_logs` (total rows: `11`)

```json
{
  "id": "6a6c5b37-2aff-4674-85c5-b6f397942ce9",
  "employee_id": 107,
  "synced_by_id": 1,
  "status": "success",
  "date_range": "Current Month",
  "records_upserted": 0,
  "created_at": "2026-08-28T10:47:07.961881",
  "completed_at": "2026-08-28T17:18:39.097010"
}
```

### `guidelines` (total rows: `93`)

```json
{
  "id": 71,
  "main_project_id": 43,
  "sub_project_id": 153,
  "title": "Review 2 - Single Frame flow",
  "content": null,
  "file_name": "Review 2 - Single Frame flow.pdf",
  "file_url": "https://ajcynsqzablkvbqeihda.supabase.co/storage/v1/object/public/guidelines/1b73f99690d4452d89efd9464f29a768.pdf",
  "uploaded_by": 153,
  "created_at": "2026-07-29T10:02:32.987524",
  "updated_at": "2026-07-29T10:02:32.987524"
}
```

### `leaves` (total rows: `1605`)

```json
{
  "id": 28,
  "employee_id": 21,
  "leave_type": "casual_sick",
  "start_date": "2026-04-13",
  "end_date": "2026-04-13",
  "reason": "Suffering from stomach illness and vomiting",
  "status": "approved",
  "approved_by": 15,
  "razorpay_applied": true,
  "created_at": "2026-04-13T01:21:52.950329",
  "updated_at": "2026-04-13T10:16:09.575167",
  "flagged": false,
  "approval_remark": null,
  "is_half_day": false,
  "half_day_slot": null,
  "is_emergency": false,
  "slack_pm_message_ts": null,
  "slack_pm_channel_id": null,
  "is_special_case": false
}
```

### `main_projects` (total rows: `62`)

```json
{
  "id": 58,
  "name": "Boston Dynamics",
  "program_manager_id": 19,
  "description": null,
  "client": "Boston Dynamics",
  "project_type": "Full",
  "global_start_date": "2026-01-15",
  "tentative_duration_months": null,
  "status": "active",
  "created_at": "2026-06-12T13:05:00.803402",
  "updated_at": "2026-06-12T13:05:00.803402",
  "program_manager_ids": [
    19
  ],
  "is_annotation": false,
  "encord_project_hash": null,
  "sentiment": null
}
```

### `notifications` (total rows: `20138`)

```json
{
  "id": 3,
  "user_id": 15,
  "title": "New leave request from Karan Paigude",
  "message": "Karan Paigude has requested Paid Leave leave from 2026-04-20 to 2026-04-20 (no PM assigned).",
  "type": "leave_applied",
  "is_read": false,
  "created_at": "2026-04-06T07:44:01.854784"
}
```

### `office_ips` (total rows: `9`)

```json
{
  "id": 2,
  "ip_address": "103.54.189.22",
  "label": "smart_manufacturing_team",
  "updated_by": 1,
  "created_at": "2026-09-16T05:49:41.019850",
  "updated_at": "2026-09-16T06:02:11.638838",
  "floor": "Floor 7"
}
```

### `onboarding_modules` (total rows: `12`)

```json
{
  "id": 1,
  "title": "Orientation",
  "description": "Introduction to the Platform\n",
  "status": "PUBLISHED",
  "assessment_url": null,
  "order": 1,
  "created_at": "2026-06-15T07:32:26.084587",
  "updated_at": "2026-10-29T08:07:11.951527"
}
```

### `onboarding_pipeline` (total rows: `102`)

```json
{
  "id": 57,
  "candidate_id": 503,
  "project_id": null,
  "buddy_id": 10,
  "status": "cancelled",
  "started_at": "2026-10-23T04:59:54.207978",
  "evaluated_at": null,
  "eval_score": null,
  "eval_notes": null,
  "created_at": "2026-10-22T13:24:01.028802",
  "updated_at": "2026-11-16T08:38:19.638858",
  "sub_project_id": 257,
  "expected_eval_date": "2026-10-30"
}
```

### `onboarding_progress` (total rows: `3159`)

```json
{
  "id": 40,
  "user_id": 77,
  "module_id": 1,
  "section_id": 17,
  "completed_at": "2026-07-16T04:54:41.260588"
}
```

### `onboarding_quiz_attempts` (total rows: `3943`)

```json
{
  "id": 254,
  "user_id": 306,
  "question_id": 38,
  "section_id": 29,
  "chosen_index": 3,
  "is_correct": true,
  "attempted_at": "2026-08-14T03:02:51.967564"
}
```

### `onboarding_quiz_questions` (total rows: `16`)

```json
{
  "id": 21,
  "section_id": 18,
  "question": "What are the three specific numerical priority levels that can be associated with an internal task in Encord?",
  "options": [
    "10, 20, and 30",
    "0, 50, and 100",
    "1, 2, and 3",
    "100, 500, and 1000"
  ],
  "correct_option_index": 1
}
```

### `onboarding_sections` (total rows: `13`)

```json
{
  "id": 17,
  "module_id": 1,
  "title": "Navigation Encord",
  "description": "Introduction to the Platform\n",
  "video_url": "https://youtu.be/bzvOu0r4u5Q",
  "video_duration": null,
  "quiz_passing_score": 75,
  "order": 0
}
```

### `payroll_additional_payments` (total rows: `242`)

```json
{
  "id": 5907,
  "payroll_run_id": 5,
  "employee_id": 211,
  "amount": 21.0,
  "created_at": "2026-08-03T05:35:06.957908"
}
```

### `payroll_bonuses` (total rows: `7`)

```json
{
  "id": 1509,
  "payroll_run_id": 10,
  "employee_id": 32,
  "amount": 5000.0,
  "created_at": "2026-08-28T10:54:41.957732"
}
```

### `payroll_leave_adjustments` (total rows: `1136`)

```json
{
  "id": 8348,
  "payroll_run_id": 9,
  "employee_id": 24,
  "leave_id": 64,
  "deduct": true,
  "created_at": "2026-07-30T12:31:04.321394",
  "unpaid_days": 4,
  "unpaid_dates": "[\"2026-05-05\", \"2026-05-06\", \"2026-05-07\", \"2026-05-08\"]"
}
```

### `payroll_runs` (total rows: `8`)

```json
{
  "id": 9,
  "month": "2026-05",
  "status": "finalized",
  "working_days": 21,
  "notes": null,
  "processed_by": 1,
  "created_at": "2026-07-30T12:31:04.321394",
  "updated_at": "2026-07-30T12:31:04.321394",
  "finalized_at": "2026-07-30T12:31:03.224774",
  "finalized_by": 1,
  "reopened_at": null,
  "reopened_by": null
}
```

### `perf_evaluations` (total rows: `1146`)

```json
{
  "id": 178,
  "project_id": 68,
  "employee_id": 248,
  "period": "2026-07",
  "parameter_values": [
    {
      "name": "Quality of Work",
      "employee_rating": 5,
      "pm_rating": 4,
      "approved": true,
      "feedback": null
    },
    {
      "name": "Productivity & Efficiency",
      "employee_rating": 5,
      "pm_rating": 3,
      "approved": true,
      "feedback": null
    },
    {
      "name": "Communication Skills",
      "employee_rating": 5,
      "pm_rating": 3,
      "approved": true,
      "feedback": null
    },
    {
      "name": "Teamwork & Collaboration",
      "employee_rating": 5,
      "pm_rating": 3,
      "approved": true,
      "feedback": null
    },
    {
      "name": "Initiative & Problem Solving",
      "employee_rating": 5,
      "pm_rating": 3,
      "approved": true,
      "feedback": null
    }
  ],
  "contributions": null,
  "strengths": null,
  "improvements": null,
  "overall_rating": 3.2,
  "status": "reviewed",
  "submitted_by": 237,
  "reviewed_by": 37,
  "created_at": "2026-07-27T14:21:31.629874",
  "updated_at": "2026-07-28T05:17:07.342046",
  "overall_comment": "Initially, it was difficult to maintain the gearing ratio as I was a new joiner and had to adapt to a new platform, workflow, and annotation process. However, with consistent practice and experience, ...(truncated)",
  "employee_overall_rating": 5.0,
  "bonus_suggested": false,
  "bonus_note": null
}
```

### `perf_project_params` (total rows: `1`)

```json
{
  "id": 3,
  "project_id": 5,
  "params": [],
  "created_at": "2026-07-09T11:14:35.361775",
  "updated_at": "2026-07-09T11:22:02.127977"
}
```

### `performance_reviews` (total rows: `1`)

```json
{
  "id": 1,
  "employee_id": 5,
  "reviewer_id": 72,
  "review_type": "performance_review",
  "title": "Yutori Verifers + PM Portal",
  "content": "Nice work.",
  "rating": 4.0,
  "period": "April 2026",
  "created_at": "2026-05-14T11:37:11.635614",
  "updated_at": "2026-05-14T11:37:11.635614"
}
```

### `product_managers` (total rows: `9`)

```json
{
  "id": 1,
  "user_id": 14,
  "name": "Piyush Dharpure",
  "email": "piyush.dharpure@autonexai360.com",
  "skills": [
    "Yutori Annotation",
    "Robotics Annotation",
    "Development"
  ],
  "status": "active",
  "created_at": "2026-04-03T13:44:26.751601",
  "updated_at": "2026-04-03T13:44:26.751601",
  "razorpay_email": "dharpure.sr@gmail.com",
  "employment_type": "Full Time",
  "project_experience": "Yutori, Netflix POC, Skild POC, Development Projects, Rhoda AI, POC",
  "work_description": "Resource Sourcing, Project Management, Quality and Delivery Management"
}
```

### `referrals` (total rows: `38`)

```json
{
  "id": 2,
  "referrer_id": 27,
  "candidate_name": "Aditya Raj Pandey ",
  "candidate_email": "adityarajpandey62003@gmail.com",
  "candidate_phone": "7394026526",
  "candidate_linkedin": "https://www.linkedin.com/in/adityarajpandey067",
  "position_applied": "Data Scientist",
  "department": "Engineering",
  "relationship": "Family",
  "note": null,
  "status": "reviewing",
  "status_note": null,
  "created_at": "2026-04-26T12:28:20.428134",
  "updated_at": "2026-04-29T10:14:44.380727"
}
```

### `refresh_tokens` (total rows: `829`)

```json
{
  "id": 80947,
  "user_id": 369,
  "token": "<REDACTED>",
  "expires_at": "2026-12-02T13:17:53.380652",
  "created_at": "2026-11-25T13:17:53.169369"
}
```

### `salary` (total rows: `533`)

```json
{
  "id": 98,
  "full_name": "Anjali yadav",
  "status": "Active",
  "employment_type": "Full-time",
  "base_pay_annual": "gAAAAABqo9tukBwquIHwAGhvTZfGJkEG-OqPTk8V3yQJJYDtN76tZOUAbadmJaamG50LX-Qtu7xi072lcnkLxsuTcNarpBzxqA==",
  "optional_bonus_annual": "gAAAAABqo9tuSPqIq5cA1yqlc2Z24BMlIDx1Jz6s6_j5U1-Qt_ut9S3cC8Y8FNazl5mTapbMXmsKbTpuJtr4QFmePvfazd6CTg==",
  "base_pay_monthly": "gAAAAABqo9tuf52VkpUyP0WWnsD99ffQU2RUFv1RKZBgdoAib-VyxIv-8Z57yLxHH9DNg_S1b5hHxhwYkj6k9tB6Kj83xxRwsw==",
  "opt_bonus_monthly": "gAAAAABqo9tu1c9odAzuWx8UQp7pqB8kW4XKU4OUhEguGO9zIli9DYV7u7XsDxcjfEenbGAfEEgGgGlPc43SPjuubcRgZyHR_Q==",
  "employee_id": 206
}
```

### `signup_requests` (total rows: `477`)

```json
{
  "id": 461,
  "name": "Kirti Kishor Suryawanshi",
  "email": "kirtiisuryawanshii@gmail.com",
  "phone": "9833811524",
  "designation": "Annotator/ Reviewer",
  "employee_type": "Intern",
  "skills": [
    "Robotics Annotation"
  ],
  "reason": "",
  "status": "approved",
  "reviewed_by": 15,
  "reviewed_at": "2026-10-07T05:50:44.015070",
  "rejection_reason": null,
  "created_at": "2026-10-07T05:43:28.128259",
  "updated_at": "2026-10-07T05:50:43.601970"
}
```

### `skills` (total rows: `8`)

```json
{
  "id": 1,
  "name": "Yutori Annotation",
  "created_at": "2026-04-03T13:46:54.755262"
}
```

### `users` (total rows: `534`)

```json
{
  "id": 46,
  "email": "aayushmali737@gmail.com",
  "password_hash": "<REDACTED>",
  "name": "Aayush Mali",
  "role": "employee",
  "employee_id": 41,
  "skills": [
    "Robotics Data Collection",
    "Robotics Annotation",
    "Quality Review"
  ],
  "is_active": true,
  "password_reset_token_hash": null,
  "password_reset_expires_at": null,
  "created_at": "2026-04-03T13:43:06.424435",
  "updated_at": "2026-11-20T08:07:55.870397",
  "slack_email": "aayushmali14@gmail.com",
  "razorpay_email": "aayushmali737@gmail.com",
  "employment_type": "Full-time",
  "project_experience": "Robotics Data Collection",
  "work_description": "To generate 4 hours of feed to train AI models, with each feed being 1 minute long.",
  "must_change_password": "<REDACTED>",
  "token_version": "<REDACTED>"
}
```

### `vendors` (total rows: `14`)

```json
{
  "id": 1,
  "name": "amazo",
  "created_at": "2026-07-23T13:01:03.092197"
}
```

### `weekly_compensation_records` (total rows: `311`)

```json
{
  "id": 125,
  "employee_id": 434,
  "project_id": 68,
  "pm_id": null,
  "daily_checkin_id": 14597,
  "work_date": "2026-11-14",
  "payroll_month": "2026-11",
  "week_number": 46,
  "is_weekend": true,
  "portal_duration_seconds": null,
  "encord_duration_seconds": 0,
  "final_duration_seconds": 0,
  "is_final_time_overridden": false,
  "hourly_rate": 166.67,
  "calculated_payout": 0.0,
  "override_payout": null,
  "edit_note": null,
  "last_edited_by": null,
  "last_edited_at": null,
  "status": "pending",
  "approved_by": null,
  "approved_at": null,
  "is_locked": false,
  "payroll_run_id": null,
  "created_at": "2026-11-14T09:41:16.153466+00:00",
  "updated_at": "2026-11-14T09:41:16.153466+00:00"
}
```

### `wfh_requests` (total rows: `1228`)

```json
{
  "id": 68,
  "employee_id": 43,
  "wfh_date": "2026-05-22",
  "reason": "",
  "status": "approved",
  "approved_by": 70,
  "remark": null,
  "created_at": "2026-05-19T13:03:33.940188",
  "updated_at": "2026-05-21T11:05:01.956727",
  "end_date": "2026-05-22",
  "flagged": false,
  "slack_pm_message_ts": null,
  "slack_pm_channel_id": null
}
```

### `wifi_networks` (total rows: `1`)

```json
{
  "id": 1,
  "name": "Autonex_Annotators703-2",
  "password": "<REDACTED>",
  "updated_by": 1,
  "created_at": "2026-06-18T05:46:45.314505",
  "updated_at": "2026-06-18T05:46:45.314505"
}
```
