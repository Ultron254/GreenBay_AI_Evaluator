"""Outcome ledger tables (v6.5, migration v650_outcomes).

  - offer_events         Append-only: everything a customer or the team did
                         with an evaluation (offer shown, accepted, rejection
                         option, counter-offer, team price, inspection,
                         purchase, resale), with who did it and when.
  - evaluation_outcomes  One row per evaluation: what the engine offered and
                         knew at offer time, then what finally happened. This
                         is the label the pricing engine learns from.

Why: until now almost nothing after the offer was recorded, so nothing could
be learned from it (audit 2026-11-22, roadmap sections 5.4, 5.5 and 7.1).

valuation_session_id is a plain indexed column, not a foreign key, for the
same reasons as partner_credits: wizard events can arrive before the
valuation row exists, the ledger can be tested on its own, and a purge of
test evaluations never cascades into outcome history.
"""

from sqlalchemy import JSON, Boolean, Column, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.sql import func

from app.database.db import Base


class OfferEvent(Base):
    """Append-only: everything a customer or the team did with an evaluation."""

    __tablename__ = "offer_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    # The browser's own key for one wizard visit. Events sent before the
    # evaluation exists carry only this; open_outcome links them afterwards.
    session_key = Column(String(36), nullable=False, index=True)
    valuation_session_id = Column(String(36), nullable=True, index=True)
    event_type = Column(String(32), nullable=False, index=True)
    # customer | system | the staff member's name for a staff action
    actor = Column(String(100), nullable=False)
    amount = Column(Float, nullable=True)   # shown / accepted / countered / priced figure
    step = Column(Integer, nullable=True)   # wizard step number, for drop-off
    data = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)


class EvaluationOutcome(Base):
    """One row per evaluation: what finally happened. This is the training label."""

    __tablename__ = "evaluation_outcomes"

    valuation_session_id = Column(String(36), primary_key=True)

    # ---- Frozen at offer time. Never updated afterwards. --------------------
    engine_version = Column(String(40), nullable=False)
    policy_version = Column(String(40), nullable=True)
    policy_arm = Column(String(24), nullable=True)       # "live" | "control" | experiment arm
    offer_propensity = Column(Float, nullable=True)      # P(this arm was shown); 1.0 when not randomised
    engine_decision = Column(String(24), nullable=True)  # accept | negotiate | decline | review | reject ...
    engine_offer = Column(Float, nullable=True)          # the engine's figure, shown or not
    offer_shown = Column(Float, nullable=True)           # what the customer saw; None when a person decides (no figure shown)
    # SHADOW: the figure under the asking-price rule that was NOT live for this
    # evaluation. Blend live (default since 30 Nov 2026): the cap-only figure.
    # Cap only live (before then): the blend figure. policy_version ends in the
    # live mode. Never shown, never used to decide.
    shadow_offer = Column(Float, nullable=True)
    offer_low = Column(Float, nullable=True)             # value band (roadmap 7.3); empty until it exists
    offer_high = Column(Float, nullable=True)
    confidence = Column(Float, nullable=True)
    reference_new_price = Column(Float, nullable=True)
    reference_level = Column(String(24), nullable=True)  # sales_stock_exact | matrix | external_research ...
    asking_price = Column(Float, nullable=True)
    category = Column(String(100), nullable=True, index=True)
    portal = Column(String(40), nullable=True)           # greenbay-ke | greenbay-ug | mika | vision-plus
    country = Column(String(10), nullable=True)
    currency = Column(String(10), nullable=True)
    # ZZTEST / ZZSMOKE deploy-check rows: kept, but left out of every summary.
    is_test = Column(Boolean, nullable=False, default=False)

    # ---- Customer -----------------------------------------------------------
    customer_decision = Column(String(24), nullable=True)  # accepted | rejected | countered | talk_to_team | no_response
    rejection_option = Column(String(4), nullable=True)    # A | B | C
    accepted_amount = Column(Float, nullable=True)
    counter_amount = Column(Float, nullable=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)

    # ---- Team price (what GreenBay staff would pay, before seeing the item) --
    team_price = Column(Float, nullable=True)
    team_price_by = Column(String(100), nullable=True)
    team_price_at = Column(DateTime(timezone=True), nullable=True)
    team_price_note = Column(Text, nullable=True)
    cx_outcome = Column(String(32), nullable=True)

    # ---- Inspection ---------------------------------------------------------
    inspection_result = Column(String(16), nullable=True)  # pass | repriced | failed
    inspected_grade = Column(String(4), nullable=True)
    inspected_working = Column(Boolean, nullable=True)
    inspected_defects = Column(JSON, nullable=True)
    model_confirmed = Column(Boolean, nullable=True)
    inspection_final_price = Column(Float, nullable=True)
    inspected_by = Column(String(100), nullable=True)
    inspected_at = Column(DateTime(timezone=True), nullable=True)

    # ---- Purchase, refurbishment, resale ------------------------------------
    purchase_price = Column(Float, nullable=True)
    purchased_at = Column(DateTime(timezone=True), nullable=True)
    purchase_by = Column(String(100), nullable=True)
    stock_serial = Column(String(60), nullable=True, index=True)  # joins to the stock sheet
    refurb_cost = Column(Float, nullable=True)
    list_price = Column(Float, nullable=True)
    sold_price = Column(Float, nullable=True)
    sold_at = Column(DateTime(timezone=True), nullable=True)
    resale_by = Column(String(100), nullable=True)

    created_at = Column(DateTime(timezone=True), server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_evaluation_outcomes_decision", "customer_decision"),
    )
