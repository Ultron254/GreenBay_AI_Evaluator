"""Partner swap flow (cfg.flow), Vision Plus since 10 Dec and Mika since
14 Dec 2026: always show a figure, record the customer's decision, the shop
selection, the team pipeline. A partner with no flow block (the plain_mika
fixture) must behave exactly as before.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import greenbay_ai_evaluator.api.router as router
from greenbay_ai_evaluator.models.evaluator_models import ValuationSession
from greenbay_ai_evaluator.models.partner_models import PartnerCredit, PartnerSelection
from greenbay_ai_evaluator.partners import ledger, notify, rules
from greenbay_ai_evaluator.partners.config import get_partner, public_config
from greenbay_ai_evaluator.tests.test_markets import calls, db  # noqa: F401 (fixtures)
from greenbay_ai_evaluator.tests.test_partners import _req, kenya, sent_emails  # noqa: F401

MIKA = get_partner("mika")
VPLUS = get_partner("vision-plus")


@pytest.fixture(autouse=True)
def team_code(monkeypatch):
    """The real code is private; tests use their own and its hash."""
    import hashlib

    for slug, code in (("vision-plus", b"team-test-1"), ("mika", b"mika-test-1")):
        monkeypatch.setitem(get_partner(slug).flow, "portal_code_sha256", hashlib.sha256(code).hexdigest())


@pytest.fixture(autouse=True)
def inline(monkeypatch):
    import threading

    class _Inline:
        def __init__(self, target=None, daemon=None, **k):
            self._t = target

        def start(self):
            if self._t:
                self._t()

    monkeypatch.setattr(threading, "Thread", _Inline)


@pytest.fixture(autouse=True)
def no_live_stock(monkeypatch):
    """Never call visionplus.co.ke from tests: the catalogue's stock stands."""
    from greenbay_ai_evaluator.partners.shop import scrape_mika, scrape_visionplus

    monkeypatch.setattr(scrape_visionplus, "live_stock", lambda product_id: None)
    monkeypatch.setattr(scrape_mika, "live_stock", lambda product_id: None)


@pytest.fixture
def client(db):  # noqa: F811
    from app.database.db import get_db
    from greenbay_ai_evaluator.partners.swap import swap_router

    app = FastAPI()
    app.include_router(swap_router, prefix="/tradein")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _vp(**kw):
    return _req(brand="Vision Plus", category="refrigerator", model="VPF250", partner={"slug": "vision-plus"}, **kw)


# ---------------------------------------------------------------------------
# config and rules
# ---------------------------------------------------------------------------
def test_flow_flags_and_private_keys_stay_private():
    for cfg, shop in ((VPLUS, "/vision-plus/shop"), (MIKA, "/mika/shop")):
        assert cfg.flow["always_show_offer"] is True and cfg.flow["min_photos"] == 3
        pub = public_config(cfg)["flow"]
        for private in ("portal_code_sha256", "portal_code", "sales_emails", "portal_email_domains", "portal_emails"):
            assert private not in pub
        assert pub["shop_path"] == shop
        for ev in ("offer_shown", "declined", "disputed", "selection"):
            assert cfg.notify[ev]


def test_plain_partner_has_no_flow(plain_mika):
    assert MIKA.flow == {} and public_config(MIKA)["flow"] == {}


def test_review_still_gets_a_figure_with_the_flag_and_not_without(plain_mika):
    kw = dict(decision="review", opening_offer=None, age_years=3, risk_score=90)
    assert rules.credit_offer(MIKA, **kw) is None
    assert rules.credit_offer(VPLUS, **kw) == VPLUS.credit.floor
    assert rules.credit_offer(VPLUS, decision="review", opening_offer=7000, age_years=3, risk_score=None) == 7000
    assert rules.credit_offer(VPLUS, decision="review", opening_offer=7000, age_years=13, risk_score=None) == 500
    assert rules.credit_offer(VPLUS, decision="reject", opening_offer=7000, age_years=3, risk_score=None) is None
    assert rules.credit_offer(VPLUS, decision="redirect_to_agents", opening_offer=0, age_years=3, risk_score=None) == 500


