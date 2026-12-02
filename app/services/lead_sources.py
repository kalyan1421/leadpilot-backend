"""Configured inbound lead channels: tokens, signatures, field mapping, sync health.

The rules a source needs live here rather than in `app/api/ingest.py` so that
every later adapter (Meta, Sheets, IndiaMart, the portals — R1b/c/d) reuses the
same verification, the same mapping and the same error accounting instead of
growing its own near-copy. The webhook in `app/api/ingest.py` is simply the
first caller.

**Why the secret is stored hashed, and what that does and does not buy.**
`LeadSource.secret_hash` holds `sha256$<hex>` — one hash pass over the secret
the founder was shown once and we never keep. The signature a sender computes
is an HMAC keyed on *that digest*, not on the secret itself, so verification
needs only the stored value. The honest accounting: a database read cannot
recover the token the founder pasted into Meta or a website plugin (secrets
get reused across systems, and that reuse is the damage a dump usually does),
but it does yield enough to forge this one source's signatures. Recovering the
secret would be strictly worse; an asymmetric scheme would be better and is
not something the senders in this market can be asked to implement.

**Why a timestamp is optional.** Several of the platforms in scope can only be
configured with a static signing secret and no timestamp field, so requiring
one would make those sources unusable. When a sender does supply one it is
covered by the signature and must be recent, which is what makes a replay
impossible. Without one, a replay produces a *re-enquiry* on an existing lead
(R2) rather than a duplicate lead — bounded, visible, and not silent.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

# The CSV importer owns the header-alias table. Importing it (rather than
# restating it) is deliberate: two copies would drift the first time someone
# teaches one of them a new spelling of "mobile number", and the founder would
# then get a different mapping from a spreadsheet than from a web form.
from app.api.lead_import import _FIELDS, _HEADER_HINTS, _normalise_header
from app.models import LeadSource

logger = logging.getLogger(__name__)

#: Kinds a source may declare. Only `webhook` has an adapter in P0 (R1a); the
#: rest are accepted so a founder can be onboarded before the adapter lands and
#: so `kind` is a closed vocabulary rather than free text on day one.
SOURCE_KINDS: Tuple[str, ...] = (
    "webhook",
    "google_sheets",
    "meta_lead_ads",
    "google_lead_forms",
    "indiamart",
    "justdial",
    "99acres",
    "magicbricks",
    "housing",
)

SIGNATURE_HEADER = "X-LeadPilot-Signature"
TIMESTAMP_HEADER = "X-LeadPilot-Timestamp"

#: How far a supplied timestamp may be from our clock. Generous because the
#: sender is someone else's cron on someone else's VM.
MAX_TIMESTAMP_SKEW = timedelta(minutes=5)

#: Ceiling on a stored `last_error`. The column is the founder's whole view of
#: why a source stopped working, so the payload is kept with the message — but
#: this writes on an unauthenticated-by-user path and must not be a way to fill
#: a database one row at a time.
MAX_ERROR_CHARS = 4_000

#: Ad-platform click identifiers, in the canonical spelling they are stored
#: under on `Lead.ad_click_ids`. Captured from the first inbound payload
#: because they exist only at the moment of the click and cannot be recovered
#: afterwards — see the column's docstring in app/models.py.
AD_CLICK_KEYS: Tuple[str, ...] = ("lead_id", "fbclid", "gclid", "gbraid", "wbraid")

_AD_CLICK_BY_NORMALISED = {_normalise_header(k): k for k in AD_CLICK_KEYS}

#: How deep into a nested payload to look. Portals and ad platforms wrap the
#: fields in one or two envelopes (`{"data": {"lead": {...}}}`), and a flat
#: scan would silently map nothing at all.
MAX_PAYLOAD_DEPTH = 4


# ---------------------------------------------------------------------------
# Tokens and signatures
# ---------------------------------------------------------------------------

def new_ingest_token() -> str:
    """The public half: it appears in the URL the founder pastes into someone
    else's admin panel, so it is URL-safe and not a secret."""
    return secrets.token_urlsafe(24)


def new_secret() -> str:
    """The private half. Returned to the founder once, at create or rotate,
    and never stored in a recoverable form."""
    return secrets.token_urlsafe(32)


def hash_secret(secret: str) -> str:
    return "sha256$" + hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _key_from_hash(secret_hash: str) -> Optional[bytes]:
    algo, _, hex_digest = (secret_hash or "").partition("$")
    if algo != "sha256" or not hex_digest:
        return None
    try:
        return bytes.fromhex(hex_digest)
    except ValueError:
        return None


