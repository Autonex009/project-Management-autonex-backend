# Autonex PM Portal: User Flows by Role

How each role signs in, what it can see and do, and the step-by-step flows for each.

**Roles covered:** Admin · HR · PM (Program Manager) · Lead (Team Lead) · Employee

> **Sources.** Permissions and endpoints were read from the code: `app/services/auth_service.py` (`require_role`), `app/services/project_scope.py` (per-project and per-person scoping) and each router in `app/api/`. Frontend page URLs come from `app/About_Project/existing_architecture/03_PAGES_AND_FRONTEND_ROUTING.md`. The frontend repo isn't in this project, so those URLs weren't re-checked. Where the older docs disagree with the code, this file follows the code (see [Section 9](#9-where-older-docs-disagree-with-the-code)).

---

## 1. Quick Reference

### 1.1 Sign-in portals

| Role | Login page | Lands on | Notes |
| :--- | :--- | :--- | :--- |
| Admin | `/login/admin` | `/admin/dashboard` | Full system access |
| HR | `/login/admin` | `/admin/dashboard` | Uses the **admin** portal. Admin + PM combined access, but a few screens are admin-only (see 1.3) |
| PM | `/login/pm` | `/pm/dashboard` | Scoped to the projects they manage |
| Lead | `/login/pm` | `/pm/dashboard` | Same portal as PM, scoped to the projects they lead |
| Employee | `/login/employee` | `/employee/dashboard` | Self-service |

Signing in through the wrong portal returns `wrong_portal` with a message naming the correct one.

### 1.2 Capability matrix

✅ = allowed · 🔸 = allowed within scope (see notes) · ❌ = denied

| Capability | Admin | HR | PM | Lead | Employee |
| :--- | :---: | :---: | :---: | :---: | :---: |
| Company-wide dashboard & KPIs | ✅ | ✅ | 🔸 | 🔸 | ❌ |
| Employee directory (list/search) | ✅ | ✅ | ✅ | ✅ read | ❌ |
| Create / delete / restore employee | ✅ | ✅ | ✅ | ❌ | ❌ |
| Edit employee profile | ✅ | ✅ | ✅ | ❌ | 🔸 own basics |
| Edit salary, designation, status | ✅ | ✅ | ✅ | ❌ | ❌ |
| Approve / reject signup requests | ✅ | ✅ | ❌ | ❌ | ❌ |
| Projects: create / edit | ✅ | ✅ | 🔸 | ❌ | ❌ |
| Projects: delete | ✅ | ✅ | ❌ | ❌ | ❌ |
| Allocations: view | ✅ | ✅ | 🔸 | 🔸 | ❌ |
| Allocations: create / edit / remove | ✅ | ✅ | 🔸 | 🔸 bulk only | ❌ |
| Daily check-in / check-out | ✅ | ✅ | ✅ | ✅ | ✅ |
| Team attendance + confirm check-ins | ❌ | ❌ | ✅ | ✅ | ❌ |
| Company attendance + sentiment | ✅ | ✅ | 🔸 | 🔸 | ❌ |
| Apply for leave / WFH | ✅ | ✅ | ✅ | ✅ | ✅ |
| Approve / reject leave & WFH | ✅ all | ✅ all | 🔸 | 🔸 | ❌ |
| Performance evaluations | ✅ | ✅ | 🔸 review | 🔸 submit | ✅ submit own |
| Weekly (weekend) compensation | ✅ | ✅ | 🔸 | 🔸 | 🔸 view own |
| Payroll & salary tables | ✅ + passcode | ✅ + passcode | ❌ | ❌ | ❌ |
| Document vault (upload/generate/download) | ✅ | ✅ | ❌ | ❌ | ❌ |
| Assessments / clusters / assignments (manage) | ✅ | ✅ | ❌ | ❌ | ❌ |
| Assessment results & proctoring (view) | ✅ all | ✅ all | 🔸 team | 🔸 team | own only |
| Take an assessment | ✅ | ✅ | ✅ | ✅ | ✅ |
| Onboarding modules (build) | ✅ | ✅ | ✅ | ❌ | ❌ |
| Onboarding pipeline (assign / evaluate) | ✅ | ✅ | ✅ | 🔸 as buddy | ❌ |
| Badges (grant / revoke) | ✅ | ✅ (via `require_role` shortcut) | ❌ | ❌ | ❌ |
| Employee notes (complaint / warning / recognition) | ✅ | ✅ | ✅ | ✅ | ❌ |
| Referrals | ✅ manage | ✅ | submit own | submit own | submit own |
| Company settings, Wi-Fi networks, Encord/hiring sync | ✅ | ✅ (via `require_role` shortcut) | ❌ | ❌ | ❌ |
| Audit logs | ✅ | ❌ (exact admin check) | ❌ | ❌ | ❌ |
| AI chat assistant | ✅ | ✅ | ✅ | ✅ | ✅ |

### 1.3 What HR can and can't do

`require_role` treats HR as Admin + PM combined, so HR passes **any** check that allows `admin` or `pm`. That includes `require_role("admin")`.

- **Strictly admin-only (HR blocked):** **Audit logs** (`/api/audit-logs`). This is the only router with an exact `role == "admin"` check.
- **Marked "admin" but HR passes:** badges (grant / revoke / expire), company settings, Wi-Fi networks, Encord sync, hiring sync and payroll. They use `require_role("admin")`, which lets HR through. Payroll additionally needs the passcode.

If HR should be blocked from the second group, add an exact-role check like the audit-log one. Don't change `require_role` itself, because the rest of the app relies on it.

### 1.4 How project scoping works

Role alone doesn't say *which* project a request touches, so project actions also check scope (`project_scope.py`):

| Action | Who may do it |
| :--- | :--- |
| Act on a **project** (allocate, edit, view roster) | That project's PM or Lead, or Admin/HR |
| Decide a **person's own request** (leave, WFH, evaluation) | Depends on the *requester's designation* (table below) |

| Requester's designation | Who can approve / reject their request |
| :--- | :--- |
| Program Manager, Project Manager, HR, Admin | **Admin only** |
| Team Lead | Their project's PM, or Admin |
| Everyone else | Their project's PM or Lead, or Admin |

Requests always move **up**: a Lead decides for their members but not for a peer Lead, and a PM's own request goes to Admin.

---

## 2. Flows Common to Everyone

These apply to all five roles.

### 2.1 First login and password
1. A new account gets a temporary password by email (from signup approval or direct creation).
2. Sign in on the correct portal. If `must_change_password` is set, a forced password-change modal appears and the portal stays locked until it is done (`POST /api/auth/change-password`).
3. Password rules: at least 8 characters, one digit, one special character.

### 2.2 Forgot password
1. On the login page, choose *Forgot password* and enter your email (`POST /api/auth/forgot-password`).
2. Open the emailed link and set a new password (`POST /api/auth/reset-password`).

### 2.3 Session
Access token plus rotating refresh token, delivered as HTTP-only cookies. The portal refreshes silently (`POST /api/auth/refresh`). Logout calls `POST /api/auth/logout`.

### 2.4 Notifications
Bell icon shows unread count (`GET /api/notifications/unread-summary`). Open the list, mark one or all as read, or clear read items. Slack DMs mirror many events: leave decisions, allocations, assessment reminders and check-in nudges.

### 2.5 Daily check-in (every role)
1. On first open of the day, the check-in modal appears. It suggests **WFH** if you have an approved WFH request for today, otherwise **WFO**.
2. Pick work mode (WFO / WFH), today's project(s) and your mood (great / okay / low / stressed). For WFO you can also choose a lunch preference.
3. Submit (`POST /api/checkins`).
   - **WFO only:** your IP must be on the office allow-list. Otherwise: *"Your current IP … is not an authorized office network."* Admin can switch this restriction off in company settings.
   - A Slack notification is posted in the background.
   - Check-ins after **11:00 IST** count as *late* in dashboards.
4. At end of day, check out (`POST /api/checkins/checkout`). You can update your mood at that point.
5. PM and Lead check-ins are confirmed by their own approval chain. Everyone else's are confirmed by their PM or Lead (see 5.4).

### 2.6 Applying for leave
1. Open the **Leaves** page and choose *Apply* (`POST /api/leaves`).
2. Choose type (paid, casual/sick, half-day first/second half, etc.), dates and a reason.
3. The server checks:
   - **Half-day timing.** First-half needs at least 1 day of notice. Second-half must be applied before 2:00 PM on the same day, and can't be applied after the date has passed.
   - **Consecutive limit.** Long stretches (over 5 consecutive days) need special approval. Only Admin/HR can apply special cases.
   - **Monthly paid-leave cap.** Going over flags the request, and the approver must then add a remark.
   - **Conflicts** with existing leaves, and sandwich-rule day counting.
4. Track status: Pending → Approved / Rejected. You can edit or cancel your own request while pending (`PUT` / `DELETE /api/leaves/{id}`).
5. Check **balances** any time (`GET /api/leaves/balances`). Interns accrue 1 paid leave per month; full-time staff follow the annual quota. Anything beyond quota becomes Leave Without Pay.

### 2.7 Applying for WFH
1. Open **WFH** and choose *Request* (`POST /api/wfh`). Single date or a range.
2. Past dates are rejected.
3. Limits are checked per employee type. Over the limit **flags** the request and requires an approver remark.

   | Employee type | Limit |
   | :--- | :--- |
   | Intern / contractor | 2 per calendar month |
   | Full-time | 4 per month and 1 per week |

4. You can edit a request until the WFH date (`PUT /api/wfh/{id}`) or cancel it.

### 2.8 AI assistant
A chat panel (`POST /api/chat/stream`, streaming) answers policy questions and can **apply for leave / WFH on your behalf** after you confirm (`/api/chat/confirm-leave`, `/confirm-wfh`, `/cancel-leave`).

### 2.9 Taking an assessment
Applies to every role that has been assigned one. Management is Admin/HR-only; taking is open to all.
1. Open your assigned list (`GET /api/assessments/my/enrollments`). A reminder arrives via notification and Slack.
2. Read the overview, then **Start** (`POST /api/assessments/enrollments/{id}/attempts`). Camera verification may be required.
3. Answers autosave as drafts. Proctoring telemetry (tab switches and similar) and a webcam recording upload run in the background.
4. **Submit** (`POST /api/assessments/attempts/{id}/submit`). You get a candidate-safe result with no answer key and no flags.
5. Retests and deadline extensions are only granted by Admin/HR.
6. The webcam recording is kept for 7 days and then purged.

### 2.10 Referrals
Submit a candidate referral (`POST /api/external/api/referrals`). View your own, and withdraw one while it's still pending. Admin sees all and updates status.

---

## 3. Admin

**Portal:** `/login/admin` → `/admin/dashboard`. Full access to everything, including audit logs (see 1.3).

### 3.1 Pages

| Page | URL | What you do there |
| :--- | :--- | :--- |
| Dashboard | `/admin/dashboard` | Headcount, project health, today's WFO / WFH / leave counts, urgent items |
| Allocations | `/admin/allocations` | Staff projects across the whole company |
| Projects | `/admin/projects` | Create / edit / delete projects |
| Employees | `/admin/employees` | Full directory and profiles |
| Leaves | `/admin/leaves` | Final approver for all leave & WFH |
| Attendance | `/admin/checkins` | Company-wide check-ins, matrix, mood analytics |
| Document vault | `/admin/documents` | Upload and generate employee documents |
| Payroll | `/admin/payroll` | Run monthly payroll (passcode required) |
| Onboarding | `/admin/onboarding` | Modules, pipeline, reports |
| Settings | `/admin/settings` | Company settings, office Wi-Fi networks |

### 3.2 Flows

**A. Approve a new-joiner signup**
1. A prospective hire enters their email on the public form (`POST /api/signup-requests/verify-email`) and receives a verification link.
2. They open the link (email is locked and pre-filled) and submit the form (`POST /api/signup-requests`).
3. Admin (or HR) opens **Signup requests**. Tab badges show pending / approved / rejected counts.
4. Optionally edit **employee type** or **designation** first. Designation decides the login role granted on approval.
5. **Approve** to create the employee and user accounts and email credentials. **Reject** with an optional message. Both can be undone.

**B. Create or manage employees**
1. *Add employee* (`POST /api/employees`), or use the approval flow above.
2. Edit profile, designation, salary and status (`PUT /api/employees/{id}`). Employees outside the admin-only field list can be edited by PM as well.
3. *Convert intern → full-time* (`POST /api/employees/{id}/convert-to-fulltime`). The same record is updated in place, so leaves, payroll and documents are preserved, and full-time leave policy applies from then on.
4. Soft-delete or restore employees.
5. Open a Slack DM with an employee, or manage their avatar.
6. Trigger or review an **Encord sync** for an employee.

**C. Projects and allocations**
1. Create a project (`POST /api/sub-projects`) and assign its PM.
2. Open **Allocations**. Use the paginated matrix. Expanding a row shows the roster, with each person's WFO / WFH / leave status and hours.
3. **Allocate** by bulk-adding employees (`POST /api/allocations/bulk`). Leave conflicts are validated first.
4. **Un-allocate** one or many (`bulk-delete`). A Slack broadcast goes out in the background.
5. Note that allocated people can be moved from other projects, and the modal tags those as "Other project".

**D. Decide leave and WFH (final approver)**
1. Open **Leaves** (or **WFH**). Filter by status, date or *today only*.
2. **Approve**, **Reject**, or undo either. The approver is always taken from your session.
3. If a request is **flagged**, you must enter a remark before approving.
4. Admin is the only approver for **PM, HR and Admin** requests.
5. Approvals can sync to Razorpay (`apply-to-razorpay`). Undoing an approval reverses that sync first.

**E. Payroll** (passcode-gated)
1. Open **Payroll** and enter the payroll passcode. Every payroll endpoint requires it.
2. Set or update base salaries on the **Pay** tab (`/api/payroll/salary-records`). Salaries are encrypted at rest.
3. **Preview** a month (`GET /api/payroll/preview?month=YYYY-MM`). Approved leaves default to *deduct*. Adjust leave deductions, bonuses and additional payments.
4. **Save draft**, then **Finalize**. Finalizing locks the month.
5. To change a locked month, **Reopen**. This only unlocks and keeps every figure. **Discard run** is the destructive option and wipes the run and all its adjustments.
6. **Export CSV**, and review historical runs.

**F. Documents**
1. Open an employee and go to **Documents**.
2. **Upload** a PDF, or **Generate** one from a template (offer letter, completion certificate), singly or in bulk.
3. Download via a 1-hour signed link. Deleting is a soft delete plus background purge from storage.

**G. Assessments, clusters and assignments**
1. **Create** an assessment blueprint (starts as draft), then **publish**. Publishing is validated.
2. Create a **cluster** (a group of employees, optionally dynamic and auto-synced by designation).
3. **Assign** an assessment to a cluster with a deadline (`POST /api/assignments`). Members are enrolled and notified.
4. Monitor **Progress & Logs**, scorecards, proctoring logs and recording playback.
5. **Grant a retest**, **extend a deadline** (never shortens), or deactivate an assignment.
6. Archive or restore assessments and clusters. Send manual reminders to everyone pending.

**H. Admin controls** (audit logs are admin-only; the rest are `require_role("admin")`, which HR also passes)
- **Company settings** (`/api/company-settings`): includes the check-in IP restriction toggle.
- **Wi-Fi networks** (`/api/wifi-networks`): office networks used to verify WFO check-ins.
- **Badges:** grant, revoke and expire.
- **Audit logs:** filter by actor, role, entity and date range. Retention window applies.
- **Encord sync** and **hiring sync** (`/api/encord/*`, `/api/hiring/*`).
- **Referrals:** update status and add notes.
- **Weekly (weekend) compensation:** approve, reject, adjust time or payout overrides, and bulk approve.

---

## 4. HR

**Portal:** `/login/admin` → `/admin/dashboard`. HR sees the same console as Admin. It is the **people-operations** role.

HR can do everything in Section 3 **except audit logs**, which are strictly admin-only (see 1.3). Badges, company settings, Wi-Fi networks and syncs are marked "admin" in code but HR passes them through the `require_role` shortcut, so the UI is what hides them from HR today.

### 4.1 HR's main flows

| Flow | Steps | Same as |
| :--- | :--- | :--- |
| Signups | Review → edit designation / type → approve or reject | 3.2 A |
| Employee lifecycle | Create, edit, convert intern → full-time, deactivate | 3.2 B |
| Leave & WFH | Final approver for everyone below PM level, and for PM requests | 3.2 D |
| Documents | Upload, generate and bulk-generate letters; manage the vault | 3.2 F |
| Payroll | Run monthly payroll (needs the passcode) | 3.2 E |
| Assessments | Create tests, build clusters, assign, grant retests, review results | 3.2 G |
| Onboarding | Build modules, bulk-assign candidates to projects and buddies | 6.2 D |
| Notes | Record complaints, warnings and recognition against employees | 7.2 |

### 4.2 Differences from Admin
- **Leave of Admin or HR:** because HR has full access, HR passes the scope check. Admin is still the intended decider for managers' requests.
- **Audit logs:** blocked by the API. Settings, Wi-Fi, badges and syncs aren't blocked at the API level (see 1.3).
- **Sentiment analytics:** full-company view, same as Admin.

---

## 5. PM (Program Manager)

**Portal:** `/login/pm` → `/pm/dashboard`. Everything is **scoped to projects you manage**. Salary, payroll, documents, assessments management, audit logs and settings are not available.

### 5.1 Pages

| Page | URL | Purpose |
| :--- | :--- | :--- |
| Dashboard | `/pm/dashboard` | Team summary, upcoming leaves, pending approvals |
| My projects | `/pm/projects` | Projects you manage |
| Team allocations | `/pm/allocations` | Staff your projects |
| Team members | `/pm/team` | Your team's profiles and KPIs |
| Team leaves | `/pm/leaves` | Approve your team's leave & WFH |
| Team presence | `/pm/attendance` | Who checked in, and confirming check-ins |
| Performance reviews | via PM portal | Review monthly evaluations |

### 5.2 Allocating people to your project
1. Open **Team allocations**. You see only your projects.
2. Expand a project to see its roster (`GET /api/allocations/project/{id}/detail`).
3. **Add people** (`POST /api/allocations/bulk`). Conflicts and leave clashes are validated. Allocation to a project you don't manage is refused (*"You can only … for projects you manage."*).
4. **Edit or remove** allocations, singly or in bulk. Slack alerts notify the affected people.
5. You can tag a person as a **team lead** for the project. That tag makes them a Lead for scoping purposes.

### 5.3 Approving leave and WFH
1. Open **Team leaves**. You see requests from people on your projects.
2. **Approve / Reject / Undo.** The approver is recorded from your session.
3. **Flagged requests** (over limit) require a remark.
4. **Who you can decide for:** regular members and your **Team Leads**.
5. **Who you cannot decide for:** peer PMs, HR and Admin. Their requests go to Admin. You get *"This request belongs to a manager, so only an admin can … for them."*
6. Your **own** leave is routed to Admin.

### 5.4 Confirming your team's check-ins
1. Open **Team presence** (`GET /api/checkins/team-today`) for today's roster: mode, time, mood, late flag.
2. **Confirm** everyone (`POST /api/checkins/team/confirm`) or pick specific people. This sets the PM-confirmed timestamp.
3. Use **Pulse** views to see overview, arrival-timing and *needs attention* lists. **Nudge** sends a Slack reminder (one per employee per day).

### 5.5 Reviewing performance evaluations
1. Employees submit monthly project evaluations, rating 5 fixed parameters from 1 to 5.
2. Open the **Performance reviews** dashboard (pre-scoped to you).
3. For each evaluation, **approve or reject each parameter**, give your own 1–5 rating, add feedback on rejected parameters, and optionally suggest a bonus.
4. PM ratings drive the overall rating, and the status becomes *reviewed*.
5. You can only review people you may decide for (same tiers as 5.3).

### 5.6 Other PM actions
- **Projects:** create and edit projects you manage. Delete is Admin-only.
- **Employees:** create, edit non-admin fields, restore, run Encord sync.
- **Guidelines:** create, upload, edit and delete project guidelines.
- **Onboarding:** build modules and quizzes, view analytics, and **assign candidates to projects** with a buddy (see 6.2 D).
- **Weekly compensation:** adjust time or payout and approve or reject weekend shifts for your team. Bulk approve is available.
- **Notes:** record complaints, warnings and recognition for your team.
- **Assessments:** view-only for your subordinate team (scorecards, proctoring logs). You cannot create or assign.
- **Employee side projects:** see your team's.

---

## 6. Lead (Team Lead)

**Portal:** `/login/pm` (same portal and pages as PM). A Lead reads what a PM reads, scoped to the projects they lead. A person is a Lead when their designation says **Team Lead**, or when they are tagged as a lead on a project allocation.

### 6.1 What a Lead can and can't do

| Can | Cannot |
| :--- | :--- |
| View team directory, allocations, leaves, WFH, check-ins | Create, delete or restore employees |
| Bulk add or remove allocations on **projects they lead** | Create a single allocation or edit one (`POST /api/allocations`, `PUT /{id}` are PM-gated) |
| Approve / reject leave & WFH for **regular members** of their projects | Decide for **PMs, peer Leads, HR or Admin** |
| Confirm team check-ins, nudge, view matrix | Edit salary, designation or status |
| Submit and review team-scoped evaluation data | Manage assessments, clusters or assignments |
| Add notes on team members | Grant badges, change settings |

> The code comments are not fully consistent. `auth.py` describes a Lead as "view-only once inside" and `require_role` says a Lead "approves nothing", while `project_scope.py` says a Lead has the same powers as a PM within their projects. **Real enforcement is the per-project and per-person scope checks**, so approval for regular members of a Lead's own project works. If the intent is genuinely view-only, the approve and allocation endpoints should be tightened.

### 6.2 Flows

**A. Daily team check** (same as 5.4)
1. Open **Team presence**. Review who is in, remote, late or low-mood.
2. Confirm check-ins, or nudge people who haven't checked in.

**B. Approve a member's leave or WFH**
1. Open **Team leaves**. Requests from your projects' members appear.
2. Approve or reject. Add a remark for flagged requests.
3. Your **own** request goes to your project's **PM** (or Admin), not a peer Lead.

**C. Adjust staffing on your project**
1. Open **Team allocations** and select a project you lead.
2. Add or remove people in bulk. Single-record create and edit are PM or Admin only.

**D. Be an onboarding buddy**
1. When a PM or HR assigns a candidate to your project with you as buddy, you see them under **My mentees** (`GET /api/onboarding/pipeline/my-mentees`).
2. The candidate confirms and a **5-day shadow period** starts, with an auto-allocation to the training project.
3. On Day 5, submit the **evaluation** (`POST /api/onboarding/pipeline/{id}/evaluate`).
4. On a **pass**, the candidate is un-allocated from training and auto-allocated to the target project.

**E. Weekend compensation**
Adjust time or payout and approve weekend shifts for your team. Rejecting is limited to Admin, HR and PM.

---

## 7. Employee

**Portal:** `/login/employee` → `/employee/dashboard`. Self-service only.

### 7.1 Pages

| Page | URL | What you do |
| :--- | :--- | :--- |
| My Home | `/employee/dashboard` | Today's status, allocations, month view |
| Check-in modal | (on open) | Daily attendance (see 2.5) |
| Leaves & requests | `/employee/leaves` | Apply for and track leave and WFH |
| Documents | `/employee/documents` | See 7.4 |
| Payslips | `/employee/payroll` | See 7.4 |

### 7.2 Flows

**A. First day**
1. Sign in with the temporary password and set a new one (2.1).
2. Complete the **onboarding modules**: read sections, mark them complete, take quizzes (`/api/onboarding/*`). Progress is tracked.
3. If you're in the **onboarding pipeline**, check for a pending assignment (`GET /api/onboarding/pipeline/my-status`) and **confirm** it. That starts the 5-day clock with your buddy.

**B. Every day**
1. Check in (2.5), and check out at the end of the day.
2. See today's project(s) and read the **guidelines** for the projects you're allocated to (`GET /api/guidelines/for-me`).

**C. Time off**
- Apply for leave (2.6) or WFH (2.7), view balances, and edit or cancel pending requests.
- Your calendar shows your own reasons in full. Others' leave reasons are redacted.
- Your request goes to your project's PM or Lead for decision.

**D. Monthly performance evaluation**
1. Open **Performance** and pick the project and month.
2. Rate each of the 5 fixed parameters from 1 to 5, then submit. It **locks after submit**.
3. Your PM reviews it, and you see the reviewed status and feedback.

**E. Weekend compensation**
If you worked a weekend or holiday shift, view your record and its approval status (`GET /api/weekly-compensation`).

**F. Growth and extras**
- **Assessments:** take the ones assigned to you (2.9).
- **Skills:** add or remove your skills.
- **Side projects:** log your own personal projects.
- **Badges:** view your earned badges.
- **Referrals:** refer candidates (2.10).
- **Profile:** update your avatar and request a login-email change (`/email/request` then `/email/verify`, restricted to the `@autonexai360.com` domain).
- **AI assistant:** ask questions and apply for leave or WFH by chat (2.8).

### 7.3 What an Employee cannot do
- See other people's salary, documents, evaluations or leave reasons.
- Approve anything, or see the company directory or dashboards.
- View other people's assessment results (only your own candidate-safe scorecard).

### 7.4 Gaps to be aware of
Two employee pages listed in the older docs don't have a matching employee-accessible API in the current code:
- **Documents.** All `/api/employees/{id}/documents/*` routes are gated to **HR/Admin** at router level. An employee cannot call them, so *My Documents* either is HR-delivered or isn't wired.
- **Payslips.** `/api/payroll/*` is admin/HR-only plus a passcode, so there is no self-service payslip endpoint.

Confirm with whoever owns the frontend whether these pages are live.

---

## 8. Cross-Role Flows (End to End)

### 8.1 Leave request: who decides

```
Employee applies ──► (flag check: over monthly cap?) ──► Pending
                                                          │
        requester is…                    decided by…      ▼
        regular member      ──►  project PM or Lead, or Admin/HR
        team lead           ──►  project PM, or Admin/HR
        PM / HR / Admin     ──►  Admin only (HR also passes scope)
                                                          │
                              Approve / Reject (+ remark if flagged)
                                                          ▼
                       Slack DM to applicant · optional Razorpay sync · audit log
```

### 8.2 New hire: signup to productive

```
Candidate: verify email ► submit signup form
        ▼
HR/Admin: review ► set designation/type ► Approve  (accounts + credentials emailed)
        ▼
Employee: first login ► change password ► onboarding modules + quizzes
        ▼
PM/HR: assign to project + buddy (pipeline)  ►  Employee confirms
        ▼
5-day shadow in the training project, with a Lead or buddy
        ▼
Buddy/PM: Day-5 evaluation
        ├─ pass ► un-allocated from training, auto-allocated to target project
        └─ not pass ► stays in the pipeline for follow-up
```

### 8.3 Daily attendance loop

```
Employee/anyone: check-in (WFO needs office IP) ► Slack post
        ▼
PM/Lead: Team presence ► confirm check-ins ► nudge anyone missing
        ▼
Admin/HR: company matrix, late counts (after 11:00 IST), sentiment analytics
```

### 8.4 Assessment lifecycle

```
Admin/HR: create blueprint ► publish ► build cluster ► assign + deadline
        ▼
Employee: notified ► start (camera check) ► autosave + proctoring ► submit
        ▼
Evaluators: Admin/HR see all · PM/Lead see their team only
            scorecards · proctoring logs · recording playback (7-day retention)
        ▼
Admin/HR: grant retest or extend deadline if needed
```

### 8.5 Monthly performance and pay

```
Employee: submit project evaluation (locked)
        ▼
PM: review parameters + rating + optional bonus suggestion
        ▼
Admin/HR: view all evaluations ► Payroll (passcode): preview ► adjust ► finalize ► export
```

---

## 9. Where Older Docs Disagree with the Code

| Topic | Older docs (`05_AUTH_ROLES_PERMISSIONS.md`, `03_…ROUTING.md`) | Current code |
| :--- | :--- | :--- |
| Employee document access | Employees "View Own Letters" | `/api/employees/*/documents*` is HR/Admin only |
| Employee payslips | Employees view own payslip | `/api/payroll/*` is admin/HR + passcode only |
| System settings | HR "View Only" | `company-settings` and `wifi-networks` use `require_role("admin")`, which **admits HR with full write access** |
| Lead permissions | View-only | Scoped PM-equivalent actions via `project_scope.py` |
| Leave approval | Lead and PM are "first-level approver" for all | Depends on the requester's designation tier (1.4) |
| Project model | Main projects and sub-projects | Per project memory, daily sheets plus allocations are the unit. Main/sub-project routes still exist in code (`/api/projects`, `/api/sub-projects-new`) |

### Verify before relying on
- **HR access to settings, Wi-Fi, badges and syncs:** allowed by the API today. If that isn't intended, add an exact-role check as audit logs do.
- **Frontend URLs** weren't verified against the frontend repo.

---

## 10. Endpoint Index by Role (summary)

| Area | Admin / HR | PM / Lead | Employee |
| :--- | :--- | :--- | :--- |
| `/api/auth/*` | all | all | all |
| `/api/checkins` | all + `/admin/*` | `/team-today`, `/team/matrix`, `/team/confirm`, `/pulse/*` | `/today`, POST, `/checkout` |
| `/api/leaves`, `/api/wfh` | full + decide | list team + decide (scoped) | apply / edit / cancel own |
| `/api/allocations` | full | `/page`, `/detail`, `/bulk*` (PM adds single create, edit and delete) | none |
| `/api/employees` | full | list / read; PM can create / edit / delete | read own |
| `/api/payroll` | admin + HR + passcode | none | none |
| `/api/employees/*/documents` | HR / admin | none | none |
| `/api/assessments`, `/clusters`, `/assignments` | manage | `scorecards`, `admin/enrollments` (read, team-scoped) | `my/enrollments`, attempt flow |
| `/api/signup-requests` | full | none | public form only |
| `/api/onboarding/modules` | build | PM build; Lead read | read / progress / quiz |
| `/api/onboarding/pipeline` | assign / evaluate | PM assign; Lead `my-mentees` + evaluate | `my-status`, confirm |
| `/api/perf-evals` | view all | PM reviews; Lead submits and reads | submit own |
| `/api/weekly-compensation` | full | adjust / approve (scoped) | list own |
| `/api/audit-logs` | admin only | none | none |
| `/api/company-settings`, `/api/wifi-networks` | admin + HR | none | none |