def test_recipients_add_cx_for_vision_plus_and_sales_for_selection(monkeypatch, plain_mika):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "cx_team_emails_ke", "cx1@greenbay.market, cx2@greenbay.market")
    shown = notify.recipients("offer_shown", "vision-plus")
    assert "cx1@greenbay.market" in shown and "alex@greenbay.market" in shown
    assert "sales@kil.africa" not in shown
    assert "sales@kil.africa" in notify.recipients("selection", "vision-plus")
    assert "cx1@greenbay.market" not in notify.recipients("accepted", "mika")


# ---------------------------------------------------------------------------
# evaluate, decide, accept
# ---------------------------------------------------------------------------
def test_review_on_vision_plus_shows_an_offer_and_emails_cx(db, kenya, sent_emails):  # noqa: F811
    out = router.evaluate_trade_in(_vp(), db)
    assert out.partner and isinstance(out.partner["credit_offer"], float)
    subjects = [s for s, *_ in sent_emails]
    assert any("Offer shown" in s for s in subjects)


def test_plain_partner_review_unchanged(db, kenya, sent_emails, plain_mika):  # noqa: F811
    out = router.evaluate_trade_in(_req(partner={"slug": "mika"}), db)
    # No offer_shown email, no decision recorded, accept still works as before.
    assert not sent_emails
    vs = db.query(ValuationSession).filter(ValuationSession.id == out.session_id).one()
    assert vs.partner_customer_decision is None
    if out.partner["credit_offer"] is not None:
        router.accept_offer(out.session_id, {"accepted_amount": out.partner["credit_offer"]}, db)
        assert vs.partner_customer_decision is None
        assert all("sales@kil.africa" not in m[3] for m in sent_emails)


def test_decline_and_dispute_are_recorded_with_note(db, kenya, client, sent_emails):  # noqa: F811
    out = router.evaluate_trade_in(_vp(), db)
    r = client.post("/tradein/partners/vision-plus/decision",
                    json={"session_id": out.session_id, "decision": "disputed", "note": "I expected 9000"})
    assert r.status_code == 200 and r.json()["decision"] == "disputed"
    vs = db.query(ValuationSession).filter(ValuationSession.id == out.session_id).one()
    assert vs.partner_customer_decision == "disputed" and vs.partner_decision_note == "I expected 9000"
    assert vs.partner_decision_at is not None
    mail = [m for m in sent_emails if "disputed" in m[0]]
    assert mail and "I expected 9000" in mail[0][1]
    assert client.post("/tradein/partners/vision-plus/decision",
                       json={"session_id": out.session_id, "decision": "maybe"}).status_code == 422
    assert client.post("/tradein/partners/mika/decision",
                       json={"session_id": out.session_id, "decision": "declined"}).status_code == 404


def test_accept_records_decision_and_creates_pending_credit(db, kenya, client):  # noqa: F811
    out = router.evaluate_trade_in(_vp(), db)
    res = router.accept_offer(out.session_id, {"accepted_amount": out.partner["credit_offer"]}, db)
    credit = db.query(PartnerCredit).one()
    assert credit.status == ledger.ACCEPTED and res.reference == credit.reference
    assert credit.reference.startswith("VP")
    vs = db.query(ValuationSession).filter(ValuationSession.id == out.session_id).one()
    assert vs.partner_customer_decision == "accepted"
    r = client.get(f"/tradein/partners/vision-plus/swap/{credit.reference}")
    body = r.json()
    assert body["decision"] == "accepted" and body["credit_status"] == "accepted"
    assert body["selection"] is None and "customer_phone" not in body and "customer_name" not in body
    assert client.get(f"/tradein/partners/mika/swap/{credit.reference}").status_code == 404


# ---------------------------------------------------------------------------
# selection and pipeline
# ---------------------------------------------------------------------------
def _accepted_vp(db):  # noqa: F811
    out = router.evaluate_trade_in(_vp(), db)
    router.accept_offer(out.session_id, {"accepted_amount": out.partner["credit_offer"]}, db)
    return out, db.query(PartnerCredit).one()


