"""Prompts as versioned files.

Every model-facing instruction lives in this directory as `<name>.md` with a
small frontmatter (name / version / description) followed by the prompt
body — byte-for-byte what is sent. `load_prompt` reads a file once, hashes
the body, and returns a `Prompt`; the hash and version land on every row of
`llm_generations`, so a prompt edit is a diff you can review and a version
you can filter on in SQL.

`_org_context.md` is the ONE organisation-context block. It used to be
duplicated in lead_analyzer and precall_brief and had already drifted
(the brief lost Website and Languages); `render_org_context` is the single
renderer both now call.
"""

from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Optional

from pydantic import BaseModel

_PROMPT_DIR = Path(__file__).resolve().parent
_FRONTMATTER_FENCE = "---\n"


class Prompt(BaseModel):
    name: str
    version: str
    description: str = ""
    text: str
    sha256: str

    @property
    def short_sha(self) -> str:
        return self.sha256[:12]


def _split_frontmatter(raw: str, path: Path) -> tuple[Dict[str, str], str]:
    """`---\\nkey: value\\n...---\\n<body>`. Deliberately not YAML: the three
    keys are flat strings, and a YAML dependency would be the only reason to
    add one to the backend."""
    if not raw.startswith(_FRONTMATTER_FENCE):
        raise ValueError(f"prompt file {path.name} has no frontmatter")
    end = raw.find("\n" + _FRONTMATTER_FENCE, len(_FRONTMATTER_FENCE))
    if end == -1:
        raise ValueError(f"prompt file {path.name} has an unterminated frontmatter")
    header = raw[len(_FRONTMATTER_FENCE):end]
    body = raw[end + 1 + len(_FRONTMATTER_FENCE):]
    meta: Dict[str, str] = {}
    for line in header.splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"prompt file {path.name}: bad frontmatter line {line!r}")
        meta[key.strip()] = value.strip()
    for required in ("name", "version"):
        if required not in meta:
            raise ValueError(f"prompt file {path.name}: frontmatter lacks {required!r}")
    return meta, body


@lru_cache(maxsize=None)
def load_prompt(name: str) -> Prompt:
    path = _PROMPT_DIR / f"{name}.md"
    raw = path.read_text(encoding="utf-8")
    meta, body = _split_frontmatter(raw, path)
    if meta["name"] != name:
        raise ValueError(f"prompt file {path.name} declares name {meta['name']!r}")
    return Prompt(
        name=name, version=meta["version"], description=meta.get("description", ""),
        text=body, sha256=hashlib.sha256(body.encode("utf-8")).hexdigest(),
    )


def list_prompts() -> list[str]:
    return sorted(p.stem for p in _PROMPT_DIR.glob("*.md"))


def _joined(values: Any) -> str:
    return ", ".join(values or []) or "not specified"


def render_org_context(org_context: Optional[Dict[str, Any]], *, empty: str = "") -> str:
    """The ORGANISATION CONTEXT block appended to a system prompt. `empty` is
    what to emit when there is no org KB at all — the analyzer wants nothing
    (its prompt then defaults is_relevant=true), the brief wants an explicit
    "none configured" line."""
    if not org_context:
        return empty
    pricing_min, pricing_max = org_context.get("pricing_min"), org_context.get("pricing_max")
    if pricing_min is not None or pricing_max is not None:
        pricing = f"{pricing_min or '?'} - {pricing_max or '?'}"
    else:
        pricing = "not specified"
    return load_prompt("_org_context").text.format(
        name=org_context.get("name") or "unknown",
        industry=org_context.get("industry") or "unspecified industry",
        website_url=org_context.get("website_url") or "not specified",
        services=_joined(org_context.get("services")),
        pricing=pricing,
        target_audience=org_context.get("target_audience") or "not specified",
        brand_voice=org_context.get("brand_voice") or "not specified",
        competitors=_joined(org_context.get("competitors")),
        languages=_joined(org_context.get("languages")),
        usps=_joined(org_context.get("usps")),
    )


__all__ = ["Prompt", "load_prompt", "list_prompts", "render_org_context"]
