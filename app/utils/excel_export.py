"""Shared, DB-pool-safe Excel (.xlsx) export builder & concurrency guardrails.

Designed for 40-thread AnyIO servers backed by a 14-connection Supabase pool:
- `export_db_guard(db)` bounds concurrent export DB queries (max 4 in-flight,
  leaving >= 10 pool slots free for live traffic) and closes `db` immediately
  after plain-Python row extraction so finite DB connections are NEVER held
  during CPU-bound `openpyxl` XML generation.
- `run_single_flight_export(...)` coalesces simultaneous identical export
  requests (double-clicks / concurrent tabs) into 1 DB query + 1 workbook build
  without serving stale data across sequential requests.
- `build_excel_response(...)` uses `openpyxl`'s `write_only=True` streaming
  writer and returns `Response(content=bytes)` to avoid extra threadpool hops.
"""
from contextlib import contextmanager
import io
import threading
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException, Response
import openpyxl
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

# Cap concurrent export DB checkouts to protect the 14-slot Supabase pool and
# 40-thread AnyIO pool during burst downloads.
_MAX_CONCURRENT_EXPORTS = 4
_EXPORT_DB_SEMAPHORE = threading.BoundedSemaphore(_MAX_CONCURRENT_EXPORTS)

# Pure in-flight single-flight registry (coalesces simultaneous identical requests).
_INFLIGHT_LOCK = threading.Lock()
_INFLIGHT_EXPORTS: Dict[Tuple[Any, ...], Dict[str, Any]] = {}

_HEADER_FILL = PatternFill(start_color="EEF2FF", end_color="EEF2FF", fill_type="solid")
_HEADER_FONT = Font(bold=True, color="1E293B", size=11)
_HEADER_BORDER = Border(bottom=Side(style="thin", color="CBD5E1"))
_HEADER_ALIGNMENT = Alignment(horizontal="left", vertical="center")
_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


@contextmanager
def export_db_guard(db: Session, acquire_timeout: float = 5.0):
    """Acquire an export concurrency slot and release the DB session on exit."""
    acquired = _EXPORT_DB_SEMAPHORE.acquire(timeout=acquire_timeout)
    if not acquired:
        raise HTTPException(
            status_code=503,
            detail="Export queue is busy. Please retry in a few seconds.",
            headers={"Retry-After": "3"},
        )
    try:
        yield db
    finally:
        try:
            db.close()
        finally:
            _EXPORT_DB_SEMAPHORE.release()


def build_excel_bytes(
    sheet_title: str,
    headers: List[str],
    rows: Iterable[List[Any]],
    number_formats: Optional[Dict[int, str]] = None,
    min_width: int = 12,
    max_width: int = 44,
) -> bytes:
    """Build a styled .xlsx workbook in write_only mode and return raw bytes."""
    rows_list = rows if isinstance(rows, list) else list(rows)
    num_cols = len(headers)

    # Single-pass width calculation in Python before opening write_only XML stream
    # (write_only requires <cols> widths to be set prior to appending rows).
    col_widths = [len(str(h or "")) for h in headers]
    for row_vals in rows_list:
        for idx in range(min(len(row_vals), num_cols)):
            val_len = len(str(row_vals[idx] if row_vals[idx] is not None else ""))
            if val_len > col_widths[idx]:
                col_widths[idx] = val_len

    wb = openpyxl.Workbook(write_only=True)
    ws = wb.create_sheet(title=sheet_title[:31])
    ws.freeze_panes = "A2"
    ws.row_dimensions[1].height = 24

    for col_idx in range(1, num_cols + 1):
        col_letter = get_column_letter(col_idx)
        ws.column_dimensions[col_letter].width = min(max(col_widths[col_idx - 1] + 4, min_width), max_width)

    header_cells = []
    for h in headers:
        cell = WriteOnlyCell(ws, value=h)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.border = _HEADER_BORDER
        cell.alignment = _HEADER_ALIGNMENT
        header_cells.append(cell)
    ws.append(header_cells)

    for row_vals in rows_list:
        if number_formats:
            styled_row = []
            for idx, val in enumerate(row_vals):
                fmt = number_formats.get(idx + 1)
                if fmt is not None:
                    cell = WriteOnlyCell(ws, value=val)
                    cell.number_format = fmt
                    styled_row.append(cell)
                else:
                    styled_row.append(val)
            ws.append(styled_row)
        else:
            ws.append(row_vals)

    if num_cols > 0:
        ws.auto_filter.ref = f"A1:{get_column_letter(num_cols)}{len(rows_list) + 1}"

    output = io.BytesIO()
    wb.save(output)
    return output.getvalue()


def build_excel_response(
    sheet_title: str,
    headers: List[str],
    rows: Iterable[List[Any]],
    filename: str,
    number_formats: Optional[Dict[int, str]] = None,
    min_width: int = 12,
    max_width: int = 44,
) -> Response:
    """Build a styled .xlsx workbook and return a direct bytes Response."""
    content = build_excel_bytes(
        sheet_title=sheet_title,
        headers=headers,
        rows=rows,
        number_formats=number_formats,
        min_width=min_width,
        max_width=max_width,
    )
    return xlsx_response(content, filename)


def xlsx_response(content: bytes, filename: str) -> Response:
    return Response(
        content=content,
        media_type=_XLSX_MEDIA_TYPE,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


def run_single_flight_export(
    flight_key: Tuple[Any, ...],
    producer: Callable[[], Tuple[bytes, str]],
) -> Response:
    """Coalesce simultaneous identical exports so burst clicks hit DB once."""
    with _INFLIGHT_LOCK:
        entry = _INFLIGHT_EXPORTS.get(flight_key)
        if entry is None:
            entry = {
                "event": threading.Event(),
                "result": None,
                "error": None,
            }
            _INFLIGHT_EXPORTS[flight_key] = entry
            is_leader = True
        else:
            is_leader = False

    if not is_leader:
        entry["event"].wait(timeout=20.0)
        if entry["error"] is not None:
            raise entry["error"]
        if entry["result"] is not None:
            content, filename = entry["result"]
            return xlsx_response(content, filename)
        raise HTTPException(
            status_code=503,
            detail="Export timed out waiting for concurrent request. Please retry.",
            headers={"Retry-After": "3"},
        )

    try:
        content, filename = producer()
        entry["result"] = (content, filename)
        return xlsx_response(content, filename)
    except Exception as exc:
        entry["error"] = exc
        raise
    finally:
        with _INFLIGHT_LOCK:
            if _INFLIGHT_EXPORTS.get(flight_key) is entry:
                _INFLIGHT_EXPORTS.pop(flight_key, None)
        entry["event"].set()
