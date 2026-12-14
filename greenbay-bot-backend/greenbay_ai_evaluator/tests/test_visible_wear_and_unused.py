"""Owner's decisions of 3 Dec 2026, from the WhatsApp group analysis
(audit-2026-11-22/whatsapp_pricing_analysis.md, sections 2.6 and 4):

1. Dents, rust or stains go to a person. The team refused 15 of 26 such items
   and bought 3. The seller's word is enough; the photos count at medium or
   high severity and only when not negated. The guide figure is priced at
   grade C. Light scratches alone do not count. The word "rust" never rejects.
2. "New, never used" is grade N: 1.25 x the standard figure, capped at 75% of
   new (the team paid 58 to 70%), the per-category ceiling still on top. Photos
   that show use make it like new at most. Over 2 years old, a person decides.

Offline and deterministic: the engine and the real /evaluate handler with every
outside service replaced. The wizard's side is in test_wizard_condition_questions.py.
"""

from __future__ import annotations

import pytest

from greenbay_ai_evaluator.api import router
from greenbay_ai_evaluator.api.schemas import EvaluateRequest
from greenbay_ai_evaluator.engine import offer_engine as oe
from greenbay_ai_evaluator.engine import value_policy as vp
from greenbay_ai_evaluator.models.partner_models import PartnerCredit
from greenbay_ai_evaluator.services import email_service, risk_service
from greenbay_ai_evaluator.tests.test_evaluate_route_policy import (  # noqa: F401 (fixtures)
    _internet,
    _stored,
    _with_photo,
    photos,
)
from greenbay_ai_evaluator.tests.test_markets import _req as market_req, calls, db  # noqa: F401 (fixtures)
from greenbay_ai_evaluator.tests.test_partners import _req as partner_req, kenya  # noqa: F401 (fixtures)
from greenbay_ai_evaluator.tests.test_pricing_policy_engine import policy, run  # noqa: F401 (fixture)

_EM_DASH = "—"
NEGATED = "No dents, scratches, rust or discoloration are visible"


def _vision(description, severity="medium", dtype="cosmetic"):
    return {"type": dtype, "description": description, "severity": severity, "source": "vision"}


# ---------------------------------------------------------------------------
# 1. reading dents, rust or stains
# ---------------------------------------------------------------------------
class TestReadingVisibleWear:
    @pytest.mark.parametrize("text", [
        NEGATED, NEGATED.lower(), "no dents, scratches, rust or discolouration visible on the exterior",
        "No visible dents or rust", "Clean body with no dents or rust", "without any dents, scratches or rust",
        "Clean interior, free of rust or corrosion", "rust-free stainless steel body", "Not rusted",
        "Dents or rust: none", "Dents or rust are not visible", "rust is not present",
        "There are no signs of rust", "Minor scratches, no rust", "Stainless steel door, trusted brand",
        "A few light scratches on the door", "",
    ])
    def test_negations_and_other_words_are_not_wear(self, text):
        assert vp.mentions_visible_wear(text) is False

    @pytest.mark.parametrize("text", [
        "Dent on the left side panel", "Rust spots near the hinge", "Rusted base panel with holes",
        "Corrosion around the door hinge", "Heavy dent on the left side", "Stained interior shelves",
        "No scratches, but a large dent on the door", "Dent on the left side, no rust",
        "No visible damage; light rust spots near the hinge", "no handle, rust on the base",
        "Small dent on the side panel, not visible from the front",
    ])
    def test_reported_wear(self, text):
        assert vp.mentions_visible_wear(text) is True

    @pytest.mark.parametrize("defect,expected", [
        # The seller's own entries: the wizard's answer, an older client's chips, a note.
        ({"type": "visible_wear", "description": "Dents, rust or stains", "severity": "medium"}, True),
        ({"type": "rust", "description": "Rust"}, True),
        ({"type": "cosmetic_dent", "description": "Dents", "severity": "medium"}, True),
        ({"type": "user_reported", "description": "small dent on the door"}, True),
        ({"type": "user_reported", "description": "works fine, no rust or dents"}, False),
        ({"type": "cosmetic_scratch", "description": "Scratches", "severity": "medium"}, False),
        ({"type": "missing_parts", "description": "Missing parts"}, False),
        # The photos: medium or high only, and not negated.
        (_vision("Rust on the lower door edge"), True),
        (_vision("Large dent on the right side", "high"), True),
        (_vision("Rust on the lower door edge", "low"), False),
        (_vision(NEGATED), False),
        (_vision(NEGATED, "high", "rust"), False),
        (_vision("Orange patches near the hinge", "medium", "rust"), True),
        (_vision("Light scratches on the top", "medium", "scratch"), False),
        (_vision("Dust on the rear grille"), False),
    ])
    def test_one_defect_entry(self, defect, expected):
        assert vp.reports_visible_wear(defect) is expected


