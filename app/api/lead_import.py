"""Bulk lead import from a spreadsheet.

Three steps, deliberately separate endpoints rather than one upload-and-commit:

  1. `/parse`    — read the file, guess which column is which, hand back rows.
  2. `/validate` — classify each row (ok / duplicate / invalid) so the founder
                   can FIX bad rows in the browser and re-check them, instead
                   of re-exporting the sheet.
  3. `/commit`   — create only the rows they approved.

Nothing is staged server-side between steps: the rows round-trip through the
client. That keeps this stateless (no import-session table, no cleanup job) at
the cost of sending the rows twice, which is the right trade at the file sizes
this accepts.

Every row goes through `_create_lead_row` — the same core `POST /api/leads`
uses — so the importer cannot drift from the single-lead path on duplicate
handling, archived-lead revival, assignment or provenance.
"""

import csv
import io
import logging
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy.orm import Session

from app.api.auth import require_role
from app.api.calls import LeadCreateStatus, _create_lead_row, _pick_telecaller_for_assignment
from app.database import get_db
from app.models import User
from app.utils.push_notifications import send_push_to_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/leads/import", tags=["lead-import"])

# Caps. A sales floor's list is hundreds of rows, not hundreds of thousands —
# these exist so one pasted export can't wedge the request or the browser grid.
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000

# Header text -> our field. Matched case-insensitively on the normalised header
# (lowercased, non-alphanumerics stripped), so "Phone No.", "phone_no" and
# "PHONE NO" all land on the same field.
_HEADER_HINTS: Dict[str, Tuple[str, ...]] = {
    "name": ("name", "leadname", "fullname", "customername", "clientname", "contactname", "customer", "client"),
    "phone": ("phone", "phoneno", "phonenumber", "mobile", "mobileno", "mobilenumber", "contact", "contactno", "number", "whatsapp"),
    "source": ("source", "leadsource", "channel", "campaign", "medium"),
    "reason": ("reason", "enquiry", "enquirytype", "interest", "requirement", "remarks", "notes", "comment", "comments", "message"),
}

_FIELDS = ("name", "phone", "source", "reason")


def _normalise_header(value: Any) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _guess_mapping(columns: List[str]) -> Dict[str, Optional[str]]:
    """Best-effort column -> field guess. Exact hint match wins over a
    substring one, so a sheet with both "Name" and "Company Name" maps `name`
    to the exact column rather than whichever appears first."""
    mapping: Dict[str, Optional[str]] = {f: None for f in _FIELDS}
    normalised = [(col, _normalise_header(col)) for col in columns]

    for field, hints in _HEADER_HINTS.items():
        for col, norm in normalised:
            if norm in hints and col not in mapping.values():
                mapping[field] = col
                break
        if mapping[field] is None:
            for col, norm in normalised:
                if norm and any(h in norm for h in hints) and col not in mapping.values():
                    mapping[field] = col
                    break
    return mapping


def _rows_from_csv(raw: bytes) -> Tuple[List[str], List[Dict[str, str]]]:
    # utf-8-sig strips the BOM Excel writes on "CSV UTF-8" export, which would
    # otherwise corrupt the FIRST header ("﻿Name") and break its mapping.
    for encoding in ("utf-8-sig", "utf-16", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    else:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Couldn't read this file's text encoding. Re-save it as CSV UTF-8 and try again.",
        )

    sample = text[:4096]
    try:
        dialect: Any = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel  # a single-column file has no delimiter to find

    reader = csv.reader(io.StringIO(text), dialect)
    rows = [r for r in reader if any((c or "").strip() for c in r)]
    if not rows:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="This file has no rows.")

    header = [str(c or "").strip() for c in rows[0]]
    columns = _dedupe_columns(header)
    out = [
        {columns[i]: str(row[i]).strip() if i < len(row) else "" for i in range(len(columns))}
        for row in rows[1 : MAX_ROWS + 1]
    ]
    return columns, out


def _rows_from_xlsx(raw: bytes) -> Tuple[List[str], List[Dict[str, str]]]:
    try:
        from openpyxl import load_workbook
    except ImportError:  # pragma: no cover - dependency is declared
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Excel support isn't installed on the server.",
        )

    try:
        # read_only + data_only: stream rather than build the whole object
        # graph, and take cached formula RESULTS rather than "=A1&B1".
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Couldn't read this spreadsheet. If it's an older .xls, re-save it as .xlsx and try again.",
        )

    try:
        ws = wb.worksheets[0]
        raw_rows = [
            row for row in ws.iter_rows(max_row=MAX_ROWS + 1, values_only=True)
            if row and any(str(c).strip() for c in row if c is not None)
        ]
    finally:
        wb.close()

    if not raw_rows:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="This spreadsheet has no rows.")

    header = [str(c).strip() if c is not None else "" for c in raw_rows[0]]
    columns = _dedupe_columns(header)
    out = [
        {
            columns[i]: _cell_text(row[i]) if i < len(row) else ""
            for i in range(len(columns))
        }
        for row in raw_rows[1:]
    ]
    return columns, out


