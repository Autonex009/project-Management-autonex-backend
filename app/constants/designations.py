"""Shared designation & role mappings used across employee management and dynamic cohorts."""

import re
from typing import Optional

DESIGNATION_ROLE_MAP = {
    "Admin": "admin",
    "HR": "hr",   # combined Admin + PM access
    "Program Manager": "pm",
    # Reads everything a PM reads, approves nothing — see services/project_scope.py.
    # Must stay in step with DESIGNATION_ACCESS in api/auth.py.
    "Team Lead": "team_lead",
    "Annotator/ Reviewer": "employee",
    "Annotator/Reviewer": "employee",
    "Annotator": "employee",
    "Reviewer": "employee",
    "Developer": "employee",
}

ANNOTATOR_REVIEWER_DESIGNATIONS = (
    "Annotator/ Reviewer",
    "Annotator/Reviewer",
    "Annotator",
    "Reviewer",
    "QA",
)
DEVELOPER_DESIGNATIONS = ("Developer",)
PM_DESIGNATIONS = ("Program Manager",)
TEAM_LEAD_DESIGNATIONS = ("Team Lead",)

# Current 7-parameter weighted self-evaluation targets annotator, reviewer, QC, and Team Lead roles.
# HR, Developer, and Project/Program Manager (PM) designations use the legacy 5-parameter form —
# explicitly NOT Team Lead.
_LEGACY_SELF_EVAL_DESIGNATION_RE = re.compile(
    r"(?:^|[\s/,()-])(?:hr|pm)(?:$|[\s/,()-])|human\s*resources?|developer|project\s*manager|program\s*manager",
    re.IGNORECASE,
)


def uses_legacy_self_eval(
    designation: Optional[str],
    role: Optional[str] = None,
) -> bool:
    """Return True for HR, Developer, and Project/Program Manager (PM) designations (uses 5-param form)."""
    cleaned = (designation or "").strip()
    if cleaned:
        return bool(_LEGACY_SELF_EVAL_DESIGNATION_RE.search(cleaned))
    return (role or "").strip().lower() in ("hr", "pm")