def test_selection_is_stored_latest_wins_and_emails_sales(db, kenya, client, sent_emails):  # noqa: F811
    _, credit = _accepted_vp(db)
    prod = {"id": "tv-55", "name": "Vision Plus 55 inch Smart TV", "model": "VP8855S", "price": 54999,
            "currency": "KES", "url": "https://visionplus.example/tv-55", "image": "https://visionplus.example/tv.jpg",
            "specs": {"Screen": "55 inch"}, "dimensions": "123 x 71 x 8 cm"}
    r = client.post("/tradein/partners/vision-plus/selection",
                    json={"reference": credit.reference, "product_id": "tv-55", "product": prod})
    assert r.status_code == 200
    b = r.json()
    assert b["ok"] and b["reference"] == credit.reference and b["credit_status"] == "accepted"
    assert b["product"]["model"] == "VP8855S"
    sel_mail = [m for m in sent_emails if "picked a product" in m[0]]
    to_sales = [m for m in sel_mail if "sales@kil.africa" in m[3]]
    assert to_sales and "VP8855S" in to_sales[0][1]
    # Vision Plus cannot open GreenBay's staff page (Google sign-in): their
    # copy points at their team portal, and no GreenBay inbox shares it.
    assert notify.OPS_PAGE not in to_sales[0][1] and notify.OPS_PAGE not in to_sales[0][2]
    assert "team portal" in to_sales[0][1]
    assert to_sales[0][3] == ["sales@kil.africa"]
    prod2 = dict(prod, id="tv-43", name="Vision Plus 43 inch TV", model="VP8843S", price=32999)
    client.post("/tradein/partners/vision-plus/selection", json={"reference": credit.reference, "product": prod2})
    assert db.query(PartnerSelection).count() == 2
    state = client.get(f"/tradein/partners/vision-plus/swap/{credit.reference}").json()
    assert state["selection"]["model"] == "VP8843S"
    assert client.post("/tradein/partners/vision-plus/selection",
                       json={"reference": "VP-NOPE", "product": prod}).status_code == 404
    assert client.post("/tradein/partners/mika/selection",
                       json={"reference": credit.reference, "product": prod}).status_code == 404


def test_pipeline_needs_the_code_and_skips_test_rows(db, kenya, client):  # noqa: F811
    _, credit = _accepted_vp(db)
    router.evaluate_trade_in(_vp(seller_name="ZZTEST Smoke"), db)
    assert client.get("/tradein/partners/vision-plus/team/wrong/pipeline").status_code == 404
    assert client.get("/tradein/partners/mika/team/team-test-1/pipeline").status_code == 404
    assert client.get("/tradein/partners/vision-plus/team/team-test-1/pipeline?days=90").status_code == 401
    r = client.get("/tradein/partners/vision-plus/team/team-test-1/pipeline?days=90",
                   headers={"X-Portal-Email": "abigail@kil.africa"})
    assert r.status_code == 200
    assert r.headers["X-Robots-Tag"].startswith("noindex") and "no-store" in r.headers["Cache-Control"]
    body = r.json()
    assert body["partner"] == "vision-plus" and body["summary"]["evaluations"] == 1
    assert body["summary"]["accepted"] == 1 and body["summary"]["credit_pending_total"] > 0
    item = body["items"][0]
    assert item["reference"] == credit.reference and item["decision"] == "accepted"
    assert item["customer_phone"] and item["item"]["brand"] == "Vision Plus"


def test_team_page_route_checks_the_code():
    from greenbay_ai_evaluator.partners.api import register_partner_pages

    app = FastAPI()
    register_partner_pages(app)
    c = TestClient(app)
    assert c.get("/vision-plus/team/nope").status_code == 404
    r = c.get("/vision-plus/team/team-test-1")
    assert r.status_code == 200 and r.headers["X-Robots-Tag"].startswith("noindex")
    assert c.get("/mika/team/team-test-1").status_code == 404
    mika = c.get("/mika/team/mika-test-1")
    assert mika.status_code == 200 and 'data-partner="mika"' in mika.text and "Vision Plus" not in mika.text


