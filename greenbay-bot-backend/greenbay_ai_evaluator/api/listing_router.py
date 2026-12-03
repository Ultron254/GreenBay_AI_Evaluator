"""Routes for listing requests ("List it on GreenBay at my price").

Mounted under /tradein (app/main.py), before the evaluator router:

  POST /tradein/{session_id}/listing-request
       Public, like the accept and rejection routes: the customer's form.
       Stores the request, marks the evaluation as rejected with option A,
       patches the same Airtable fields the rejection route patches, and
       emails that market's vendor managers.

  GET  /tradein/admin/listing-requests            staff
  GET  /tradein/admin/listing-requests/due        staff
  POST /tradein/admin/listing-requests/{reference}/check-in   staff

The three staff routes carry customers' names and phone numbers, so all of
them need a staff session (Google sign-in on the evaluations page) or the
admin key (X-Admin-Key header or ?key=), never the read-only key: the same
choice as /tradein/pickup-requests. A signed-in person's check-in is recorded
under their own email; with the admin key, ``staff_name`` says who it was.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from app.database.db import get_db
from greenbay_ai_evaluator.api.schemas import PHONE_ERROR_MESSAGE, _strip_tags, normalise_phone
from greenbay_ai_evaluator.api.staff_auth import Staff, operator, verify_staff
from greenbay_ai_evaluator.models.evaluator_models import ValuationSession
from greenbay_ai_evaluator.services import listing_request_service as listings

listing_router = APIRouter()

REJECTED_AS_LISTING = "rejected_option_A"

_EMAIL_RE = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class ListingRequestIn(BaseModel):
    """The customer's listing form. Strict: unknown fields are refused."""

    model_config = ConfigDict(extra="forbid")

    customer_price: float = Field(
        ..., gt=0, le=50_000_000,
        description="The price the customer wants to sell at, in the evaluation's currency",
    )
    contact_name: str = Field(..., min_length=2, max_length=100)
    contact_phone: str = Field(..., max_length=30)
    contact_email: str | None = Field(None, max_length=200)
    area: str = Field(..., min_length=2, max_length=200, description="Area or town")
    weekly_checkin_consent: bool = Field(
        ..., description="Must be true: the customer agrees to a weekly check-in call or WhatsApp",
    )
    improved_offer: float | None = Field(
        None, ge=0, le=50_000_000,
        description="The improved offer the customer was shown, if any (for the team's information)",
    )

    @field_validator("contact_name", "area", "contact_email", mode="before")
    @classmethod
    def sanitise(cls, v: Any) -> Any:  # noqa: N805
        return _strip_tags(v) if isinstance(v, str) else v

    @field_validator("contact_email")
    @classmethod
    def check_email(cls, v: str | None) -> str | None:  # noqa: N805
        if v is None or not v.strip():
            return None
        v = v.strip()
        if not _EMAIL_RE.match(v):
            raise ValueError("Enter a valid email address, or leave it blank.")
        return v

    @field_validator("weekly_checkin_consent")
    @classmethod
    def consent_is_required(cls, v: bool) -> bool:  # noqa: N805
        if v is not True:
            raise ValueError("Please agree to the weekly check-in so we can keep your listing up to date.")
        return v


class ListingRequestOut(BaseModel):
    session_id: str
    reference: str
    status: str
    currency: str
    customer_price: float
    commission_pct: float
    customer_receives: float
    platform_fee: float
    next_checkin_due: datetime | None = None
    message: str


class CheckInIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: str = Field(
        ..., max_length=30,
        description="still_available | price_changed | no_answer | sold_on_greenbay | sold_elsewhere | withdrawn",
    )
    staff_name: str | None = Field(
        None, max_length=100,
        description="Who made the check-in. Required with the admin key; ignored for a signed-in person",
    )
    note: str | None = Field(None, max_length=1000)
    new_price: float | None = Field(None, gt=0, le=50_000_000, description="Required for price_changed")

    @field_validator("outcome", "staff_name", "note", mode="before")
    @classmethod
    def sanitise(cls, v: Any) -> Any:  # noqa: N805
        return _strip_tags(v) if isinstance(v, str) else v


def _row(listing, as_of: datetime | None = None) -> dict[str, Any]:
    out = listings.snapshot(listing)
    out["days_overdue"] = listings.days_overdue(listing, as_of)
    # True when the weekly check-in is due now (the staff page marks these).
    out["due"] = listings.is_due(listing, as_of)
    return out


def _fail(err: listings.ListingError) -> HTTPException:
    return HTTPException(status_code=err.status, detail=err.message)


