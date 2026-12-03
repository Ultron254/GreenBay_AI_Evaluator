"""A customer who is not happy with the price (Nov 2026).

What this locks down:

1. The one improved offer. At most 10% above the first offer, rounded down to
   the market's step, never above the acquisition ceiling and never above what
   the customer asked for. The browser shows it; the accept route enforces it.
2. The three other options. "Talk to our team" emails that market's CX list,
   "List it on GreenBay at my price" stores a listing request and emails that
   market's vendor managers, the 10/90 split is as before.
3. Test records (ZZTEST, ZZSMOKE) never reach a market team.
4. The listing request's life: weekly check-ins, admin key on every staff
   route.
5. Copy: no em dashes, the commission said plainly as 5%, no promise of
   instant payment or reply times, no hard-coded currency.

Everything runs offline: SQLite in memory, the real route handlers, and every
network-facing call (email transport, Airtable, WhatsApp) replaced.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import greenbay_ai_evaluator.api.router as router
from greenbay_ai_evaluator.api.schemas import RejectionChoiceRequest
from greenbay_ai_evaluator.config import CURRENCY_CONFIG
from greenbay_ai_evaluator.models.evaluator_models import ValuationSession
from greenbay_ai_evaluator.models.listing_models import ListingRequest
from greenbay_ai_evaluator.services import listing_request_service as listings
from greenbay_ai_evaluator.services import rejection_email_service as emails
from greenbay_ai_evaluator.services.improved_offer import (
    IMPROVED_OFFER_MAX_UPLIFT,
    clamp_accepted_amount,
    improved_offer,
    improved_offer_cap,
    listing_split,
    round_step_for,
)

BACKEND = Path(__file__).resolve().parents[2]
APP_JS = (BACKEND / "frontend" / "app.js").read_text(encoding="utf-8")
STYLES = (BACKEND / "frontend" / "styles.css").read_text(encoding="utf-8")
ADMIN_KEY = "a-private-key-used-only-in-these-tests"

# The part of app.js this feature owns: from "Not happy with the price" to the
# accept handler.
_SECTION = APP_JS[APP_JS.index(" NOT HAPPY WITH THE PRICE"):APP_JS.index("async function acceptOffer(")]

PHONES = {"KE": "254712345678", "UG": "256772123456", "NG": "2348031234567"}
CURRENCIES = {"KE": "KES", "UG": "UGX", "NG": "NGN"}


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def db():
    from app.database.db import Base
    import app.database.models  # noqa: F401  (registers tables)
    import greenbay_ai_evaluator.models.evaluator_models  # noqa: F401

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


@pytest.fixture
def outbox(monkeypatch):
    """Every way out of the process, replaced. Returns what was sent."""
    import threading

    import greenbay_ai_evaluator.services.airtable_service as airtable
    import greenbay_ai_evaluator.services.email_service as email
    import greenbay_ai_evaluator.services.internal_notification_service as notify

    sent: dict[str, list] = {"emails": [], "airtable": [], "whatsapp": []}

    def fake_send(subject, text_body, html_body, recipients=None):
        sent["emails"].append({"subject": subject, "text": text_body, "html": html_body,
                               "to": list(recipients or [])})
        return True

    monkeypatch.setattr(email, "_send_ses", fake_send)
    monkeypatch.setattr(email, "presign_session_images", lambda vs, **k: [])
    monkeypatch.setattr(airtable, "patch_record_fields",
                        lambda sid, fields: sent["airtable"].append((sid, fields)) or True)
    monkeypatch.setattr(notify, "notify_internal_team", lambda payload: sent["whatsapp"].append(payload))

    class _Inline:  # email workers run on a thread; run them inline instead
        def __init__(self, target=None, daemon=None, **k):
            self._t = target

        def start(self):
            if self._t:
                self._t()

    monkeypatch.setattr(threading, "Thread", _Inline)
    return sent


@pytest.fixture
def settings(monkeypatch):
    """The live settings object with known recipient lists."""
    from app.config import get_settings

    s = get_settings()
    values = {
        "team_notification_emails": "leads-ke@example.test",
        "team_notification_emails_ug": "leads-ug@example.test",
        "team_notification_emails_ng": "leads-ng@example.test",
        "team_notification_emails_test": "tester@example.test",
        "cx_team_emails_ke": "", "cx_team_emails_ug": "", "cx_team_emails_ng": "",
        "vendor_manager_emails_ke": "", "vendor_manager_emails_ug": "", "vendor_manager_emails_ng": "",
    }
    for name, value in values.items():
        monkeypatch.setattr(s, name, value)
    return s


def _session(db, country="KE", **kw) -> ValuationSession:
    fields = dict(
        category="refrigerator", brand="Samsung", model="RT34K5532S8", age_years=2,
        condition_grade="B", seller_name="Wanjiku Kamau", seller_phone=PHONES[country],
        seller_asking_price=None, opening_offer=10_000.0, acquisition_ceiling=13_000.0,
        confidence_score=86.0, decision="negotiate", country=country,
        currency_code=CURRENCIES[country],
    )
    fields.update(kw)
    vs = ValuationSession(**fields)
    db.add(vs)
    db.commit()
    return vs


def _listing_body(country="KE", **kw) -> dict:
    body = dict(
        customer_price=14_000, contact_name="Wanjiku Kamau", contact_phone=PHONES[country],
        contact_email="wanjiku@example.test", area="Kasarani", weekly_checkin_consent=True,
    )
    body.update(kw)
    return body


@pytest.fixture
def client(db, outbox, settings, monkeypatch):
    from app.database.db import get_db
    from greenbay_ai_evaluator.api.listing_router import listing_router

    monkeypatch.setenv("DASHBOARD_KEY", ADMIN_KEY)
    monkeypatch.delenv("READONLY_DASHBOARD_KEY", raising=False)
    monkeypatch.delenv("ALLOW_DEFAULT_DASHBOARD_KEY", raising=False)
    app = FastAPI()
    app.include_router(listing_router, prefix="/tradein")
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _admin():
    return {"X-Admin-Key": ADMIN_KEY}


# ---------------------------------------------------------------------------
# 1. the improved offer: the maths
# ---------------------------------------------------------------------------
class TestImprovedOfferCap:
    def test_the_uplift_is_ten_percent(self):
        assert IMPROVED_OFFER_MAX_UPLIFT == 0.10

    @pytest.mark.parametrize("opening,ceiling,step,expected", [
        (10_000, 13_000, 500, 11_000),       # 10% exactly on a step
        (15_000, 19_500, 500, 16_500),       # 15000 * 1.1 is 16500.000000000002 as a float
        (8_000, 10_400, 500, 8_500),         # 8,800 rounds DOWN: 9,000 would be 12.5%
        (7_500, 9_750, 500, 8_000),          # 8,250 rounds down to 8,000
        (10_000, 10_600, 500, 10_500),       # the ceiling binds before 10%
        (10_000, 10_000, 500, 10_000),       # ceiling at the offer: no room
        (10_000, 9_000, 500, 10_000),        # a ceiling below the offer never lowers it
        (3_000, 3_900, 500, 3_000),          # 10% is under one step: no room
        (780_000, 1_014_000, 10_000, 850_000),   # UGX: 858,000 rounds down
        (335_000, 435_500, 5_000, 365_000),      # NGN: 368,500 rounds down
        (10_000, None, 500, 11_000),         # no ceiling on the row
        (8_200, 10_660, 500, 9_000),         # an opening offer off the step grid
    ])
    def test_cap(self, opening, ceiling, step, expected):
        assert improved_offer_cap(opening, ceiling, step) == expected

    @pytest.mark.parametrize("opening", [5_000, 6_500, 9_000, 12_500, 27_500, 110_000, 780_000])
    @pytest.mark.parametrize("step", [500, 5_000, 10_000])
    def test_never_more_than_ten_percent_and_never_below_the_offer(self, opening, step):
        cap = improved_offer_cap(opening, opening * 1.3, step)
        assert opening <= cap <= opening * 1.10 + 1e-6

    def test_no_offer_means_no_cap(self):
        assert improved_offer_cap(0, 5_000, 500) == 0
        assert improved_offer_cap(None, 5_000, 500) == 0

    def test_round_step_comes_from_the_market(self):
        assert (round_step_for("KE"), round_step_for("UG"), round_step_for("NG")) == (500, 10_000, 5_000)
        assert round_step_for(None) == 500


class TestImprovedOfferForACustomerPrice:
    def test_their_figure_when_it_is_within_the_cap(self):
        assert improved_offer(10_700, 10_000, 13_000, 500) == 10_700

    def test_the_cap_when_their_figure_is_above_it(self):
        assert improved_offer(18_000, 10_000, 13_000, 500) == 11_000

    def test_never_above_what_they_asked(self):
        for asked in (10_100, 10_500, 10_999, 11_000):
            assert improved_offer(asked, 10_000, 13_000, 500) == asked

    def test_nothing_to_improve_when_the_offer_already_covers_it(self):
        assert improved_offer(9_000, 10_000, 13_000, 500) is None
        assert improved_offer(10_000, 10_000, 13_000, 500) is None
        assert improved_offer(None, 10_000, 13_000, 500) is None


class TestServerClampMaths:
    def _clamp(self, amount, **kw):
        args = dict(opening_offer=10_000, acquisition_ceiling=13_000, round_step=500)
        args.update(kw)
        return clamp_accepted_amount(amount, **args)

    def test_a_browser_sending_more_is_cut_to_the_cap(self):
        assert self._clamp(13_000) == 11_000          # the old 30% ceiling no longer works
        assert self._clamp(900_000) == 11_000

    def test_the_opening_offer_and_anything_below_it_pass(self):
        assert self._clamp(10_000) == 10_000
        assert self._clamp(8_000) == 8_000

    def test_a_figure_within_the_cap_is_kept_exactly(self):
        assert self._clamp(10_700, customer_price=10_700) == 10_700

    def test_the_ceiling_binds(self):
        assert self._clamp(11_000, acquisition_ceiling=10_600) == 10_500

    def test_never_above_the_asking_price(self):
        assert self._clamp(11_000, customer_price=10_500) == 10_500

    def test_an_asking_price_below_the_offer_never_lowers_the_offer(self):
        assert self._clamp(10_000, customer_price=6_000) == 10_000
        assert self._clamp(11_000, customer_price=6_000) == 10_000

    def test_an_asking_price_cannot_raise_the_cap(self):
        assert self._clamp(50_000, customer_price=50_000) == 11_000

    def test_market_rounding(self):
        assert self._clamp(900_000, opening_offer=780_000, acquisition_ceiling=1_014_000,
                           round_step=10_000) == 850_000

    def test_partner_floor_is_always_acceptable(self):
        assert self._clamp(500, opening_offer=300, acquisition_ceiling=390, floor_amount=500) == 500
        assert self._clamp(900_000, opening_offer=300, acquisition_ceiling=390, floor_amount=500) == 500

    def test_junk_is_not_an_amount(self):
        assert self._clamp("abc") == 0
        assert self._clamp(-5) == 0


# ---------------------------------------------------------------------------
# 1b. the browser works out the same figures
# ---------------------------------------------------------------------------
_NODE = shutil.which("node")


def _js_function(name: str) -> str:
    start = APP_JS.index(f"function {name}(")
    return APP_JS[start:APP_JS.index("\n}\n", start) + 3]


class TestBrowserAndServerAgree:
    def test_round_steps_match_the_market_config(self):
        for code, cfg in CURRENCY_CONFIG.items():
            block = APP_JS[APP_JS.index(f"    {code}: {{"):]
            block = block[:block.index("copy: {")]
            assert re.search(rf"roundStep: {cfg['round_step']}\b", block), code

    def test_the_browser_uses_the_market_step(self):
        assert "MARKET.roundStep" in _js_function("answerDesiredPrice")

    def test_uplift_constant_matches(self):
        assert re.search(r"const IMPROVED_OFFER_MAX_UPLIFT = 0\.10;", APP_JS)

    @pytest.mark.skipif(_NODE is None, reason="node is not installed")
    def test_same_cap_and_same_answer_on_client_shaped_inputs(self):
        cases = []
        for step in (500, 5_000, 10_000):
            for opening in (3_000, 5_000, 7_500, 8_000, 8_200, 10_000, 15_000, 27_500, 335_000, 780_000):
                for ceiling in (None, 0, opening, opening * 1.06, opening * 1.3):
                    for asked in (opening * 0.8, opening, opening + 100, opening * 1.07, opening * 1.1, opening * 2):
                        cases.append([asked, opening, opening, ceiling, step])
        # the asking price shown as the offer when it is below ours
        cases.append([9_500, 9_000, 10_000, 13_000, 500])
        script = (
            "const IMPROVED_OFFER_MAX_UPLIFT = 0.10;\n"
            + _js_function("improvedOfferCap") + _js_function("improvedOfferFor")
            + "const cases = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
            + "console.log(JSON.stringify(cases.map(c => ["
            + "improvedOfferCap(c[2], c[3], c[4]), improvedOfferFor(c[0], c[1], c[2], c[3], c[4])])));\n"
        )
        out = subprocess.run([_NODE, "-e", script], input=json.dumps(cases),
                             capture_output=True, text=True, timeout=60, check=True)
        results = json.loads(out.stdout)
        assert len(results) == len(cases) > 900
        for (asked, shown, opening, ceiling, step), (js_cap, js_answer) in zip(cases, results):
            cap = improved_offer_cap(opening, ceiling, step)
            assert js_cap == cap, (opening, ceiling, step)
            if asked <= shown:
                assert js_answer == {"kind": "covered", "amount": shown}
            elif asked <= cap:
                assert js_answer == {"kind": "match", "amount": asked}
            else:
                assert js_answer == {"kind": "cap", "amount": cap}
            if shown == opening:
                # the server-side rule gives the same figure (None: nothing to improve)
                assert (improved_offer(asked, opening, ceiling, step) or shown) == js_answer["amount"]
            # whatever the browser shows, the server would store it unchanged
            assert clamp_accepted_amount(
                js_answer["amount"], opening_offer=opening, acquisition_ceiling=ceiling,
                round_step=step, customer_price=asked,
            ) == js_answer["amount"]


# ---------------------------------------------------------------------------
# 1c. the accept route enforces it
# ---------------------------------------------------------------------------
class TestAcceptRouteEnforcesTheCap:
    def test_browser_sending_a_higher_number_is_clamped(self, db, outbox, settings):
        vs = _session(db)
        res = router.accept_offer(vs.id, {"accepted_amount": 13_000}, db)
        assert res.final_offer == 11_000
        assert db.get(ValuationSession, vs.id).final_offer == 11_000

    def test_the_customers_own_figure_is_stored(self, db, outbox, settings):
        vs = _session(db)
        res = router.accept_offer(vs.id, {"accepted_amount": 10_700, "customer_price": 10_700}, db)
        assert res.final_offer == 10_700

    def test_the_ceiling_still_binds(self, db, outbox, settings):
        vs = _session(db, acquisition_ceiling=10_600.0)
        assert router.accept_offer(vs.id, {"accepted_amount": 11_000}, db).final_offer == 10_500

    def test_never_above_the_stored_asking_price(self, db, outbox, settings):
        vs = _session(db, seller_asking_price=10_500.0)
        assert router.accept_offer(vs.id, {"accepted_amount": 11_000}, db).final_offer == 10_500

    def test_never_above_the_price_sent_with_the_accept(self, db, outbox, settings):
        vs = _session(db, seller_asking_price=12_000.0)
        res = router.accept_offer(vs.id, {"accepted_amount": 11_000, "customer_price": 10_500}, db)
        assert res.final_offer == 10_500

    def test_a_made_up_customer_price_gains_nothing(self, db, outbox, settings):
        vs = _session(db)
        res = router.accept_offer(vs.id, {"accepted_amount": 50_000, "customer_price": 50_000}, db)
        assert res.final_offer == 11_000

    @pytest.mark.parametrize("country,opening,ceiling,expected", [
        ("UG", 780_000.0, 1_014_000.0, 850_000),
        ("NG", 335_000.0, 435_500.0, 365_000),
    ])
    def test_rounds_to_the_markets_step(self, db, outbox, settings, country, opening, ceiling, expected):
        vs = _session(db, country=country, opening_offer=opening, acquisition_ceiling=ceiling)
        assert router.accept_offer(vs.id, {"accepted_amount": opening * 3}, db).final_offer == expected

    def test_plain_accept_is_untouched(self, db, outbox, settings):
        vs = _session(db)
        assert router.accept_offer(vs.id, {"accepted_amount": 10_000}, db).final_offer == 10_000
        other = _session(db)
        assert router.accept_offer(other.id, None, db).final_offer == 10_000

    def test_an_asking_price_below_the_offer_is_accepted_as_shown(self, db, outbox, settings):
        vs = _session(db, seller_asking_price=8_000.0, decision="accept")
        assert router.accept_offer(vs.id, {"accepted_amount": 8_000}, db).final_offer == 8_000


# ---------------------------------------------------------------------------
# 2. the choices: who is told
# ---------------------------------------------------------------------------
class TestRecipientLists:
    @pytest.mark.parametrize("country", ["KE", "UG", "NG"])
    def test_default_is_the_markets_lead_recipients(self, settings, country):
        expected = [f"leads-{country.lower()}@example.test"]
        assert emails.team_recipients(emails.CX, country) == expected
        assert emails.team_recipients(emails.VENDOR_MANAGERS, country) == expected

    @pytest.mark.parametrize("country", ["KE", "UG", "NG"])
    def test_each_list_is_set_per_market(self, settings, monkeypatch, country):
        low = country.lower()
        monkeypatch.setattr(settings, f"cx_team_emails_{low}", f"cx-{low}@example.test, cx2-{low}@example.test")
        monkeypatch.setattr(settings, f"vendor_manager_emails_{low}", f"vm-{low}@example.test")
        assert emails.team_recipients(emails.CX, country) == [f"cx-{low}@example.test", f"cx2-{low}@example.test"]
        assert emails.team_recipients(emails.VENDOR_MANAGERS, country) == [f"vm-{low}@example.test"]
        # the other markets are untouched
        for other in {"KE", "UG", "NG"} - {country}:
            assert emails.team_recipients(emails.CX, other) == [f"leads-{other.lower()}@example.test"]

    def test_the_environment_variable_names(self, monkeypatch):
        from app.config import Settings

        names = [f"{team}_{m}" for team in ("CX_TEAM_EMAILS", "VENDOR_MANAGER_EMAILS") for m in ("KE", "UG", "NG")]
        for name in names:
            monkeypatch.setenv(name, f"{name.lower()}@example.test")
        s = Settings(_env_file=None)
        for name in names:
            assert getattr(s, name.lower()) == f"{name.lower()}@example.test"

    def test_blank_by_default_so_the_fallback_applies(self, monkeypatch):
        from app.config import Settings

        for name in ("CX_TEAM_EMAILS_KE", "VENDOR_MANAGER_EMAILS_UG"):
            monkeypatch.delenv(name, raising=False)
        s = Settings(_env_file=None)
        assert s.cx_team_emails_ke == "" and s.vendor_manager_emails_ug == ""

    def test_a_test_record_goes_to_the_tester_only(self, settings, monkeypatch):
        monkeypatch.setattr(settings, "cx_team_emails_ke", "cx-ke@example.test")
        for snap in ({"country": "KE", "model": "ZZTEST fridge"},
                     {"country": "UG", "seller_name": "ZZSMOKE probe"},
                     {"country": "NG", "contact_name": "ZZ TEST"},
                     {"country": "KE", "is_test": True}):
            assert emails.recipients_for(emails.CX, snap) == ["tester@example.test"]
            assert emails.recipients_for(emails.VENDOR_MANAGERS, snap) == ["tester@example.test"]

    def test_a_real_name_containing_zz_is_not_a_test_record(self, settings):
        assert emails.recipients_for(emails.CX, {"country": "KE", "seller_name": "Buzz Test"}) == [
            "leads-ke@example.test"]


class TestTalkToOurTeam:
    @pytest.mark.parametrize("country,offer,ceiling,improved,wanted", [
        ("KE", 10_000.0, 13_000.0, 11_000, 14_000),
        ("UG", 780_000.0, 1_014_000.0, 850_000, 1_200_000),
        ("NG", 335_000.0, 435_500.0, 365_000, 420_000),
    ])
    def test_emails_that_markets_cx_list(self, db, outbox, settings, monkeypatch,
                                         country, offer, ceiling, improved, wanted):
        low = country.lower()
        monkeypatch.setattr(settings, f"cx_team_emails_{low}", f"cx-{low}@example.test")
        monkeypatch.setattr(settings, f"vendor_manager_emails_{low}", f"vm-{low}@example.test")
        vs = _session(db, country=country, opening_offer=offer, acquisition_ceiling=ceiling)
        res = router.rejection_choice(
            vs.id, RejectionChoiceRequest(option="C", customer_asking_price=wanted, improved_offer=improved), db)
        assert res.option == "C"
        assert len(outbox["emails"]) == 1
        mail = outbox["emails"][0]
        assert mail["to"] == [f"cx-{low}@example.test"]
        cur = CURRENCIES[country]
        assert cur in mail["subject"] and f"GB-{vs.id[:8]}" in mail["subject"]
        for needed in ("Samsung RT34K5532S8", f"Our offer: {cur} {offer:,.0f}",
                       f"Improved offer: {cur} {improved:,.0f}", f"Customer's price: {cur} {wanted:,.0f}",
                       "Wanjiku Kamau", PHONES[country], "Talk to our team", f"GB-{vs.id[:8]}"):
            assert needed in mail["text"], needed
        if country != "KE":
            assert "KES" not in mail["text"] and "KES" not in mail["subject"]
        assert f"wa.me/{PHONES[country]}" in mail["html"] and f"tel:+{PHONES[country]}" in mail["html"]

    def test_records_the_choice_and_patches_airtable(self, db, outbox, settings):
        vs = _session(db)
        router.rejection_choice(vs.id, RejectionChoiceRequest(option="C"), db)
        row = db.get(ValuationSession, vs.id)
        assert row.decision == row.final_decision == "rejected_option_C"
        assert outbox["airtable"] == [(vs.id, {"Evaluation Status": "rejected_option_C",
                                               "Customer Decision": "rejected_option_C"})]

    def test_the_improved_offer_reported_is_never_above_the_cap(self, db, outbox, settings):
        vs = _session(db)
        router.rejection_choice(vs.id, RejectionChoiceRequest(option="C", improved_offer=40_000), db)
        assert "KES 11,000" in outbox["emails"][0]["text"] and "40,000" not in outbox["emails"][0]["text"]

    def test_no_improved_offer_is_said_plainly(self, db, outbox, settings):
        vs = _session(db)
        router.rejection_choice(vs.id, RejectionChoiceRequest(option="C"), db)
        text = outbox["emails"][0]["text"]
        assert "Improved offer: None made" in text and "Customer's price: Not given" in text

    def test_message_makes_no_promise_of_a_reply_time(self, db, outbox, settings):
        vs = _session(db)
        msg = router.rejection_choice(vs.id, RejectionChoiceRequest(option="C"), db).message
        assert not re.search(r"shortly|instant|immediately|right away|within \d+ (minutes|hours)", msg, re.I)
        assert "—" not in msg

    def test_a_test_record_emails_the_tester_and_sends_no_whatsapp(self, db, outbox, settings, monkeypatch):
        monkeypatch.setattr(settings, "cx_team_emails_ke", "cx-ke@example.test")
        vs = _session(db, model="ZZSMOKE-PROBE", seller_name="ZZSMOKE")
        router.rejection_choice(vs.id, RejectionChoiceRequest(option="C"), db)
        assert [m["to"] for m in outbox["emails"]] == [["tester@example.test"]]
        assert outbox["emails"][0]["subject"].startswith("[TEST] ")
        assert outbox["whatsapp"] == []

    def test_a_real_record_still_alerts_the_whatsapp_line(self, db, outbox, settings):
        vs = _session(db)
        router.rejection_choice(vs.id, RejectionChoiceRequest(option="C"), db)
        assert outbox["whatsapp"][0]["extra"] == "Option C: Talk to Team"


class TestSplitAndLegacyChoices:
    def test_split_is_as_before_and_goes_to_the_market_team(self, db, outbox, settings, monkeypatch):
        monkeypatch.setattr(settings, "cx_team_emails_ug", "cx-ug@example.test")
        vs = _session(db, country="UG", opening_offer=780_000.0)
        res = router.rejection_choice(vs.id, RejectionChoiceRequest(option="B"), db)
        assert (res.upfront_amount, res.balance_amount) == (78_000, 702_000)
        assert "UGX 78,000" in res.message and "UGX 702,000" in res.message and "KES" not in res.message
        assert db.get(ValuationSession, vs.id).final_decision == "rejected_option_B"
        assert [m["to"] for m in outbox["emails"]] == [["leads-ug@example.test"]]

    @pytest.mark.parametrize("offer, upfront", [
        (24_500.0, 2_500.0),    # banker's rounding gave 2,400 + 22,000 = 24,400
        (21_500.0, 2_200.0),
        (20_000.0, 2_000.0),
        (5_400.0, 500.0),
        (670_000.0, 67_000.0),
        (235_000.0, 23_500.0),
    ])
    def test_split_adds_up_to_the_offer(self, db, outbox, settings, offer, upfront):
        vs = _session(db, opening_offer=offer)
        res = router.rejection_choice(vs.id, RejectionChoiceRequest(option="B"), db)
        assert (res.upfront_amount, res.balance_amount) == (upfront, offer - upfront)
        assert res.upfront_amount + res.balance_amount == offer

    @pytest.mark.skipif(_NODE is None, reason="node is not installed")
    def test_the_wizard_shows_the_split_the_server_records(self, db, outbox, settings):
        body = _js_function("showOtherOptions")
        lines = [ln.strip() for ln in body.splitlines() if ln.strip().startswith(("const upfront", "const balance"))]
        assert len(lines) == 2, lines
        offers = [24_500, 21_500, 20_000, 5_400, 670_000, 235_000, 27_500, 8_200]
        script = ("const offers = %s;\nconsole.log(JSON.stringify(offers.map(offer => { %s return [upfront, balance]; })));"
                  % (json.dumps(offers), " ".join(lines)))
        out = subprocess.run([_NODE, "-e", script], capture_output=True, text=True, timeout=60, check=True)
        for offer, (js_up, js_bal) in zip(offers, json.loads(out.stdout)):
            vs = _session(db, opening_offer=float(offer))
            res = router.rejection_choice(vs.id, RejectionChoiceRequest(option="B"), db)
            assert (js_up, js_bal) == (res.upfront_amount, res.balance_amount), offer

    def test_a_bare_option_a_reaches_the_vendor_managers(self, db, outbox, settings, monkeypatch):
        monkeypatch.setattr(settings, "vendor_manager_emails_ng", "vm-ng@example.test")
        vs = _session(db, country="NG")
        res = router.rejection_choice(vs.id, RejectionChoiceRequest(option="A"), db)
        assert [m["to"] for m in outbox["emails"]] == [["vm-ng@example.test"]]
        assert "collection" not in res.message.lower()      # the item stays with the customer

    def test_an_accepted_offer_cannot_be_turned_into_a_rejection(self, db, outbox, settings):
        vs = _session(db)
        router.accept_offer(vs.id, {"accepted_amount": 10_000}, db)
        outbox["emails"].clear()
        for option in ("A", "B", "C"):
            with pytest.raises(HTTPException) as e:
                router.rejection_choice(vs.id, RejectionChoiceRequest(option=option), db)
            assert e.value.status_code == 409
        assert db.get(ValuationSession, vs.id).final_decision == "accepted"
        assert outbox["emails"] == []

    def test_unknown_session_is_a_404(self, db, outbox, settings):
        with pytest.raises(HTTPException) as e:
            router.rejection_choice("no-such-session", RejectionChoiceRequest(option="C"), db)
        assert e.value.status_code == 404


# ---------------------------------------------------------------------------
# 3. list it on GreenBay at my price
# ---------------------------------------------------------------------------
class TestListingRequestIsStored:
    def test_stores_everything_the_team_needs(self, client, db, outbox):
        vs = _session(db)
        before = datetime.now(timezone.utc)
        r = client.post(f"/tradein/{vs.id}/listing-request",
                        json=_listing_body(improved_offer=11_000, contact_phone="0712 345 678"))
        assert r.status_code == 200, r.text
        out = r.json()
        row = db.query(ListingRequest).one()
        assert re.fullmatch(r"GBL-[2-9A-HJ-KM-NP-Z]{6}", row.reference) and out["reference"] == row.reference
        assert (row.valuation_session_id, row.country, row.currency_code) == (vs.id, "KE", "KES")
        assert row.item_summary == "Samsung RT34K5532S8 refrigerator"
        assert (row.customer_price, row.commission_pct) == (14_000, 5.0)
        assert (row.opening_offer, row.improved_offer) == (10_000, 11_000)
        assert (row.contact_name, row.contact_phone) == ("Wanjiku Kamau", "254712345678")
        assert (row.contact_email, row.contact_area) == ("wanjiku@example.test", "Kasarani")
        assert row.consent_weekly_checkin is True and row.consent_at is not None
        assert (row.status, row.is_test, row.checkin_count) == ("open", False, 0)
        created = listings._aware(row.created_at)
        assert before - timedelta(seconds=5) <= created <= datetime.now(timezone.utc)
        assert listings._aware(row.next_checkin_due) == created + timedelta(days=7)
        assert row.last_checkin_at is None

    def test_the_customer_keeps_95_percent(self, client, db, outbox):
        vs = _session(db)
        out = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body()).json()
        assert (out["commission_pct"], out["customer_receives"], out["platform_fee"]) == (5.0, 13_300, 700)
        assert out["currency"] == "KES" and out["status"] == "open"
        assert "95%" in out["message"] and "5% platform fee" in out["message"]
        assert out["reference"] in out["message"]
        assert listings.LISTING_COMMISSION_PCT == 5.0
        assert listing_split(25_000, 5) == (23_750, 1_250)

    def test_writes_the_choice_to_the_evaluation_and_airtable(self, client, db, outbox):
        vs = _session(db)
        client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body())
        row = db.get(ValuationSession, vs.id)
        assert row.decision == row.final_decision == "rejected_option_A"
        assert outbox["airtable"] == [(vs.id, {"Evaluation Status": "rejected_option_A",
                                               "Customer Decision": "rejected_option_A"})]

    @pytest.mark.parametrize("country", ["KE", "UG", "NG"])
    def test_emails_that_markets_vendor_managers(self, client, db, outbox, settings, monkeypatch, country):
        low = country.lower()
        monkeypatch.setattr(settings, f"vendor_manager_emails_{low}", f"vm-{low}@example.test")
        monkeypatch.setattr(settings, f"cx_team_emails_{low}", f"cx-{low}@example.test")
        vs = _session(db, country=country)
        r = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body(country))
        assert r.status_code == 200, r.text
        assert [m["to"] for m in outbox["emails"]] == [[f"vm-{low}@example.test"]]
        mail = outbox["emails"][0]
        cur = CURRENCIES[country]
        assert cur in mail["subject"] and r.json()["reference"] in mail["subject"]
        assert f"{cur} 14,000" in mail["text"] and PHONES[country] in mail["text"]
        if country != "KE":
            assert "KES" not in mail["text"] and "KES" not in mail["subject"]

    def test_a_second_submit_updates_the_listing_and_emails_once(self, client, db, outbox):
        vs = _session(db)
        first = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body()).json()
        second = client.post(f"/tradein/{vs.id}/listing-request",
                             json=_listing_body(customer_price=15_000)).json()
        assert second["reference"] == first["reference"]
        assert db.query(ListingRequest).count() == 1
        assert db.query(ListingRequest).one().customer_price == 15_000
        assert len(outbox["emails"]) == 1

    def test_the_improved_offer_stored_is_never_above_the_cap(self, client, db, outbox):
        vs = _session(db)
        client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body(improved_offer=99_000))
        assert db.query(ListingRequest).one().improved_offer == 11_000


class TestListingRequestIsRefused:
    @pytest.mark.parametrize("change", [
        {"weekly_checkin_consent": False},
        {"weekly_checkin_consent": None},
        {"area": ""},
        {"contact_name": "W"},
        {"contact_phone": "12345"},
        {"contact_email": "not-an-email"},
        {"customer_price": 0},
        {"customer_price": -100},
        {"is_admin": True},
    ])
    def test_bad_form_is_a_422_and_stores_nothing(self, client, db, outbox, change):
        vs = _session(db)
        r = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body(**change))
        assert r.status_code == 422, r.text
        assert db.query(ListingRequest).count() == 0 and outbox["emails"] == []
        assert db.get(ValuationSession, vs.id).final_decision is None

    def test_the_tick_box_is_required(self, client, db, outbox):
        vs = _session(db)
        body = _listing_body()
        del body["weekly_checkin_consent"]
        assert client.post(f"/tradein/{vs.id}/listing-request", json=body).status_code == 422

    def test_email_is_optional(self, client, db, outbox):
        vs = _session(db)
        r = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body(contact_email=None))
        assert r.status_code == 200 and db.query(ListingRequest).one().contact_email is None

    def test_unknown_session(self, client, db, outbox):
        assert client.post("/tradein/nope/listing-request", json=_listing_body()).status_code == 404

    @pytest.mark.parametrize("fields", [
        {"final_decision": "accepted", "decision": "accepted"},
        {"decision": "reject"},
        {"partner_id": "mika"},
    ])
    def test_what_cannot_be_listed(self, client, db, outbox, fields):
        vs = _session(db, **fields)
        r = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body())
        assert r.status_code == 409 and "—" not in r.json()["detail"]
        assert db.query(ListingRequest).count() == 0 and outbox["emails"] == []

    def test_tags_are_stripped_from_free_text(self, client, db, outbox):
        vs = _session(db)
        client.post(f"/tradein/{vs.id}/listing-request",
                    json=_listing_body(contact_name="<b>Wanjiku</b>", area="<script>x</script>Kasarani"))
        row = db.query(ListingRequest).one()
        assert "<" not in row.contact_name and "<" not in row.contact_area


class TestListingTestRecords:
    @pytest.mark.parametrize("session_fields,body", [
        ({"model": "ZZTEST-1"}, {}),
        ({"seller_name": "ZZSMOKE"}, {}),
        ({}, {"contact_name": "ZZTEST Probe"}),
    ])
    def test_emails_nobody_real(self, client, db, outbox, settings, monkeypatch, session_fields, body):
        monkeypatch.setattr(settings, "vendor_manager_emails_ke", "vm-ke@example.test")
        vs = _session(db, **session_fields)
        r = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body(**body))
        assert r.status_code == 200, r.text
        assert db.query(ListingRequest).one().is_test is True
        assert [m["to"] for m in outbox["emails"]] == [["tester@example.test"]]
        assert outbox["emails"][0]["subject"].startswith("[TEST] ")
        assert outbox["whatsapp"] == []

    def test_no_tester_configured_means_nothing_is_sent(self, client, db, outbox, settings, monkeypatch):
        monkeypatch.setattr(settings, "team_notification_emails_test", "")
        vs = _session(db, model="ZZTEST-1")
        assert client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body()).status_code == 200
        assert outbox["emails"] == []

    def test_left_out_of_the_staff_lists(self, client, db, outbox):
        real = _session(db)
        probe = _session(db, model="ZZTEST-1")
        client.post(f"/tradein/{real.id}/listing-request", json=_listing_body())
        client.post(f"/tradein/{probe.id}/listing-request", json=_listing_body())
        rows = client.get("/tradein/admin/listing-requests", headers=_admin()).json()
        assert rows["count"] == 1 and rows["listing_requests"][0]["valuation_session_id"] == real.id
        with_tests = client.get("/tradein/admin/listing-requests?include_test=true", headers=_admin()).json()
        assert with_tests["count"] == 2
        for row in db.query(ListingRequest).all():
            row.next_checkin_due = datetime.now(timezone.utc) - timedelta(days=1)
        db.commit()
        assert client.get("/tradein/admin/listing-requests/due", headers=_admin()).json()["count"] == 1


# ---------------------------------------------------------------------------
# 4. staff routes: admin key, weekly check-ins
# ---------------------------------------------------------------------------
_STAFF_CALLS = [
    ("get", "/tradein/admin/listing-requests", None),
    ("get", "/tradein/admin/listing-requests/due", None),
    ("post", "/tradein/admin/listing-requests/GBL-AAAAAA/check-in",
     {"outcome": "still_available", "staff_name": "Achieng"}),
]


class TestStaffRoutesNeedTheAdminKey:
    @pytest.mark.parametrize("method,path,body", _STAFF_CALLS)
    def test_no_key_or_a_wrong_key_is_forbidden(self, client, method, path, body):
        kwargs = {"json": body} if body else {}
        assert getattr(client, method)(path, **kwargs).status_code == 403
        assert getattr(client, method)(path, headers={"X-Admin-Key": "wrong"}, **kwargs).status_code == 403

    @pytest.mark.parametrize("method,path,body", _STAFF_CALLS)
    def test_the_read_only_key_is_not_enough(self, client, monkeypatch, method, path, body):
        monkeypatch.setenv("READONLY_DASHBOARD_KEY", "a-read-only-key-for-these-tests")
        kwargs = {"json": body} if body else {}
        r = getattr(client, method)(path, headers={"X-Admin-Key": "a-read-only-key-for-these-tests"}, **kwargs)
        assert r.status_code == 403

    @pytest.mark.parametrize("method,path,body", _STAFF_CALLS)
    def test_a_public_key_value_opens_nothing(self, client, monkeypatch, method, path, body):
        monkeypatch.setenv("DASHBOARD_KEY", "greenbay-admin-2026")
        kwargs = {"json": body} if body else {}
        r = getattr(client, method)(path, headers={"X-Admin-Key": "greenbay-admin-2026"}, **kwargs)
        assert r.status_code == 503

    def test_every_staff_route_declares_the_staff_gate(self):
        # 30 Nov 2026: staff sign in with Google. The gate is verify_staff: the
        # admin key OR a staff session (the three tests above still hold for keys).
        from greenbay_ai_evaluator.api.listing_router import listing_router
        from greenbay_ai_evaluator.api.staff_auth import verify_staff

        staff = [r for r in listing_router.routes if "/admin/" in r.path]
        assert len(staff) == 3
        for route in staff:
            assert verify_staff in [d.call for d in route.dependant.dependencies], route.path

    def test_the_customer_route_is_not_shadowed_by_the_session_wildcard(self):
        src = (BACKEND / "app" / "main.py").read_text(encoding="utf-8")
        assert src.index("include_router(listing_router") < src.index("include_router(evaluator_router")


class TestWeeklyCheckIns:
    def _listing(self, client, db, **kw) -> str:
        vs = _session(db, **kw)
        return client.post(f"/tradein/{vs.id}/listing-request",
                           json=_listing_body(kw.get("country", "KE"))).json()["reference"]

    def _make_due(self, db, ref, days=1):
        row = db.query(ListingRequest).filter_by(reference=ref).one()
        row.next_checkin_due = datetime.now(timezone.utc) - timedelta(days=days)
        db.commit()

    def _checkin(self, client, ref, **body):
        body.setdefault("staff_name", "Achieng")
        return client.post(f"/tradein/admin/listing-requests/{ref}/check-in", json=body, headers=_admin())

    def test_a_new_listing_is_listed_but_not_yet_due(self, client, db):
        ref = self._listing(client, db)
        rows = client.get("/tradein/admin/listing-requests", headers=_admin()).json()
        assert [r["reference"] for r in rows["listing_requests"]] == [ref]
        row = rows["listing_requests"][0]
        assert row["contact_phone"] == PHONES["KE"] and row["customer_receives"] == 13_300
        assert client.get("/tradein/admin/listing-requests/due", headers=_admin()).json()["count"] == 0

    def test_due_after_seven_days_most_overdue_first(self, client, db):
        a, b = self._listing(client, db), self._listing(client, db)
        self._make_due(db, a, days=2)
        self._make_due(db, b, days=9)
        due = client.get("/tradein/admin/listing-requests/due", headers=_admin()).json()
        assert [r["reference"] for r in due["listing_requests"]] == [b, a]
        assert [r["days_overdue"] for r in due["listing_requests"]] == [9, 2]
        assert due["checkin_interval_days"] == 7

    def test_filter_by_country(self, client, db):
        ke, ug = self._listing(client, db), self._listing(client, db, country="UG")
        self._make_due(db, ke)
        self._make_due(db, ug)
        due = client.get("/tradein/admin/listing-requests/due?country=ug", headers=_admin()).json()
        assert [r["reference"] for r in due["listing_requests"]] == [ug]
        rows = client.get("/tradein/admin/listing-requests?country=KE", headers=_admin()).json()
        assert [r["reference"] for r in rows["listing_requests"]] == [ke]

    def test_still_available_moves_the_next_check_in_seven_days_on(self, client, db):
        ref = self._listing(client, db)
        self._make_due(db, ref)
        before = datetime.now(timezone.utc)
        r = self._checkin(client, ref, outcome="still_available", note="Still in the kitchen, works")
        assert r.status_code == 200, r.text
        row = db.query(ListingRequest).filter_by(reference=ref).one()
        due = listings._aware(row.next_checkin_due)
        assert before + timedelta(days=7) - timedelta(seconds=5) <= due <= datetime.now(timezone.utc) + timedelta(days=7)
        assert (row.status, row.checkin_count, row.last_checkin_outcome) == ("open", 1, "still_available")
        assert (row.last_checkin_by, row.last_checkin_note) == ("Achieng", "Still in the kitchen, works")
        assert row.checkin_log[0]["outcome"] == "still_available"
        assert client.get("/tradein/admin/listing-requests/due", headers=_admin()).json()["count"] == 0

    def test_price_changed_needs_and_stores_the_new_price(self, client, db):
        ref = self._listing(client, db)
        assert self._checkin(client, ref, outcome="price_changed").status_code == 422
        r = self._checkin(client, ref, outcome="price_changed", new_price=12_500)
        assert r.status_code == 200 and r.json()["customer_price"] == 12_500
        assert r.json()["customer_receives"] == 11_875 and r.json()["status"] == "open"
        row = db.query(ListingRequest).filter_by(reference=ref).one()
        assert row.checkin_log[-1]["old_price"] == 14_000 and row.checkin_log[-1]["price"] == 12_500
        assert row.next_checkin_due is not None

    @pytest.mark.parametrize("outcome,status", [
        ("sold_elsewhere", "sold_elsewhere"), ("withdrawn", "withdrawn"), ("sold_on_greenbay", "sold"),
    ])
    def test_an_outcome_that_ends_the_listing_closes_it(self, client, db, outcome, status):
        ref = self._listing(client, db)
        self._make_due(db, ref)
        r = self._checkin(client, ref, outcome=outcome)
        assert r.status_code == 200 and r.json()["status"] == status
        assert r.json()["next_checkin_due"] is None and r.json()["closed_at"] is not None
        assert client.get("/tradein/admin/listing-requests/due", headers=_admin()).json()["count"] == 0
        assert client.get("/tradein/admin/listing-requests", headers=_admin()).json()["count"] == 0
        closed = client.get(f"/tradein/admin/listing-requests?status={status}", headers=_admin()).json()
        assert closed["count"] == 1
        # and a closed listing takes no more check-ins
        assert self._checkin(client, ref, outcome="still_available").status_code == 409

    def test_three_missed_check_ins_make_it_stale_and_an_answer_reopens_it(self, client, db):
        ref = self._listing(client, db)
        for expected in ("open", "open", "stale"):
            assert self._checkin(client, ref, outcome="no_answer").json()["status"] == expected
        assert client.get("/tradein/admin/listing-requests?status=stale", headers=_admin()).json()["count"] == 1
        reopened = self._checkin(client, ref, outcome="still_available").json()
        assert reopened["status"] == "open" and reopened["missed_checkins"] == 0
        assert reopened["next_checkin_due"] is not None and reopened["checkin_count"] == 4

    def test_bad_check_ins(self, client, db):
        ref = self._listing(client, db)
        assert self._checkin(client, ref, outcome="eaten by a goat").status_code == 422
        assert self._checkin(client, ref, outcome="still_available", staff_name="").status_code == 422
        assert self._checkin(client, "GBL-NOPE22", outcome="still_available").status_code == 404
        assert client.get("/tradein/admin/listing-requests?status=bogus", headers=_admin()).status_code == 422
        assert db.query(ListingRequest).one().checkin_count == 0

    def test_reference_is_case_insensitive(self, client, db):
        ref = self._listing(client, db)
        assert self._checkin(client, ref.lower(), outcome="still_available").status_code == 200

    def test_a_new_listing_can_follow_a_withdrawn_one(self, client, db):
        vs = _session(db)
        first = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body()).json()["reference"]
        self._checkin(client, first, outcome="withdrawn")
        second = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body()).json()["reference"]
        assert second != first and db.query(ListingRequest).count() == 2


# ---------------------------------------------------------------------------
# 5. the emails are actionable and honest
# ---------------------------------------------------------------------------
def _listing_snapshot(**kw) -> dict:
    snap = dict(
        reference="GBL-7K3QXM", valuation_session_id="1234abcd-0000", country="UG", currency_code="UGX",
        item_summary="Hisense H55 tv monitor", model="H55", condition_grade="B",
        opening_offer=780_000, improved_offer=850_000, customer_price=1_200_000, commission_pct=5.0,
        contact_name="Nakato Aisha", contact_phone="256772123456", contact_email="nakato@example.test",
        contact_area="Ntinda, Kampala", consent_at=datetime(2026, 11, 30, tzinfo=timezone.utc),
        next_checkin_due=datetime(2026, 12, 7, tzinfo=timezone.utc), image_urls=["https://img.test/1.jpg"],
    )
    snap.update(kw)
    return snap


class TestListingEmail:
    def test_subject_has_country_item_price_and_reference(self):
        subject, _, _ = emails.build_listing_request_email(_listing_snapshot())
        assert subject == "[GreenBay Uganda] Listing request: Hisense H55 tv monitor, UGX 1,200,000 (GBL-7K3QXM)"

    def test_says_who_to_call_and_what_they_chose(self):
        _, text, html = emails.build_listing_request_email(_listing_snapshot())
        assert text.startswith("Nakato Aisha wants to list this item on GreenBay at UGX 1,200,000. Call 256772123456")
        assert "Customer chose: List it on GreenBay at their own price" in text
        assert "Who to call: Nakato Aisha" in text and "Area or town: Ntinda, Kampala" in text
        assert "wa.me/256772123456" in html and "tel:+256772123456" in html

    def test_states_the_commission_plainly(self):
        _, text, _ = emails.build_listing_request_email(_listing_snapshot())
        assert "5% platform fee, taken only when it sells: UGX 60,000" in text
        assert "The customer keeps 95%: UGX 1,140,000" in text

    def test_states_the_weekly_check_in_duty(self):
        _, text, _ = emails.build_listing_request_email(_listing_snapshot())
        assert "Weekly check-in: Your duty." in text
        assert "agreed to a weekly call or WhatsApp on 30 Nov 2026" in text
        assert "First check-in due 07 Dec 2026" in text
        assert "With the customer until it sells" in text
        # 30 Nov 2026: check-ins are recorded on the Listings tab of the staff
        # page (staff sign in with Google), not by calling the route with a key.
        assert "Record each check-in on the Listings tab of the evaluations page (reference GBL-7K3QXM)." in text
        assert "admin key" not in text

    def test_shows_both_offers_and_the_photos(self):
        _, text, html = emails.build_listing_request_email(_listing_snapshot())
        assert "Our offer: UGX 780,000" in text and "Improved offer: UGX 850,000" in text
        assert "Photos: 1 attached below" in text and "https://img.test/1.jpg" in html

    def test_photos_are_reported_honestly(self):
        _, none, _ = emails.build_listing_request_email(_listing_snapshot(image_urls=[]))
        assert "none submitted" in none
        _, lost, _ = emails.build_listing_request_email(_listing_snapshot(image_urls=[], image_s3_keys=["k"]))
        assert "S3" in lost and "none submitted" not in lost

    def test_customer_text_cannot_inject_markup(self):
        _, text, html = emails.build_listing_request_email(
            _listing_snapshot(contact_name="<img src=x onerror=alert(1)>", contact_area="A & B <b>"))
        assert "<img src=x" not in html and "<b>" not in html
        assert "A & B" in text

    def test_test_records_are_marked(self):
        subject, _, _ = emails.build_listing_request_email(_listing_snapshot(model="ZZTEST-9"))
        assert subject.startswith("[TEST] [GreenBay Uganda] ")


class TestCxEmail:
    def _snap(self, **kw):
        snap = dict(
            id="abcd1234-ffff", brand="LG", model="GR-B202", category="refrigerator", age_years=3.0,
            condition_grade="C", seller_name="Chiamaka Obi", seller_phone="2348031234567",
            seller_asking_price=400_000, opening_offer=335_000, country="NG", currency_code="NGN",
            image_urls=[], customer_price=420_000, improved_offer=365_000,
        )
        snap.update(kw)
        return snap

    def test_subject_has_country_item_price_and_reference(self):
        subject, _, _ = emails.build_cx_callback_email(self._snap())
        assert subject == "[GreenBay Nigeria] Call back: LG GR-B202 refrigerator, offer NGN 335,000 (GB-abcd1234)"

    def test_has_everything_needed_to_call_back(self):
        _, text, html = emails.build_cx_callback_email(self._snap())
        assert text.startswith("Chiamaka Obi turned down our offer and asked to talk to our team. Call 2348031234567.")
        for line in ("Customer chose: Talk to our team", "Who to call: Chiamaka Obi",
                     "Item: LG GR-B202 refrigerator", "Our offer: NGN 335,000",
                     "Improved offer: NGN 365,000", "Customer's price: NGN 420,000",
                     "Photos: none submitted by the customer", "Age: 3 years", "Condition: Grade C"):
            assert line in text, line
        assert "wa.me/2348031234567" in html

    def test_falls_back_to_the_step_three_asking_price(self):
        _, text, _ = emails.build_cx_callback_email(self._snap(customer_price=None))
        assert "Customer's price: NGN 400,000" in text

    def test_a_missing_phone_is_said_plainly(self):
        _, text, html = emails.build_cx_callback_email(self._snap(seller_phone=""))
        assert "No phone was captured." in text and "wa.me" not in html

    def test_no_em_dashes_in_either_email(self):
        for parts in (emails.build_cx_callback_email(self._snap()),
                      emails.build_cx_callback_email(self._snap(seller_phone="", customer_price=None,
                                                                 seller_asking_price=None, improved_offer=None)),
                      emails.build_listing_request_email(_listing_snapshot()),
                      emails.build_listing_request_email(_listing_snapshot(contact_email=None, improved_offer=None))):
            for part in parts:
                assert "—" not in part and "–" not in part


# ---------------------------------------------------------------------------
# 6. copy and screens
# ---------------------------------------------------------------------------
class TestCopyRules:
    def test_no_em_dashes_on_the_new_screens(self):
        assert "—" not in _SECTION and "–" not in _SECTION

    def test_no_em_dashes_anywhere_the_customer_reads_in_the_wizard(self):
        # Comments may use them; nothing the page shows or the chat panel says may.
        code = re.sub(r"/\*.*?\*/", "", APP_JS, flags=re.S)
        code = re.sub(r"(?m)^\s*//.*$", "", code)
        assert [ln.strip()[:80] for ln in code.splitlines() if "—" in ln or "–" in ln] == []

    def test_commission_is_five_percent_in_the_browser_too(self):
        assert re.search(r"const LISTING_COMMISSION_PCT = 5;", APP_JS)
        assert "const LISTING_KEEPS_PCT = 100 - LISTING_COMMISSION_PCT;" in APP_JS

    def test_the_three_short_lines(self):
        form = _SECTION[_SECTION.index("function openListingForm"):_SECTION.index("function readListingForm")]
        for line in (
            "<li>The item stays with you until it sells.</li>",
            "<li>When a buyer pays your price, you receive ${LISTING_KEEPS_PCT}%. "
            "GreenBay keeps a ${LISTING_COMMISSION_PCT}% platform fee.</li>",
            "<li>We check in each week to confirm it is still available and in good condition.</li>",
        ):
            assert line in form, line

    def test_the_question_and_the_two_answers(self):
        assert "What price did you have in mind?" in _SECTION
        assert "match: 'We can do'," in _SECTION and "cap: 'The most we can offer is'," in _SECTION
        assert "Still not right? You have other options." in _SECTION

    def test_currency_is_never_hard_coded(self):
        assert not re.search(r"(?<!format)(KES|UGX|NGN)", _SECTION)
        assert "curSym()" in _SECTION

    def test_no_promise_of_instant_payment_or_a_reply_time(self):
        banned = r"instant|immediately|right away|shortly|same day|within \d+ (minutes|hours)|24 hours"
        assert not re.search(banned, _SECTION, re.I)
        import inspect

        from greenbay_ai_evaluator.api import listing_router as lr
        assert not re.search(banned, inspect.getsource(lr.create_listing_request), re.I)

    def test_server_messages_have_no_em_dash(self, client, db, outbox):
        vs = _session(db)
        out = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body()).json()
        assert "—" not in out["message"]
        other = _session(db)
        for option in ("A", "C"):
            assert "—" not in router.rejection_choice(other.id, RejectionChoiceRequest(option=option), db).message


class TestScreens:
    def test_the_offer_card_keeps_both_buttons(self):
        show = APP_JS[APP_JS.index("function showResults(data)"):APP_JS.index("function submitExpertFeedback")]
        assert 'onclick="acceptOffer(${offer})"' in show
        assert 'onclick="showRejectionOptions()">Not happy with the price?</button>' in show

    def test_the_improved_offer_is_never_agreed_in_the_browser(self):
        body = _js_function("answerDesiredPrice")
        assert 'onclick="acceptOffer(${answer.amount})"' in body
        assert "showPickupDropoffChoice" not in body and "status = 'accepted'" not in body

    def test_one_improvement_only(self):
        body = _js_function("answerDesiredPrice")
        assert "neg.status = 'improved'" in body and "input.disabled = true" in body
        for gone in ("function submitCounterOffer", "function handleNegotiationResponse", "maxRounds"):
            assert gone not in APP_JS

    def test_the_accept_sends_the_price_the_customer_named(self):
        accept = APP_JS[APP_JS.index("async function acceptOffer("):]
        assert "customer_price: state.negotiation.customerPrice || null" in accept[:2500]

    def test_three_options_with_the_listing_card_first_and_primary(self):
        body = _js_function("showOtherOptions")
        first, second, third = (body.index('onclick="openListingForm()"'),
                                body.index("selectRejectionOption('C')"),
                                body.index("selectRejectionOption('B')"))
        assert first < second < third
        assert 'class="choice-card choice-card--feature" onclick="openListingForm()"' in body
        assert body.count('class="choice-card') == 3

    def test_the_listing_form_fields(self):
        form = _SECTION[_SECTION.index("function openListingForm"):_SECTION.index("function readListingForm")]
        for field in ("listingPrice", "listingName", "listingPhone", "listingEmail", "listingArea", "listingConsent"):
            assert f'id="{field}"' in form, field
        assert '<input type="checkbox" id="listingConsent">' in form
        assert "(optional)" in form[form.index('for="listingEmail"'):form.index('id="listingEmail"')]
        # prefilled from step 4 through the DOM, never through the markup
        assert "getElementById('listingName').value = a.sellerName" in form
        assert "getElementById('listingPhone').value = a.sellerPhone" in form
        assert "${a.sellerName" not in form and "${escapeHtml(a.sellerName" not in form

    def test_the_form_checks_the_tick_box_and_sends_the_consent(self):
        read = _js_function("readListingForm")
        assert "getElementById('listingConsent')?.checked" in read
        assert "weekly_checkin_consent: true" in read
        assert "isValidPhone(" in read and "MARKET.copy.phoneError" in read

    def test_a_listing_is_only_confirmed_with_a_reference_from_the_server(self):
        submit = APP_JS[APP_JS.index("async function submitListingRequest("):APP_JS.index("function showListingConfirmed(")]
        assert "/listing-request`" in submit
        ok = submit[submit.index("if (resp.ok)"):]
        assert ok.index("result.reference") < ok.index("showListingConfirmed(")
        assert "nothing has been recorded" in submit and "wa.me" in submit

    def test_talk_to_our_team_keeps_the_whatsapp_link_and_sends_the_prices(self):
        select = APP_JS[APP_JS.index("async function selectRejectionOption("):APP_JS.index("function showRejectionRecorded(")]
        assert "customer_asking_price: neg.customerPrice || a.price || null" in select
        assert "improved_offer: neg.improvedOffer || null" in select
        recorded = _js_function("showRejectionRecorded")
        assert "https://wa.me/${MARKET.whatsapp}?text=" in recorded and "Open WhatsApp" in recorded

    def test_works_where_there_are_no_outlets(self):
        # Uganda and Nigeria have outlets: []; nothing on these screens reads them.
        assert "outlets" not in _SECTION

    def test_partner_pages_never_reach_these_screens(self):
        show = APP_JS[APP_JS.index("function showResults(data)"):APP_JS.index("function submitExpertFeedback")]
        assert show.index("if (partnerRender('offer', data, { offer, currency })) return;") < show.index(
            'onclick="showRejectionOptions()"')
        partner_js = (BACKEND / "frontend" / "partner.js").read_text(encoding="utf-8")
        assert "showRejectionOptions" not in partner_js and "openListingForm" not in partner_js

    def test_tap_targets_and_focus_states(self):
        css = STYLES[STYLES.index("/* ---------- Not happy with the price"):STYLES.index("/* Outlets */")]
        assert ".check-row input:focus-visible { outline: 3px solid var(--ring); outline-offset: 2px; }" in css
        check_row = css[css.index(".check-row {"):css.index("}", css.index(".check-row {"))]
        assert "min-height: 44px" in check_row
        for rule in (".price-ask-row .btn", ".reoffer .btn"):
            block = css[css.index(rule):css.index("}", css.index(rule))]
            assert "min-height: 52px" in block, rule
        # a message line that is always present, so an error moves nothing
        assert re.search(r"\.field-msg \{[^}]*min-height: 21px", css)
        assert "var(--grad)" not in css      # the brand gradient stays on the hero word only


# ---------------------------------------------------------------------------
# 7. migration v650_listing_requests
# ---------------------------------------------------------------------------
class TestMigration:
    def _load(self):
        import importlib.util

        path = BACKEND / "alembic" / "versions" / "v6_5_0_add_listing_requests.py"
        spec = importlib.util.spec_from_file_location("v650", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _run(self, engine, fn="upgrade"):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        mod = self._load()
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                getattr(mod, fn)()
        return mod

    def test_follows_the_partner_migration(self):
        pytest.importorskip("alembic")
        mod = self._load()
        assert (mod.revision, mod.down_revision) == ("v650_listing_requests", "v640_partners")

    def test_the_chain_has_one_head(self):
        versions = BACKEND / "alembic" / "versions"
        revs, downs = set(), set()
        for path in versions.glob("*.py"):
            src = path.read_text(encoding="utf-8")
            revs.update(re.findall(r"^revision(?:: str)? = ['\"]([^'\"]+)['\"]", src, re.M))
            for line in re.findall(r"^down_revision[^=]*= (.+)$", src, re.M):
                downs.update(re.findall(r"['\"]([^'\"]+)['\"]", line))
        assert "v650_listing_requests" in revs
        assert len(revs - downs) == 1, f"more than one migration head: {sorted(revs - downs)}"

    def test_creates_the_table_matching_the_model_and_is_idempotent(self):
        pytest.importorskip("alembic")
        from sqlalchemy import inspect

        from app.database.db import Base

        engine = create_engine("sqlite://")
        self._run(engine)
        self._run(engine)      # a second run is a no-op, not an error
        insp = inspect(engine)
        assert "listing_requests" in insp.get_table_names()
        model_cols = set(Base.metadata.tables["listing_requests"].columns.keys())
        assert {c["name"] for c in insp.get_columns("listing_requests")} == model_cols
        model_idx = {i.name for i in Base.metadata.tables["listing_requests"].indexes}
        assert {i["name"] for i in insp.get_indexes("listing_requests")} == model_idx
        self._run(engine, "downgrade")
        assert "listing_requests" not in inspect(engine).get_table_names()
