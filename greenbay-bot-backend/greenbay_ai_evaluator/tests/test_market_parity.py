"""Two owner decisions of 30 Nov 2026, on the real route handlers, offline.

A. Uganda and Nigeria get the same flow as Kenya. An evaluation there that
   meets the engine's own conditions is shown its offer, and the customer can
   accept it, get the one improved offer, or pick one of the three other
   options, each in the local currency and each emailing that country's team.
   Nothing forces a market to a person any more.

C. A customer whose item goes to a person sees NO figure. The engine's guide
   figure stays in the stored row, the ledger, the staff page and the lead
   email, and is left out of everything a browser can read: the evaluate
   response, the public read-back, the accept route and the 10/90 split.

Everything network-facing is replaced (the fixtures from test_markets and
test_partners), and no email leaves the process.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import greenbay_ai_evaluator.api.router as router
from greenbay_ai_evaluator.api import listing_router, outcome_router
from greenbay_ai_evaluator.api.schemas import PickupNotifyRequest, RejectionChoiceRequest
from greenbay_ai_evaluator.config import PICKUP_WHATSAPP, get_currency_config
from greenbay_ai_evaluator.models.evaluator_models import ValuationSession
from greenbay_ai_evaluator.models.listing_models import ListingRequest
from greenbay_ai_evaluator.models.outcome_models import EvaluationOutcome
from greenbay_ai_evaluator.services import outcome_service
from greenbay_ai_evaluator.services.improved_offer import improved_offer_cap
from greenbay_ai_evaluator.services.market_price_service import InternetPriceResult
from greenbay_ai_evaluator.tests.test_markets import _req, calls, db  # noqa: F401 (fixtures)
from greenbay_ai_evaluator.tests.test_partners import kenya  # noqa: F401 (fixture)

BACKEND = Path(__file__).resolve().parents[2]
APP_JS = (BACKEND / "frontend" / "app.js").read_text(encoding="utf-8")
PARTNER_JS = (BACKEND / "frontend" / "partner.js").read_text(encoding="utf-8")
ADMIN_KEY = "a-private-key-used-only-in-these-tests"
EM_DASH = "—"

MARKETS = [("UG", "UGX", "Uganda"), ("NG", "NGN", "Nigeria")]
MONEY_FIELDS = ("opening_offer", "acquisition_ceiling", "walkaway_limit", "estimated_resale_value")


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def world(kenya, monkeypatch):  # noqa: F811
    """Every way out of the process, replaced, with known recipient lists.
    ``kenya`` already replaces the lookups, Airtable's write, the WhatsApp
    alert and the lead email, and runs threads inline."""
    import greenbay_ai_evaluator.services.airtable_service as airtable
    import greenbay_ai_evaluator.services.email_service as email
    from app.config import get_settings

    sent: list[dict] = []
    monkeypatch.setattr(email, "_send_ses", lambda subject, text, html, recipients=None: sent.append(
        {"subject": subject, "text": text, "html": html, "to": list(recipients or [])}) or True)
    monkeypatch.setattr(email, "presign_session_images", lambda vs, **k: [])
    monkeypatch.setattr(airtable, "patch_record_fields", lambda sid, fields: True)
    s = get_settings()
    for name, value in {
        "team_notification_emails": "leads-ke@example.test",
        "team_notification_emails_ug": "leads-ug@example.test",
        "team_notification_emails_ng": "leads-ng@example.test",
        "team_notification_emails_test": "tester@example.test",
        "cx_team_emails_ke": "cx-ke@example.test",
        "cx_team_emails_ug": "cx-ug@example.test",
        "cx_team_emails_ng": "cx-ng@example.test",
        "vendor_manager_emails_ke": "vm-ke@example.test",
        "vendor_manager_emails_ug": "vm-ug@example.test",
        "vendor_manager_emails_ng": "vm-ng@example.test",
    }.items():
        monkeypatch.setattr(s, name, value)
    kenya["emails"] = sent
    return kenya


@pytest.fixture
def client(db, world, monkeypatch):  # noqa: F811
    from app.database.db import get_db

    monkeypatch.setenv("DASHBOARD_KEY", ADMIN_KEY)
    app = FastAPI()
    app.include_router(listing_router.listing_router, prefix="/tradein")
    app.include_router(outcome_router.outcome_admin_router, prefix="/tradein")
    app.include_router(router.evaluator_router, prefix="/tradein")
    app.dependency_overrides[get_db] = lambda: db
    c = TestClient(app)
    c.admin = {"X-Admin-Key": ADMIN_KEY}
    return c


def _stored(db, sid) -> ValuationSession:  # noqa: F811
    db.expire_all()
    return db.query(ValuationSession).filter(ValuationSession.id == sid).one()


def _no_lookup(monkeypatch):
    """The price lookup finds nothing: the figure rests on a guess, so a person decides."""
    monkeypatch.setattr(router, "search_internet_price", lambda **k: InternetPriceResult(
        launch_price=None, confidence=0, currency="KES", status="null_price", sources=[], providers={}))


def _figure_strings(amount: float) -> set[str]:
    n = int(round(amount))
    return {str(n), f"{n:,}", f"{n:,}".replace(",", " ")}


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _carries_no_figure(payload, *amounts) -> bool:
    text = payload if isinstance(payload, str) else json.dumps(payload, default=str)
    text = _UUID.sub("", text)   # a random session id may happen to contain the digits
    return not any(s in text for a in amounts if a for s in _figure_strings(a))


# ---------------------------------------------------------------------------
# A. Uganda and Nigeria: the same flow as Kenya
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("country,currency,name", MARKETS)
class TestSameFlowAsKenya:
    def test_an_evaluation_that_meets_the_engines_conditions_is_shown_its_offer(
            self, db, world, country, currency, name):  # noqa: F811
        out = router.evaluate_trade_in(_req(country), db)
        step = get_currency_config(country)["round_step"]
        assert (out.currency_code, out.country) == (currency, country)
        assert out.decision == "negotiate" and out.confidence_score >= 80
        assert out.opening_offer > 0 and out.opening_offer % step == 0
        assert out.acquisition_ceiling % step == 0 and out.estimated_resale_value % step == 0
        assert out.customer_message is None and out.price_verification is not None
        row = db.query(EvaluationOutcome).filter_by(valuation_session_id=out.session_id).one()
        assert row.offer_shown == out.opening_offer and row.currency == currency
        vs = _stored(db, out.session_id)
        assert vs.valuation_snapshot["policy"]["instant_offer"] is True
        assert vs.valuation_snapshot["policy"]["review_reasons"] == []
        # Staff are told which sources the figure did not use, and nothing calls it preliminary.
        assert "preliminary" not in (vs.decision_reason or "").lower()
        assert "AUTO-ROUTED" not in (vs.decision_reason or "")

    def test_the_same_item_in_kenya_gets_the_same_decision(self, db, world, country, currency, name):  # noqa: F811
        local = router.evaluate_trade_in(_req(country), db)
        ke = router.evaluate_trade_in(_req("KE"), db)
        assert local.decision == ke.decision == "negotiate"

    def test_the_engines_own_conditions_still_send_an_item_to_a_person(
            self, db, world, country, currency, name):  # noqa: F811
        for kw in ({"age_years": 7}, {"age_years": 5.5},
                   {"defects": [{"type": "noisy", "description": "Noisy compressor", "severity": "medium"}]}):
            out = router.evaluate_trade_in(_req(country, **kw), db)
            assert out.decision == "review", kw
            assert all(getattr(out, f) is None for f in MONEY_FIELDS), kw
            assert _stored(db, out.session_id).opening_offer > 0, kw   # staff keep the guide figure

    def test_the_limits_are_converted_to_the_local_currency(self, db, world, country, currency, name, monkeypatch):  # noqa: F811
        # A new price over KES 100,000 in local money: dearer than anything
        # GreenBay has bought, so a person sets the price, as in Kenya.
        scale = router.local_units_per_kes(country)
        price = round(150_000 * scale)
        monkeypatch.setattr(router, "search_internet_price", lambda **k: InternetPriceResult(
            launch_price=price, confidence=70, currency=currency, status="ok", sources=[], providers={},
            agreement="agree"))
        out = router.evaluate_trade_in(_req(country), db)
        reason = _stored(db, out.session_id).decision_reason
        assert out.decision == "review" and f"costs over {currency} " in reason and "KES" not in reason

    def test_accept_stores_the_offer_and_emails_that_countrys_team(self, db, world, country, currency, name):  # noqa: F811
        out = router.evaluate_trade_in(_req(country), db)
        res = router.accept_offer(out.session_id, {"accepted_amount": out.opening_offer}, db)
        assert res.decision == "accepted" and res.final_offer == out.opening_offer
        mail = world["emails"][-1]
        assert mail["to"] == [f"leads-{country.lower()}@example.test"]
        assert "ACCEPTED" in mail["subject"] and f"[{name}]" in mail["subject"]
        assert f"{currency} {out.opening_offer:,.0f}" in mail["text"] and "KES " not in mail["text"]
        assert "no promises" not in res.message.lower() and EM_DASH not in res.message

    def test_the_one_improved_offer_is_clamped_to_the_markets_step(self, db, world, country, currency, name):  # noqa: F811
        out = router.evaluate_trade_in(_req(country), db)
        step = get_currency_config(country)["round_step"]
        cap = improved_offer_cap(out.opening_offer, out.acquisition_ceiling, step)
        asked = out.opening_offer * 3
        res = router.accept_offer(out.session_id, {"accepted_amount": asked, "customer_price": asked}, db)
        assert res.final_offer == cap and cap % step == 0
        assert out.opening_offer <= cap <= out.opening_offer * 1.10 + 1e-6

    def test_talk_to_our_team_emails_that_countrys_cx_list(self, db, world, country, currency, name):  # noqa: F811
        out = router.evaluate_trade_in(_req(country), db)
        res = router.rejection_choice(
            out.session_id, RejectionChoiceRequest(option="C", customer_asking_price=out.opening_offer * 2), db)
        assert res.option == "C" and res.upfront_amount is None and EM_DASH not in res.message
        mail = world["emails"][-1]
        assert mail["to"] == [f"cx-{country.lower()}@example.test"]
        assert f"[GreenBay {name}]" in mail["subject"] and "Call back" in mail["subject"]
        assert f"{currency} {out.opening_offer:,.0f}" in mail["text"] and "KES " not in mail["text"]

    def test_list_at_my_price_emails_that_countrys_vendor_managers(self, db, world, client, country, currency, name):  # noqa: F811
        out = router.evaluate_trade_in(_req(country), db)
        price = out.opening_offer * 2
        phone = {"UG": "0772123456", "NG": "08031234567"}[country]
        r = client.post(f"/tradein/{out.session_id}/listing-request", json={
            "customer_price": price, "contact_name": "Nakato Test", "contact_phone": phone,
            "area": "Kampala" if country == "UG" else "Lagos", "weekly_checkin_consent": True})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["currency"] == currency and body["customer_price"] == price
        assert body["customer_receives"] == price * 0.95 and body["platform_fee"] == price * 0.05
        listing = db.query(ListingRequest).one()
        assert (listing.country, listing.currency_code) == (country, currency)
        mail = world["emails"][-1]
        assert mail["to"] == [f"vm-{country.lower()}@example.test"]
        assert f"[GreenBay {name}]" in mail["subject"] and "Listing request" in mail["subject"]
        assert f"{currency} {price:,.0f}" in mail["text"] and "KES " not in mail["text"]

    def test_the_10_90_split_is_in_the_local_currency(self, db, world, country, currency, name):  # noqa: F811
        out = router.evaluate_trade_in(_req(country), db)
        res = router.rejection_choice(out.session_id, RejectionChoiceRequest(option="B"), db)
        assert res.upfront_amount == out.opening_offer * 0.10
        assert res.balance_amount == out.opening_offer * 0.90
        assert res.upfront_amount + res.balance_amount == out.opening_offer
        assert f"{currency} {res.upfront_amount:,.0f}" in res.message and "KES" not in res.message
        assert world["emails"][-1]["to"] == [f"leads-{country.lower()}@example.test"]

    def test_a_pickup_goes_to_that_markets_line_in_its_own_currency(self, db, world, country, currency, name):  # noqa: F811
        out = router.evaluate_trade_in(_req(country), db)
        router.accept_offer(out.session_id, {"accepted_amount": out.opening_offer}, db)
        res = router.notify_pickup(PickupNotifyRequest(
            valuation_session_id=out.session_id, seller_name="Nakato Test", seller_phone="0772123456",
            appliance_description="Samsung fridge", agreed_price=out.opening_offer,
            pickup_address="Plot 4, Main Road", preferred_day="Tomorrow"), db)
        assert res.whatsapp_link.startswith(f"https://wa.me/{PICKUP_WHATSAPP[country]}?text=")
        assert f"{currency}%20{out.opening_offer:,.0f}".replace(",", "%2C") in res.whatsapp_link
        assert "KES%20" not in res.whatsapp_link and "Newton" not in res.message


class TestKenyaIsUnchanged:
    def test_a_kenyan_pickup_still_goes_to_the_sourcing_lead_in_kes(self, db, world):  # noqa: F811
        out = router.evaluate_trade_in(_req("KE"), db)
        res = router.notify_pickup(PickupNotifyRequest(
            valuation_session_id=out.session_id, seller_name="Wanjiku", seller_phone="0712345678",
            agreed_price=22_500, pickup_address="Delta 40, Kasarani"), db)
        assert res.whatsapp_link.startswith(f"https://wa.me/{router.NEWTON_PHONE}?text=")
        assert "KES%2022%2C500" in res.whatsapp_link and "Newton" in res.message
        assert PICKUP_WHATSAPP["KE"] == router.NEWTON_PHONE

    def test_a_pickup_with_no_evaluation_is_treated_as_kenyan(self, db, world):  # noqa: F811
        res = router.notify_pickup(PickupNotifyRequest(
            seller_name="Wanjiku", seller_phone="0712345678", agreed_price=5_000,
            pickup_address="Roysambu"), db)
        assert f"wa.me/{router.NEWTON_PHONE}" in res.whatsapp_link and "KES%205%2C000" in res.whatsapp_link


class TestWizardSourceForEveryMarket:
    def _block(self, code: str) -> str:
        start = APP_JS.index(f"    {code}: {{")
        nxt = {"KE": "    UG: {", "UG": "    NG: {", "NG": "\n};"}[code]
        return APP_JS[start:APP_JS.index(nxt, start)]

    def test_uganda_and_nigeria_have_no_outlets_so_only_a_pickup_is_offered(self):
        for code in ("UG", "NG"):
            assert "outlets: []," in self._block(code)
        choice = APP_JS[APP_JS.index("function showPickupDropoffChoice"):APP_JS.index("function showPickupForm")]
        assert "MARKET.outlets.length ?" in choice and "Schedule a pickup" in choice
        assert "MARKET.copy.pickupLine" in choice          # the market's own pickup line
        assert "Collection arranged by our Uganda team" in self._block("UG")
        assert "Collection arranged by our Nigeria team" in self._block("NG")

    def test_no_market_copy_promises_a_preliminary_estimate_or_a_reply_time(self):
        for code in ("KE", "UG", "NG"):
            block = self._block(code).lower()
            assert "preliminary" not in block and "estimate straight away" not in block, code
            assert "within 24" not in block and "shortly" not in block, code
            assert EM_DASH not in self._block(code), code

    def test_money_always_comes_from_the_market(self):
        results = APP_JS[APP_JS.index("function showResults"):APP_JS.index("UTILITY FUNCTIONS")]
        assert not re.search(r"['`>]\s*(KES|UGX|NGN) ", results), "no hard-coded currency in the result screens"
        assert "MARKET.roundStep" in results   # the improved offer rounds to the market's step

    def test_kenya_only_reference_data_is_not_shown_elsewhere(self):
        assert "hasLocalSales: true" in self._block("KE")
        for code in ("UG", "NG"):
            assert "hasLocalSales: false" in self._block(code)
        assert "MARKET.hasLocalSales ? ['Comparable sales found'" in APP_JS
        assert "if (MARKET.code === 'KE') loadRelatedProducts" in APP_JS


# ---------------------------------------------------------------------------
# C. No figure for a customer whose item goes to a person
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("country", ["KE", "UG", "NG"])
class TestNoFigureWhenAPersonDecides:
    def test_the_response_carries_no_figure_anywhere(self, db, world, country, monkeypatch):  # noqa: F811
        out = router.evaluate_trade_in(_req(country, age_years=7, seller_asking_price=None), db)
        vs = _stored(db, out.session_id)
        assert out.decision == "review" and vs.opening_offer > 0
        assert all(getattr(out, f) is None for f in MONEY_FIELDS)
        assert out.price_verification is None
        assert out.decision_reason == router.REVIEW_CUSTOMER_MESSAGE == out.customer_message
        body = out.model_dump_json()
        assert _carries_no_figure(body, vs.opening_offer, vs.acquisition_ceiling, vs.estimated_resale_value,
                                  vs.walkaway_limit)
        assert "Indicative" not in body and "indication" not in body.lower()

    def test_the_customer_message_promises_a_call_and_nothing_else(self, db, world, country):  # noqa: F811
        msg = router.REVIEW_CUSTOMER_MESSAGE
        assert "specialist" in msg and "confirm your offer" in msg and "call you" in msg and "WhatsApp" in msg
        assert EM_DASH not in msg and not re.search(r"\d", msg)
        for promise in ("shortly", "within", "minutes", "hours", "today", "instant"):
            assert promise not in msg.lower()

    def test_staff_keep_the_figure(self, db, world, client, country):  # noqa: F811
        out = router.evaluate_trade_in(_req(country, age_years=7), db)
        vs = _stored(db, out.session_id)
        t = client.get(f"/tradein/admin/outcomes/{out.session_id}", headers=client.admin).json()
        assert t["evaluation"]["engine_offer"] == vs.opening_offer > 0
        assert t["evaluation"]["offer_shown"] is None
        assert t["snapshot"]["policy"]["indicative_offer"] == vs.opening_offer
        assert t["snapshot"]["policy"]["review_reasons"]
        assert "Indicative figure for staff" in t["evaluation"]["decision_reason"]
        # The lead email is built from the stored row, so the team still sees it.
        from greenbay_ai_evaluator.services.email_service import build_outcome_email, snapshot_session
        _subject, text, _html = build_outcome_email(snapshot_session(vs), "NEEDS REVIEW")
        assert f"{vs.currency_code} {vs.opening_offer:,.0f}" in text

    def test_the_accept_route_cannot_accept_the_guide_figure(self, db, world, country):  # noqa: F811
        out = router.evaluate_trade_in(_req(country, age_years=7), db)
        guide = _stored(db, out.session_id).opening_offer
        for body in ({"accepted_amount": guide}, {"accepted_amount": 1}, {}, None):
            with pytest.raises(HTTPException) as e:
                router.accept_offer(out.session_id, body, db)
            assert e.value.status_code == 409 and e.value.detail == router.NO_OFFER_TO_ACCEPT
            assert _carries_no_figure(str(e.value.detail), guide)
        vs = _stored(db, out.session_id)
        assert vs.final_decision is None and vs.final_offer is None and vs.decision == "review"
        assert db.query(EvaluationOutcome).filter_by(valuation_session_id=out.session_id).one().customer_decision is None

    def test_the_10_90_split_cannot_be_used_to_read_the_figure(self, db, world, country):  # noqa: F811
        out = router.evaluate_trade_in(_req(country, age_years=7), db)
        with pytest.raises(HTTPException) as e:
            router.rejection_choice(out.session_id, RejectionChoiceRequest(option="B"), db)
        assert e.value.status_code == 409
        vs = _stored(db, out.session_id)
        assert vs.final_decision is None and vs.final_offer is None

    def test_talking_to_the_team_still_works_and_answers_with_no_figure(self, db, world, country):  # noqa: F811
        out = router.evaluate_trade_in(_req(country, age_years=7), db)
        guide = _stored(db, out.session_id).opening_offer
        res = router.rejection_choice(out.session_id, RejectionChoiceRequest(option="C"), db)
        assert res.upfront_amount is None and res.balance_amount is None
        assert _carries_no_figure(res.model_dump_json(), guide)

    def test_the_public_read_back_gives_away_no_figure(self, db, world, client, country):  # noqa: F811
        out = router.evaluate_trade_in(_req(country, age_years=7), db)
        vs = _stored(db, out.session_id)
        r = client.get(f"/tradein/{out.session_id}")
        assert r.status_code == 200
        body = r.json()
        assert all(body[f] is None for f in MONEY_FIELDS) and body["retail_price"] is None
        assert body["negotiation_rounds"] == [] and body["decision_ledger"] == []
        assert body["decision"] == "review" and body["decision_reason"] == router.REVIEW_CUSTOMER_MESSAGE
        assert _carries_no_figure(r.text, vs.opening_offer, vs.acquisition_ceiling, vs.estimated_resale_value)
        # Talking to the team rewrites the stored decision; the figure still does not appear.
        router.rejection_choice(out.session_id, RejectionChoiceRequest(option="C"), db)
        again = client.get(f"/tradein/{out.session_id}")
        assert again.json()["opening_offer"] is None and _carries_no_figure(again.text, vs.opening_offer)

    def test_the_expert_price_routes_cannot_be_used_to_read_the_figure(self, db, world, client, country):  # noqa: F811
        out = router.evaluate_trade_in(_req(country, age_years=7), db)
        guide = _stored(db, out.session_id).opening_offer
        body = {"valuation_session_id": out.session_id, "expert_name": "Anyone", "expert_price": 1000}
        r = client.post("/tradein/expert-feedback", json=body)
        assert r.status_code == 200 and r.json()["system_price"] is None and r.json()["price_difference"] is None
        assert _carries_no_figure(r.text, guide, guide - 1000)
        listed = client.get(f"/tradein/expert-feedback/{out.session_id}")
        assert [row["system_price"] for row in listed.json()] == [None]
        assert _carries_no_figure(listed.text, guide, guide - 1000)
        # It is stored, and staff still see it.
        staff = client.get(f"/tradein/expert-feedback/{out.session_id}", headers=client.admin).json()
        assert staff[0]["system_price"] == guide and staff[0]["price_difference"] == 1000 - guide
        again = client.post("/tradein/expert-feedback", json=body, headers=client.admin).json()
        assert again["system_price"] == guide
        # An evaluation the customer was shown an offer for answers as before.
        shown = router.evaluate_trade_in(_req(country), db)
        ok = client.post("/tradein/expert-feedback", json={**body, "valuation_session_id": shown.session_id})
        assert ok.json()["system_price"] == shown.opening_offer

    def test_staff_read_the_whole_record_with_the_admin_key(self, db, world, client, country):  # noqa: F811
        out = router.evaluate_trade_in(_req(country, age_years=7), db)
        vs = _stored(db, out.session_id)
        full = client.get(f"/tradein/{out.session_id}", headers=client.admin).json()
        assert full["opening_offer"] == vs.opening_offer and full["decision_ledger"]
        assert client.get(f"/tradein/{out.session_id}", headers={"X-Admin-Key": "wrong"}).json()["opening_offer"] is None

    def test_an_offer_the_customer_was_shown_reads_back_and_can_be_accepted(self, db, world, client, country):  # noqa: F811
        out = router.evaluate_trade_in(_req(country), db)
        assert out.decision == "negotiate" and out.opening_offer > 0
        body = client.get(f"/tradein/{out.session_id}").json()
        assert body["opening_offer"] == out.opening_offer and body["decision_ledger"]
        res = router.accept_offer(out.session_id, {"accepted_amount": out.opening_offer}, db)
        assert res.final_offer == out.opening_offer
        # Accepting twice is still harmless, and the read-back still shows the deal.
        assert router.accept_offer(out.session_id, {"accepted_amount": out.opening_offer}, db).decision == "accepted"
        assert client.get(f"/tradein/{out.session_id}").json()["opening_offer"] == out.opening_offer


class TestOtherRoadsToAPerson:
    def test_no_new_price_found(self, db, world, monkeypatch):  # noqa: F811
        _no_lookup(monkeypatch)
        out = router.evaluate_trade_in(_req("KE"), db)
        assert out.decision == "review" and all(getattr(out, f) is None for f in MONEY_FIELDS)

    def test_a_turned_down_item_and_a_hand_over_to_agents_carry_no_figure_either(self, db, world):  # noqa: F811
        rejected = router.evaluate_trade_in(_req("KE", condition_grade="D"), db)
        assert rejected.decision == "reject" and all(getattr(rejected, f) is None for f in MONEY_FIELDS)
        assert "minimum quality standards" in rejected.decision_reason   # written for the customer
        with pytest.raises(HTTPException) as e:
            router.accept_offer(rejected.session_id, {"accepted_amount": 5000}, db)
        assert e.value.status_code == 409

    def test_a_low_confidence_offer_is_treated_as_no_offer_everywhere(self):
        shown = outcome_service.engine_figure_is_shown
        assert shown("negotiate", 80) and shown("accept", 97) and shown("DECLINE", 80.0)
        assert not shown("negotiate", 79.9) and not shown("review", 97) and not shown("reject", 90)
        assert not shown("redirect_to_agents", 90) and not shown(None, None) and not shown("accepted", 90)

    @pytest.mark.usefixtures("plain_mika")
    def test_a_partner_review_still_shows_no_figure_and_cannot_be_accepted(self, db, world):  # noqa: F811
        from greenbay_ai_evaluator.tests.test_partners import _req as partner_req

        out = router.evaluate_trade_in(partner_req(partner={"slug": "mika"}, age_years=7), db)
        assert out.decision == "review" and out.partner["credit_offer"] is None
        assert all(getattr(out, f) is None for f in MONEY_FIELDS)
        with pytest.raises(HTTPException) as e:
            router.accept_offer(out.session_id, {"accepted_amount": 9000}, db)
        assert e.value.status_code == 409


class TestWizardShowsNoFigureOnReview:
    """The review branch of showResults in app.js, and the partner review card."""

    def _review_branch(self) -> str:
        start = APP_JS.index("if (needsPerson) {")
        return APP_JS[start:APP_JS.index("if (partnerRender('offer'", start)]

    def test_no_amount_range_or_confidence_is_rendered(self):
        branch = self._review_branch()
        for banned in ("formatKES", "${offer}", "offer >", "opening_offer", "estimated_resale_value",
                       "acquisition_ceiling", "confidence.toFixed", "Confidence", "estimate", "Estimate",
                       "customer_message", "price_verification", "data-amount"):
            assert banned not in branch, banned

    def test_it_says_a_specialist_will_confirm_and_call_with_whatsapp(self):
        branch = self._review_branch()
        assert "A specialist will confirm your offer" in branch
        assert "confirm your offer and call you" in branch
        assert "wa.me/${MARKET.whatsapp}" in branch and "You can also message us on WhatsApp." in branch
        assert EM_DASH not in branch
        for promise in ("shortly", "within", "minutes", "24 hours"):
            assert promise not in branch, promise

    def test_the_chat_panel_message_has_no_figure(self):
        branch = self._review_branch()
        chat = branch[branch.index("addChatMessage('bot'"):]
        assert "formatKES" not in chat and "currency" not in chat and "estimate" not in chat.lower()

    def test_the_old_labels_are_gone_everywhere(self):
        assert "Preliminary estimate" not in APP_JS and "preliminary estimate" not in APP_JS
        assert "AI estimate:" not in APP_JS

    def test_the_gate_is_the_servers_rule(self):
        # The same rule as outcome_service.engine_figure_is_shown.
        assert "confidence < 80 || data.decision === 'review' || data.decision === 'redirect_to_agents'" in APP_JS

    def test_partner_pages_show_no_figure_on_review(self):
        card = PARTNER_JS[PARTNER_JS.index("function reviewCard()"):PARTNER_JS.index("function acceptedCard(")]
        assert "money(" not in card and "amount" not in card and "data-countup" not in card
        assert "before we put a figure on it" in card and "We will call you" in card
        render = PARTNER_JS[PARTNER_JS.index("if (kind === 'review')"):PARTNER_JS.index("if (kind === 'accepted')")]
        assert "money(" not in render and "before we give you a figure" in render


# ---------------------------------------------------------------------------
# The WhatsApp flow (app/webhooks/flowcart.py) calls the same evaluate route
# ---------------------------------------------------------------------------
class TestWhatsAppFlowShowsNoFigureEither:
    """It used to answer a review with the confidence score, stay in the
    "negotiating" state, and confirm a deal at the guide figure if the customer
    then typed "accept". The evaluate route now sends it no figure for such an
    item, so the flow has to end the conversation instead."""

    def _session(self, flowcart, **answers):
        return {
            "session_id": "wa_test000001", "phone": "254712345678", "state": flowcart.ConvoState.PRICE_ASK,
            "language": "en", "answers": {"brand": "Samsung", "category": "refrigerator", **answers},
            "photos": [], "evaluation": None,
        }

    def _answer(self, monkeypatch, result, text="make me an offer"):
        from app.webhooks import flowcart

        monkeypatch.setattr(flowcart, "_call_evaluator", lambda session: dict(result))
        session = self._session(flowcart)
        return flowcart, session, flowcart.process_message(session, text, None)

    def _no_offer(self, decision, confidence):
        return {"session_id": "5ffb52e9-99da-49b2-a6d9-d98228ee0060", "decision": decision,
                "confidence_score": confidence, "opening_offer": None, "acquisition_ceiling": None,
                "estimated_resale_value": None, "walkaway_limit": None, "price_verification": None,
                "currency_code": "KES", "condition_grade": "B"}

    @pytest.mark.parametrize("decision,confidence", [
        ("review", 34.2), ("review", 75.0), ("redirect_to_agents", 86.0), ("reject", 90.0), ("negotiate", 60.0),
    ])
    def test_a_person_decides_no_figure_no_score_and_the_conversation_ends(self, monkeypatch, decision, confidence):
        flowcart, session, reply = self._answer(monkeypatch, self._no_offer(decision, confidence))
        text = reply["text"]
        assert "call you" in text and "buttons" not in reply
        assert "Confidence" not in text and "%" not in text and "KES" not in text
        assert not re.search(r"\d{3,}", text.replace("5ffb52e9-99da-49b2-a6d9-d98228ee0060", ""))
        for promise in ("shortly", "within", "24 hours"):
            assert promise not in text
        assert EM_DASH not in text
        assert session["state"] == flowcart.ConvoState.DEAL_CLOSED
        if decision == "review":
            assert "A specialist on our team will look at your item, confirm your offer and call you." in text

    def test_typing_accept_afterwards_confirms_nothing(self, monkeypatch):
        flowcart, session, _ = self._answer(monkeypatch, self._no_offer("review", 34.2))
        posted = []
        import requests

        monkeypatch.setattr(requests, "post", lambda *a, **k: posted.append(a))
        reply = flowcart.process_message(session, "accept", None)
        assert "Deal confirmed" not in reply["text"] and "Amount" not in reply["text"]
        assert posted == []   # the accept route is not even called

    def test_a_missing_figure_can_never_become_a_deal(self):
        from app.webhooks import flowcart

        session = self._session(flowcart)
        session["state"] = flowcart.ConvoState.NEGOTIATING
        for evaluation in ({"opening_offer": None, "currency_code": "KES"}, {"currency_code": "KES"}, {}, None):
            session["state"] = flowcart.ConvoState.NEGOTIATING
            session["evaluation"] = evaluation
            for typed in ("accept", "not happy", "2", "hello"):
                session["state"] = flowcart.ConvoState.NEGOTIATING
                reply = flowcart.process_message(session, typed, None)
                assert "Deal confirmed" not in reply["text"] and "upfront" not in reply["text"], (evaluation, typed)
                assert "confirm your offer and call you" in reply["text"]

    def test_an_offer_is_still_shown_as_before(self, monkeypatch):
        flowcart, session, reply = self._answer(monkeypatch, {
            "session_id": "5ffb52e9-99da-49b2-a6d9-d98228ee0060", "decision": "negotiate",
            "confidence_score": 86.0, "opening_offer": 21000.0, "currency_code": "KES", "condition_grade": "B",
            "price_verification": {"num_sources": 2}})
        assert "*KES 21,000*" in reply["text"] and reply["buttons"]
        assert session["state"] == flowcart.ConvoState.NEGOTIATING


# ---------------------------------------------------------------------------
# The deploy check asserts the new behaviour honestly, for all three markets
# ---------------------------------------------------------------------------
@pytest.fixture
def deploy_check(client, monkeypatch):
    path = BACKEND / "scripts" / "e2e_check.py"
    spec = importlib.util.spec_from_file_location("e2e_check_markets_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _Requests:
        @staticmethod
        def get(url, headers=None, timeout=None, allow_redirects=True):
            return client.get(url.replace(mod.BASE, ""), headers=headers or {}, follow_redirects=allow_redirects)

        @staticmethod
        def post(url, json=None, headers=None, timeout=None):
            return client.post(url.replace(mod.BASE, ""), json=json, headers=headers or {})

    monkeypatch.setattr(mod, "requests", _Requests)
    monkeypatch.setattr(mod, "KEY", ADMIN_KEY)
    monkeypatch.setattr(mod.time, "sleep", lambda s: None)
    mod.results.clear()
    return mod


class TestDeployCheck:
    @pytest.mark.parametrize("country", ["KE", "UG", "NG"])
    def test_it_passes_when_the_customer_is_shown_the_offer(self, deploy_check, country):
        sid = deploy_check.evaluate(country)
        deploy_check.database(country, sid)
        failed = [label for ok, label in deploy_check.results if not ok]
        assert failed == [], failed
        labels = " | ".join(label for _, label in deploy_check.results)
        assert f"{country} offer shown (decision=negotiate)" in labels
        assert "public read-back shows the offer" in labels

    @pytest.mark.parametrize("country", ["KE", "UG", "NG"])
    def test_it_passes_when_the_smoke_item_legitimately_needs_a_person(self, deploy_check, country, monkeypatch):
        # The smoke item is a made-up model: the lookup may find no price for it.
        _no_lookup(monkeypatch)
        sid = deploy_check.evaluate(country)
        deploy_check.database(country, sid)
        failed = [label for ok, label in deploy_check.results if not ok]
        assert failed == [], failed
        labels = " | ".join(label for _, label in deploy_check.results)
        assert f"{country} goes to a person (decision=review)" in labels
        assert "response carries no figure" in labels and "public read-back gives away no figure" in labels

    def test_it_no_longer_asserts_that_uganda_and_nigeria_are_reviewed(self):
        src = (BACKEND / "scripts" / "e2e_check.py").read_text(encoding="utf-8")
        assert "expect_review" not in src and "routed to a person" not in src

    def test_it_fails_if_a_figure_leaks_for_an_item_that_goes_to_a_person(self, deploy_check, monkeypatch):
        _no_lookup(monkeypatch)
        real = router.outcome_service.engine_figure_is_shown
        monkeypatch.setattr(router.outcome_service, "engine_figure_is_shown", lambda *a, **k: True)
        deploy_check.evaluate("UG")
        monkeypatch.setattr(router.outcome_service, "engine_figure_is_shown", real)
        failed = [label for ok, label in deploy_check.results if not ok]
        assert any("response carries no figure" in label for label in failed), deploy_check.results