# ---------------------------------------------------------------------------
# 1. the engine: a person decides, the guide figure at grade C
# ---------------------------------------------------------------------------
class TestVisibleWearInTheEngine:
    def test_the_sellers_yes_goes_to_a_person_at_the_grade_c_figure(self, policy):
        plain = run(policy)
        assert plain.instant_offer and plain.decision != "review"
        worn = run(policy, visible_wear=True)
        as_c = run(policy, condition_grade="C")
        assert worn.decision == "review" and not worn.instant_offer and worn.confidence_score < 80
        assert "visible_wear" in worn.guardrails_fired
        assert any("the seller reports dents, rust or stains" in r for r in worn.review_reasons)
        assert worn.condition_grade == "C"
        assert worn.opening_offer == worn.indicative_offer == as_c.opening_offer < plain.opening_offer
        assert worn.value_target == pytest.approx(plain.value_target * 0.80)
        assert "Visible wear" in worn.pricing_justification and "Priced at grade C, not B" in worn.pricing_justification
        for text in (worn.decision_reason, worn.pricing_justification, *worn.review_reasons):
            assert _EM_DASH not in text

    @pytest.mark.parametrize("dtype", ["rust", "cosmetic_dent", "visible_wear", "stain"])
    def test_an_older_clients_chip_is_enough(self, policy, dtype):
        r = run(policy, defects=[{"type": dtype, "description": dtype.title(), "severity": "medium"}])
        assert r.decision == "review" and "visible_wear" in r.guardrails_fired and r.condition_grade == "C"

    def test_the_photos_at_medium_or_high_go_to_a_person(self, policy):
        r = run(policy, defects=[_vision("Rust on the lower door edge")])
        assert r.decision == "review" and "visible_wear" in r.guardrails_fired
        assert any("the photos show rust on the lower door edge" in x for x in r.review_reasons)

    def test_the_photos_at_low_severity_do_not(self, policy):
        r = run(policy, defects=[_vision("Rust on the lower door edge", "low")])
        assert r.instant_offer and "visible_wear" not in r.guardrails_fired and r.condition_grade == "B"

    def test_a_negated_note_from_the_photos_does_not(self, policy):
        plain = run(policy)
        r = run(policy, defects=[_vision(NEGATED), _vision(NEGATED, "high", "rust")])
        assert r.instant_offer and r.opening_offer == plain.opening_offer
        assert "visible_wear" not in r.guardrails_fired

    def test_light_scratches_alone_do_not(self, policy):
        plain = run(policy)
        r = run(policy, defects=[{"type": "cosmetic_scratch", "description": "Scratches", "severity": "medium"},
                                 _vision("Light scratches on the top panel", "medium", "scratch")])
        assert r.instant_offer and r.opening_offer == plain.opening_offer

    def test_grade_c_and_d_are_not_raised(self, policy):
        assert run(policy, condition_grade="C", visible_wear=True).condition_grade == "C"
        d = run(policy, condition_grade="D", visible_wear=True)
        assert d.condition_grade == "D" and "functional_fault" in d.guardrails_fired


