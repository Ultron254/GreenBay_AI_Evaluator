"""Listing requests: "List it on GreenBay at my price" (Nov 2026).

A customer who turns the cash offer down can ask us to list the item at the
price they want. The item stays with them until it sells. When a buyer pays
their price GreenBay keeps a platform fee (LISTING_COMMISSION_PCT, 5%) and
forwards the rest. Nothing is charged before a sale.

Because the item is not in our hands, staff check in every week
(CHECKIN_INTERVAL_DAYS) to confirm it is still available, unsold and in good
condition. Each check-in is recorded with ``record_checkin`` and moves the
next one a week on; an outcome that ends the listing closes it instead.

    open            listed, check-ins running
    sold            sold through GreenBay (commission due)
    sold_elsewhere  the customer sold it themselves
    withdrawn       the customer no longer wants it listed
    stale           STALE_AFTER_MISSED_CHECKINS check-ins in a row with no
                    answer; reopened by the next check-in that reaches them

This module holds the rules and the database work. The routes are in
greenbay_ai_evaluator/api/listing_router.py.
"""

from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy.orm import Session

from greenbay_ai_evaluator.models.listing_models import ListingRequest
from greenbay_ai_evaluator.services.improved_offer import (
    improved_offer_cap,
    listing_split,
    round_step_for,
)

# GreenBay's platform fee on a listing, taken only when the item sells.
LISTING_COMMISSION_PCT: float = 5.0
CHECKIN_INTERVAL_DAYS: int = 7
STALE_AFTER_MISSED_CHECKINS: int = 3

OPEN = "open"
SOLD = "sold"
SOLD_ELSEWHERE = "sold_elsewhere"
WITHDRAWN = "withdrawn"
STALE = "stale"
STATUSES = (OPEN, SOLD, SOLD_ELSEWHERE, WITHDRAWN, STALE)
CLOSED_STATUSES = (SOLD, SOLD_ELSEWHERE, WITHDRAWN)

# What a check-in can find, and the status it leaves the listing in.
CHECKIN_OUTCOMES: dict[str, str] = {
    "still_available": OPEN,
    "price_changed": OPEN,
    "no_answer": OPEN,          # becomes STALE after too many in a row
    "sold_on_greenbay": SOLD,
    "sold_elsewhere": SOLD_ELSEWHERE,
    "withdrawn": WITHDRAWN,
}

# No 0/O or 1/I/L: a reference is read out over the phone.
_REFERENCE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
REFERENCE_PREFIX = "GBL"


