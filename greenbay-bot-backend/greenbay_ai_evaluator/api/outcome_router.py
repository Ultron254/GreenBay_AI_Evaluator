"""Outcome ledger routes, mounted under /tradein (before the evaluator router,
whose GET /{session_id} is a wildcard).

Two routers, nothing shared:

* ``outcome_public_router``  one route, no key:

      POST /tradein/events   {"type": "...", "session_key": "...", ...}  -> 204

  The wizard's pings: started, step reached, offer on screen, counter-offer,
  "talk to our team". Whitelisted types only, a body of at most 2 KB, a cap
  on events per visit, and nothing is ever returned. Like the partner "start"
  ping it sits behind nginx's per-IP limit on /tradein/.

* ``outcome_admin_router``   a staff session (Google sign-in) or the admin
  key. GreenBay staff record what happened next (team price, inspection,
  purchase, refurbishment and resale) and read the queue, one evaluation's
  timeline and the engine versus team summary. Every write names the person
  doing it: a signed-in person is recorded by their own email, whatever the
  page sent; a caller with the admin key must send ``actor``. The name is
  stored with the event.

Event body (every field but ``type`` is optional unless noted):

    type         wizard_start | wizard_step | offer_shown | counter_offer | talk_to_team
    session_key  the wizard's own id for this visit (a UUID made at wizard
                 start); required until an evaluation exists
    session_id   the evaluation's session_id, once /evaluate has answered;
                 required for offer_shown, counter_offer and talk_to_team
    amount       the figure on screen (offer_shown) or asked for
                 (counter_offer, required)
    step         wizard step number, 0 to 50
    step_name    short label for the step, at most 60 characters
    screen       where the button was pressed, at most 60 characters

FRONTEND WIRING STILL TO DO (frontend/app.js was not touched; it is being
rewritten on another branch). Send each with fetch(..., {keepalive: true})
and ignore the result, as partnerPing() does:

 1. Wizard start: make a UUID once per visit, keep it in the wizard state,
    send {type: "wizard_start", session_key}.
 2. Each step shown: {type: "wizard_step", session_key, step, step_name}.
 3. POST /tradein/evaluate: add "session_key" to the request body, so the
    pings above are linked to the evaluation.
 4. showResults(), where GA4 "offer_shown" fires and a figure is on screen:
    {type: "offer_shown", session_key, session_id, amount: <figure shown>}.
 5. The counter-offer box (submitCounterOffer, and the "What would you
    accept?" field on the new rejection screen):
    {type: "counter_offer", session_key, session_id, amount}.
 6. Every "talk to our team" or WhatsApp button outside rejection option C:
    {type: "talk_to_team", session_key, session_id, screen}.

Accepting an offer and choosing a rejection option need no frontend work:
the accept-offer and rejection-choice routes record them on the server.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.database.db import get_db
from greenbay_ai_evaluator.api.staff_auth import Staff, operator, verify_staff
from greenbay_ai_evaluator.config import CURRENCY_CONFIG
from greenbay_ai_evaluator.models.outcome_models import OfferEvent
from greenbay_ai_evaluator.services import outcome_service

outcome_public_router = APIRouter()
outcome_admin_router = APIRouter()

MAX_EVENT_BYTES = 2048          # the whole request body
MAX_EVENTS_PER_VISIT = 80       # per session_key; a real visit sends about ten
_MAX_AMOUNT = 50_000_000        # the same ceiling the evaluate request uses
_NEEDS_EVALUATION = frozenset({"offer_shown", "counter_offer", "talk_to_team"})


# ===========================================================================
# Public: the wizard's event pings
# ===========================================================================
async def _event_payload(request: Request) -> dict[str, Any]:
    """The JSON body, refused before it is read when it is not tiny."""
    declared = request.headers.get("content-length", "")
    if not declared.isdigit() or int(declared) > MAX_EVENT_BYTES:
        raise HTTPException(413, "Event too large")
    raw = await request.body()
    if len(raw) > MAX_EVENT_BYTES:
        raise HTTPException(413, "Event too large")
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        raise HTTPException(422, "Send JSON")
    if not isinstance(body, dict):
        raise HTTPException(422, "Send a JSON object")
    return body


def _key(value: Any) -> str:
    """A session key or id: letters, digits and hyphens, 8 to 36 characters."""
    text = str(value or "").strip()
    if 8 <= len(text) <= 36 and all(ch.isalnum() or ch == "-" for ch in text):
        return text
    return ""


def _patch_airtable_counter(session_id: str, amount: float) -> None:
    """Counter Offer on the Airtable row, off the request thread. The column
    is optional: a base without it drops the value and nothing else."""
    def _run() -> None:
        try:
            from greenbay_ai_evaluator.services.airtable_service import patch_record_fields
            patch_record_fields(session_id, {"Counter Offer": float(amount)})
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Airtable counter-offer patch failed: {e}")

    threading.Thread(target=_run, daemon=True).start()


@outcome_public_router.post("/events", status_code=204)
def tradein_event(body: dict = Depends(_event_payload), db: Session = Depends(get_db)):
    event_type = str(body.get("type") or "").strip().lower()
    if event_type not in outcome_service.PUBLIC_EVENTS:
        raise HTTPException(422, "Unknown event type")

    session_id = _key(body.get("session_id"))
    session_key = _key(body.get("session_key")) or session_id
    if not session_key:
        raise HTTPException(422, "Send session_key")
    if event_type in _NEEDS_EVALUATION and not session_id:
        raise HTTPException(422, "Send session_id for this event")

    amount = None
    if body.get("amount") is not None:
        try:
            amount = float(body["amount"])
        except (TypeError, ValueError):
            raise HTTPException(422, "amount must be a number")
        if not (0 < amount <= _MAX_AMOUNT):
            raise HTTPException(422, "amount is out of range")
    if event_type == "counter_offer" and amount is None:
        raise HTTPException(422, "Send amount for a counter-offer")

    step = None
    if body.get("step") is not None:
        try:
            step = int(body["step"])
        except (TypeError, ValueError):
            raise HTTPException(422, "step must be a number")
        if not (0 <= step <= 50):
            raise HTTPException(422, "step is out of range")

    data = {k: str(body[k])[:60] for k in ("screen", "step_name") if body.get(k)}

    try:
        if session_id:
            vs = outcome_service.find_session(db, session_id) if len(session_id) == 36 else None
            if vs is None:
                return Response(status_code=204)  # not ours: say nothing, store nothing
            session_id = vs.id
        seen = db.query(OfferEvent.id).filter(OfferEvent.session_key == session_key).count()
        if seen >= MAX_EVENTS_PER_VISIT:
            return Response(status_code=204)
    except Exception as e:  # noqa: BLE001, a ping never fails the visitor
        logger.warning(f"tradein event: {event_type} not checked: {e}")
        return Response(status_code=204)

    if event_type == "counter_offer":
        if outcome_service.record_customer_decision(
            db, session_id, decision=outcome_service.COUNTERED, amount=amount, data=data or None,
        ):
            _patch_airtable_counter(session_id, amount)
    elif event_type == "talk_to_team":
        outcome_service.record_customer_decision(
            db, session_id, decision=outcome_service.TALK_TO_TEAM, data=data or None,
        )
    else:
        outcome_service.record_event(
            db, session_key=session_key, event_type=event_type, actor="customer",
            valuation_session_id=session_id or None, amount=amount, step=step,
            data=data or None, commit=True,
        )
    return Response(status_code=204)


# ===========================================================================
# GreenBay staff (a staff session or the admin key). Every write carries the
# operator's name: the session's email, or ``actor`` with the admin key.
# ===========================================================================
class _Action(BaseModel):
    model_config = ConfigDict(extra="forbid")
    actor: str | None = Field(
        None, max_length=100,
        description="Who is doing this. Required with the admin key; ignored for a signed-in person",
    )
    note: str | None = Field(None, max_length=1000)


class TeamPrice(_Action):
    price: float = Field(..., gt=0, le=_MAX_AMOUNT, description="What GreenBay would pay")


class Inspection(_Action):
    result: str = Field(..., max_length=16, description="pass | repriced | failed")
    grade: str | None = Field(None, max_length=1, description="A | B | C | D as inspected")
    working: bool | None = None
    defects: list[str] = Field(default_factory=list, max_length=15)
    model_confirmed: bool | None = None
    final_price: float | None = Field(None, gt=0, le=_MAX_AMOUNT)


class Purchase(_Action):
    price: float = Field(..., gt=0, le=_MAX_AMOUNT)
    purchased_on: str | None = Field(None, max_length=10, description="YYYY-MM-DD; today when left out")
    stock_serial: str | None = Field(None, max_length=60, description="Product Serial Number in the stock sheet")


class Resale(_Action):
    refurb_cost: float | None = Field(None, ge=0, le=_MAX_AMOUNT)
    list_price: float | None = Field(None, gt=0, le=_MAX_AMOUNT)
    sold_price: float | None = Field(None, gt=0, le=_MAX_AMOUNT)
    sold_on: str | None = Field(None, max_length=10, description="YYYY-MM-DD")


def _refuse(e: outcome_service.OutcomeError) -> HTTPException:
    status = 404 if e.code == "not_found" else 409
    return HTTPException(status, {"code": e.code, "message": e.message})


def _run(db: Session, fn, *args, **kwargs):
    try:
        out = fn(*args, **kwargs)
        db.commit()
        return out
    except outcome_service.OutcomeError as e:
        db.rollback()
        raise _refuse(e)


def _timeline(db: Session, session_id: str) -> dict[str, Any]:
    try:
        out = outcome_service.timeline(db, session_id)
    except outcome_service.OutcomeError as e:
        raise _refuse(e)
    out["photos"] = _photo_links(db, out["evaluation"]["session_id"])
    return out


def _photo_links(db: Session, session_id: str) -> list[str]:
    """Short-lived links to the stored photos, so staff can price from them."""
    try:
        from greenbay_ai_evaluator.services.email_service import presign_session_images

        vs = outcome_service.find_session(db, session_id)
        return presign_session_images(vs, expires_in_seconds=3600) if vs is not None else []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"outcome ops: photo links unavailable: {e}")
        return []


@outcome_admin_router.get("/admin/outcomes/queue")
def admin_outcome_queue(view: str = Query("awaiting", max_length=20), days: int = Query(30, ge=1, le=3650),
                        limit: int = Query(100, ge=1, le=500), db: Session = Depends(get_db),
                        staff: Staff = Depends(verify_staff)):
    """Recent evaluations awaiting a team price or a customer decision."""
    try:
        # Offers nobody answered within 48 hours are labelled before listing.
        outcome_service.mark_no_response(db)
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.warning(f"outcome ops: no-response sweep failed: {e}")
    try:
        items = outcome_service.queue(db, view=view, days=days, limit=limit)
    except outcome_service.OutcomeError as e:
        raise HTTPException(422, {"code": e.code, "message": e.message})
    return {
        "view": view, "days": days, "items": items,
        "markets": [{"country": code, "currency": str(cfg["code"])} for code, cfg in CURRENCY_CONFIG.items()],
    }


@outcome_admin_router.get("/admin/outcomes/summary")
def admin_outcome_summary(days: int = Query(90, ge=1, le=3650), country: str = Query("KE", max_length=5),
                          db: Session = Depends(get_db), staff: Staff = Depends(verify_staff)):
    """Engine versus team: decisions, and the engine and shadow offers against
    the team price and the purchase price, by category and by week."""
    return outcome_service.summary(db, days=days, country=country)


@outcome_admin_router.get("/admin/outcomes/{session_id}")
def admin_outcome_timeline(session_id: str, db: Session = Depends(get_db), staff: Staff = Depends(verify_staff)):
    """One evaluation: offer-time snapshot, events in order, outcome so far."""
    return _timeline(db, session_id)


@outcome_admin_router.post("/admin/outcomes/{session_id}/team-price")
def admin_team_price(session_id: str, body: TeamPrice, db: Session = Depends(get_db),
                     staff: Staff = Depends(verify_staff)):
    body.actor = operator(staff, body.actor)
    _run(db, outcome_service.record_team_price, db, session_id, price=body.price, actor=body.actor, note=body.note)
    return _timeline(db, session_id)


@outcome_admin_router.post("/admin/outcomes/{session_id}/inspection")
def admin_inspection(session_id: str, body: Inspection, db: Session = Depends(get_db),
                     staff: Staff = Depends(verify_staff)):
    body.actor = operator(staff, body.actor)
    _run(db, outcome_service.record_inspection, db, session_id, result=body.result, actor=body.actor,
         grade=body.grade, working=body.working, defects=body.defects, model_confirmed=body.model_confirmed,
         final_price=body.final_price, note=body.note)
    return _timeline(db, session_id)


@outcome_admin_router.post("/admin/outcomes/{session_id}/purchase")
def admin_purchase(session_id: str, body: Purchase, db: Session = Depends(get_db),
                   staff: Staff = Depends(verify_staff)):
    body.actor = operator(staff, body.actor)
    _run(db, outcome_service.record_purchase, db, session_id, price=body.price, actor=body.actor,
         purchased_on=body.purchased_on, stock_serial=body.stock_serial, note=body.note)
    return _timeline(db, session_id)


@outcome_admin_router.post("/admin/outcomes/{session_id}/resale")
def admin_resale(session_id: str, body: Resale, db: Session = Depends(get_db),
                 staff: Staff = Depends(verify_staff)):
    body.actor = operator(staff, body.actor)
    _run(db, outcome_service.record_resale, db, session_id, actor=body.actor, refurb_cost=body.refurb_cost,
         list_price=body.list_price, sold_price=body.sold_price, sold_on=body.sold_on, note=body.note)
    return _timeline(db, session_id)