# ---------------------------------------------------------------------------
# 2. grade N: new, never used
# ---------------------------------------------------------------------------
class TestNewNeverUsed:
    def test_the_multiplier_is_1_25_of_the_standard_figure(self):
        assert vp.condition_multiplier("N") == 1.25
        assert vp.condition_multiplier("A") == 1.10   # like new is unchanged
        for cat, new, age in (("refrigerator", 40_000, 1), ("tv_monitor", 50_000, 0.5), ("washing_machine", 60_000, 2)):
            n = vp.value_breakdown(cat, new, age, "N")
            b = vp.value_breakdown(cat, new, age, "B")
            assert not n.grade_cap_applied
            assert n.value == pytest.approx(b.value * 1.25)

    def test_the_cap_is_75_percent_of_new(self):
        assert vp.NEW_PRICE_CAP["N"] == 0.75 and vp.NEW_PRICE_CAP["A"] == 0.70
        # A cheap fridge: the price-level factor is at its top, 0.46 x 1.45 x 1.25 = 0.83 of new.
        n = vp.value_breakdown("refrigerator", 10_000, 0.5, "N")
        assert n.grade_cap_applied and n.share == 0.75 and n.value == pytest.approx(7_500)

    def test_the_per_category_ceiling_still_applies(self):
        p = vp.price_item("refrigerator", 10_000, 0.5, "N")
        assert p.breakdown.share == 0.75
        assert p.offer <= vp.new_price_ceiling_share("refrigerator") * 10_000 == 7_000
        assert p.new_price_ceiling_applied
        microwave = vp.price_item("microwave", 4_000, 0.5, "N")
        assert microwave.offer <= 0.50 * 4_000

    def test_the_engine_prices_n_above_like_new(self, policy):
        b, a, n = (run(policy, condition_grade=g) for g in "BAN")
        assert n.instant_offer and n.condition_grade == "N"
        assert n.value_target == pytest.approx(b.value_target * 1.25)
        assert b.opening_offer < a.opening_offer < n.opening_offer
        assert "grade N (new, never used)" in n.pricing_justification
        assert "new and never used 1.25" in n.pricing_justification

    @pytest.mark.parametrize("age,person", [(0.5, False), (1, False), (2, False), (3, True), (4, True), (6.5, True)])
    def test_over_2_years_old_goes_to_a_person(self, policy, age, person):
        r = run(policy, condition_grade="N", age_years=age)
        assert ("unused_over_two_years" in r.guardrails_fired) is person
        if person:
            assert r.decision == "review"
            why = next(x for x in r.review_reasons if "never used" in x)
            assert "unusual" in why and f"{age:g} years old" in why and _EM_DASH not in why

    def test_like_new_over_2_years_is_not_this_rule(self, policy):
        assert "unused_over_two_years" not in run(policy, condition_grade="A", age_years=3).guardrails_fired

    def test_the_sellers_claim_counts_even_when_the_photos_lowered_it(self, policy):
        r = run(policy, condition_grade="A", seller_grade="N", age_years=3)
        assert "unused_over_two_years" in r.guardrails_fired and r.condition_grade == "A"
        assert "The photos show signs of use, so it is priced as like new" in r.pricing_justification

    def test_n_with_dents_rust_or_stains_goes_to_a_person_at_c(self, policy):
        r = run(policy, condition_grade="N", visible_wear=True)
        assert r.decision == "review" and r.condition_grade == "C" and "visible_wear" in r.guardrails_fired
        assert "Priced at grade C, not N" in r.pricing_justification


class TestReconcileNewNeverUsed:
    @pytest.mark.parametrize("vision,expected", [
        ("A", ("N", False)), ("N", ("N", False)), ("", ("N", False)), (None, ("N", False)),
        ("B", ("A", False)),                   # signs of use: like new at most, no person for that alone
        ("C", ("C", True)), ("D", ("D", True)),  # two grades below like new
    ])
    def test_photos_that_show_use_make_it_like_new_at_most(self, vision, expected):
        grade, person, why = vp.reconcile_grade("N", vision)
        assert (grade, person) == expected
        if vision in ("B", "C", "D"):
            assert "new and never used" in why and _EM_DASH not in why
        else:
            assert why == ""

    def test_the_other_grades_are_unchanged(self):
        assert vp.reconcile_grade("A", "B") == ("A", False, "")
        assert vp.reconcile_grade("A", "N") == ("A", False, "")
        assert vp.reconcile_grade("B", "D")[:2] == ("D", True)


