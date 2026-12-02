"""Google Sheets lead source (PRD_P0_PARITY R1a): poll a sheet, turn new rows into leads.

How a client connects a sheet
-----------------------------
1. The founder creates a `google_sheets` lead source with the sheet's URL (or
   id) and, optionally, the tab name.
2. The response carries `service_account_email`. The founder shares the sheet
   with that address as a **Viewer**. Nothing else: no OAuth screen, no script
   pasted into the sheet.
3. The beat task `leadpilot.sync_google_sheets` reads every enabled sheet
   source every few minutes; `POST /api/lead-sources/{id}/sync` runs one now.

Why polling and not an Apps Script `onEdit` push
------------------------------------------------
Most sheets this is pointed at are filled by *another program* — Meta's lead
form export, Zapier, a website plugin, Google Forms. Apps Script's `onEdit` and
`onChange` triggers do not fire for writes made through the API, which is how
every one of those writes. A push would work in a demo where someone types a
row by hand and silently miss every real lead. A poll sees every row however it
arrived, at the cost of a few minutes' latency.

The cursor
----------
`LeadSource.sync_cursor` is the 1-based sheet row number of the last row that
was handled. The sheet is treated as **append-only**: new leads are new rows at
the bottom. Each row is committed with its lead before the cursor moves past
it, so a crash mid-batch resumes at the first unhandled row rather than
replaying the batch.

- First sync: by default only rows added *after* the source is connected become
  leads (`config.import_existing = true` backfills the rows already there).
  Importing a 2,000-row history by default would assign and push 2,000 "new"
  leads the moment a founder clicks Connect.
- A row with no name or phone that is the **last** row is left alone and
  retried next poll — it is probably someone still typing. One followed by
  later rows is genuinely incomplete: it is skipped and named in `last_error`.
- If the sheet shrinks below the cursor (rows deleted, sheet re-sorted), the
  cursor is clamped and the founder is told; dedupe in `create_lead_row()`
  turns any row seen again into a re-enquiry, never a second lead.

Every row goes through `create_lead_row()` with `origin=CAPTURED`, exactly like
the webhook, so dedupe, assignment, DND and the re-enquiry merge apply.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.models import LeadSource
from app.services import lead_sources as sources_service
from app.services.leads_intel import (
    SYSTEM_ACTOR,
    LeadCreateStatus,
    LeadOrigin,
    create_lead_row,
)

logger = logging.getLogger(__name__)

KIND = "google_sheets"
SCOPES = ("https://www.googleapis.com/auth/spreadsheets.readonly",)
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"

#: Rows handled per source per run. A backlog larger than this drains over a
#: few polls instead of holding one worker (and one lock) for minutes.
MAX_ROWS_PER_SYNC = 500

#: Column range read. 26 columns covers every lead-form export seen so far;
#: the API trims trailing empty rows and cells itself.
READ_COLUMNS = "A:Z"

_SHEET_URL_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9-_]+)")
_SHEET_ID_RE = re.compile(r"^[a-zA-Z0-9-_]{20,}$")

#: (spreadsheet_id, a1_range) -> rows. Injected by tests; production uses
#: `_fetch_values` against the Sheets API.
Fetcher = Callable[[str, str], List[List[Any]]]


class SheetsConfigError(ValueError):
    """The source's config cannot be turned into a sheet to read."""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

def parse_spreadsheet_id(value: str) -> str:
    """Accept the URL a founder copies out of the address bar, or a bare id."""
    raw = (value or "").strip()
    match = _SHEET_URL_RE.search(raw)
    if match:
        return match.group(1)
    if _SHEET_ID_RE.match(raw):
        return raw
    raise SheetsConfigError(
        "Paste the Google Sheet's link (https://docs.google.com/spreadsheets/d/…) or its id."
    )


