"""
Tests for greenbay_ai_evaluator.engine.offer_engine

Every test is deterministic — no mocking of external services required.
Kept in sync with the v7 engine (Nov 2026), which prices from the value policy:
  value target = new price x share of new x age factor x price level x condition
  offer        = value target, taken with the asking price, capped, rounded
The rules of the policy have their own files: test_value_policy.py (the pure
module) and test_pricing_policy_engine.py (the engine, rule by rule).
"""

import pytest

from greenbay_ai_evaluator.engine.offer_engine import (
    Comparable,
    PricingPolicyData,
    ValuationResult,
    _compute_confidence,
    compute_valuation,
    depreciation_factor,
)


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def default_policy() -> PricingPolicyData:
    """Standard refrigerator pricing policy."""
    return PricingPolicyData(
        category="refrigerator",
        margin_pct=0.15,
        max_offer_pct=0.70,
        walkaway_pct=0.45,
        brand_premium_json={"Samsung": 1.10, "LG": 1.05},
        condition_multiplier_json={"A": 1.0, "B": 0.85, "C": 0.65, "D": 0.45},
    )


@pytest.fixture
def basic_inputs(default_policy):
    """Minimal valid inputs — low evidence, so confidence stays low."""
    return dict(
        category="refrigerator",
        brand="Samsung",
        model="RF28",
        age_years=2.0,
        condition_grade="B",
        condition_score=75.0,
        defects=[],
        seller_asking_price=None,
        image_quality_score=80.0,
        risk_score=20.0,
        comparables=[],
        pricing_policy=default_policy,
        retail_price=100_000.0,
    )


@pytest.fixture
def high_conf_inputs(default_policy):
    """Inputs the engine may price on its own, so the decision branches
    (accept/negotiate/decline) can be exercised: a verified new price, 2 years
    old, no fault, an offer under the auto-offer limit. The evidence beside it
    (sales stock, matrix, 5 comparables, 4 sources, vision) lifts the score."""
    return dict(
        category="refrigerator",
        brand="Samsung",
        model="RF28",
        age_years=2.0,
        condition_grade="B",
        condition_score=75.0,
        defects=[],
        seller_asking_price=None,
        image_quality_score=85.0,
        risk_score=20.0,
        comparables=[Comparable(resale_price=40_000, weight=1.0) for _ in range(5)],
        pricing_policy=default_policy,
        retail_price=120_000.0,
        price_verification={
            "num_real_sources": 4,
            "num_sources": 4,
            "reconciled_price": 100_000,
            "new_price_verified": True,
            # Over KES 60,000 new the engine prices on its own only when two
            # sources agree (value_policy.ONE_SOURCE_MAX_NEW_PRICE_KES).
            "new_price_agreement": "agree",
            "vision_analysis": {"ok": 1},
            "sources": [],
        },
        has_matrix_match=True,
        has_sales_stock_match=True,
    )


# ---------------------------------------------------------------------------
# depreciation_factor: the LEGACY curve. Offers use value_policy.age_factor;
# this one is kept for the dashboard's ratio calibrator and must not drift.
# ---------------------------------------------------------------------------
class TestDepreciation:
    def test_zero_age_caps_at_90pct(self):
        assert depreciation_factor(0) == 0.90

    def test_negative_age_caps_at_90pct(self):
        assert depreciation_factor(-3) == 0.90

    def test_known_curve_points(self):
        # Default category (no modifier) follows the curve midpoints exactly.
        assert depreciation_factor(1.5, "") == pytest.approx(0.72, rel=1e-6)
        assert depreciation_factor(2.5, "") == pytest.approx(0.60, rel=1e-6)

    def test_monotonic_decreasing(self):
        f1 = depreciation_factor(1.0, "")
        f2 = depreciation_factor(2.0, "")
        f4 = depreciation_factor(4.0, "")
        f10 = depreciation_factor(10.0, "")
        assert f1 >= f2 >= f4 >= f10

    def test_clamped_range(self):
        for age in (0.1, 1, 3, 7, 20, 50):
            v = depreciation_factor(age, "refrigerator")
            assert 0.15 <= v <= 0.90


