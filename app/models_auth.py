"""Token state for the auth module: refresh tokens and the access-token denylist.

Kept in its own module so the identity module owns its schema; `app/models.py`
imports it at the end so the table registers on `Base.metadata` alongside
everything else (same pattern as app/models_llm.py).

One table, two kinds of row, told apart by `typ`:

  * `refresh` — one row per refresh token ever issued. `token_hash` is the
    SHA-256 of the opaque value the client holds; the raw value is never
    stored. Rotation links rows through `replaced_by`; `family_id` groups
    every token descended from one login so a replayed (already-rotated)
    token can revoke the whole session at once.
  * `access` — a DENYLIST entry: written only when an access token is revoked
    before its `exp` (logout). `id` is the JWT's `jti`; `token_hash` is NULL.
    `get_current_user` looks these up. Absence means "still valid".

The table carries `org_id`, so the tenant hook (app/db/tenancy.py) scopes it
like everything else. Every read on the auth bootstrap path — refresh, logout,
the jti check in get_current_user — runs before a tenant exists and therefore
opts out per statement with INCLUDE_ALL_TENANTS; see app/api/auth.py.
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, ForeignKey, Index, String
from sqlalchemy.sql import func

from app.database import Base

TOKEN_TYP_REFRESH = "refresh"
TOKEN_TYP_ACCESS = "access"


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"

    # jti for access rows; a fresh uuid for refresh rows.
    id = Column(String(64), primary_key=True)
    user_id = Column(String(255), ForeignKey("users.id"), nullable=False, index=True)
    org_id = Column(String(255), nullable=False, index=True)
    typ = Column(String(10), nullable=False, default=TOKEN_TYP_REFRESH)
    # SHA-256 hex of the opaque refresh token. NULL for access-denylist rows.
    token_hash = Column(String(64), nullable=True, unique=True)
    # The login that started this chain of rotations. Equal to `id` for the
    # first token of a session; copied forward on every rotation.
    family_id = Column(String(64), nullable=True, index=True)

    issued_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    # The token this one was rotated INTO. A refresh presented with
    # replaced_by set is a replay: the client that rotated it already holds
    # the successor, so whoever is presenting this one is not that client.
    replaced_by = Column(String(64), nullable=True)

    # Where the token was issued from — for the "sign out everywhere" and
    # "which device is this" views later. Best-effort, truncated, never keyed on.
    user_agent = Column(String(255), nullable=True)
    ip = Column(String(64), nullable=True)

    __table_args__ = (
        # The purge of expired rows (docs/AUTH.md) scans by this.
        Index("ix_refresh_tokens_expires_at", "expires_at"),
    )

    def __repr__(self) -> str:
        return f"<RefreshToken(id='{self.id}', typ='{self.typ}', user_id='{self.user_id}')>"