def normalise_config(config: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Validate and canonicalise a `google_sheets` source's config.

    Stored canonical so the sync never has to re-guess what a founder meant:
    `spreadsheet_id` is always an id, never a URL.
    """
    cfg = dict(config or {})
    ref = cfg.get("spreadsheet_id") or cfg.get("spreadsheet_url") or cfg.get("url")
    if not ref:
        raise SheetsConfigError("A Google Sheets source needs `spreadsheet_url` (or `spreadsheet_id`).")
    out: Dict[str, Any] = {"spreadsheet_id": parse_spreadsheet_id(str(ref))}
    if cfg.get("spreadsheet_url") or cfg.get("url"):
        out["spreadsheet_url"] = str(cfg.get("spreadsheet_url") or cfg.get("url")).strip()
    sheet_name = str(cfg.get("sheet_name") or "").strip()
    if sheet_name:
        out["sheet_name"] = sheet_name
    header_row = cfg.get("header_row", 1)
    try:
        header_row = int(header_row)
    except (TypeError, ValueError):
        raise SheetsConfigError("`header_row` must be a row number, e.g. 1.")
    if header_row < 1:
        raise SheetsConfigError("`header_row` must be 1 or more.")
    out["header_row"] = header_row
    out["import_existing"] = bool(cfg.get("import_existing", False))
    return out


def _a1_range(cfg: Dict[str, Any]) -> str:
    sheet_name = cfg.get("sheet_name")
    if not sheet_name:
        return READ_COLUMNS                 # first visible tab
    quoted = "'" + sheet_name.replace("'", "''") + "'"
    return f"{quoted}!{READ_COLUMNS}"


# ---------------------------------------------------------------------------
# Preview (test the connection before saving a source)
# ---------------------------------------------------------------------------

PREVIEW_SAMPLE_ROWS = 3


def _fetch_meta(spreadsheet_id: str) -> Dict[str, Any]:
    """Spreadsheet title and tab names."""
    res = _authorized_session().get(
        f"{SHEETS_API}/{spreadsheet_id}",
        params={"fields": "properties.title,sheets.properties.title"},
        timeout=30,
    )
    if res.status_code in (403, 404):
        raise SheetsConfigError(_access_error(res))
    res.raise_for_status()
    body = res.json()
    return {
        "title": (body.get("properties") or {}).get("title"),
        "tabs": [s["properties"]["title"] for s in body.get("sheets") or [] if s.get("properties")],
    }


def preview(config: Optional[Dict[str, Any]], *, fetch=None, fetch_meta=None) -> Dict[str, Any]:
    """Read a sheet the way a sync would, without saving anything.

    Returns the tab list, the header row, a few sample rows and a best-guess
    column mapping, so the founder picks Name and Phone from the real headers
    instead of typing them, and a wrong link or an unshared sheet shows up
    before the source exists rather than at the next poll.
    """
    from app.api.lead_import import _guess_mapping

    fetch = fetch or _fetch_values
    fetch_meta = fetch_meta or _fetch_meta
    cfg = normalise_config(config)
    meta = fetch_meta(cfg["spreadsheet_id"])
    if cfg.get("sheet_name") and cfg["sheet_name"] not in meta["tabs"]:
        raise SheetsConfigError(
            f"There's no tab called \"{cfg['sheet_name']}\". Tabs in this sheet: {', '.join(meta['tabs']) or 'none'}."
        )
    rows = fetch(cfg["spreadsheet_id"], _a1_range(cfg))
    header_row = cfg["header_row"]
    headers = [str(h).strip() for h in rows[header_row - 1]] if len(rows) >= header_row else []
    data = rows[header_row:]
    samples = [
        {h: (str(r[i]).strip() if i < len(r) else "") for i, h in enumerate(headers) if h}
        for r in data[:PREVIEW_SAMPLE_ROWS]
    ]
    return {
        "spreadsheet_title": meta["title"],
        "tabs": meta["tabs"],
        "sheet_name": cfg.get("sheet_name") or (meta["tabs"][0] if meta["tabs"] else None),
        "headers": [h for h in headers if h],
        "data_rows": len(data),
        "sample_rows": samples,
        "suggested_map": _guess_mapping([h for h in headers if h]),
        "service_account_email": service_account_email(),
    }


# ---------------------------------------------------------------------------
# Google credentials
# ---------------------------------------------------------------------------

def _service_account_info() -> Optional[Dict[str, Any]]:
    """The dedicated Sheets service account if one is set, else the Firebase
    one the backend already has for push — one Google identity is one less
    thing for a founder's IT person to allow-list. Either way the Sheets API
    must be enabled on that account's Google Cloud project."""
    raw = settings.google_sheets_service_account_json or settings.firebase_service_account_json
    if raw:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            logger.error("google_sheets: service account JSON in settings is not valid JSON")
            return None
    path = settings.google_sheets_service_account_file or settings.firebase_service_account_file
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    return None


def service_account_email() -> Optional[str]:
    """The address a founder shares their sheet with. None = not configured."""
    info = _service_account_info()
    return (info or {}).get("client_email")


_session = None


def _authorized_session():
    global _session
    if _session is None:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        info = _service_account_info()
        if not info:
            raise SheetsConfigError(
                "Google Sheets is not configured on the server (no service account)."
            )
        creds = service_account.Credentials.from_service_account_info(info, scopes=list(SCOPES))
        _session = AuthorizedSession(creds)
    return _session


def _google_reason(res) -> tuple:
    """(status, message, project) from a Google API error body, best effort."""
    try:
        err = (res.json() or {}).get("error") or {}
    except ValueError:
        return "", "", ""
    project = ""
    for detail in err.get("details") or []:
        meta = detail.get("metadata") or {}
        project = project or meta.get("consumer", "").replace("projects/", "") or meta.get("containerInfo", "")
    return str(err.get("status") or ""), str(err.get("message") or ""), project


def _access_error(res) -> str:
    """A 403/404 has three different causes; say which one Google reported.

    Sharing the sheet does not fix a disabled API, so a single "share it"
    message sent founders in circles when the real fix was a console toggle.
    """
    status, message, project = _google_reason(res)
    text = f"{status} {message}".lower()
    if "has not been used" in text or "is disabled" in text or "service_disabled" in text:
        where = f" for Google Cloud project {project}" if project else ""
        return (
            f"The Google Sheets API is turned off{where}. An administrator must enable it: "
            "Google Cloud Console > APIs & Services > Library > Google Sheets API > Enable"
            f"{' (https://console.cloud.google.com/apis/library/sheets.googleapis.com?project=' + project + ')' if project else ''}. "
            "Then press Sync now again. Sharing the sheet does not fix this."
        )
    email = service_account_email() or "the LeadPilot service account"
    if res.status_code == 404:
        return f"Sheet not found (HTTP 404). Check the link. Google said: {message[:200] or 'not found'}"
    return (
        f"Can't open the sheet (HTTP 403). Share it with {email} as Viewer, and check the link and tab name."
        + (f" Google said: {message[:200]}" if message else "")
    )


def _fetch_values(spreadsheet_id: str, a1_range: str) -> List[List[Any]]:
    from urllib.parse import quote

    url = f"{SHEETS_API}/{spreadsheet_id}/values/{quote(a1_range, safe='')}"
    res = _authorized_session().get(
        url,
        params={"majorDimension": "ROWS", "valueRenderOption": "FORMATTED_VALUE"},
        timeout=30,
    )
    if res.status_code in (403, 404):
        raise SheetsConfigError(_access_error(res))
    if res.status_code == 400:
        raise SheetsConfigError(f"Google rejected the sheet/tab name: {res.text[:300]}")
    res.raise_for_status()
    return res.json().get("values", [])


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

@dataclass
class SyncResult:
    source_id: str
    created: int = 0
    re_enquiries: int = 0
    skipped: List[str] = field(default_factory=list)
    cursor: Optional[int] = None
    error: Optional[str] = None
    lead_ids: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "source_id": self.source_id,
            "created": self.created,
            "re_enquiries": self.re_enquiries,
            "skipped": self.skipped,
            "cursor": self.cursor,
            "error": self.error,
        }


