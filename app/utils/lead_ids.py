"""Human-readable, organisation-scoped identifiers for leads.

The database UUID remains the canonical key used by routes and foreign keys.
This module only creates a stable public reference that is safe to show in the
UI, copy into support messages, and export to CSV.
"""

import re


def lead_display_id(org_slug: str | None, lead_id: str | None) -> str | None:
    """Return ``ORG-NAME-1A2B3C4D`` without changing the internal lead key."""
    if not lead_id:
        return None

    prefix = re.sub(r"[^a-zA-Z0-9]+", "-", org_slug or "ORG").strip("-").upper()
    prefix = prefix[:20].rstrip("-") or "ORG"
    token = re.sub(r"[^a-zA-Z0-9]", "", lead_id).upper()[:8]
    return f"{prefix}-{token or 'LEAD'}"
