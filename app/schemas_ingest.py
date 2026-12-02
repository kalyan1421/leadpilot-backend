"""Request schemas for lead capture and consent — app/api/lead_sources.py and
app/api/dnd.py.

Validation sits at the edge so a bad `kind` or a field map pointing at a
column that does not exist is a 422 the founder can read, rather than a row
that only misbehaves the next time a webhook fires.
"""

from typing import Any, Dict, Literal, Optional

from pydantic import BaseModel, Field, field_validator

from app.api.lead_import import _FIELDS

# Spelled out rather than generated from `lead_sources.SOURCE_KINDS`: a Literal
# needs literals. A test pins the two together so they cannot drift.
SourceKind = Literal[
    "webhook",
    "google_sheets",
    "meta_lead_ads",
    "google_lead_forms",
    "indiamart",
    "justdial",
    "99acres",
    "magicbricks",
    "housing",
]


def _check_field_map(value: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
    """A field map may only target fields a lead actually has.

    Rejecting `{"Budget": "budget"}` at the edge is the difference between a
    founder being told their mapping is wrong and a source that silently drops
    that column on every delivery from now on.
    """
    if value is None:
        return None
    unknown = sorted({v for v in value.values() if v not in _FIELDS})
    if unknown:
        raise ValueError(
            f"field_map can only target {', '.join(_FIELDS)} — got {', '.join(unknown)}"
        )
    return value


class LeadSourceCreate(BaseModel):
    label: str = Field(min_length=1, max_length=160)
    kind: SourceKind = "webhook"
    enabled: bool = True
    config: Optional[Dict[str, Any]] = None
    #: Omitted means "seed from the spreadsheet importer's aliases", which is
    #: what makes a webhook work before anyone opens the mapping UI.
    field_map: Optional[Dict[str, str]] = None

    _validate_map = field_validator("field_map")(_check_field_map)


class LeadSourceUpdate(BaseModel):
    """Every field optional: this is a PATCH, and an omitted key must leave the
    stored value alone rather than blanking it."""

    label: Optional[str] = Field(default=None, min_length=1, max_length=160)
    enabled: Optional[bool] = None
    config: Optional[Dict[str, Any]] = None
    field_map: Optional[Dict[str, str]] = None

    _validate_map = field_validator("field_map")(_check_field_map)


class DndEntryCreate(BaseModel):
    phone: str = Field(min_length=1, max_length=40)
    reason: Optional[str] = Field(default=None, max_length=160)
    # 'request' = the person asked us; 'manual' = someone on the floor decided;
    # 'import' = came in on a list. Kept because "who decided this" is the first
    # question asked when a suppression is disputed.
    source: Literal["manual", "request", "import"] = "manual"
