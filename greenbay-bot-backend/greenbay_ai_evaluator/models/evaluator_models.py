"""
SQLAlchemy models for the GreenBay AI Evaluator module.

Tables:
  - pricing_policy              — Category-level business rules (admin-configurable)
  - valuation_sessions          — One per evaluation request
  - negotiation_rounds          — Append-only log of each negotiation step
  - decision_ledger             — Immutable audit trail
  - pricing_matrix_reference    — Cached rows from board-approved pricing matrix
  - sales_stock_reference       — Cached rows from outlet stock control sheet
  - offer_events, evaluation_outcomes: the outcome ledger (models/outcome_models.py)
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Column,
    Integer,
    String,
    Float,
    Boolean,
    DateTime,
    Text,
    ForeignKey,
    JSON,
    Index,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database.db import Base


# ---------------------------------------------------------------------------
# PricingPolicy — category-level business rules
# ---------------------------------------------------------------------------
class PricingPolicy(Base):
    """Category-level pricing rules used by the offer engine."""

    __tablename__ = "pricing_policy"

    id = Column(Integer, primary_key=True, index=True)
    category = Column(String(100), unique=True, nullable=False, index=True)

    # Margin & offer bounds (as decimals, e.g. 0.30 = 30%)
    margin_pct = Column(Float, nullable=False)
    max_offer_pct = Column(Float, nullable=False)
    walkaway_pct = Column(Float, nullable=False)

    # Depreciation rates (annual)
    depreciation_year1 = Column(Float, nullable=True)
    depreciation_year2_3 = Column(Float, nullable=True)
    depreciation_year4_5 = Column(Float, nullable=True)
    depreciation_year6_plus = Column(Float, nullable=True)

    # Negotiation parameters
    round_step_pct = Column(Float, nullable=True)
    max_negotiation_rounds = Column(Integer, nullable=True)

    # JSON lookup tables
    brand_premium_json = Column(JSON, nullable=True)
    condition_multiplier_json = Column(JSON, nullable=True)

    # Lifecycle
    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())


# ---------------------------------------------------------------------------
# ValuationSession — one per evaluation request
# ---------------------------------------------------------------------------
class ValuationSession(Base):
    """Captures the full deterministic valuation for a trade-in session."""

    __tablename__ = "valuation_sessions"

    id = Column(
        String(36),
        primary_key=True,
        default=lambda: str(uuid.uuid4()),
        index=True,
    )
    trade_in_session_id = Column(
        Integer,
        ForeignKey("trade_in_sessions.id"),
        nullable=True,
        index=True,
    )

    # Product info
    category = Column(String(100), nullable=True)
    brand = Column(String(100), nullable=True)
    model = Column(String(200), nullable=True)
    age_years = Column(Float, nullable=True)

    # Condition
    condition_grade = Column(String(10), nullable=True)  # A / B / C / D
    condition_score = Column(Float, nullable=True)  # 0-100
    defects = Column(JSON, nullable=True)

    # Seller
    seller_name = Column(String(100), nullable=True)
    seller_phone = Column(String(20), nullable=True)
    seller_asking_price = Column(Float, nullable=True)

    # Service scores
    image_quality_score = Column(Float, nullable=True)  # 0-100
    risk_score = Column(Float, nullable=True)  # 0-100

    # S3 object keys for the submitted photos, re-presigned on demand so the
    # CX handoff can show the images long after the upload URLs expire.
    image_s3_keys = Column(JSON, nullable=True)

    # Valuation results
    retail_price = Column(Float, nullable=True)
    estimated_resale_value = Column(Float, nullable=True)
    confidence_score = Column(Float, nullable=True)  # 0-100
    acquisition_ceiling = Column(Float, nullable=True)
    opening_offer = Column(Float, nullable=True)
    walkaway_limit = Column(Float, nullable=True)

    # Decision
    decision = Column(String(20), nullable=True)  # accept / negotiate / decline / review
    decision_reason = Column(Text, nullable=True)

    # Snapshots for auditability
    pricing_policy_snapshot = Column(JSON, nullable=True)
    comparable_data = Column(JSON, nullable=True)

    # Multi-country (v6)
    country = Column(String(10), nullable=True, default="KE")
    currency_code = Column(String(10), nullable=True, default="KES")

    # Appliance size (v6.1 — drives accurate per-size pricing)
    size_value = Column(Float, nullable=True)   # e.g. 55 (inches), 8 (kg), 250 (litres)
    size_unit = Column(String(20), nullable=True)  # "inch" | "kg" | "litre"
    size_source = Column(String(20), nullable=True)  # "user" | "vision" | "model_lookup"

    # Final negotiation outcome (set when negotiation concludes)
    final_decision = Column(String(20), nullable=True)  # accept | decline
    final_offer = Column(Float, nullable=True)

    # Campaign attribution captured by the web frontend on first load
    # (v6.3, migration v630_attribution). All optional; WhatsApp-originated
    # evaluations leave them empty.
    utm_source = Column(String(200), nullable=True)
    utm_medium = Column(String(200), nullable=True)
    utm_campaign = Column(String(200), nullable=True)
    utm_content = Column(String(200), nullable=True)
    referrer = Column(String(500), nullable=True)
    landing_url = Column(String(2000), nullable=True)

    # Partner trade-in (v6.4, migration v640_partners). Set only when the
    # evaluation came from a partner site such as /mika; empty otherwise.
    partner_id = Column(String(40), nullable=True, index=True)
    partner_channel = Column(String(40), nullable=True)   # website | shop | staff | direct ...
    partner_shop = Column(String(60), nullable=True)      # shop slug, when it came from a shop
    partner_placement = Column(String(60), nullable=True)  # banner | sticker | product-page ...
    partner_qr_code = Column(String(24), nullable=True, index=True)
    partner_source = Column(String(160), nullable=True)   # e.g. mika-website-banner
    buy_intent_category = Column(String(60), nullable=True)
    buy_intent_model = Column(String(200), nullable=True)
    partner_offer = Column(Float, nullable=True)  # credit offered after partner rules
    # Partner swap decision (v6.7, migration v670_partner_swap): the customer's
    # answer to the figure on screen, when the partner's flow asks for one.
    partner_customer_decision = Column(String(20), nullable=True)  # accepted | declined | disputed
    partner_decision_at = Column(DateTime, nullable=True)
    partner_decision_note = Column(Text, nullable=True)

    # Outcome ledger (v6.5, migration v650_outcomes). Which engine priced this
    # and what it knew at the time: base value and source, each price source's
    # figure, ratio used, guardrails fired, the shadow offer, stage timings.
    # Written once by services/outcome_service.open_outcome.
    engine_version = Column(String(40), nullable=True)
    valuation_snapshot = Column(JSON, nullable=True)

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    trade_in_session = relationship("TradeInSession", foreign_keys=[trade_in_session_id])
    negotiation_rounds = relationship(
        "NegotiationRound",
        back_populates="valuation_session",
        cascade="all, delete-orphan",
        order_by="NegotiationRound.round_number",
    )
    ledger_entries = relationship(
        "DecisionLedger",
        back_populates="valuation_session",
        cascade="all, delete-orphan",
        order_by="DecisionLedger.created_at",
    )

    __table_args__ = (
        Index("ix_valuation_sessions_category", "category"),
        Index("ix_valuation_sessions_created", "created_at"),
    )


# ---------------------------------------------------------------------------
# NegotiationRound — append-only per-round record
# ---------------------------------------------------------------------------
class NegotiationRound(Base):
    """Single offer/counter round within a negotiation."""

    __tablename__ = "negotiation_rounds"

    id = Column(Integer, primary_key=True, index=True)
    valuation_session_id = Column(
        String(36),
        ForeignKey("valuation_sessions.id"),
        nullable=False,
        index=True,
    )

    round_number = Column(Integer, nullable=False)
    actor = Column(String(20), nullable=False)  # "system" | "seller"
    offer_amount = Column(Float, nullable=False)
    ceiling_at_time = Column(Float, nullable=True)

    decision = Column(String(20), nullable=False)  # accept / counter / decline / review
    reason = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    valuation_session = relationship("ValuationSession", back_populates="negotiation_rounds")


# ---------------------------------------------------------------------------
# DecisionLedger — immutable audit trail
# ---------------------------------------------------------------------------
class DecisionLedger(Base):
    """Immutable event log for every decision in the valuation lifecycle."""

    __tablename__ = "decision_ledger"

    id = Column(Integer, primary_key=True, index=True)
    valuation_session_id = Column(
        String(36),
        ForeignKey("valuation_sessions.id"),
        nullable=False,
        index=True,
    )

    event_type = Column(String(50), nullable=False)
    # evaluation_created, offer_made, counter_received, counter_offered,
    # accepted, declined, escalated

    actor = Column(String(20), nullable=False)  # "system" | "seller" | "admin"
    data = Column(JSON, nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now())

    # Relationships
    valuation_session = relationship("ValuationSession", back_populates="ledger_entries")

    __table_args__ = (
        Index("ix_decision_ledger_event", "event_type"),
        Index("ix_decision_ledger_created", "created_at"),
    )


# ---------------------------------------------------------------------------
# PricingMatrixReference — cached pricing matrix from Google Sheet
# ---------------------------------------------------------------------------
class PricingMatrixReference(Base):
    """Row from the board-approved pricing matrix Google Sheet."""

    __tablename__ = "pricing_matrix_reference"

    id = Column(Integer, primary_key=True, index=True)
    brand = Column(String(200), nullable=True, index=True)
    model = Column(String(300), nullable=True, index=True)
    category = Column(String(100), nullable=True, index=True)
    age_band = Column(String(50), nullable=True)
    base_min = Column(Float, nullable=True)
    base_max = Column(Float, nullable=True)
    condition_grade = Column(String(10), nullable=True)
    recommended_min = Column(Float, nullable=True)
    recommended_max = Column(Float, nullable=True)
    new_price = Column(Float, nullable=True)
    sheet_tab = Column(String(100), nullable=True)
    raw_json = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# ---------------------------------------------------------------------------
# SalesStockReference — cached outlet stock control data
# ---------------------------------------------------------------------------
class SalesStockReference(Base):
    """Row from the outlet stock control Google Sheet (everything ever sold)."""

    __tablename__ = "sales_stock_reference"

    id = Column(Integer, primary_key=True, index=True)
    product_category = Column(String(100), nullable=True, index=True)
    brand_name = Column(String(200), nullable=True, index=True)
    product_name = Column(String(300), nullable=True)
    model_number = Column(String(300), nullable=True, index=True)
    product_quality = Column(String(50), nullable=True)
    purchase_cost = Column(Float, nullable=True)
    selling_price = Column(Float, nullable=True)
    raw_json = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# Partner trade-in tables live in their own module; importing it here
# registers them wherever the evaluator models are loaded (init_db, tests).
from greenbay_ai_evaluator.models import partner_models  # noqa: E402,F401
# Listing requests ("List it on GreenBay at my price"), registered the same way.
from greenbay_ai_evaluator.models import listing_models  # noqa: E402,F401
# Outcome ledger tables (offer_events, evaluation_outcomes), same arrangement.
from greenbay_ai_evaluator.models import outcome_models  # noqa: E402,F401
