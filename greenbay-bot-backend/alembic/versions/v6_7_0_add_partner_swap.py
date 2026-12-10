"""v6.7.0: partner swap decision and the product picked in the partner shop.

valuation_sessions gets partner_customer_decision, partner_decision_at and
partner_decision_note. New table partner_selections (PartnerSelection in
greenbay_ai_evaluator/models/partner_models.py).

Idempotent like v6.5/v6.6: only creates what is missing.

Revision ID: v670_partner_swap
Revises: v660_listing_digest
Create Date: 2026-12-10 12:50:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "v670_partner_swap"
down_revision = "v660_listing_digest"
branch_labels = None
depends_on = None

_TABLE = "partner_selections"
_VS = "valuation_sessions"
_COLS = [
    ("partner_customer_decision", sa.String(20)),
    ("partner_decision_at", sa.DateTime()),
    ("partner_decision_note", sa.Text()),
]


def _insp():
    return sa.inspect(op.get_bind())


def upgrade() -> None:
    insp = _insp()
    have = {c["name"] for c in insp.get_columns(_VS)}
    for name, typ in _COLS:
        if name not in have:
            op.add_column(_VS, sa.Column(name, typ, nullable=True))
    if _TABLE not in insp.get_table_names():
        op.create_table(
            _TABLE,
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("partner_id", sa.String(40), nullable=False),
            sa.Column("valuation_session_id", sa.String(36), nullable=True),
            sa.Column("reference", sa.String(40), nullable=False),
            sa.Column("product_id", sa.String(120), nullable=True),
            sa.Column("product_name", sa.String(300), nullable=True),
            sa.Column("product_model", sa.String(160), nullable=True),
            sa.Column("price", sa.Float(), nullable=True),
            sa.Column("currency", sa.String(8), nullable=True),
            sa.Column("product_url", sa.Text(), nullable=True),
            sa.Column("image_url", sa.Text(), nullable=True),
            sa.Column("specs", sa.Text(), nullable=True),
            sa.Column("dimensions", sa.String(200), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
        op.create_index("ix_partner_selections_partner_id", _TABLE, ["partner_id"])
        op.create_index("ix_partner_selections_valuation_session_id", _TABLE, ["valuation_session_id"])
        op.create_index("ix_partner_selections_reference", _TABLE, ["reference"])


def downgrade() -> None:
    insp = _insp()
    if _TABLE in insp.get_table_names():
        op.drop_table(_TABLE)
    have = {c["name"] for c in insp.get_columns(_VS)}
    for name, _ in reversed(_COLS):
        if name in have:
            op.drop_column(_VS, name)