def _cell(row: List[Any], i: int) -> str:
    return str(row[i]).strip() if i < len(row) and row[i] is not None else ""


def sync_source(
    db: Session,
    source: LeadSource,
    *,
    fetch: Optional[Fetcher] = None,
    push=None,
) -> SyncResult:
    """Read new rows from one sheet source and create leads from them.

    Must be called inside `tenant(source.org_id)`. Never raises for a sheet
    problem: the reason goes to `source.last_error`, where the founder looks.
    """
    from app.services.lead_notifications import notify_captured_leads

    result = SyncResult(source_id=source.id)
    fetch = fetch or _fetch_values

    try:
        cfg = normalise_config(source.config)
        rows = fetch(cfg["spreadsheet_id"], _a1_range(cfg))
    except SheetsConfigError as exc:
        result.error = str(exc)
        sources_service.record_error(db, source, str(exc))
        return result
    except Exception as exc:                                  # network, auth, 5xx
        logger.exception("google_sheets.fetch_failed source_id=%s", source.id)
        result.error = f"Could not read the sheet: {exc}"
        sources_service.record_error(db, source, result.error)
        return result

    header_row = cfg["header_row"]                            # 1-based
    if len(rows) < header_row:
        # An empty sheet is not an error — the form just hasn't had a lead yet.
        if source.sync_cursor is None:
            source.sync_cursor = str(header_row)
        result.cursor = int(source.sync_cursor)
        sources_service.record_sync(db, source)
        return result

    headers = [str(h).strip() for h in rows[header_row - 1]]
    last_row = len(rows)                                      # 1-based number of the last row

    if source.sync_cursor is None:
        # First sync. Rows already in the sheet are history unless the founder
        # asked to import them — see the module docstring.
        source.sync_cursor = str(header_row if cfg["import_existing"] else last_row)
        if not cfg["import_existing"]:
            result.cursor = last_row
            sources_service.record_sync(db, source)
            return result

    cursor = int(source.sync_cursor)
    warnings: List[str] = []
    if cursor > last_row:
        warnings.append(
            f"The sheet now ends at row {last_row} but row {cursor} had already been read — "
            "rows were deleted or re-sorted. Reading continues from row "
            f"{last_row + 1}; keep new leads appended at the bottom."
        )
        cursor = last_row
        source.sync_cursor = str(cursor)
        db.commit()

    created_ids: List[str] = []
    outcomes = []
    end = min(last_row, cursor + MAX_ROWS_PER_SYNC)
    for row_number in range(cursor + 1, end + 1):
        row = rows[row_number - 1]
        if not any(_cell(row, i) for i in range(len(row))):
            source.sync_cursor = str(row_number)              # blank spacer row
            continue

        record = {h or f"column_{i + 1}": _cell(row, i) for i, h in enumerate(headers)}
        fields = sources_service.map_payload(record, source.field_map)
        missing = [f for f in ("name", "phone") if not fields.get(f)]
        if missing:
            if row_number == last_row:
                # Probably being typed right now: wait for it, don't skip it.
                break
            result.skipped.append(f"row {row_number}: no {' or '.join(missing)}")
            source.sync_cursor = str(row_number)
            continue

        payload = {**record, "_sheet": {"spreadsheet_id": cfg["spreadsheet_id"], "row": row_number}}
        outcome = create_lead_row(
            db, source.org_id, SYSTEM_ACTOR,
            name=fields["name"],
            phone=fields["phone"],
            reason=fields.get("reason"),
            source=fields.get("source") or source.label or KIND,
            origin=LeadOrigin.CAPTURED,
            source_id=source.id,
            payload=payload,
            ad_click_ids=sources_service.extract_ad_click_ids(record),
            commit=False,
        )
        if outcome.status is LeadCreateStatus.INVALID:
            result.skipped.append(f"row {row_number}: {outcome.error}")
        elif outcome.status is LeadCreateStatus.RE_ENQUIRY:
            result.re_enquiries += 1
        else:
            result.created += 1
            created_ids.append(outcome.lead.id)
        # The lead and the cursor move in one commit: a crash between rows
        # resumes exactly at the first unhandled row.
        source.sync_cursor = str(row_number)
        db.commit()
        if outcome.status is not LeadCreateStatus.INVALID:
            outcomes.append(outcome)

    result.cursor = int(source.sync_cursor)
    result.lead_ids = created_ids

    # After the batch, not per row: the founder gets one "5 new leads from
    # <sheet>" rather than five, while each telecaller still hears about
    # their own lead.
    notify_captured_leads(db, source, outcomes, push=push)

    problems = warnings + result.skipped
    if problems:
        sources_service.record_error(
            db, source, "Some rows were not imported:\n" + "\n".join(problems[:50])
        )
        # Still a sync: the sheet was read and rows were handled.
        source.last_sync_at = datetime.now(timezone.utc)
        db.commit()
    else:
        sources_service.record_sync(db, source)

    logger.info(
        "google_sheets.synced source_id=%s org_id=%s created=%d re_enquiries=%d skipped=%d cursor=%s",
        source.id, source.org_id, result.created, result.re_enquiries,
        len(result.skipped), result.cursor,
    )
    return result