# ---------------------------------------------------------------------------
# POST /{session_id}/listing-request  (public)
# ---------------------------------------------------------------------------
@listing_router.post("/{session_id}/listing-request", response_model=ListingRequestOut)
def create_listing_request(
    session_id: str,
    body: ListingRequestIn,
    db: Session = Depends(get_db),
):
    """The customer turns the offer down and lists the item at their price."""
    vs = db.query(ValuationSession).filter(ValuationSession.id == session_id).first()
    if not vs:
        raise HTTPException(404, "Valuation session not found")

    country = str(vs.country or "KE").upper()
    phone = normalise_phone(body.contact_phone, country)
    if phone is None:
        raise HTTPException(422, f"contact_phone: {PHONE_ERROR_MESSAGE}")

    try:
        listing, created = listings.create_listing_request(
            db, vs,
            customer_price=body.customer_price,
            contact_name=body.contact_name.strip(),
            contact_phone=phone,
            contact_email=body.contact_email,
            contact_area=body.area.strip(),
            improved_offer=body.improved_offer,
        )
    except listings.ListingError as e:
        db.rollback()
        raise _fail(e)

    # The same record the rejection route writes: option A is the listing.
    vs.decision = REJECTED_AS_LISTING
    vs.final_decision = REJECTED_AS_LISTING
    db.commit()
    db.refresh(listing)

    snap = listings.snapshot(listing)
    currency = snap["currency_code"]

    try:
        from greenbay_ai_evaluator.services.airtable_service import patch_record_fields
        patch_record_fields(session_id, {
            "Evaluation Status": REJECTED_AS_LISTING,
            "Customer Decision": REJECTED_AS_LISTING,
        })
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Airtable listing-request patch failed: {e}")

    # A corrected price or a double tap updates the same listing; the vendor
    # managers are told once, when it is created.
    if created:
        if not snap["is_test"]:
            try:
                from greenbay_ai_evaluator.services.internal_notification_service import notify_internal_team
                notify_internal_team({
                    "outcome": "REJECTED",
                    "product": snap["item_summary"],
                    "ai_price": vs.opening_offer or 0,
                    "currency": currency,
                    "confidence": vs.confidence_score or 0,
                    "customer_name": snap["contact_name"],
                    "customer_phone": snap["contact_phone"],
                    "session_id": session_id,
                    "extra": (
                        f"Option A: list on GreenBay at {currency} {snap['customer_price']:,.0f} "
                        f"({snap['reference']})"
                    ),
                })
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Listing notification failed: {e}")
        try:
            from greenbay_ai_evaluator.services.email_service import snapshot_session
            from greenbay_ai_evaluator.services.rejection_email_service import send_listing_request_email
            session_snap = snapshot_session(vs)
            send_listing_request_email({
                **snap,
                "seller_name": session_snap.get("seller_name"),
                "image_urls": session_snap.get("image_urls"),
                "image_s3_keys": getattr(vs, "image_s3_keys", None),
            })
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Listing request email failed: {e}")

    pct = snap["commission_pct"]
    return ListingRequestOut(
        session_id=session_id,
        reference=snap["reference"],
        status=snap["status"],
        currency=currency,
        customer_price=snap["customer_price"],
        commission_pct=pct,
        customer_receives=snap["customer_receives"],
        platform_fee=snap["platform_fee"],
        next_checkin_due=snap["next_checkin_due"],
        message=(
            f"We have your listing request. Your reference is {snap['reference']}. "
            "Our team will contact you to confirm the details. The item stays with you "
            f"until it sells. When a buyer pays your price you receive {100 - pct:g}% and "
            f"GreenBay keeps a {pct:g}% platform fee. We check in each week to confirm it "
            "is still available and in good condition."
        ),
    )


# ---------------------------------------------------------------------------
# Staff routes (admin key)
# ---------------------------------------------------------------------------
@listing_router.get("/admin/listing-requests")
def list_listing_requests(
    status: str = "open",
    country: str | None = None,
    include_test: bool = False,
    limit: int = 200,
    db: Session = Depends(get_db),
    staff: Staff = Depends(verify_staff),
):
    """Listing requests, newest first. status: open (default), sold,
    sold_elsewhere, withdrawn, stale or all. Test records are left out unless
    include_test=true."""
    if status != "all" and status not in listings.STATUSES:
        raise HTTPException(422, "status must be one of: all, " + ", ".join(listings.STATUSES))
    rows = listings.list_listing_requests(
        db, status=status, country=country, include_test=include_test, limit=limit,
    )
    now = datetime.now(timezone.utc)
    return {"count": len(rows), "status": status, "listing_requests": [_row(r, now) for r in rows]}


@listing_router.get("/admin/listing-requests/due")
def listing_requests_due(
    country: str | None = None,
    include_test: bool = False,
    limit: int = 500,
    db: Session = Depends(get_db),
    staff: Staff = Depends(verify_staff),
):
    """Open listings whose weekly check-in is due now, most overdue first."""
    now = datetime.now(timezone.utc)
    rows = listings.due_for_checkin(
        db, country=country, as_of=now, include_test=include_test, limit=limit,
    )
    return {
        "count": len(rows),
        "as_of": now,
        "checkin_interval_days": listings.CHECKIN_INTERVAL_DAYS,
        "listing_requests": [_row(r, now) for r in rows],
    }


@listing_router.post("/admin/listing-requests/{reference}/check-in")
def record_listing_checkin(
    reference: str,
    body: CheckInIn,
    db: Session = Depends(get_db),
    staff: Staff = Depends(verify_staff),
):
    """Record what a weekly check-in found. An outcome that keeps the listing
    open moves the next check-in 7 days on; one that ends it closes it."""
    body.staff_name = operator(staff, body.staff_name, "staff_name")
    listing = listings.get_by_reference(db, reference)
    if listing is None:
        raise HTTPException(404, "Listing request not found")
    try:
        listings.record_checkin(
            db, listing,
            outcome=body.outcome,
            staff_name=body.staff_name,
            note=body.note,
            new_price=body.new_price,
        )
    except listings.ListingError as e:
        db.rollback()
        raise _fail(e)
    db.commit()
    db.refresh(listing)
    logger.info(
        f"Listing {listing.reference}: check-in '{body.outcome}' by {body.staff_name}, "
        f"now {listing.status}"
    )
    return _row(listing)
