"""v6.6.0: the weekly listing check-in email is sent once per week and market.

New table: listing_digest_runs. One row per ISO week and market for which the
Monday email to the vendor managers has been claimed. The unique (week,
country) pair is the guard: a restart, a second worker or a second tick on the
same Monday cannot send it again. Shape matches
greenbay_ai_evaluator/models/listing_models.py (ListingDigestRun).

Idempotent like v6.5: inspects the live schema and only creates what is
missing, so it is safe where init_db's create_all already made the table.

Revision ID: v660_listing_digest
Revises: v650_outcomes
Create Date: 2026-11-30 21:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "v660_listing_digest"
down_revision = "v650_outcomes"
branch_labels = None
depends_on = None

_TABLE = "listing_digest_runs"


def _has_table(name: str) -> bool:
    return name in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if _has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("week", sa.String(10), nullable=False),
        sa.Column("country", sa.String(10), nullable=False),
        sa.Column("listings", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("recipients", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("sent", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.UniqueConstraint("week", "country", name="uq_listing_digest_runs_week_country"),
    )


def downgrade() -> None:
    if _has_table(_TABLE):
        op.drop_table(_TABLE)