def test_vision_plus_accept_on_a_review_item_is_not_refused(db, kenya, sent_emails, monkeypatch):  # noqa: F811
    """The figure-shown rule refuses Accept for hidden figures, but a partner
    swap is guarded by its credit, so a review-routed Vision Plus item that was
    shown a credit can be accepted."""
    from greenbay_ai_evaluator.services import outcome_service

    out = router.evaluate_trade_in(_vp(), db)
    # Treat it as an item that went to a person: no engine figure was shown.
    monkeypatch.setattr(outcome_service, "engine_figure_was_shown", lambda *_a, **_k: False)
    amount = out.partner["credit_offer"]
    assert amount and amount >= 500
    router.accept_offer(out.session_id, {"accepted_amount": amount}, db)
    vs = db.query(ValuationSession).filter(ValuationSession.id == out.session_id).one()
    assert vs.partner_customer_decision == "accepted"
    credit = db.query(PartnerCredit).filter(PartnerCredit.valuation_session_id == vs.id).one()
    assert credit.status == ledger.ACCEPTED


def test_selection_takes_the_listing_from_the_catalogue(db, kenya, client, sent_emails):  # noqa: F811
    """The browser sends only an id; price, model, specs and dimensions come
    from the scraped Vision Plus catalogue, so they cannot be made up."""
    from greenbay_ai_evaluator.partners.shop.catalogue import list_products

    _, credit = _accepted_vp(db)
    p = next(x for x in list_products("vision-plus") if x.get("dimensions") and x.get("in_stock"))
    r = client.post("/tradein/partners/vision-plus/selection",
                    json={"reference": credit.reference, "product_id": str(p["id"]),
                          "product": {"id": p["id"], "name": "made up", "price": 1}})
    assert r.status_code == 200
    got = r.json()["product"]
    assert got["name"] == p["name"] and got["price"] == float(p["price"]) and got["model"] == p["model"]
    assert got["specs"] and got["dimensions"]


def test_out_of_stock_cannot_be_picked(db, kenya, client, sent_emails, monkeypatch):  # noqa: F811
    """Agreed with Vision Plus on 10 Dec: an item they are out of cannot be
    picked, whether the catalogue already knows it or their site says so now."""
    from greenbay_ai_evaluator.partners.shop import scrape_visionplus
    from greenbay_ai_evaluator.partners.shop.catalogue import list_products

    _, credit = _accepted_vp(db)
    out = next(x for x in list_products("vision-plus") if not x.get("in_stock"))
    r = client.post("/tradein/partners/vision-plus/selection",
                    json={"reference": credit.reference, "product_id": str(out["id"])})
    assert r.status_code == 409 and "out of stock" in r.json()["detail"]
    instock = next(x for x in list_products("vision-plus") if x.get("in_stock"))
    monkeypatch.setattr(scrape_visionplus, "live_stock", lambda product_id: False)  # sold out since the scrape
    r = client.post("/tradein/partners/vision-plus/selection",
                    json={"reference": credit.reference, "product_id": str(instock["id"])})
    assert r.status_code == 409
    assert db.query(PartnerSelection).count() == 0
    assert not [m for m in sent_emails if "picked a product" in m[0]]
    monkeypatch.setattr(scrape_visionplus, "live_stock", lambda product_id: True)  # back in stock
    r = client.post("/tradein/partners/vision-plus/selection",
                    json={"reference": credit.reference, "product_id": str(out["id"])})
    assert r.status_code == 200


def test_team_portal_opens_only_for_work_emails(client):
    """Agreed with Allan on 14 Dec: the link alone is not enough; the page
    asks for a work email at Vision Plus or GreenBay (no code is sent)."""
    url = "/tradein/partners/vision-plus/team/team-test-1"
    for ok in ("sales@kil.africa", "Winnie.A@KIL.africa", "cx@greenbay.market"):
        r = client.post(url + "/signin", json={"email": ok})
        assert r.status_code == 200 and r.json()["email"] == ok.lower()
    for bad in ("someone@gmail.com", "x@kil.africa.evil.com", "kil.africa", "", "a@b"):
        assert client.post(url + "/signin", json={"email": bad}).status_code == 403
    assert client.post("/tradein/partners/vision-plus/team/wrong/signin",
                       json={"email": "sales@kil.africa"}).status_code == 404
    assert client.get(url + "/pipeline", headers={"X-Portal-Email": "someone@gmail.com"}).status_code == 401
    assert client.get(url + "/pipeline", headers={"X-Portal-Email": "sales@kil.africa"}).status_code == 200