class ListingError(Exception):
    """A request the rules refuse. *status* is the HTTP status to answer with."""

    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; they were stored as UTC."""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _new_reference(db: Session) -> str:
    for _ in range(20):
        ref = f"{REFERENCE_PREFIX}-" + "".join(secrets.choice(_REFERENCE_ALPHABET) for _ in range(6))
        if not db.query(ListingRequest.id).filter(ListingRequest.reference == ref).first():
            return ref
    raise ListingError("reference_space", "Could not make a reference. Please try again.", 503)


def item_summary(vs: Any) -> str:
    parts = [
        str(getattr(vs, "brand", "") or "").strip(),
        str(getattr(vs, "model", "") or "").strip(),
        str(getattr(vs, "category", "") or "").replace("_", " ").strip(),
    ]
    return (" ".join(p for p in parts if p) or "Appliance")[:300]


def is_test_listing(vs: Any, contact_name: str | None) -> bool:
    """The project's probe markers (ZZTEST, ZZSMOKE, ...) on the evaluation's
    model or seller name, or on the name typed into the listing form."""
    from greenbay_ai_evaluator.partners.reports import is_test_row

    return is_test_row(getattr(vs, "model", None), getattr(vs, "seller_name", None), contact_name)


def refusal_reason(vs: Any) -> str:
    """"" when this evaluation can be listed, else why it cannot."""
    if getattr(vs, "partner_id", None):
        return "A partner swap cannot be listed here. Please talk to our team."
    if (getattr(vs, "final_decision", None) or "") == "accepted":
        return "This offer has already been accepted, so the item cannot be listed as well."
    if (getattr(vs, "decision", None) or "") == "reject":
        return "This item does not meet our minimum condition, so we cannot list it."
    return ""


def create_listing_request(
    db: Session,
    vs: Any,
    *,
    customer_price: float,
    contact_name: str,
    contact_phone: str,
    contact_area: str,
    contact_email: str | None = None,
    improved_offer: float | None = None,
    now: datetime | None = None,
) -> tuple[ListingRequest, bool]:
    """Store the customer's listing request. Returns (listing, created).

    A second submit for the same evaluation (a double tap, or a corrected
    price) updates the open listing and keeps its reference: created is then
    False, so the caller does not email the vendor managers twice.

    The caller has already validated the fields and the consent tick; this
    refuses only what the evaluation itself rules out. Does not commit.
    """
    reason = refusal_reason(vs)
    if reason:
        raise ListingError("not_listable", reason)

    now = now or _now()
    country = str(getattr(vs, "country", None) or "KE").upper()
    opening = getattr(vs, "opening_offer", None)

    # The improved offer comes from the browser and is kept for the team's
    # information only. Never record more than the app could have offered.
    shown = None
    if improved_offer and opening and float(improved_offer) > float(opening):
        cap = improved_offer_cap(opening, getattr(vs, "acquisition_ceiling", None), round_step_for(country))
        shown = min(float(improved_offer), cap)
        if shown <= float(opening):
            shown = None  # the cap left no room: there was no improvement

    listing = (
        db.query(ListingRequest)
        .filter(ListingRequest.valuation_session_id == str(vs.id), ListingRequest.status == OPEN)
        .order_by(ListingRequest.created_at.desc())
        .first()
    )
    created = listing is None
    if created:
        listing = ListingRequest(
            reference=_new_reference(db),
            valuation_session_id=str(vs.id),
            country=country,
            currency_code=str(getattr(vs, "currency_code", None) or "KES"),
            item_summary=item_summary(vs),
            category=getattr(vs, "category", None),
            brand=getattr(vs, "brand", None),
            model=getattr(vs, "model", None),
            condition_grade=getattr(vs, "condition_grade", None),
            opening_offer=opening,
            commission_pct=LISTING_COMMISSION_PCT,
            status=OPEN,
            checkin_count=0,
            missed_checkins=0,
            checkin_log=[],
            created_at=now,
            next_checkin_due=now + timedelta(days=CHECKIN_INTERVAL_DAYS),
        )
        db.add(listing)

    listing.customer_price = float(customer_price)
    listing.improved_offer = shown
    listing.contact_name = contact_name
    listing.contact_phone = contact_phone
    listing.contact_email = contact_email or None
    listing.contact_area = contact_area
    listing.consent_weekly_checkin = True
    listing.consent_at = now
    listing.is_test = is_test_listing(vs, contact_name)
    db.flush()
    return listing, created


def snapshot(listing: ListingRequest) -> dict[str, Any]:
    """Plain values copied off the row: safe on another thread, and the shape
    the admin routes return."""
    keeps, fee = listing_split(listing.customer_price, listing.commission_pct)
    return {
        "reference": listing.reference,
        "valuation_session_id": listing.valuation_session_id,
        "country": listing.country,
        "currency_code": listing.currency_code,
        "item_summary": listing.item_summary,
        "category": listing.category,
        "brand": listing.brand,
        "model": listing.model,
        "condition_grade": listing.condition_grade,
        "opening_offer": listing.opening_offer,
        "improved_offer": listing.improved_offer,
        "customer_price": listing.customer_price,
        "commission_pct": listing.commission_pct,
        "customer_receives": keeps,
        "platform_fee": fee,
        "contact_name": listing.contact_name,
        "contact_phone": listing.contact_phone,
        "contact_email": listing.contact_email,
        "contact_area": listing.contact_area,
        "consent_weekly_checkin": bool(listing.consent_weekly_checkin),
        "consent_at": _aware(listing.consent_at),
        "status": listing.status,
        "is_test": bool(listing.is_test),
        "checkin_count": listing.checkin_count or 0,
        "missed_checkins": listing.missed_checkins or 0,
        "last_checkin_at": _aware(listing.last_checkin_at),
        "last_checkin_outcome": listing.last_checkin_outcome,
        "last_checkin_by": listing.last_checkin_by,
        "last_checkin_note": listing.last_checkin_note,
        "checkin_log": list(listing.checkin_log or []),
        "next_checkin_due": _aware(listing.next_checkin_due),
        "closed_at": _aware(listing.closed_at),
        "created_at": _aware(listing.created_at),
    }


def list_listing_requests(
    db: Session,
    *,
    status: str | None = OPEN,
    country: str | None = None,
    include_test: bool = False,
    limit: int = 200,
) -> list[ListingRequest]:
    """Newest first. *status* None or "all" returns every status."""
    q = db.query(ListingRequest)
    if status and status != "all":
        q = q.filter(ListingRequest.status == status)
    if country:
        q = q.filter(ListingRequest.country == country.strip().upper())
    if not include_test:
        q = q.filter(ListingRequest.is_test.is_(False))
    return q.order_by(ListingRequest.created_at.desc()).limit(max(1, min(int(limit), 1000))).all()


def due_for_checkin(
    db: Session,
    *,
    country: str | None = None,
    as_of: datetime | None = None,
    include_test: bool = False,
    limit: int = 500,
) -> list[ListingRequest]:
    """Open listings whose weekly check-in is due, most overdue first."""
    as_of = as_of or _now()
    q = db.query(ListingRequest).filter(
        ListingRequest.status == OPEN,
        ListingRequest.next_checkin_due.isnot(None),
        ListingRequest.next_checkin_due <= as_of,
    )
    if country:
        q = q.filter(ListingRequest.country == country.strip().upper())
    if not include_test:
        q = q.filter(ListingRequest.is_test.is_(False))
    return q.order_by(ListingRequest.next_checkin_due.asc()).limit(max(1, min(int(limit), 1000))).all()


def is_due(listing: ListingRequest, as_of: datetime | None = None) -> bool:
    """True when an open listing's weekly check-in is due now."""
    due = _aware(listing.next_checkin_due)
    return listing.status == OPEN and due is not None and due <= (as_of or _now())