def _signed_message(body: bytes, timestamp: Optional[str]) -> bytes:
    return f"{timestamp}.".encode("utf-8") + body if timestamp else body


def sign(secret: str, body: bytes, timestamp: Optional[str] = None) -> str:
    """What a sender computes. Also what the tests and the founder-facing
    integration snippet use, so the one definition cannot drift from the
    verifier below."""
    key = hashlib.sha256(secret.encode("utf-8")).digest()
    return hmac.new(key, _signed_message(body, timestamp), hashlib.sha256).hexdigest()


def verify_signature(
    secret_hash: Optional[str],
    body: bytes,
    provided: Optional[str],
    timestamp: Optional[str] = None,
    *,
    now: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """`(ok, reason)`. The reason is for the source's error log, never for the
    sender: telling an unauthenticated caller *why* their signature failed is
    how a signing scheme gets probed apart."""
    key = _key_from_hash(secret_hash or "")
    if key is None:
        return False, "source has no signing secret configured"
    if not provided:
        return False, f"missing {SIGNATURE_HEADER}"

    if timestamp:
        stamped = _parse_timestamp(timestamp)
        if stamped is None:
            return False, f"unparseable {TIMESTAMP_HEADER}"
        current = now or datetime.now(timezone.utc)
        if abs(current - stamped) > MAX_TIMESTAMP_SKEW:
            return False, f"{TIMESTAMP_HEADER} outside the {int(MAX_TIMESTAMP_SKEW.total_seconds())}s window"

    expected = hmac.new(key, _signed_message(body, timestamp), hashlib.sha256).hexdigest()
    # Senders write it both ways; GitHub's "sha256=" prefix is the common one.
    candidate = provided.strip()
    if candidate.lower().startswith("sha256="):
        candidate = candidate[len("sha256="):]
    if not hmac.compare_digest(expected, candidate.lower()):
        return False, "signature mismatch"
    return True, ""


def _parse_timestamp(value: str) -> Optional[datetime]:
    raw = (value or "").strip()
    if not raw:
        return None
    if raw.isdigit():                       # unix seconds — what most senders emit
        try:
            return datetime.fromtimestamp(int(raw), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Field mapping
# ---------------------------------------------------------------------------

def default_field_map() -> Dict[str, str]:
    """`{incoming field: lead field}`, seeded from the importer's aliases.

    Stored on the source at creation rather than resolved at ingest time so
    that what a founder edits in the mapping UI is the whole truth about how
    their payload is read — a hidden fallback table underneath an editable map
    is how "I removed that mapping and it still happens" starts.
    """
    return {alias: field for field, aliases in _HEADER_HINTS.items() for alias in aliases}


def _walk(payload: Any, depth: int = 0) -> Iterable[Tuple[str, Any]]:
    """Breadth-first `(key, scalar)` pairs. Breadth-first so an envelope's own
    key wins over an identically-named one buried deeper."""
    if depth > MAX_PAYLOAD_DEPTH:
        return
    if isinstance(payload, dict):
        nested: List[Any] = []
        for key, value in payload.items():
            if isinstance(value, (dict, list)):
                nested.append(value)
            else:
                yield str(key), value
        for value in nested:
            yield from _walk(value, depth + 1)
    elif isinstance(payload, list):
        for item in payload:
            yield from _walk(item, depth + 1)


def map_payload(payload: Any, field_map: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Incoming payload -> `{name, phone, source, reason}`.

    Matching is on the normalised key (lowercased, non-alphanumerics dropped),
    the same rule the spreadsheet importer uses, so "Phone No.", "phone_no" and
    "phoneNo" all land on the same field.
    """
    mapping = {
        _normalise_header(key): field
        for key, field in (field_map or default_field_map()).items()
        if field in _FIELDS
    }
    # A payload that spells a field exactly as we name it is mapped even when a
    # founder has pruned the alias list down to their own two columns.
    for field in _FIELDS:
        mapping.setdefault(field, field)

    out: Dict[str, str] = {}
    for key, value in _walk(payload):
        field = mapping.get(_normalise_header(key))
        if field is None or field in out or value is None:
            continue
        text = str(value).strip()
        if text:
            out[field] = text
    return out


def payload_field_names(payload: Any) -> List[str]:
    """Every field name the payload carries, at any depth we look at.

    Put in the source's error log when a required field maps to nothing: "no
    value mapped for phone" is only actionable next to the list of names that
    *were* sent.
    """
    return sorted({str(key) for key, _ in _walk(payload)})


def extract_ad_click_ids(payload: Any) -> Optional[Dict[str, str]]:
    """Click identifiers present anywhere in the payload, or None.

    Deliberately independent of `field_map`: these are not fields a founder
    maps, they are evidence that has to be taken whether or not anyone has
    configured anything, because P1's offline-conversion upload cannot say
    which click converted without them and they cannot be collected later.
    """
    found: Dict[str, str] = {}
    for key, value in _walk(payload):
        canonical = _AD_CLICK_BY_NORMALISED.get(_normalise_header(key))
        if canonical is None or canonical in found or value is None:
            continue
        text = str(value).strip()
        if text:
            found[canonical] = text
    return found or None


# ---------------------------------------------------------------------------
# Lookup, sync health and serialisation
# ---------------------------------------------------------------------------

def source_for_token(db: Session, ingest_token: str) -> Optional[LeadSource]:
    """Resolve the URL's token to a source.

    Reads across tenants on purpose: the webhook has no authenticated user, so
    there is no tenant set yet — the *source* is what establishes it. The
    caller then enters `tenant(source.org_id)` before touching anything else.
    """
    from app.db.tenancy import INCLUDE_ALL_TENANTS

    if not ingest_token:
        return None
    return (
        db.query(LeadSource)
        .execution_options(**{INCLUDE_ALL_TENANTS: True})
        .filter(LeadSource.ingest_token == ingest_token)
        .first()
    )


def record_sync(db: Session, source: LeadSource, *, commit: bool = True) -> None:
    """Mark a delivery that actually produced a decision about a lead.

    Clearing the last error here is the point: the founder's question is "is
    this working *now*", and an error that stayed on screen after the source
    recovered trains people to ignore the field.
    """
    source.last_sync_at = datetime.now(timezone.utc)
    source.last_error = None
    source.last_error_at = None
    if commit:
        db.commit()


def record_error(
    db: Session,
    source: LeadSource,
    message: str,
    *,
    raw: Optional[bytes] = None,
    commit: bool = True,
) -> None:
    """Store why a delivery was refused, with the payload that caused it.

    The payload is kept verbatim (to the cap) because "malformed" is never
    actionable on its own — the founder needs to see what their sender sent to
    fix the mapping at the other end. `last_sync_at` is deliberately NOT
    touched: a rejected delivery is not a sync, and counting it as one would
    make a source that has been failing for a week look healthy.
    """
    text = message
    if raw:
        try:
            decoded = raw.decode("utf-8", errors="replace")
        except Exception:                                   # pragma: no cover - decode is total
            decoded = "<undecodable body>"
        text = f"{message}\n\n--- payload ---\n{decoded}"
    if len(text) > MAX_ERROR_CHARS:
        text = text[:MAX_ERROR_CHARS] + "… (truncated)"
    source.last_error = text
    source.last_error_at = datetime.now(timezone.utc)
    if commit:
        db.commit()


def build_source(
    org_id: str,
    *,
    kind: str,
    label: str,
    enabled: bool = True,
    config: Optional[Dict[str, Any]] = None,
    field_map: Optional[Dict[str, str]] = None,
) -> Tuple[LeadSource, str]:
    """A new source plus its one-time plaintext secret."""
    secret = new_secret()
    row = LeadSource(
        id=str(uuid.uuid4()),
        org_id=org_id,
        kind=kind,
        label=label.strip(),
        enabled=enabled,
        config=config or None,
        field_map=field_map or default_field_map(),
        ingest_token=new_ingest_token(),
        secret_hash=hash_secret(secret),
    )
    return row, secret


def ingest_path(source: LeadSource) -> Optional[str]:
    return f"/api/ingest/{source.ingest_token}" if source.ingest_token else None


def serialize(source: LeadSource, *, secret: Optional[str] = None) -> Dict[str, Any]:
    """`secret` is passed only by the two endpoints that just minted one; every
    other read of a source cannot show it, because it is not stored."""
    body: Dict[str, Any] = {
        "id": source.id,
        "kind": source.kind,
        "label": source.label,
        "enabled": source.enabled,
        "config": source.config,
        "field_map": source.field_map,
        "ingest_token": source.ingest_token,
        "ingest_path": ingest_path(source),
        "signature_header": SIGNATURE_HEADER,
        "timestamp_header": TIMESTAMP_HEADER,
        "last_sync_at": source.last_sync_at.isoformat() if source.last_sync_at else None,
        "last_error": source.last_error,
        "last_error_at": source.last_error_at.isoformat() if source.last_error_at else None,
        "created_at": source.created_at.isoformat() if source.created_at else None,
    }
    if secret is not None:
        body["secret"] = secret
    return body