# ---------------------------------------------------------------------------
# _compute_confidence
# ---------------------------------------------------------------------------
class TestConfidence:
    def test_no_data_is_zero(self):
        assert _compute_confidence(0, 0.0, False, False, False) == 0.0

    def test_comparables_scale(self):
        s1 = _compute_confidence(1, 50.0, False, False, False)
        s3 = _compute_confidence(3, 50.0, False, False, False)
        s5 = _compute_confidence(5, 50.0, False, False, False)
        assert s1 < s3 < s5

    def test_image_quality_contribution(self):
        low = _compute_confidence(0, 10.0, False, False, False)
        high = _compute_confidence(0, 90.0, False, False, False)
        assert high > low

    def test_strong_evidence_clears_80(self):
        score = _compute_confidence(
            5, 85.0, True, True, True,
            price_verification_sources=4,
            has_model=True,
            has_vision_analysis=True,
            has_matrix_match=True,
            has_sales_stock_match=True,
        )
        assert score >= 80.0

    def test_matrix_only_capped_at_70(self):
        score = _compute_confidence(
            0, 100.0, True, True, True,
            price_verification_sources=4,
            has_matrix_match=True,
        )
        assert score <= 70.0


# ---------------------------------------------------------------------------
# Source outages and the confidence score (Sep 2026)
# ---------------------------------------------------------------------------
class TestConfidenceSourceOutage:
    """A price source being DOWN is recorded and named, and changes the score
    only behind the opt-in setting (default: score exactly as before)."""

    _EVIDENCE = dict(
        comparables_count=5, image_quality_score=85.0, has_seller_asking=True,
        has_age=True, has_brand=True, has_model=True, has_vision_analysis=True,
    )

    def test_default_ignores_outages_entirely(self):
        for sources in range(0, 6):
            base = _compute_confidence(**self._EVIDENCE, price_verification_sources=sources)
            for down in range(0, 7):
                assert _compute_confidence(
                    **self._EVIDENCE, price_verification_sources=sources,
                    unavailable_verification_sources=down,
                ) == base

    def test_no_outage_means_the_setting_changes_nothing(self):
        for sources in range(0, 6):
            assert _compute_confidence(
                **self._EVIDENCE, price_verification_sources=sources,
                renormalise_unavailable_sources=True,
            ) == _compute_confidence(**self._EVIDENCE, price_verification_sources=sources)

    def test_thresholds(self):
        from greenbay_ai_evaluator.engine.offer_engine import _verification_tier_thresholds as t
        assert t(0) == (4, 3, 2, 1)
        assert t(1) == (4, 3, 2, 1)      # one of seven down: 3.43 rounds UP to 4
        assert t(2) == (3, 3, 2, 1)
        assert t(3) == (3, 2, 2, 1)
        assert t(4) == t(3)              # clamped: a bigger outage earns no more
        assert t(6) == t(3)
        assert t(99) == t(3)
        assert t(-3) == (4, 3, 2, 1)

    def test_one_source_down_never_changes_the_score(self):
        for sources in range(0, 6):
            assert _compute_confidence(
                **self._EVIDENCE, price_verification_sources=sources,
                unavailable_verification_sources=1, renormalise_unavailable_sources=True,
            ) == _compute_confidence(**self._EVIDENCE, price_verification_sources=sources)

    def test_renormalising_adds_at_most_five_points_and_never_subtracts(self):
        for sources in range(0, 6):
            base = _compute_confidence(**self._EVIDENCE, price_verification_sources=sources)
            for down in range(0, 8):  # every possible count, and one beyond
                on = _compute_confidence(
                    **self._EVIDENCE, price_verification_sources=sources,
                    unavailable_verification_sources=down,
                    renormalise_unavailable_sources=True,
                )
                assert base <= on <= base + 5.0

    def test_a_dead_source_is_never_counted_as_evidence(self):
        # Zero answers earn zero verification points however many were down.
        assert _compute_confidence(
            **self._EVIDENCE, price_verification_sources=0,
            unavailable_verification_sources=6, renormalise_unavailable_sources=True,
        ) == _compute_confidence(**self._EVIDENCE, price_verification_sources=0)

    def test_hard_caps_still_apply_when_renormalising(self):
        score = _compute_confidence(
            0, 100.0, True, True, True, price_verification_sources=3,
            has_matrix_match=True,
            unavailable_verification_sources=3, renormalise_unavailable_sources=True,
        )
        assert score <= 70.0

    def test_outage_is_named_in_trace_and_review_reason(self, basic_inputs):
        result = compute_valuation(**basic_inputs, unavailable_sources=["internet_lookup"])
        assert result.decision == "review"
        assert "SOURCE OUTAGE: internet_lookup" in result.pricing_justification
        assert "price source(s) down during this evaluation: internet_lookup" in result.decision_reason

    def test_no_outage_leaves_trace_and_reason_untouched(self, basic_inputs):
        result = compute_valuation(**basic_inputs)
        assert "SOURCE OUTAGE" not in result.pricing_justification
        assert "price source(s) down" not in result.decision_reason

    def test_outage_does_not_move_the_offer_or_the_score_by_default(self, basic_inputs):
        plain = compute_valuation(**basic_inputs)
        outage = compute_valuation(**basic_inputs, unavailable_sources=["internet_lookup"])
        assert outage.opening_offer == plain.opening_offer
        assert outage.confidence_score == plain.confidence_score