def test_partner_sees_the_model_number_without_reading_notes(db, kenya, client):  # noqa: F811
    assert notify.short_model("VPSC3150B (3 Gas + 1 Electric, read from the side rating label; small print") == "VPSC3150B"
    assert notify.short_model("VP5C3150B (read from the side barcode sticker; partly legible)") == "VP5C3150B"
    assert notify.short_model("VP8855S") == "VP8855S" and notify.short_model(None) is None
    s = {"partner": "vision-plus", "reference": "VP-TEST", "brand": "Vision Plus", "category": "cooker_oven",
         "model": "VPSC3150B (read from the side rating label)", "offered_amount": 11000}
    subj_p, text_p, _ = notify.build("accepted", s, partner_view=True)
    subj_s, text_s, _ = notify.build("accepted", s)
    assert "rating label" not in subj_p and "rating label" not in text_p and "VPSC3150B" in subj_p
    assert "rating label" in text_s  # GreenBay staff keep the full note


# ---------------------------------------------------------------------------
# Mika (14 Dec 2026): the same flow, its own shop, portal and people
# ---------------------------------------------------------------------------
def test_mika_portal_opens_only_for_the_named_people(client):
    """Allan named three Dawda Group addresses; GreenBay staff can open it too."""
    url = "/tradein/partners/mika/team/mika-test-1"
    for ok in ("coo@dawdagroup.com", "GS@dawdagroup.com", "it@dawdagroup.com", "cx@greenbay.market"):
        assert client.post(url + "/signin", json={"email": ok}).status_code == 200
    for bad in ("ceo@dawdagroup.com", "sales@kil.africa", "someone@gmail.com"):
        assert client.post(url + "/signin", json={"email": bad}).status_code == 403
    assert client.post("/tradein/partners/mika/team/team-test-1/signin",
                       json={"email": "gs@dawdagroup.com"}).status_code == 404
    assert client.get(url + "/pipeline").status_code == 401
    assert client.get(url + "/pipeline", headers={"X-Portal-Email": "it@dawdagroup.com"}).status_code == 200


def test_mika_alerts_go_to_the_named_people(monkeypatch):
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "cx_team_emails_ke", "cx1@greenbay.market")
    picked = notify.recipients("selection", "mika")
    assert "gs@dawdagroup.com" in picked and "it@dawdagroup.com" in picked and "cx1@greenbay.market" in picked
    assert "sales@kil.africa" not in picked
    assert "gs@dawdagroup.com" not in notify.recipients("offer_shown", "mika")
    assert notify.partner_team_emails("mika") >= {"gs@dawdagroup.com", "it@dawdagroup.com"}


def test_mika_review_shows_a_figure_and_accept_opens_credit(db, kenya, client, sent_emails):  # noqa: F811
    out = router.evaluate_trade_in(_req(partner={"slug": "mika"}), db)
    assert out.partner and isinstance(out.partner["credit_offer"], float)
    assert any("Offer shown" in s for s, *_ in sent_emails)
    res = router.accept_offer(out.session_id, {"accepted_amount": out.partner["credit_offer"]}, db)
    credit = db.query(PartnerCredit).filter_by(valuation_session_id=out.session_id).one()
    assert credit.status == ledger.ACCEPTED and res.reference == credit.reference
    body = client.get(f"/tradein/partners/mika/swap/{credit.reference}").json()
    assert body["decision"] == "accepted" and "customer_phone" not in body


def test_mika_shop_page_and_catalogue():
    from greenbay_ai_evaluator.partners.shop import catalogue
    from greenbay_ai_evaluator.partners.shop.router import register_shop_pages, shop_api_router

    app = FastAPI()
    app.include_router(shop_api_router, prefix="/tradein")
    register_shop_pages(app)
    c = TestClient(app)
    page = c.get("/mika/shop")
    assert page.status_code == 200 and 'data-partner="mika"' in page.text and "Vision Plus" not in page.text
    assert c.get("/mika/shop/?ref=MK-1", follow_redirects=False).headers["location"] == "/mika/shop?ref=MK-1"
    data = c.get("/tradein/partners/mika/shop/products").json()
    assert len(data["products"]) >= 100 and data["menu"]
    p = data["products"][0]
    assert p["url"].startswith("https://mikaappliances.com/product/") and p["price"] and "in_stock" in p
    assert catalogue.get_product("mika", p["id"])["name"] == p["name"]