def days_overdue(listing: ListingRequest, as_of: datetime | None = None) -> int:
    due = _aware(listing.next_checkin_due)
    if due is None:
        return 0
    return max(0, ((as_of or _now()) - due).days)


def get_by_reference(db: Session, reference: str) -> ListingRequest | None:
    ref = (reference or "").strip().upper()
    if not ref:
        return None
    return db.query(ListingRequest).filter(ListingRequest.reference == ref).first()


def record_checkin(
    db: Session,
    listing: ListingRequest,
    *,
    outcome: str,
    staff_name: str,
    note: str | None = None,
    new_price: float | None = None,
    now: datetime | None = None,
) -> ListingRequest:
    """Record what a weekly check-in found. Does not commit.

    still_available, price_changed and no_answer keep the listing open and
    move the next check-in 7 days on from now. sold_on_greenbay,
    sold_elsewhere and withdrawn close it: no further check-in is due.
    """
    outcome = (outcome or "").strip().lower()
    if outcome not in CHECKIN_OUTCOMES:
        raise ListingError(
            "unknown_outcome",
            "outcome must be one of: " + ", ".join(CHECKIN_OUTCOMES),
            422,
        )
    staff = (staff_name or "").strip()
    if not staff:
        raise ListingError("staff_required", "Say who made the check-in, so the record has a name.", 422)
    if listing.status in CLOSED_STATUSES:
        raise ListingError(
            "closed",
            f"Listing {listing.reference} is already {listing.status.replace('_', ' ')}.",
        )
    if outcome == "price_changed":
        if not new_price or float(new_price) <= 0:
            raise ListingError("price_required", "A price change needs the new price.", 422)

    now = now or _now()
    entry: dict[str, Any] = {
        "at": now.isoformat(),
        "outcome": outcome,
        "by": staff[:100],
        "note": (note or "").strip()[:1000] or None,
    }
    if outcome == "price_changed":
        entry["old_price"] = listing.customer_price
        entry["price"] = float(new_price)
        listing.customer_price = float(new_price)

    if outcome == "no_answer":
        listing.missed_checkins = (listing.missed_checkins or 0) + 1
    else:
        listing.missed_checkins = 0

    status = CHECKIN_OUTCOMES[outcome]
    if outcome == "no_answer" and listing.missed_checkins >= STALE_AFTER_MISSED_CHECKINS:
        status = STALE
    listing.status = status

    if status == OPEN:
        listing.next_checkin_due = now + timedelta(days=CHECKIN_INTERVAL_DAYS)
        listing.closed_at = None
    else:
        listing.next_checkin_due = None
        listing.closed_at = now if status in CLOSED_STATUSES else None

    listing.last_checkin_at = now
    listing.last_checkin_outcome = outcome
    listing.last_checkin_by = staff[:100]
    listing.last_checkin_note = entry["note"]
    listing.checkin_count = (listing.checkin_count or 0) + 1
    # A new list, not an append: SQLAlchemy does not see a JSON list mutate.
    listing.checkin_log = list(listing.checkin_log or []) + [entry]
    db.flush()
    return listing