class TestLegacyConsumersOfGradeN:
    def test_a_to_d_consumers_read_n_as_a(self):
        assert vp.legacy_grade("N") == "A" and vp.legacy_grade("n") == "A" and vp.legacy_grade("B") == "B"
        assert oe.CONDITION_FACTORS["N"] == oe.CONDITION_FACTORS["A"]
        assert oe.condition_factor("N") == oe.condition_factor("A")

    def test_the_risk_rule_treats_n_like_a(self):
        n = risk_service.assess_risk(category="refrigerator", condition_grade="N", age_years=6, image_urls=["x"])
        a = risk_service.assess_risk(category="refrigerator", condition_grade="A", age_years=6, image_urls=["x"])
        assert n.score == a.score > 0

    def test_labels(self):
        assert vp.grade_label("N") == "N (new, never used)"
        assert vp.grade_label("b") == "B (used, works well)"
        assert vp.grade_label("Good") == "Good" and vp.grade_label(None) == ""
        assert "Condition grade: N (new, never used)" in email_service._summarise_issues([], "N")

    def test_the_wizard_letter_maps_to_n(self):
        from greenbay_ai_evaluator.config import CONDITION_GRADE_MAP

        assert CONDITION_GRADE_MAP["n"] == "N"


# ---------------------------------------------------------------------------
# the real /evaluate handler
# ---------------------------------------------------------------------------
@pytest.fixture
def verified_price(kenya, monkeypatch):  # noqa: F811
    """Kenya, the lookup agrees on 65,000 new: the engine shows a figure for
    a clean grade B fridge (22,500)."""
    monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
    box: dict = {}
    monkeypatch.setattr(router, "airtable_write_async", lambda payload: box.setdefault("airtable", []).append(payload))
    kenya["box"] = box
    return kenya


class TestVisibleWearInTheRoute:
    def test_old_clients_still_validate(self, db, verified_price):  # noqa: F811
        req = market_req("KE", defects=[])
        assert req.visible_wear is False
        assert "visible_wear" in EvaluateRequest.model_fields
        assert router.evaluate_trade_in(req, db).decision == "negotiate"

    def test_the_sellers_yes_goes_to_a_person(self, db, verified_price):  # noqa: F811
        out = router.evaluate_trade_in(market_req("KE", defects=[], visible_wear=True), db)
        assert out.decision == "review" and out.opening_offer is None and out.confidence_score < 80
        assert out.customer_message == router.REVIEW_CUSTOMER_MESSAGE
        row = _stored(db, out)
        assert row.condition_grade == "C" and out.condition_grade == "C"
        assert row.opening_offer == 18_000   # 22,356 x 0.80, rounded: the grade C guide figure
        assert "dents, rust or stains" in row.decision_reason
        snap = row.valuation_snapshot
        assert "visible_wear" in snap["guardrails_fired"]
        assert snap["item"]["visible_wear"] is True and snap["item"]["seller_condition"] == "B"
        assert verified_price["box"]["airtable"][-1]["Condition"] == "C"

    def test_the_no_answer_is_an_offer(self, db, verified_price):  # noqa: F811
        out = router.evaluate_trade_in(market_req("KE", defects=[], visible_wear=False), db)
        assert out.decision == "negotiate" and out.opening_offer == 22_500

    def test_a_rust_chip_goes_to_a_person_and_is_never_rejected(self, db, verified_price):  # noqa: F811
        out = router.evaluate_trade_in(
            market_req("KE", defects=[{"type": "rust", "description": "Rust", "severity": "medium"}]), db)
        assert out.decision == "review" and out.decision != "reject"
        row = _stored(db, out)
        assert row.opening_offer > 0 and "dents, rust or stains" in row.decision_reason
        assert "minimum quality" not in row.decision_reason

    @pytest.mark.parametrize("dtype", ["rust", "rusted", "corrosion", "heavy_dent"])
    def test_no_rust_or_dent_type_rejects(self, db, verified_price, dtype):  # noqa: F811
        out = router.evaluate_trade_in(market_req("KE", defects=[{"type": dtype, "severity": "high"}]), db)
        assert out.decision == "review"

    def test_real_hard_rejects_stay(self, db, verified_price):  # noqa: F811
        assert router.evaluate_trade_in(market_req("KE", condition_grade="D", defects=[]), db).decision == "reject"
        for dtype in ("shattered", "broken", "major_crack"):
            out = router.evaluate_trade_in(market_req("KE", defects=[{"type": dtype}]), db)
            assert out.decision == "reject", dtype
        out = router.evaluate_trade_in(market_req("KE", defects=[{"type": "not_working", "description": "Doesn't turn on"}]), db)
        assert out.decision in ("reject", "review")   # a fault: never an offer

    def test_a_scratch_chip_alone_is_still_an_offer(self, db, verified_price):  # noqa: F811
        out = router.evaluate_trade_in(market_req("KE"), db)   # the fixture ticks "Scratches"
        assert out.decision == "negotiate" and out.opening_offer == 22_500

    def test_the_lead_email_shows_the_answer(self, db, verified_price):  # noqa: F811
        router.evaluate_trade_in(market_req("KE", defects=[
            {"type": "visible_wear", "description": "Dents, rust or stains", "severity": "medium"}],
            visible_wear=True), db)
        snap = verified_price["lead_email"][-1]
        text = email_service._summarise_issues(snap["defects"], snap["condition_grade"])
        assert "Dents, rust or stains (medium)" in text and "Condition grade: C" in text


