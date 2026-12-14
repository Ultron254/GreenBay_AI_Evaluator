"""The partner swap flow after the figure is shown (Vision Plus first).

Switched on per partner by the ``flow`` block in its config file; a partner
without it (Mika) behaves exactly as before.

Routes (mounted under /tradein):

    POST /partners/{slug}/decision                 decline or dispute, with a note
    POST /partners/{slug}/selection                the product picked in the shop
    GET  /partners/{slug}/swap/{reference}         state for the shop / return page
    POST /partners/{slug}/team/{code}/signin       work-email check for the team portal
    GET  /partners/{slug}/team/{code}/pipeline     the partner team's pipeline (X-Portal-Email header)

Accept still goes through /tradein/{session_id}/accept-offer, which creates
the credit through the ledger (accepted: pending, not usable until GreenBay
checks the item and issues it) and records the decision via ``on_accept``.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from loguru import logger
from sqlalchemy.orm import Session

from app.database.db import get_db
from greenbay_ai_evaluator.models.partner_models import PartnerCredit, PartnerSelection
from greenbay_ai_evaluator.partners import ledger
from greenbay_ai_evaluator.partners.config import PartnerConfig, flow, get_partner
from greenbay_ai_evaluator.partners.notify import short_model

swap_router = APIRouter()  # mounted under /tradein

DECISIONS = ("accepted", "declined", "disputed")
PENDING_STATUSES = frozenset({ledger.ACCEPTED, ledger.PENDING_VALIDATION, ledger.VALIDATED})
ISSUED_STATUSES = frozenset({ledger.ISSUED, ledger.PARTIALLY_REDEEMED, ledger.REDEEMED})
PHOTO_LINK_SECONDS = 7 * 24 * 3600  # SigV4 presigned URLs cannot outlive 7 days

_NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "X-Robots-Tag": "noindex, nofollow"}


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _cfg(slug: str) -> PartnerConfig:
    cfg = get_partner(slug)
    if cfg is None:
        raise HTTPException(404, "Unknown partner")
    return cfg


def photos(vs, expires: int = PHOTO_LINK_SECONDS) -> list[str]:
    try:
        from greenbay_ai_evaluator.services.email_service import presign_session_images

        return presign_session_images(vs, expires_in_seconds=expires) if vs is not None else []
    except Exception as e:  # noqa: BLE001
        logger.warning(f"swap: photo links unavailable: {e}")
        return []


def alert_extras(vs, **extra: Any) -> dict[str, Any]:
    """Age, grade and photo links for a swap email."""
    if vs is None:
        return dict(extra)
    links = photos(vs)
    out: dict[str, Any] = {
        "age_years": getattr(vs, "age_years", None),
        "grade": getattr(vs, "condition_grade", None),
        "photos": links,
        "customer_name": getattr(vs, "seller_name", None),
        "customer_phone": getattr(vs, "seller_phone", None),
    }
    if not links and getattr(vs, "image_s3_keys", None):
        from greenbay_ai_evaluator.partners.notify import OPS_PAGE

        out["photos_note"] = f"See the ops page: {OPS_PAGE}"
    # Credit-row values win where they exist; drop empty session values.
    out = {k: v for k, v in out.items() if v not in (None, "", [])}
    out.update(extra)
    return out


def send(event: str, credit, vs=None, **extra: Any) -> None:
    """Fire one swap email. Never raises."""
    try:
        from greenbay_ai_evaluator.partners.notify import notify

        extras = alert_extras(vs, **extra)
        if credit is not None:
            # The credit row's name and phone are the canonical ones.
            for k in ("customer_name", "customer_phone"):
                if getattr(credit, k, None):
                    extras.pop(k, None)
        notify(event, credit, **extras)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"swap {event} email failed: {e}")


def record_decision(vs, decision: str, note: str | None = None) -> None:
    if decision not in DECISIONS:
        raise ValueError(decision)
    vs.partner_customer_decision = decision
    vs.partner_decision_at = _now()
    if note is not None:
        vs.partner_decision_note = (note or "").strip()[:2000] or None


def _session(db: Session, session_id: str):
    from greenbay_ai_evaluator.models.evaluator_models import ValuationSession

    return db.query(ValuationSession).filter(ValuationSession.id == str(session_id)).first()


def _amount(credit) -> float | None:
    if credit is None:
        return None
    for k in ("issued_amount", "agreed_amount", "offered_amount"):
        v = getattr(credit, k, None)
        if v is not None:
            return float(v)
    return None


def _latest_selection(db: Session, partner_id: str, reference: str) -> PartnerSelection | None:
    return (db.query(PartnerSelection)
            .filter(PartnerSelection.partner_id == partner_id, PartnerSelection.reference == reference)
            .order_by(PartnerSelection.created_at.desc(), PartnerSelection.id.desc())
            .first())


def selection_dict(sel: PartnerSelection | None) -> dict[str, Any] | None:
    if sel is None:
        return None
    try:
        specs = json.loads(sel.specs) if sel.specs else {}
    except (TypeError, ValueError):
        specs = {}
    dims = sel.dimensions
    # Specs and dimensions follow the current listing: picks saved before the
    # 10 Dec fix carried description tables Vision Plus does not show.
    # Name and price stay as they were when the customer picked.
    live = _catalogue_product(sel.partner_id, sel.product_id) if sel.product_id else None
    if live is not None:
        fresh = _clean_product(live, sel.product_id, sel.currency or "")
        specs, dims = fresh["specs"], fresh["dimensions"]
    return {"id": sel.product_id, "name": sel.product_name, "model": sel.product_model, "price": sel.price,
            "currency": sel.currency, "url": sel.product_url, "image": sel.image_url, "specs": specs,
            "dimensions": dims,
            "picked_at": sel.created_at.isoformat() if sel.created_at else None}


# ---------------------------------------------------------------------------
# decision: decline or dispute
# ---------------------------------------------------------------------------
@swap_router.post("/partners/{slug}/decision")
def partner_decision(slug: str, body: dict | None = Body(default=None), db: Session = Depends(get_db)):
    cfg = _cfg(slug)
    if not flow(cfg, "decision_buttons"):
        raise HTTPException(404, "Not available")
    body = body if isinstance(body, dict) else {}
    decision = str(body.get("decision") or "").strip().lower()
    if decision not in ("declined", "disputed"):
        raise HTTPException(422, "decision must be declined or disputed")
    vs = _session(db, str(body.get("session_id") or ""))
    if vs is None or vs.partner_id != cfg.slug:
        raise HTTPException(404, "Unknown evaluation")
    if vs.partner_customer_decision == "accepted":
        raise HTTPException(409, "This offer is already accepted.")
    note = str(body.get("note") or "")[:2000]
    record_decision(vs, decision, note)
    credit = ledger.for_session(db, vs.id)
    db.commit()
    if credit is not None:
        send(decision, credit, vs, decision=decision, note=note or None)
    return {"ok": True, "decision": decision, "reference": credit.reference if credit else None}


# ---------------------------------------------------------------------------
# selection: the product picked in the partner shop
# ---------------------------------------------------------------------------
def _catalogue_product(slug: str, product_id: str | None) -> dict | None:
    if not product_id:
        return None
    try:
        from greenbay_ai_evaluator.partners.shop.catalogue import get_product  # type: ignore
    except ImportError:
        return None
    try:
        p = get_product(slug, product_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"swap: catalogue lookup failed for {product_id}: {e}")
        return None
    if p is None:
        return None
    if not isinstance(p, dict):
        p = getattr(p, "model_dump", None)() if hasattr(p, "model_dump") else dict(vars(p))
    return p


def _in_stock_now(slug: str, product_id: str | None) -> bool:
    try:
        from greenbay_ai_evaluator.partners.shop.catalogue import in_stock_now
    except ImportError:
        return True
    try:
        return in_stock_now(slug, product_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"swap: stock check failed for {product_id}: {e}")
        return True


def _clean_product(p: dict, product_id: str | None, currency: str) -> dict[str, Any]:
    def s(key, n=300):
        v = p.get(key)
        return str(v).strip()[:n] if v not in (None, "") else None

    try:
        price = float(p.get("price")) if p.get("price") not in (None, "") else None
    except (TypeError, ValueError):
        price = None
    def pairs(v) -> dict:
        # The catalogue keeps specs and dimensions as [{label, value}, ...].
        if isinstance(v, dict):
            return v
        if isinstance(v, list):
            return {str(x.get("label") or "")[:80]: x.get("value") for x in v
                    if isinstance(x, dict) and x.get("label") and x.get("value") not in (None, "")}
        return {}

    specs = pairs(p.get("specs"))
    dims = p.get("dimensions")
    if isinstance(dims, (dict, list)):
        dims = "; ".join(f"{k}: {v}" for k, v in pairs(dims).items())
    return {"id": s("id", 120) or product_id, "name": s("name"), "model": s("model", 160), "price": price,
            "currency": s("currency", 8) or currency, "url": s("url", 2000), "image": s("image", 2000),
            "specs": {str(k)[:80]: str(v)[:300] for k, v in list(specs.items())[:40]},
            "dimensions": (str(dims)[:200] if dims else None)}


@swap_router.post("/partners/{slug}/selection")
def partner_selection(slug: str, body: dict | None = Body(default=None), db: Session = Depends(get_db)):
    cfg = _cfg(slug)
    if not flow(cfg, "shop_path"):
        raise HTTPException(404, "Not available")
    body = body if isinstance(body, dict) else {}
    reference = str(body.get("reference") or "").strip().upper()[:40]
    credit = ledger.get_for_partner(db, cfg.slug, reference=reference) if reference else None
    if credit is None:
        raise HTTPException(404, "Unknown reference")
    posted = body.get("product") if isinstance(body.get("product"), dict) else {}
    product_id = str(body.get("product_id") or posted.get("id") or "").strip()[:120] or None
    catalogued = _catalogue_product(cfg.slug, product_id)
    source = catalogued or posted
    if not source:
        raise HTTPException(422, "product is required")
    if catalogued is not None and not _in_stock_now(cfg.slug, product_id):
        # Agreed with Vision Plus on 10 Dec: no picks of out-of-stock items.
        raise HTTPException(409, f"This product is out of stock at {cfg.name} right now. Please pick another one.")
    product = _clean_product(source, product_id, cfg.currency)
    if not product.get("name") and not product.get("model"):
        raise HTTPException(422, "product name or model is required")

    sel = PartnerSelection(
        partner_id=cfg.slug, valuation_session_id=credit.valuation_session_id, reference=credit.reference,
        product_id=product["id"], product_name=product["name"], product_model=product["model"],
        price=product["price"], currency=product["currency"], product_url=product["url"],
        image_url=product["image"], specs=json.dumps(product["specs"]) if product["specs"] else None,
        dimensions=product["dimensions"], created_at=_now(),  # microseconds: latest wins
    )
    db.add(sel)
    db.commit()

    vs = _session(db, credit.valuation_session_id) if credit.valuation_session_id else None
    specs_text = ", ".join(f"{k}: {v}" for k, v in product["specs"].items())
    send("selection", credit, vs, selection={**product, "specs_text": specs_text})
    return {"ok": True, "reference": credit.reference, "credit_amount": _amount(credit),
            "credit_status": credit.status, "product": product}


@swap_router.get("/partners/{slug}/swap/{reference}")
def partner_swap_state(slug: str, reference: str, db: Session = Depends(get_db)):
    cfg = _cfg(slug)
    ref = (reference or "").strip().upper()[:40]
    credit = ledger.get_for_partner(db, cfg.slug, reference=ref) if ref else None
    if credit is None:
        raise HTTPException(404, "Unknown reference")
    vs = _session(db, credit.valuation_session_id) if credit.valuation_session_id else None
    decision = getattr(vs, "partner_customer_decision", None) if vs is not None else None
    if decision is None and credit.status != ledger.OFFERED:
        decision = "accepted"
    body = {"reference": credit.reference, "credit_amount": _amount(credit), "credit_status": credit.status,
            "currency": credit.currency or cfg.currency, "decision": decision,
            "selection": selection_dict(_latest_selection(db, cfg.slug, credit.reference))}
    return JSONResponse(body, headers=_NO_CACHE)


# ---------------------------------------------------------------------------
# team pipeline (the partner's own page, behind a private code)
# ---------------------------------------------------------------------------
def check_portal_code(cfg: PartnerConfig | None, code: str) -> bool:
    """The private team link. Only a SHA-256 of the code is kept in the repo
    (flow.portal_code_sha256), so the link itself never lands in git."""
    import hashlib
    import hmac

    expected = str(flow(cfg, "portal_code_sha256") or "").strip().lower()
    if not expected:
        return False
    given = hashlib.sha256((code or "").strip().lower().encode()).hexdigest()
    return hmac.compare_digest(expected, given)


_EMAIL_RE = re.compile(r"^[^@\s]{1,64}@([a-z0-9-]+(?:\.[a-z0-9-]+)+)$")


def portal_email_ok(cfg: PartnerConfig | None, email: str | None) -> bool:
    """The team portal opens only for a work email at an allowed domain
    (flow.portal_email_domains), a named address (flow.portal_emails) or a
    listed sales address. There is no code
    sent to the inbox: this keeps out anyone who only has the link."""
    e = (email or "").strip().lower()
    m = _EMAIL_RE.match(e)
    if cfg is None or not m:
        return False
    domains = {str(d).strip().lower().lstrip("@") for d in (flow(cfg, "portal_email_domains") or []) if d}
    listed = {str(r).strip().lower() for r in
              list(flow(cfg, "sales_emails") or []) + list(flow(cfg, "portal_emails") or [])}
    return m.group(1) in domains or e in listed


@swap_router.post("/partners/{slug}/team/{code}/signin")
def partner_team_signin(slug: str, code: str, body: dict | None = Body(default=None)):
    cfg = get_partner(slug)
    if cfg is None or not check_portal_code(cfg, code):
        raise HTTPException(404, "Not found")
    email = str((body or {}).get("email") or "").strip().lower()[:254]
    if not portal_email_ok(cfg, email):
        logger.info(f"Team portal sign-in refused for {cfg.slug}: {email!r}")
        raise HTTPException(403, "This email is not on the list for this page. Use your work email, "
                                 "or ask GreenBay to add you.")
    logger.info(f"Team portal sign-in for {cfg.slug}: {email}")
    return JSONResponse({"ok": True, "email": email}, headers=_NO_CACHE)


@swap_router.get("/partners/{slug}/team/{code}/pipeline")
def partner_pipeline(slug: str, code: str, days: int = Query(90, ge=1, le=730), db: Session = Depends(get_db),
                     x_portal_email: str | None = Header(default=None)):
    cfg = get_partner(slug)
    if cfg is None or not check_portal_code(cfg, code):
        raise HTTPException(404, "Not found")
    if not portal_email_ok(cfg, x_portal_email):
        raise HTTPException(401, "Sign in with your work email")
    from greenbay_ai_evaluator.models.evaluator_models import ValuationSession
    from greenbay_ai_evaluator.partners.reports import is_test_row

    since = _now() - timedelta(days=days)
    sessions = (db.query(ValuationSession)
                .filter(ValuationSession.partner_id == cfg.slug, ValuationSession.created_at >= since)
                .order_by(ValuationSession.created_at.desc())
                .limit(1000).all())
    ids = [str(v.id) for v in sessions]
    credits = {c.valuation_session_id: c for c in
               (db.query(PartnerCredit).filter(PartnerCredit.partner_id == cfg.slug,
                                               PartnerCredit.valuation_session_id.in_(ids)).all() if ids else [])}
    selections: dict[str, PartnerSelection] = {}
    if credits:
        refs = [c.reference for c in credits.values()]
        for sel in (db.query(PartnerSelection)
                    .filter(PartnerSelection.partner_id == cfg.slug, PartnerSelection.reference.in_(refs))
                    .order_by(PartnerSelection.created_at.asc(), PartnerSelection.id.asc()).all()):
            selections[sel.reference] = sel  # latest wins

    summary = {"evaluations": 0, "offers_shown": 0, "accepted": 0, "declined": 0, "disputed": 0,
               "no_answer": 0, "items_picked": 0, "credit_pending_total": 0.0, "credit_issued_total": 0.0}
    items = []
    for vs in sessions:
        credit = credits.get(str(vs.id))
        name = (credit.customer_name if credit else None) or vs.seller_name
        if is_test_row(vs.model, vs.brand, name, vs.seller_name):
            continue
        summary["evaluations"] += 1
        offer = vs.partner_offer if vs.partner_offer is not None else (credit.offered_amount if credit else None)
        decision = vs.partner_customer_decision
        if decision is None and credit is not None and credit.status not in (ledger.OFFERED, ledger.CANCELLED,
                                                                             ledger.EXPIRED):
            decision = "accepted"
        if offer is not None:
            summary["offers_shown"] += 1
            if decision in DECISIONS:
                summary[decision] += 1
            else:
                summary["no_answer"] += 1
        sel = selections.get(credit.reference) if credit else None
        if sel is not None:
            summary["items_picked"] += 1
        status = credit.status if credit else None
        amount = _amount(credit)
        if status in PENDING_STATUSES and amount:
            summary["credit_pending_total"] += amount
        if status in ISSUED_STATUSES and credit.issued_amount:
            summary["credit_issued_total"] += float(credit.issued_amount)
        sd = selection_dict(sel)
        items.append({
            "session_ref": str(vs.id)[:8].upper(),
            "created_at": vs.created_at.isoformat() if vs.created_at else None,
            "customer_name": name,
            "customer_phone": (credit.customer_phone if credit else None) or vs.seller_phone,
            "item": {"category": vs.category, "brand": vs.brand, "model": short_model(vs.model),
                     "age_years": vs.age_years, "grade": vs.condition_grade},
            "photos": photos(vs, expires=24 * 3600),
            "offer_amount": offer,
            "decision": decision,
            "decision_note": vs.partner_decision_note,
            "decision_at": vs.partner_decision_at.isoformat() if vs.partner_decision_at else None,
            "reference": credit.reference if credit else None,
            "credit_status": status,
            "credit_amount": amount,
            "buy_intent": {"category": vs.buy_intent_category, "model": vs.buy_intent_model},
            "selection": ({k: sd[k] for k in ("name", "model", "price", "url", "image", "dimensions")}
                          if sd else None),
        })
    body = {"partner": cfg.slug, "name": cfg.name, "generated_at": _now().isoformat() + "Z",
            "summary": summary, "items": items}
    return JSONResponse(body, headers=_NO_CACHE)
