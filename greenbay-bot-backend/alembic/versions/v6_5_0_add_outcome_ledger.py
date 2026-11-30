"""v6.5.0: outcome ledger (what happened after the offer).

valuation_sessions gains two nullable columns: engine_version and
valuation_snapshot (what the engine knew when it priced the item).

New tables: offer_events (append-only: offer shown, accepted, rejection
option, counter-offer, team price, inspection, purchase, resale) and
evaluation_outcomes (one row per evaluation: the offer-time snapshot, the
customer's decision, the team price, inspection, purchase, refurbishment and
resale). Shapes match greenbay_ai_evaluator/models/outcome_models.py.

Self-contained and idempotent like v6.4: it inspects the live schema and only
adds what is missing, so it is safe where init_db's create_all already made
the tables, and safe to run beside any other revision that chains from
v640_partners (if two heads appear, add an alembic merge revision; nothing
here depends on the other branch).

Revision ID: v650_outcomes
Revises: v650_listing_requests
Create Date: 2026-11-30 09:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "v650_outcomes"
down_revision = "v650_listing_requests"
branch_labels = None
depends_on = None

_SESSION_COLUMNS = (
    ("engine_version", sa.String(40)),
    ("valuation_snapshot", sa.JSON()),
)


def _inspector():
    return sa.inspect(op.get_bind())


def _existing_columns(table: str) -> set[str]:
    try:
        return {c["name"] for c in _inspector().get_columns(table)}
    except Exception:  # noqa: BLE001, table may not exist yet on a bare DB
        return set()


def _has_table(name: str) -> bool:
    return name in _inspector().get_table_names()


def upgrade() -> None:
    cols = _existing_columns("valuation_sessions")
    if cols:
        for name, col_type in _SESSION_COLUMNS:
            if name not in cols:
                op.add_column("valuation_sessions", sa.Column(name, col_type, nullable=True))

    if not _has_table("offer_events"):
        op.create_table(
            "offer_events",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("session_key", sa.String(36), nullable=False),
            sa.Column("valuation_session_id", sa.String(36), nullable=True),
            sa.Column("event_type", sa.String(32), nullable=False),
            sa.Column("actor", sa.String(100), nullable=False),
            sa.Column("amount", sa.Float(), nullable=True),
            sa.Column("step", sa.Integer(), nullable=True),
            sa.Column("data", sa.JSON(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index("ix_offer_events_session_key", "offer_events", ["session_key"])
        op.create_index("ix_offer_events_valuation_session_id", "offer_events", ["valuation_session_id"])
        op.create_index("ix_offer_events_event_type", "offer_events", ["event_type"])
        op.create_index("ix_offer_events_created_at", "offer_events", ["created_at"])

    if not _has_table("evaluation_outcomes"):
        op.create_table(
            "evaluation_outcomes",
            sa.Column("valuation_session_id", sa.String(36), primary_key=True),
            # frozen at offer time
            sa.Column("engine_version", sa.String(40), nullable=False),
            sa.Column("policy_version", sa.String(40), nullable=True),
            sa.Column("policy_arm", sa.String(24), nullable=True),
            sa.Column("offer_propensity", sa.Float(), nullable=True),
            sa.Column("engine_decision", sa.String(24), nullable=True),
            sa.Column("engine_offer", sa.Float(), nullable=True),
            sa.Column("offer_shown", sa.Float(), nullable=True),
            sa.Column("shadow_offer", sa.Float(), nullable=True),
            sa.Column("offer_low", sa.Float(), nullable=True),
            sa.Column("offer_high", sa.Float(), nullable=True),
            sa.Column("confidence", sa.Float(), nullable=True),
            sa.Column("reference_new_price", sa.Float(), nullable=True),
            sa.Column("reference_level", sa.String(24), nullable=True),
            sa.Column("asking_price", sa.Float(), nullable=True),
            sa.Column("category", sa.String(100), nullable=True),
            sa.Column("portal", sa.String(40), nullable=True),
            sa.Column("country", sa.String(10), nullable=True),
            sa.Column("currency", sa.String(10), nullable=True),
            sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.false()),
            # customer
            sa.Column("customer_decision", sa.String(24), nullable=True),
            sa.Column("rejection_option", sa.String(4), nullable=True),
            sa.Column("accepted_amount", sa.Float(), nullable=True),
            sa.Column("counter_amount", sa.Float(), nullable=True),
            sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
            # team price
            sa.Column("team_price", sa.Float(), nullable=True),
            sa.Column("team_price_by", sa.String(100), nullable=True),
            sa.Column("team_price_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("team_price_note", sa.Text(), nullable=True),
            sa.Column("cx_outcome", sa.String(32), nullable=True),
            # inspection
            sa.Column("inspection_result", sa.String(16), nullable=True),
            sa.Column("inspected_grade", sa.String(4), nullable=True),
            sa.Column("inspected_working", sa.Boolean(), nullable=True),
            sa.Column("inspected_defects", sa.JSON(), nullable=True),
            sa.Column("model_confirmed", sa.Boolean(), nullable=True),
            sa.Column("inspection_final_price", sa.Float(), nullable=True),
            sa.Column("inspected_by", sa.String(100), nullable=True),
            sa.Column("inspected_at", sa.DateTime(timezone=True), nullable=True),
            # purchase, refurbishment, resale
            sa.Column("purchase_price", sa.Float(), nullable=True),
            sa.Column("purchased_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("purchase_by", sa.String(100), nullable=True),
            sa.Column("stock_serial", sa.String(60), nullable=True),
            sa.Column("refurb_cost", sa.Float(), nullable=True),
            sa.Column("list_price", sa.Float(), nullable=True),
            sa.Column("sold_price", sa.Float(), nullable=True),
            sa.Column("sold_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("resale_by", sa.String(100), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
        )
        op.create_index("ix_evaluation_outcomes_category", "evaluation_outcomes", ["category"])
        op.create_index("ix_evaluation_outcomes_stock_serial", "evaluation_outcomes", ["stock_serial"])
        op.create_index("ix_evaluation_outcomes_created_at", "evaluation_outcomes", ["created_at"])
        op.create_index("ix_evaluation_outcomes_decision", "evaluation_outcomes", ["customer_decision"])


def downgrade() -> None:
    for table in ("evaluation_outcomes", "offer_events"):
        if _has_table(table):
            op.drop_table(table)
    cols = _existing_columns("valuation_sessions")
    for name, _ in reversed(_SESSION_COLUMNS):
        if name in cols:
            op.drop_column("valuation_sessions", name)