class TestPhotosInTheRoute:
    def test_the_negated_sentence_at_medium_is_still_an_offer(self, db, photos):  # noqa: F811
        clean = router.evaluate_trade_in(_with_photo(), db)
        photos["vision"]["defects"] = [{"type": "cosmetic", "description": NEGATED, "severity": "medium"}]
        out = router.evaluate_trade_in(_with_photo(), db)
        assert out.decision == "negotiate" and out.opening_offer == clean.opening_offer

    def test_rust_in_the_photos_goes_to_a_person_not_a_reject(self, db, photos):  # noqa: F811
        photos["vision"]["defects"] = [
            {"type": "rust", "description": "Rusted base panel with holes", "severity": "high"}]
        out = router.evaluate_trade_in(_with_photo(), db)
        assert out.decision == "review"
        row = _stored(db, out)
        assert "the photos show rusted base panel with holes" in row.decision_reason
        assert row.condition_grade == "C"

    def test_a_dent_in_the_photos_at_low_severity_is_an_offer(self, db, photos):  # noqa: F811
        photos["vision"]["defects"] = [{"type": "dent", "description": "Tiny dent on the back", "severity": "low"}]
        assert router.evaluate_trade_in(_with_photo(), db).decision == "negotiate"

    def test_a_major_crack_in_the_photos_still_rejects(self, db, photos):  # noqa: F811
        photos["vision"]["defects"] = [
            {"type": "crack", "description": "Major crack across the glass top", "severity": "high"}]
        assert router.evaluate_trade_in(_with_photo(), db).decision == "reject"

    def test_new_with_photos_that_show_use_is_like_new(self, db, photos):  # noqa: F811
        photos["vision"]["condition_grade"] = "B"
        out = router.evaluate_trade_in(_with_photo(condition_grade="N"), db)
        assert out.condition_grade == "A" and out.decision == "negotiate"
        like_new = router.evaluate_trade_in(_with_photo(condition_grade="A"), db)
        assert out.opening_offer == like_new.opening_offer

    def test_new_with_photos_two_grades_below_like_new_goes_to_a_person(self, db, photos):  # noqa: F811
        photos["vision"]["condition_grade"] = "C"
        out = router.evaluate_trade_in(_with_photo(condition_grade="N"), db)
        assert out.decision == "review" and out.condition_grade == "C"
        assert "new and never used" in _stored(db, out).decision_reason

    def test_new_with_clean_photos_keeps_n(self, db, photos):  # noqa: F811
        photos["vision"]["condition_grade"] = "A"
        out = router.evaluate_trade_in(_with_photo(condition_grade="N"), db)
        assert out.condition_grade == "N" and out.decision == "negotiate"

    def test_new_with_rust_in_the_photos_follows_the_wear_rule(self, db, photos):  # noqa: F811
        photos["vision"].update(condition_grade="A", defects=[
            {"type": "rust", "description": "Rust spots on the base", "severity": "medium"}])
        out = router.evaluate_trade_in(_with_photo(condition_grade="N"), db)
        assert out.decision == "review" and out.condition_grade == "C"


