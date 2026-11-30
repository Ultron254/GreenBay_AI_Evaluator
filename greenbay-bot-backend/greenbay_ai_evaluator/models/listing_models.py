"""Listing requests (v6.5, migration v650_listing_requests).

  - listing_requests  One row per customer who turned our cash offer down and
                      asked to list the item on GreenBay at their own price.
                      The item stays with them until it sells; GreenBay keeps
                      a commission (5%) only when it does, and checks in each
                      week to confirm the item is still available.

valuation_session_id is a plain indexed column, not a foreign key (the same
choice as partner_credits), so the table can be tested on its own and a purge
of test evaluations never cascades into it.
"""

import uuid

from sqlalchemy import JSON, Boolean, Column, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.sql import func

from app.database.db import Base


class ListingRequest(Base):
    __tablename__ = "listing_requests"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # The customer's reference, e.g. GBL-7K3QXM. Shown on the confirmation
    # screen and in the vendor managers' email.
    reference = Column(String(16), nullable=False, unique=True, index=True)
    valuation_session_id = Column(String(36), nullable=False, index=True)

    country = Column(String(10), nullable=False, default="KE")
    currency_code = Column(String(10), nullable=False, default="KES")

    # Snapshot of the item as evaluated.
    item_summary = Column(String(300), nullable=False)
    category = Column(String(100), nullable=True)
    brand = Column(String(100), nullable=True)
    model = Column(String(200), nullable=True)
    condition_grade = Column(String(10), nullable=True)

    # What we offered, what we improved it to (if we did), what they want.
    opening_offer = Column(Float, nullable=True)
    improved_offer = Column(Float, nullable=True)
    customer_price = Column(Float, nullable=False)
    commission_pct = Column(Float, nullable=False, default=5.0)

    contact_name = Column(String(100), nullable=False)
    contact_phone = Column(String(20), nullable=False)
    contact_email = Column(String(200), nullable=True)
    contact_area = Column(String(200), nullable=True)

    # The customer ticked "I agree to a weekly check-in"; when they did.
    consent_weekly_checkin = Column(Boolean, nullable=False, default=False)
    consent_at = Column(DateTime(timezone=True), nullable=True)

    # open | sold | sold_elsewhere | withdrawn | stale
    status = Column(String(20), nullable=False, default="open", index=True)
    # ZZTEST / ZZSMOKE rows: stored, never emailed to a market team, and left
    # out of the staff lists unless asked for.
    is_test = Column(Boolean, nullable=False, default=False)

    last_checkin_at = Column(DateTime(timezone=True), nullable=True)
    last_checkin_outcome = Column(String(30), nullable=True)
    last_checkin_by = Column(String(100), nullable=True)
    last_checkin_note = Column(Text, nullable=True)
    checkin_count = Column(Integer, nullable=False, default=0)
    missed_checkins = Column(Integer, nullable=False, default=0)  # no-answers in a row
    # Every check-in, oldest first: {at, outcome, by, note, price}.
    checkin_log = Column(JSON, nullable=True)
    # created + 7 days, then 7 days after each check-in. Null once closed.
    next_checkin_due = Column(DateTime(timezone=True), nullable=True, index=True)

    closed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("ix_listing_requests_status_due", "status", "next_checkin_due"),
    )