def _cell_text(value: Any) -> str:
    """Excel hands back numbers for phone columns. `str(9876543210.0)` would
    put a ".0" in the middle of a phone number, so integral floats are
    rendered without one."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _dedupe_columns(header: List[str]) -> List[str]:
    """Column names are dict keys here, so blanks and repeats have to be made
    unique or a duplicate header would silently swallow the earlier column."""
    seen: Dict[str, int] = {}
    out: List[str] = []
    for i, col in enumerate(header):
        name = col or f"Column {i + 1}"
        if name in seen:
            seen[name] += 1
            name = f"{name} ({seen[name]})"
        else:
            seen[name] = 0
        out.append(name)
    return out


@router.post("/parse", status_code=status.HTTP_200_OK)
async def parse_import_file(
    file: UploadFile = File(...),
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Read an uploaded .csv/.tsv/.xlsx and return its columns, its rows, and a
    guess at which column holds what. No leads are created."""
    filename = (file.filename or "").lower()
    raw = await file.read()
    if not raw:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="That file is empty.")
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"That file is larger than {MAX_FILE_BYTES // (1024 * 1024)}MB. Split it and import in batches.",
        )

    if filename.endswith(".xlsx") or filename.endswith(".xlsm"):
        columns, rows = _rows_from_xlsx(raw)
    elif filename.endswith(".xls"):
        # Supporting the ancient BIFF format would mean another dependency for
        # a format Excel itself has discouraged for 15 years.
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Old .xls files aren't supported. Open it in Excel, re-save as .xlsx, and try again.",
        )
    elif filename.endswith(".csv") or filename.endswith(".tsv") or filename.endswith(".txt"):
        columns, rows = _rows_from_csv(raw)
    else:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail="Upload a .csv or .xlsx file.",
        )

    truncated = len(rows) >= MAX_ROWS
    return {
        "columns": columns,
        "rows": rows[:MAX_ROWS],
        "row_count": len(rows[:MAX_ROWS]),
        "suggested_mapping": _guess_mapping(columns),
        # Told, not silently dropped — an import that quietly stops at row 2000
        # is how half a list goes missing without anyone noticing.
        "truncated": truncated,
        "max_rows": MAX_ROWS,
    }


def _mapped(row: Dict[str, Any], mapping: Dict[str, Optional[str]], field: str) -> str:
    col = mapping.get(field)
    if not col:
        return ""
    return str(row.get(col) or "").strip()


def _validate_rows(
    db: Session, org_id: str, rows: List[Dict[str, Any]], mapping: Dict[str, Optional[str]]
) -> List[Dict[str, Any]]:
    """Classify each row without writing anything.

    Duplicate detection covers BOTH directions: against leads already in the
    org, and against earlier rows of this same file — a sheet listing the same
    number twice would otherwise pass validation and then half-fail at commit.
    """
    from app.utils.memory_bubble import normalize_phone

    from app.api.calls import find_lead_by_phone

    seen_keys: Dict[str, int] = {}
    out: List[Dict[str, Any]] = []

    for index, row in enumerate(rows):
        name = _mapped(row, mapping, "name")
        phone = _mapped(row, mapping, "phone")
        errors: List[str] = []

        if not name:
            errors.append("Name is missing")
        contact_key = normalize_phone(phone) if phone else ""
        if not phone:
            errors.append("Phone number is missing")
        elif len(contact_key) < 10:
            errors.append("Phone number needs at least 10 digits")

        if errors:
            out.append({
                "index": index,
                "status": "invalid",
                "errors": errors,
                "name": name,
                "phone": phone,
                "source": _mapped(row, mapping, "source"),
                "reason": _mapped(row, mapping, "reason"),
            })
            continue

        duplicate_of = None
        if contact_key in seen_keys:
            duplicate_of = f"row {seen_keys[contact_key] + 1} of this file"
        else:
            existing = find_lead_by_phone(db, org_id, phone)
            if existing is not None:
                duplicate_of = existing.name or "an existing lead"
            seen_keys[contact_key] = index

        out.append({
            "index": index,
            "status": "duplicate" if duplicate_of else "ok",
            "errors": [],
            "duplicate_of": duplicate_of,
            "name": name,
            "phone": phone,
            "source": _mapped(row, mapping, "source"),
            "reason": _mapped(row, mapping, "reason"),
        })
    return out