class TestNewNeverUsedInTheRoute:
    def test_n_is_priced_stored_and_sent_everywhere_as_n(self, db, verified_price):  # noqa: F811
        out = router.evaluate_trade_in(market_req("KE", condition_grade="N", defects=[]), db)
        # 65,000 x 0.46 x exp(-0.07 x 1.5) x (65,000 / 35,000)^-0.30 x 1.25 = 27,945
        assert out.decision == "negotiate" and out.opening_offer == 28_000 and out.condition_grade == "N"
        row = _stored(db, out)
        assert row.condition_grade == "N"
        assert row.valuation_snapshot["item"]["condition_grade"] == "N"
        assert row.valuation_snapshot["item"]["seller_condition"] == "N"
        assert verified_price["box"]["airtable"][-1]["Condition"] == "N"
        assert verified_price["append_tracker_row"][-1]["condition"] == "N"
        assert verified_price["lead_email"][-1]["condition_grade"] == "N"

    def test_n_over_2_years_goes_to_a_person(self, db, verified_price):  # noqa: F811
        out = router.evaluate_trade_in(market_req("KE", condition_grade="N", age_years=3, defects=[]), db)
        assert out.decision == "review" and out.opening_offer is None
        assert "unusual" in _stored(db, out).decision_reason

    def test_the_pickup_message_names_the_grade(self, db, verified_price):  # noqa: F811
        from greenbay_ai_evaluator.api.schemas import PickupNotifyRequest

        res = router.notify_pickup(PickupNotifyRequest(
            seller_name="Test Seller", seller_phone="0712345678", appliance_description="Samsung fridge",
            condition_grade="N", agreed_price=28000, pickup_address="Westlands"), db)
        assert "N%20%28new%2C%20never%20used%29" in res.whatsapp_link


class TestPartnerPages:
    def test_n_on_a_partner_page_is_credited_at_the_n_figure(self, db, verified_price):  # noqa: F811
        b = router.evaluate_trade_in(partner_req(partner={"slug": "mika"}, age_years=1), db)
        n = router.evaluate_trade_in(partner_req(partner={"slug": "mika"}, age_years=1, condition_grade="N"), db)
        assert n.decision == "negotiate" and n.condition_grade == "N"
        assert n.partner["credit_offer"] == n.opening_offer > b.partner["credit_offer"]

    @pytest.mark.usefixtures("plain_mika")
    def test_the_credit_rules_are_unchanged(self, db, verified_price):  # noqa: F811
        # 12 years and over: the nominal KES 500, whatever the engine says.
        old = router.evaluate_trade_in(
            partner_req(partner={"slug": "mika"}, age_years=13, condition_grade="N", visible_wear=True), db)
        assert old.partner["credit_offer"] == 500
        # Dents, rust or stains under 12 years: a person decides, no credit on screen.
        worn = router.evaluate_trade_in(
            partner_req(partner={"slug": "mika"}, age_years=1, visible_wear=True), db)
        assert worn.decision == "review" and worn.partner["credit_offer"] is None
        assert db.query(PartnerCredit).filter_by(valuation_session_id=worn.session_id).count() == 0