# ---------------------------------------------------------------------------
# compute_valuation — full pipeline
# ---------------------------------------------------------------------------
class TestComputeValuation:
    def test_returns_valuation_result(self, basic_inputs):
        assert isinstance(compute_valuation(**basic_inputs), ValuationResult)

    def test_the_base_is_the_new_price_formula(self, basic_inputs, high_conf_inputs):
        # No verified price in basic_inputs, so the source says so.
        assert compute_valuation(**basic_inputs).base_value_source == "formula_unverified_price"
        assert compute_valuation(**high_conf_inputs).base_value_source == "new_price_formula"

    def test_brand_premium_no_longer_applied(self, basic_inputs):
        # The fixture's policy still carries Samsung 1.10 and LG 1.05.
        result_samsung = compute_valuation(**basic_inputs)
        basic_inputs["brand"] = "NoBrand"
        result_nobrand = compute_valuation(**basic_inputs)
        assert result_samsung.brand_adjusted_value == result_nobrand.brand_adjusted_value
        assert result_samsung.opening_offer == result_nobrand.opening_offer

    def test_condition_affects_value(self, basic_inputs):
        basic_inputs["condition_grade"] = "A"
        result_a = compute_valuation(**basic_inputs)
        basic_inputs["condition_grade"] = "D"
        result_d = compute_valuation(**basic_inputs)
        assert result_a.condition_adjusted_value > result_d.condition_adjusted_value

    def test_defect_deductions(self, basic_inputs):
        # A missing part is 5% of the value. A broken seal is a functional
        # fault: it is not deducted, the item goes to a person.
        basic_inputs["defects"] = [{"type": "broken_seal"}, {"type": "missing_shelf"}]
        result = compute_valuation(**basic_inputs)
        assert result.defect_deduction_total == pytest.approx(result.condition_adjusted_value * 0.05, abs=0.01)
        assert [d["class"] for d in result.defect_details] == ["functional_fault", "missing_part"]
        assert result.decision == "review"

    def test_defect_deduction_capped_at_25pct(self, basic_inputs):
        basic_inputs["defects"] = [{"type": "missing_shelf"}] * 10
        result = compute_valuation(**basic_inputs)
        assert result.defect_deduction_total <= result.condition_adjusted_value * 0.25
        assert result.defect_deduction_total == pytest.approx(result.condition_adjusted_value * 0.10, abs=0.01)

    def test_no_image_quality_penalty(self, basic_inputs):
        basic_inputs["image_quality_score"] = 80.0
        good = compute_valuation(**basic_inputs)
        basic_inputs["image_quality_score"] = 30.0
        bad = compute_valuation(**basic_inputs)
        assert bad.image_quality_penalty_applied is False
        assert good.image_quality_penalty_applied is False
        assert bad.estimated_resale_value == good.estimated_resale_value
        assert bad.opening_offer == good.opening_offer
        assert "poor_photos" in bad.guardrails_fired and bad.decision == "review"

    def test_risk_adjustment(self, basic_inputs):
        basic_inputs["risk_score"] = 20.0
        low = compute_valuation(**basic_inputs)
        basic_inputs["risk_score"] = 60.0
        high = compute_valuation(**basic_inputs)
        assert low.risk_adjustment_applied is False
        assert high.risk_adjustment_applied is True
        assert high.acquisition_ceiling < low.acquisition_ceiling

    def test_ceiling_always_gte_opening(self, basic_inputs):
        result = compute_valuation(**basic_inputs)
        assert result.acquisition_ceiling >= result.opening_offer

    def test_opening_always_gte_walkaway(self, basic_inputs):
        result = compute_valuation(**basic_inputs)
        assert result.opening_offer >= result.walkaway_limit