@router.post("/validate", status_code=status.HTTP_200_OK)
async def validate_import_rows(
    body: Dict[str, Any],
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Classify rows as ok / duplicate / invalid. Called on upload and again
    after the founder edits a row in the review grid."""
    rows = body.get("rows")
    mapping = body.get("mapping") or {}
    if not isinstance(rows, list):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="rows must be a list")
    if len(rows) > MAX_ROWS:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"At most {MAX_ROWS} rows can be imported at once.",
        )
    if not mapping.get("name") or not mapping.get("phone"):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Map both a Name column and a Phone column before importing.",
        )

    results = _validate_rows(db, current_user.org_id, rows, mapping)
    return {
        "rows": results,
        "summary": {
            "ok": sum(1 for r in results if r["status"] == "ok"),
            "duplicate": sum(1 for r in results if r["status"] == "duplicate"),
            "invalid": sum(1 for r in results if r["status"] == "invalid"),
        },
    }


@router.post("/commit", status_code=status.HTTP_200_OK)
async def commit_import(
    body: Dict[str, Any],
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Create the approved rows.

    Each row carries already-resolved `name`/`phone`/`source`/`reason` (the
    review grid's values, including anything the founder fixed by hand) and an
    optional `assigned_to`. Rows are re-checked as they're written, so a
    duplicate that appeared between validate and commit is skipped rather than
    exploding the whole batch.
    """
    rows = body.get("rows")
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="rows must be a non-empty list")
    if len(rows) > MAX_ROWS:
        raise HTTPException(
            status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"At most {MAX_ROWS} rows can be imported at once.",
        )

    org_id = current_user.org_id

    # Owner ids are validated ONCE for the batch rather than per row — the
    # whole point of hoisting the check out of `_create_lead_row`.
    valid_owners = {
        u.id
        for u in db.query(User).filter(
            User.org_id == org_id,
            User.role == "telecaller",
            User.is_active == True,  # noqa: E712
        )
    }
    batch_owner = (body.get("assigned_to") or "").strip() or None
    if batch_owner and batch_owner not in valid_owners:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="assigned_to must be an active telecaller on this organisation",
        )

    created = restored = skipped = 0
    failures: List[Dict[str, Any]] = []
    # {telecaller_id: count} — the import sends ONE push per telecaller at the
    # end. `_create_lead_row` reports who to notify per row; firing those
    # individually would mean a 200-lead import sending 200 notifications.
    notify_counts: Dict[str, int] = {}

    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            failures.append({"index": index, "reason": "Malformed row"})
            continue

        owner = (row.get("assigned_to") or "").strip() or batch_owner
        if owner and owner not in valid_owners:
            failures.append({
                "index": index,
                "name": row.get("name"),
                "phone": row.get("phone"),
                "reason": "The chosen owner is not an active telecaller",
            })
            continue

        result = _create_lead_row(
            db, org_id, current_user,
            name=row.get("name") or "",
            phone=row.get("phone") or "",
            reason=(row.get("reason") or "").strip() or None,
            # A sheet without a source column still deserves an honest
            # provenance rather than a blank one.
            source=(row.get("source") or "").strip() or "Import",
            assigned_to=owner,
            commit=False,
        )

        if result.status is LeadCreateStatus.CREATED:
            created += 1
        elif result.status is LeadCreateStatus.RESTORED:
            restored += 1
        elif result.status is LeadCreateStatus.DUPLICATE:
            skipped += 1
            failures.append({
                "index": index,
                "name": row.get("name"),
                "phone": row.get("phone"),
                "reason": f"Already a lead ({result.existing_name})",
            })
            continue
        else:
            failures.append({
                "index": index,
                "name": row.get("name"),
                "phone": row.get("phone"),
                "reason": result.error or "Could not be saved",
            })
            continue

        if result.notify_user_id:
            notify_counts[result.notify_user_id] = notify_counts.get(result.notify_user_id, 0) + 1

    db.commit()
    logger.info(
        "lead_import.commit org_id=%s by_user=%s created=%s restored=%s skipped=%s failed=%s",
        org_id, current_user.id, created, restored, skipped, len(failures) - skipped,
    )

    for user_id, count in notify_counts.items():
        # Blocking Firebase round-trip — off the event loop, same as every
        # other push in this codebase.
        import asyncio

        await asyncio.to_thread(
            send_push_to_user,
            db, user_id,
            title="New leads assigned",
            body=f"{count} new {'lead has' if count == 1 else 'leads have'} been assigned to you",
            data={"type": "leads_imported", "count": str(count)},
        )

    return {
        "created": created,
        "restored": restored,
        "skipped": skipped,
        "failed": failures,
        "notified": len(notify_counts),
    }


@router.get("/telecallers", status_code=status.HTTP_200_OK)
async def import_assignable_telecallers(
    current_user: User = Depends(require_role("founder", "admin")),
    db: Session = Depends(get_db),
):
    """Who the review grid can assign rows to, plus who round-robin would pick
    by default — so the grid can show "Auto (Priya Menon)" rather than an
    unexplained "Auto"."""
    telecallers = (
        db.query(User)
        .filter(
            User.org_id == current_user.org_id,
            User.role == "telecaller",
            User.is_active == True,  # noqa: E712
        )
        .order_by(User.name.asc())
        .all()
    )
    return {
        "telecallers": [{"id": u.id, "name": u.name} for u in telecallers],
        "default_owner_id": _pick_telecaller_for_assignment(db, current_user.org_id),
    }
