"""Invariants that must hold for EVERY offer, whatever path produced it.

Five pricing defects reached production this year, each found by inspecting one
code path at a time: offers above the seller's ask, offers at 100% of resale, a
fabricated anchor arming a guardrail, an unreachable confidence tier, and a
floor with no margin check. Per-path tests kept missing them because the bug
was always in the interaction between guardrails.

These tests assert properties over a wide grid of inputs instead, so a new
rule that violates one is caught without anyone thinking to test it.

Nov 2026: the grid now runs for all three pricing presets and both
asking-price modes, with a verified and an unverified new price, and the safety
properties are:

  * the offer is never above the asking price
  * the offer is never above the new-price ceiling
  * the offer never rises with age or with a worse condition
  * a dearer item is never offered less than a cheaper one of the same age and grade
  * no instant offer on a guess, or on anything else the engine may not price alone
"""

from __future__ import annotations

import itertools

import pytest

from greenbay_ai_evaluator.engine import value_policy as vp
from greenbay_ai_evaluator.engine.offer_engine import (
    PricingPolicyData,
    _max_tradein_to_new,
    compute_valuation,
)
from greenbay_ai_evaluator.engine.pricing_settings import PricingSettings

CATEGORIES = ["refrigerator", "tv_monitor", "washing_machine", "cooker_oven", "microwave"]
GRADES = ["A", "B", "C", "D"]
AGES = [0.5, 2.0, 5.0, 12.0]
RETAILS = [8_000.0, 50_000.0, 250_000.0]
ASKS = [None, 5_000.0, 30_000.0, 500_000.0]
SETTINGS = [
    PricingSettings(preset=preset, asking_price_mode=mode)
    for preset in ("conservative", "recommended", "generous")
    for mode in ("cap_only", "blend")
]
INSTANT = {"accept", "negotiate", "decline"}


@pytest.fixture(scope="module")
def policy():
    return PricingPolicyData(
        category="tv",
        margin_pct=0.15,
        max_offer_pct=0.70,
        walkaway_pct=0.45,
        brand_premium_json={"Samsung": 1.10},
        condition_multiplier_json={"A": 1.0, "B": 0.85, "C": 0.65, "D": 0.45},
    )


def _verified(price: float) -> dict:
    return {"num_real_sources": 2, "num_sources": 2, "reconciled_price": price,
            "new_price_verified": True, "new_price_agreement": "agree", "sources": []}


def _run(policy, category, grade, age, retail, ask, settings=None, verified=True, **over):
    kw = dict(
        pricing_policy=policy,
        category=category,
        brand="Samsung",
        model="TEST-1",
        age_years=age,
        condition_grade=grade,
        condition_score={"A": 95, "B": 78, "C": 55, "D": 30}[grade],
        retail_price=retail,
        seller_asking_price=ask,
        defects=[],
        comparables=[],
        image_quality_score=80.0,
        risk_score=10.0,
        price_verification=_verified(retail) if verified else None,
        retail_price_is_guess=not verified,
        settings=settings or PricingSettings(),
    )
    kw.update(over)
    return compute_valuation(**kw)


@pytest.fixture(scope="module")
def results(policy):
    return [
        ((category, grade, age, retail, ask, settings, verified),
         _run(policy, category, grade, age, retail, ask, settings, verified))
        for category, grade, age, retail, ask in itertools.product(CATEGORIES, GRADES, AGES, RETAILS, ASKS)
        for settings in SETTINGS
        for verified in (True, False)
    ]


class TestOfferOrdering:
    def test_walkaway_never_exceeds_offer(self, results):
        for case, r in results:
            assert r.walkaway_limit <= r.opening_offer + 1e-6, case

    def test_offer_never_exceeds_ceiling(self, results):
        for case, r in results:
            assert r.opening_offer <= r.acquisition_ceiling + 1e-6, case

    def test_nothing_is_negative(self, results):
        for case, r in results:
            assert r.opening_offer >= 0, case
            assert r.walkaway_limit >= 0, case
            assert r.estimated_resale_value >= 0, case

    def test_decisions_are_the_known_ones(self, results):
        for case, r in results:
            assert r.decision in INSTANT | {"review"}, case


class TestNeverBidAboveTheAsk:
    def test_offer_respects_seller_asking_price(self, results):
        for case, r in results:
            ask = case[4]
            if ask:
                assert r.opening_offer <= ask + 1e-6, case
                assert r.acquisition_ceiling <= ask + 1e-6, case
                assert r.offer_cap_only <= ask + 1e-6 and r.offer_asking_blend <= ask + 1e-6, case


class TestNeverAboveTheNewPriceCeiling:
    def test_offer_and_ceiling_stay_under_the_share_of_new(self, results):
        for case, r in results:
            category, retail = case[0], case[3]
            cap = retail * _max_tradein_to_new(category)
            floor = vp.MIN_OFFER_KES   # the KES 300 minimum may sit above the cap of a tiny item
            assert r.opening_offer <= max(cap, floor) + 1e-6, case
            assert r.acquisition_ceiling <= max(cap, floor) + 1e-6, case


class TestMarginIsNeverFullyGivenAway:
    def test_offer_stays_under_the_expected_list_price(self, results):
        """The offer is 0.72 of the expected list price, 0.94 with the largest
        asking-price lift (generous, 1.30). Rounding of a small figure aside."""
        for case, r in results:
            if r.estimated_resale_value <= 0:
                continue
            assert r.opening_offer <= r.estimated_resale_value * 0.95 + 300, case

    def test_cap_only_never_pays_above_our_value(self, results):
        for case, r in results:
            if case[5].asking_price_mode != "cap_only":
                continue
            assert r.opening_offer <= max(r.policy_value, vp.MIN_OFFER_KES) + 250, case