# ---------------------------------------------------------------------------
# Decision logic — exercised with high-confidence inputs
# ---------------------------------------------------------------------------
class TestDecisionLogic:
    def test_high_conf_inputs_clear_gate(self, high_conf_inputs):
        result = compute_valuation(**high_conf_inputs)
        assert result.confidence_score >= 80.0

    def test_accept_when_seller_below_opening(self, high_conf_inputs):
        ref = compute_valuation(**high_conf_inputs)
        high_conf_inputs["seller_asking_price"] = ref.opening_offer * 0.8
        assert compute_valuation(**high_conf_inputs).decision == "accept"

    def test_negotiate_when_no_asking_price(self, high_conf_inputs):
        high_conf_inputs["seller_asking_price"] = None
        assert compute_valuation(**high_conf_inputs).decision == "negotiate"

    def test_negotiate_between_opening_and_ceiling(self, high_conf_inputs):
        ref = compute_valuation(**high_conf_inputs)
        high_conf_inputs["seller_asking_price"] = (ref.opening_offer + ref.acquisition_ceiling) / 2
        assert compute_valuation(**high_conf_inputs).decision == "negotiate"

    def test_decline_when_way_above_ceiling(self, high_conf_inputs):
        ref = compute_valuation(**high_conf_inputs)
        high_conf_inputs["seller_asking_price"] = ref.acquisition_ceiling * 2
        assert compute_valuation(**high_conf_inputs).decision == "decline"

    def test_review_when_high_risk(self, high_conf_inputs):
        high_conf_inputs["risk_score"] = 80.0
        assert compute_valuation(**high_conf_inputs).decision == "review"

    def test_low_evidence_routes_to_review(self, basic_inputs):
        # No reference, no matrix, no sales stock -> confidence < 80 -> review.
        result = compute_valuation(**basic_inputs)
        assert result.confidence_score < 80
        assert result.decision == "review"


# ---------------------------------------------------------------------------
# Determinism
# ---------------------------------------------------------------------------
class TestDeterminism:
    def test_identical_inputs_produce_identical_outputs(self, high_conf_inputs):
        r1 = compute_valuation(**high_conf_inputs)
        r2 = compute_valuation(**high_conf_inputs)
        assert r1.estimated_resale_value == r2.estimated_resale_value
        assert r1.opening_offer == r2.opening_offer
        assert r1.confidence_score == r2.confidence_score
        assert r1.decision == r2.decision

    def test_output_independent_of_call_order(self, basic_inputs):
        r1 = compute_valuation(**basic_inputs)
        basic_inputs["retail_price"] = 200_000
        _ = compute_valuation(**basic_inputs)
        basic_inputs["retail_price"] = 100_000
        r3 = compute_valuation(**basic_inputs)
        assert r1.estimated_resale_value == r3.estimated_resale_value
