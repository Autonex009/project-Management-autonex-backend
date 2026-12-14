from pydantic import BaseModel, Field, validator, root_validator
from datetime import date
from typing import Optional
from app.constants.leave_types import LEAVE_TYPE_CHOICES, SICK_LEAVE_2027_START, normalize_leave_type


def _validate_reason_text(v: str) -> str:
    if not v or not v.strip():
        raise ValueError("Reason cannot be empty or just whitespace.")
    return v.strip()


def _validate_sick_leave_effective_date(leave_type: str, start_date: Optional[date]) -> str:
    """Block casual_sick for 2026 dates (paused), allow starting 2027-01-01."""
    normalized = normalize_leave_type(leave_type)
    if normalized in ("casual_sick", "casual", "sick"):
        if start_date is None or start_date < SICK_LEAVE_2027_START:
            raise ValueError(
                "Sick / Casual leave is temporarily paused for 2026. "
                "Sick Leave (3 days/year) is available starting 01/01/2027."
            )
    return normalized

class LeaveBase(BaseModel):
    employee_id: int = Field(..., gt=0)
    is_half_day: Optional[bool] = False
    half_day_slot: Optional[str] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    leave_type: str
    reason: Optional[str] = None
    is_emergency: Optional[bool] = False
    is_special_case: Optional[bool] = False

    @root_validator(pre=True)
    def map_half_day_leave_type(cls, values):
        leave_type = values.get("leave_type")
        if leave_type in ("first_half", "second_half"):
            values["is_half_day"] = True
            values["half_day_slot"] = leave_type
            if "start_date" in values:
                values["end_date"] = values["start_date"]
        return values

    @validator("leave_type")
    def validate_leave_type(cls, v):
        normalized = normalize_leave_type(v)
        if normalized not in LEAVE_TYPE_CHOICES:
            raise ValueError(f"leave_type must be one of: {', '.join(LEAVE_TYPE_CHOICES)}")
        return normalized

    @validator("half_day_slot")
    def validate_half_day_slot(cls, v, values):
        if values.get("is_half_day"):
            if v not in ("first_half", "second_half"):
                raise ValueError("half_day_slot must be 'first_half' or 'second_half' when is_half_day is True")
        else:
            if v is not None:
                raise ValueError("half_day_slot must be None when is_half_day is False")
        return v

    @validator("end_date")
    def end_after_start(cls, v, values):
        if "start_date" in values:
            start_val = values["start_date"]
            if start_val is None or v is None:
                return v
            if values.get("is_half_day"):
                if v != start_val:
                    raise ValueError("end_date must be equal to start_date for half-day leaves")
            elif v < start_val:
                raise ValueError("end_date must be >= start_date")
        return v


class LeaveCreate(LeaveBase):
    reason: str = Field(..., min_length=1)

    @validator("reason")
    def validate_reason(cls, v):
        return _validate_reason_text(v)

    @validator("leave_type")
    def block_paused_sick_leave(cls, v, values):
        return _validate_sick_leave_effective_date(v, values.get("start_date"))


class LeaveUpdate(LeaveBase):
    reason: str = Field(..., min_length=1)

    @validator("reason")
    def validate_reason(cls, v):
        return _validate_reason_text(v)

    @validator("leave_type")
    def block_paused_sick_leave(cls, v, values):
        return _validate_sick_leave_effective_date(v, values.get("start_date"))


class Leave(LeaveBase):
    leave_id: int
    status: Optional[str] = "pending"
    approved_by: Optional[int] = None
    # Display name for ``approved_by``, resolved server-side. Any PM of a project the
    # employee is on may decide, so "who actually did this" is not inferable from the
    # employee — and ``approved_by`` is a users.id, which the client cannot resolve.
    approved_by_name: Optional[str] = None
    razorpay_applied: Optional[bool] = False
    flagged: Optional[bool] = False
    approval_remark: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
