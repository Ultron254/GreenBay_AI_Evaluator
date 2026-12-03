"""v6.5.0: listing requests ("List it on GreenBay at my price").

New table: listing_requests. One row per customer who turned the cash offer
down and asked to list the item at their own price, with their contact
details, their consent to a weekly check-in, the commission (5%), a status
(open, sold, sold_elsewhere, withdrawn, stale) and when the next check-in is
due. Shape matches greenbay_ai_evaluator/models/listing_models.py.

Idempotent like v6.4: inspects the live schema and only creates what is
missing, so it is safe where init_db's create_all already made the table.

Revision ID: v650_listing_requests
Revises: v640_partners
Create Date: 2026-11-30 09:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "v650_listing_requests"
down_revision = "v640_partners"
branch_labels = None
depends_on = None

_TABLE = "listing_requests"


def _has_table(name: str) -> bool:
    return name in sa.inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if _has_table(_TABLE):
        return
    op.create_table(
        _TABLE,
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("reference", sa.String(16), nullable=False),
        sa.Column("valuation_session_id", sa.String(36), nullable=False),
        sa.Column("country", sa.String(10), nullable=False, server_default="KE"),
        sa.Column("currency_code", sa.String(10), nullable=False, server_default="KES"),
        sa.Column("item_summary", sa.String(300), nullable=False),
        sa.Column("category", sa.String(100), nullable=True),
        sa.Column("brand", sa.String(100), nullable=True),
        sa.Column("model", sa.String(200), nullable=True),
        sa.Column("condition_grade", sa.String(10), nullable=True),
        sa.Column("opening_offer", sa.Float(), nullable=True),
        sa.Column("improved_offer", sa.Float(), nullable=True),
        sa.Column("customer_price", sa.Float(), nullable=False),
        sa.Column("commission_pct", sa.Float(), nullable=False, server_default="5"),
        sa.Column("contact_name", sa.String(100), nullable=False),
        sa.Column("contact_phone", sa.String(20), nullable=False),
        sa.Column("contact_email", sa.String(200), nullable=True),
        sa.Column("contact_area", sa.String(200), nullable=True),
        sa.Column("consent_weekly_checkin", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("consent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(20), nullable=False, server_default="open"),
        sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("last_checkin_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_checkin_outcome", sa.String(30), nullable=True),
        sa.Column("last_checkin_by", sa.String(100), nullable=True),
        sa.Column("last_checkin_note", sa.Text(), nullable=True),
        sa.Column("checkin_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("missed_checkins", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("checkin_log", sa.JSON(), nullable=True),
        sa.Column("next_checkin_due", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index("ix_listing_requests_reference", _TABLE, ["reference"], unique=True)
    op.create_index("ix_listing_requests_valuation_session_id", _TABLE, ["valuation_session_id"])
    op.create_index("ix_listing_requests_status", _TABLE, ["status"])
    op.create_index("ix_listing_requests_next_checkin_due", _TABLE, ["next_checkin_due"])
    op.create_index("ix_listing_requests_status_due", _TABLE, ["status", "next_checkin_due"])


def downgrade() -> None:
    if _has_table(_TABLE):
        op.drop_table(_TABLE)
