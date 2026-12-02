"""Building a WhatsApp share: placeholder resolution and the `wa.me` deep link.

Locked decision D4: WhatsApp is a DEEP LINK, not the Business API. The server
resolves the template against the lead and hands back a URL; the telecaller's
phone opens WhatsApp with that message already typed and a human presses the
button. There is no API acknowledgement anywhere in that sequence — which is
why nothing in this module, and nothing in any response built from it, may use
the words "sent" or "delivered". We know the message was SHARED. That is all
we know, and the founder-facing number must not claim more (see the
`LeadTouchpoint` docstring in app/models.py).

Why the link is built server-side rather than in the app: phone normalisation
and URL encoding are exactly the kind of thing that silently differs between
Android, iOS and the founder web console, and a wrong `wa.me` number opens a
chat with a stranger. One implementation, one set of tests.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional
from urllib.parse import quote

from fastapi import HTTPException, status

from app.models import Lead, Organization, User

#: `{{lead_name}}`, `{{ lead_name }}`, `{{Lead_Name}}` — all one placeholder.
PLACEHOLDER_PATTERN = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")

#: Default dialling code for a bare national number. India-first product, and
#: `normalize_phone` (app/utils/memory_bubble.py) already peels 91 off the
#: contact key on the way in, so this puts back what that stripped. Overridable
#: per deployment without a code change.
DEFAULT_COUNTRY_CODE = os.getenv("WHATSAPP_DEFAULT_COUNTRY_CODE", "91")


@dataclass
class ShareContext:
    """Everything a placeholder may be resolved against."""

    lead: Lead
    org: Optional[Organization] = None
    user: Optional[User] = None


def _first_name(ctx: ShareContext) -> Optional[str]:
    name = (ctx.lead.name or "").strip()
    return name.split()[0] if name else None


# The placeholder table. Adding a field is ONE line here — deliberately, so the
# next request ("put the service name in the brochure message") is a one-line
# change rather than a parser rewrite.
RESOLVERS: Dict[str, Callable[[ShareContext], Optional[str]]] = {
    "lead_name": lambda ctx: (ctx.lead.name or "").strip() or None,
    "first_name": _first_name,
    "lead_phone": lambda ctx: (ctx.lead.phone or "").strip() or None,
    "org_name": lambda ctx: ((ctx.org.name if ctx.org else None) or "").strip() or None,
    "telecaller_name": lambda ctx: ((ctx.user.name if ctx.user else None) or "").strip() or None,
}

#: What a KNOWN placeholder becomes when the data behind it is missing. A name
#: we do not hold degrades to a greeting that still reads as written by a
#: person; everything else disappears rather than apologising for itself.
FALLBACKS: Dict[str, str] = {
    "lead_name": "there",
    "first_name": "there",
}


@dataclass
class ResolvedMessage:
    """A template body with its placeholders filled in."""

    text: str
    #: Placeholders the template used that this build could not fill: an
    #: unknown name, or a known one with no data behind it. Reported so the
    #: founder's template editor can show it — never rendered to the customer.
    unresolved: List[str] = field(default_factory=list)


def resolve_body(body: str, ctx: ShareContext) -> ResolvedMessage:
    """Fill `{{placeholder}}`s from the lead (and org/telecaller).

    A placeholder we cannot fill is REMOVED, never left as literal braces. A
    prospect receiving "Hi {{lead_name}}, about your enquiry" is worse than no
    message at all: it tells them, in one line, that they are a row in a
    database and that nobody read what was about to go out.
    """
    unresolved: List[str] = []

    def _substitute(match: "re.Match[str]") -> str:
        key = match.group(1).lower()
        resolver = RESOLVERS.get(key)
        if resolver is None:
            unresolved.append(match.group(1))
            return FALLBACKS.get(key, "")
        value = resolver(ctx)
        if value:
            return value
        unresolved.append(match.group(1))
        return FALLBACKS.get(key, "")

    return ResolvedMessage(text=_tidy(PLACEHOLDER_PATTERN.sub(_substitute, body)), unresolved=unresolved)


def _tidy(text: str) -> str:
    """Clean up after a removed placeholder.

    Dropping `{{foo}}` out of "Hi {{foo}}, ..." leaves "Hi , ..." — the gap is
    as obviously machine-made as the braces were. Conservative on purpose:
    horizontal whitespace and orphaned punctuation only, so a deliberately
    formatted message keeps its line breaks.
    """
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\s+([,.!?;:])", r"\1", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return "\n".join(line.strip() for line in text.split("\n")).strip()


def with_attachment(text: str, attachment_url: Optional[str]) -> str:
    """Append the template's attachment link, if it has one.

    A `wa.me` link carries text and nothing else — it cannot attach a file. The
    honest version of "optional attachment" on this transport is therefore a
    URL in the body, which is also what makes the open trackable later (R13).
    """
    url = (attachment_url or "").strip()
    if not url:
        return text
    return f"{text}\n{url}" if text else url


def normalise_wa_phone(phone: Optional[str]) -> str:
    """A `wa.me`-shaped number: digits only, country code included.

    `wa.me/<number>` takes a full international number with no `+`, spaces or
    dashes, and silently opens a chat with whatever number it is handed — so a
    10-digit Indian number posted verbatim reaches a stranger somewhere. Returns
    "" when there is nothing usable, which the caller turns into a 422 rather
    than a link.
    """
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        return ""
    if digits.startswith("00"):          # IDD dial-out prefix
        digits = digits[2:]
    if len(digits) == 11 and digits.startswith("0"):   # national trunk prefix
        digits = digits[1:]
    if len(digits) == 10:                # bare national number
        digits = f"{DEFAULT_COUNTRY_CODE}{digits}"
    # E.164 allows 15 digits; anything outside that is not a phone number.
    return digits if 10 <= len(digits) <= 15 else ""


def whatsapp_deep_link(phone: Optional[str], message: str) -> str:
    """The URL that opens WhatsApp with `message` prepared for `phone`."""
    number = normalise_wa_phone(phone)
    if not number:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="This lead has no usable phone number, so WhatsApp cannot be opened",
        )
    # safe="" so every reserved character (&, ?, #, /, +) in the body is
    # encoded — an unencoded "&" truncates the message at that word.
    return f"https://wa.me/{number}?text={quote(message, safe='')}"