class TestConfidenceIsBounded:
    def test_confidence_within_range(self, results):
        for case, r in results:
            assert 0.0 <= r.confidence_score <= 97.0, case

    def test_low_confidence_is_never_auto_accepted(self, results):
        for case, r in results:
            if r.confidence_score < 80.0:
                assert r.decision == "review", case

    def test_a_review_is_never_scored_as_shown(self, results):
        for case, r in results:
            assert (r.decision == "review") == (r.confidence_score < 80.0), case


class TestNoInstantOfferTheEngineMayNotMake:
    def test_no_instant_offer_on_a_guess(self, results):
        for case, r in results:
            if not case[6]:
                assert r.decision == "review" and r.instant_offer is False, case
                assert r.confidence_score <= 60, case

    def test_no_instant_offer_over_five_years_or_for_grade_d(self, results):
        for case, r in results:
            grade, age = case[1], case[2]
            if age > 5 or grade == "D":
                assert r.decision == "review", case

    def test_no_instant_offer_over_the_limit(self, results):
        for case, r in results:
            if r.decision in INSTANT:
                assert r.opening_offer <= r.auto_offer_limit + 1e-6, case

    def test_an_instant_offer_needs_all_four_conditions(self, results):
        for case, r in results:
            if r.decision in INSTANT:
                _, grade, age, _, _, _, verified = case
                assert verified and age <= 5 and grade != "D" and not r.functional_faults, case


class TestMonotonicity:
    """Same item, worse condition or older, must never be worth more; a dearer
    one never less."""

    @pytest.mark.parametrize("settings", SETTINGS, ids=lambda s: s.label())
    def test_worse_grade_never_pays_more(self, policy, settings):
        for category, age, retail, ask in itertools.product(CATEGORIES, AGES, RETAILS, ASKS):
            prev = None
            for grade in ("A", "B", "C"):
                r = _run(policy, category, grade, age, retail, ask, settings)
                if prev is not None:
                    assert r.opening_offer <= prev + 1e-6, (category, grade, age, retail, ask)
                prev = r.opening_offer

    @pytest.mark.parametrize("settings", SETTINGS, ids=lambda s: s.label())
    def test_older_item_never_pays_more(self, policy, settings):
        for category, grade, retail, ask in itertools.product(CATEGORIES, GRADES, RETAILS, ASKS):
            prev = None
            for age in [0.0, 0.5, 1.0, 2.0, 3.0, 4.0, 5.0, 6.5, 10.0, 12.0]:
                r = _run(policy, category, grade, age, retail, ask, settings)
                if prev is not None:
                    assert r.opening_offer <= prev + 1e-6, (category, grade, age, retail, ask)
                prev = r.opening_offer

    @pytest.mark.parametrize("settings", SETTINGS, ids=lambda s: s.label())
    def test_a_dearer_item_is_never_offered_less(self, policy, settings):
        prices = [3_000.0, 8_000.0, 20_000.0, 50_000.0, 65_000.0, 120_000.0, 250_000.0, 325_000.0,
                  330_000.0, 400_000.0, 600_000.0]
        for category, grade, age, ask in itertools.product(CATEGORIES, ("A", "B", "C"), AGES, ASKS):
            prev = None
            for retail in prices:
                r = _run(policy, category, grade, age, retail, ask, settings)
                if prev is not None:
                    assert r.opening_offer >= prev - 1e-6, (category, grade, age, retail, ask)
                prev = r.opening_offer

    @pytest.mark.parametrize("settings", SETTINGS, ids=lambda s: s.label())
    def test_a_higher_ask_never_lowers_the_offer(self, policy, settings):
        for category, grade, age, retail in itertools.product(CATEGORIES, ("A", "B", "C"), (0.5, 2.0), RETAILS):
            prev = None
            for ask in (1_000.0, 4_000.0, 9_000.0, 20_000.0, 45_000.0, 90_000.0, 400_000.0):
                r = _run(policy, category, grade, age, retail, ask, settings)
                if prev is not None:
                    assert r.opening_offer >= prev - 1e-6, (category, grade, age, retail, ask)
                prev = r.opening_offer

    def test_a_faulty_item_never_shows_more_than_a_working_one(self, policy):
        for category, age, retail in itertools.product(CATEGORIES, AGES, RETAILS):
            ok = _run(policy, category, "B", age, retail, None)
            faulty = _run(policy, category, "B", age, retail, None, defects=[{"type": "not_working"}])
            assert faulty.opening_offer <= ok.opening_offer, (category, age, retail)


class TestPresetOrder:
    def test_conservative_recommended_generous(self, policy):
        """At and above each category's reference price. (Below it the presets
        cross, because they also differ in the price-level effect.)"""
        for category in CATEGORIES:
            ref = vp.PRESETS["recommended"][vp.canonical_category(category)][3]
            for mult, grade, age in itertools.product((1.0, 2.0, 5.0), ("A", "B", "C"), (0.5, 2.0, 4.0)):
                c, r, g = (
                    _run(policy, category, grade, age, ref * mult, None, PricingSettings(preset=p)).opening_offer
                    for p in ("conservative", "recommended", "generous")
                )
                assert c <= r <= g, (category, mult, grade, age)
