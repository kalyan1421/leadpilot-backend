"""Human-readable, organisation-scoped identifiers for leads and clients.

The database UUID remains the canonical key used by routes and foreign keys.
These are public references for the UI, support messages and CSV exports:

    lead    <lead prefix>-<number>     VELVO-00001
    client  <client prefix>-<number>   VELVO-C-00001

Numbers are allocated once (app.models allocation hooks) and never change.
Prefixes and digit count are org settings, so changing them relabels every
ID without renumbering anything.
"""

import re
from typing import Any, Optional

DEFAULT_DIGITS = 5
MIN_DIGITS, MAX_DIGITS = 3, 8


def _clean(value: Optional[str]) -> str:
    return re.sub(r"[^A-Z0-9-]+", "", (value or "").upper()).strip("-")[:20]


def default_lead_prefix(org_name: Optional[str]) -> str:
    """First word of the org name: "Velvo Media" -> VELVO, "Glow Skin Clinic" -> GLOW."""
    words = re.findall(r"[A-Za-z0-9]+", org_name or "")
    return (words[0].upper()[:12] if words else "") or "LEAD"


def lead_prefix(org: Any) -> str:
    return _clean(getattr(org, "lead_id_prefix", None)) or default_lead_prefix(getattr(org, "name", None))


def client_prefix(org: Any) -> str:
    return _clean(getattr(org, "client_id_prefix", None)) or f"{lead_prefix(org)}-C"


def id_digits(org: Any) -> int:
    d = getattr(org, "id_digits", None) or DEFAULT_DIGITS
    return max(MIN_DIGITS, min(MAX_DIGITS, int(d)))


def _legacy(org: Any, lead_id: Optional[str]) -> Optional[str]:
    """Pre-numbering format, only for a row that somehow has no number."""
    if not lead_id:
        return None
    prefix = re.sub(r"[^a-zA-Z0-9]+", "-", getattr(org, "slug", None) or "ORG").strip("-").upper()[:20].rstrip("-") or "ORG"
    return f"{prefix}-{re.sub(r'[^a-zA-Z0-9]', '', lead_id).upper()[:8] or 'LEAD'}"


def lead_display_id(org: Any, lead: Any) -> Optional[str]:
    if lead is None:
        return None
    number = getattr(lead, "lead_number", None)
    if not number:
        return _legacy(org, getattr(lead, "id", None))
    return f"{lead_prefix(org)}-{number:0{id_digits(org)}d}"


def client_display_id(org: Any, lead: Any) -> Optional[str]:
    number = getattr(lead, "client_number", None) if lead is not None else None
    if not number:
        return None
    return f"{client_prefix(org)}-{number:0{id_digits(org)}d}"
