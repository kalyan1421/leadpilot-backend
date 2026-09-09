"""add refresh_tokens (refresh tokens + access-token denylist)

One table for both the opaque refresh tokens (only a SHA-256 stored) and the
denylist of access-token `jti`s revoked before expiry. See app/models_auth.py
and docs/AUTH.md.

Revision ID: ii8b9c0d1e2f
Revises: ff5y6z7a8b9c
Create Date: 2026-09-09
"""
from alembic import op
import sqlalchemy as sa

revision = "ii8b9c0d1e2f"
down_revision = "ff5y6z7a8b9c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Idempotent by necessity, like every recent migration here: app/main.py
    # called Base.metadata.create_all() at startup for months, so on any
    # database where the API booted with these models present the table exists
    # while alembic_version does not know it. Production hit exactly this on
    # 2026-09-07 (DuplicateTable on org_services), and CI reproduces the same
    # shape on purpose. Same guard pattern as aa0t1u2v3w4x.
    bind = op.get_bind()
    if "refresh_tokens" in sa.inspect(bind).get_table_names():
        return

    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("user_id", sa.String(length=255), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("org_id", sa.String(length=255), nullable=False),
        sa.Column("typ", sa.String(length=10), nullable=False, server_default="refresh"),
        sa.Column("token_hash", sa.String(length=64), nullable=True),
        sa.Column("family_id", sa.String(length=64), nullable=True),
        sa.Column("issued_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("replaced_by", sa.String(length=64), nullable=True),
        sa.Column("user_agent", sa.String(length=255), nullable=True),
        sa.Column("ip", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])
    op.create_index("ix_refresh_tokens_org_id", "refresh_tokens", ["org_id"])
    op.create_index("ix_refresh_tokens_token_hash", "refresh_tokens", ["token_hash"], unique=True)
    op.create_index("ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"])
    op.create_index("ix_refresh_tokens_expires_at", "refresh_tokens", ["expires_at"])


def downgrade() -> None:
    op.drop_index("ix_refresh_tokens_expires_at", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_family_id", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_token_hash", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_org_id", table_name="refresh_tokens")
    op.drop_index("ix_refresh_tokens_user_id", table_name="refresh_tokens")
    op.drop_table("refresh_tokens")
