"""
Regression tests for the pricing-safety rules:

  - New-price consistency ceiling (offer may never approach a new unit's price)
  - Per-category MAX_TRADEIN_TO_NEW resolution
  - reconcile_retail_price excludes frontend category-default estimates
  - How two new-price sources are combined
  - The dashboard's acquisition ratios (no longer used for offers)

Nov 2026: the engine now prices from the value policy. The 60% new-price floor
and the review-on-breach rule of the ceiling were removed with the base values
that made them necessary; see test_pricing_policy_engine.py for the new rules.

All deterministic — no network, DB, or LLM calls.
"""

import pytest

from greenbay_ai_evaluator.engine.offer_engine import (
    DEFAULT_MAX_TRADEIN_TO_NEW,
    PricingPolicyData,
    _max_tradein_to_new,
    compute_valuation,
    reconcile_retail_price,
    select_new_price_estimate,
)
from greenbay_ai_evaluator.services.reference_data_service import (
    DEFAULT_ACQUISITION_RATIO,
    get_category_acquisition_ratio,
)


@pytest.fixture
def policy() -> PricingPolicyData:
    return PricingPolicyData(
        category="tv",
        margin_pct=0.15,
        max_offer_pct=0.70,
        walkaway_pct=0.45,
        brand_premium_json={},
        condition_multiplier_json={"A": 1.0, "B": 0.85, "C": 0.65, "D": 0.45},
    )


# ---------------------------------------------------------------------------
# _max_tradein_to_new
# ---------------------------------------------------------------------------
class TestMaxTradeInToNew:
    def test_known_categories(self):
        # Jul 2026: caps recalibrated to sit near the internal team's ~P80
        # pay-ratio (team medians: TV 0.59, fridge 0.50, microwave 0.26) so
        # the ceiling catches absurdity without clipping normal deals.
        assert _max_tradein_to_new("tv") == 0.70
        assert _max_tradein_to_new("refrigerator") == 0.70
        assert _max_tradein_to_new("microwave") == 0.50   # was 0.45; the policy's safety net is 0.50
        assert _max_tradein_to_new("water_dispenser") == 0.50
        assert _max_tradein_to_new("cooker_oven") == 0.60
        assert _max_tradein_to_new("kettle") == 0.30

    def test_separator_insensitive(self):
        assert _max_tradein_to_new("tv monitor") == 0.70
        assert _max_tradein_to_new("tv-monitor") == 0.70

    def test_unknown_uses_default(self):
        assert _max_tradein_to_new("spaceship") == DEFAULT_MAX_TRADEIN_TO_NEW

    def test_empty_uses_default(self):
        assert _max_tradein_to_new("") == DEFAULT_MAX_TRADEIN_TO_NEW


# ---------------------------------------------------------------------------
# New-price consistency ceiling: kept as a safety net
# ---------------------------------------------------------------------------
class TestNewPriceCeiling:
    """The ceiling can no longer be breached by an inflated base value (a stock
    median or a matrix row is not a base any more). What can still reach it is
    the asking-price lift on a cheap like-new item, so that is what is tested."""

    def _inputs(self, policy, **over):
        base = dict(
            category="tv",
            brand="Sony",
            model="X90",
            age_years=0.3,
            condition_grade="A",
            condition_score=90.0,
            defects=[],
            # A very high ask: under ASKING_PRICE_MODE=blend it lifts the offer
            # to 1.20 x value, which is over 70% of new for this item.
            seller_asking_price=90_000.0,
            image_quality_score=85.0,
            risk_score=20.0,
            comparables=[],
            pricing_policy=policy,
            retail_price=6_000.0,
            price_verification={
                "reconciled_price": 6_000,
                "new_price_verified": True,
                "num_real_sources": 4,
                "num_sources": 4,
                "sources": [],
            },
        )
        base.update(over)
        return base

    def test_offer_capped_below_new_price(self, policy, monkeypatch):
        monkeypatch.setenv("ASKING_PRICE_MODE", "blend")
        result = compute_valuation(**self._inputs(policy))
        # TV ceiling is 70% of the 6,000 new price => 4,200 max.
        assert result.opening_offer <= 4_200
        assert result.new_price_ceiling_applied is True
        assert "New-price ceiling" in result.guardrail_note
        assert result.acquisition_ceiling <= 4_200

    def test_an_inflated_stock_figure_can_no_longer_breach_it(self, policy):
        # The old breach: a 45,000 "resale" median for a TV that costs 40,000 new.
        inputs = self._inputs(
            policy, age_years=1.0, seller_asking_price=None, retail_price=40_000.0,
            price_verification={"reconciled_price": 40_000, "new_price_verified": True,
                                "num_real_sources": 4, "num_sources": 4, "sources": []},
            reference_resale_value=45_000.0, reference_source="sales_stock_exact",
            has_matrix_match=True, has_sales_stock_match=True,
        )
        result = compute_valuation(**inputs)
        assert result.opening_offer <= 28_000          # 70% of 40,000
        assert result.new_price_ceiling_applied is False
        assert result.base_value_source == "new_price_formula"

    def test_the_cap_is_measured_against_the_price_the_value_came_from(self, policy):
        result = compute_valuation(**self._inputs(policy, seller_asking_price=None))
        assert result.new_price_anchor == 6_000 and result.new_price_anchor_verified is True

    def test_the_ceiling_alone_does_not_send_an_offer_to_a_person(self, policy, monkeypatch):
        # It binds only where the policy's own arithmetic passes it, which is
        # not a sign of an unreliable input.
        monkeypatch.setenv("ASKING_PRICE_MODE", "blend")
        result = compute_valuation(**self._inputs(policy))
        assert result.new_price_ceiling_applied is True
        assert result.decision != "review" and result.confidence_score >= 80


# ---------------------------------------------------------------------------
# reconcile_retail_price — estimate exclusion
# ---------------------------------------------------------------------------
class TestReconcileEstimateExclusion:
    def test_category_default_not_a_real_source(self):
        pv = reconcile_retail_price(
            frontend_price=45_000, frontend_source="category_default",
        )
        assert pv["num_real_sources"] == 0
        assert pv["new_price_verified"] is False
        frontend_src = next(s for s in pv["sources"] if s["source"] == "frontend")
        assert frontend_src.get("excluded_from_blend") is True

    def test_estimate_excluded_from_blend(self):
        # Estimate (45k) must NOT drag the reconciled price; only the real
        # internet price (30k) should drive it.
        pv = reconcile_retail_price(
            frontend_price=45_000,
            frontend_source="category_default",
            internet_price=30_000,
        )
        assert pv["num_real_sources"] == 1
        assert pv["reconciled_price"] == pytest.approx(30_000, abs=500)

    def test_real_frontend_source_counts(self):
        pv = reconcile_retail_price(
            frontend_price=50_000, frontend_source="user_entered",
        )
        assert pv["num_real_sources"] == 1
        assert pv["reconciled_price"] == pytest.approx(50_000, abs=500)


# ---------------------------------------------------------------------------
# reconcile_retail_price — trade-in contamination fix (Jul 2026)
# Historical closed-deal / expert / marketplace prices are TRADE-IN level and
# must never drag the NEW-price blend down (the "Roch fridge offered 5,000
# because its past trade-in price masqueraded as the new price" bug).
# ---------------------------------------------------------------------------
class TestReconcileTradeinExclusion:
    def test_historical_tradein_does_not_move_new_price(self):
        pv = reconcile_retail_price(
            frontend_price=45_000,
            frontend_source="category_default",
            internet_price=38_000,     # genuine Gemini new price
            historical_avg=10_000,     # team's past trade-in price
        )
        # The new price must stay at the grounded 38k, NOT collapse toward 10k.
        assert pv["reconciled_price"] == pytest.approx(38_000, abs=500)
        assert pv["new_price_verified"] is True
        hist = next(s for s in pv["sources"] if s["source"] == "historical_sheet")
        assert hist.get("excluded_from_blend") is True

    def test_genuine_new_price_never_discarded_as_outlier(self):
        # Old logic discarded the AI tier when it deviated >2x from the
        # trade-in tier — which is ALWAYS true since new ≈ 2x trade-in.
        pv = reconcile_retail_price(
            frontend_price=0,
            internet_price=38_000,
            historical_avg=10_000,
            expert_avg=11_000,
        )
        internet = next(s for s in pv["sources"] if s["source"] == "internet_lookup")
        assert not internet.get("discarded")
        assert pv["reconciled_price"] == pytest.approx(38_000, abs=500)

    def test_tradein_only_falls_back_unverified(self):
        # With no genuine new-price signal the blend cannot be verified.
        pv = reconcile_retail_price(
            frontend_price=45_000,
            frontend_source="category_default",
            historical_avg=10_000,
        )
        assert pv["new_price_verified"] is False
        # Trade-in intel still corroborates (counts as a real source).
        assert pv["num_real_sources"] == 1

    def test_marketplace_listing_excluded_from_new_blend(self):
        pv = reconcile_retail_price(
            frontend_price=0,
            internet_price=40_000,
            marketplace_avg=22_000,  # used Jiji listing, not a new price
        )
        assert pv["reconciled_price"] == pytest.approx(40_000, abs=500)


# ---------------------------------------------------------------------------
# Dual-source new-price merging (Gemini + Perplexity Sonar) — Jul 2026
# ---------------------------------------------------------------------------
class TestCombineNewPriceSignals:
    """Nov 2026: never the lower of two. See test_value_policy.py for the full
    rule (three or more candidates, the thresholds) and test_sonar_source.py
    for the lookup that uses it."""

    def _combine(self, g, s):
        from greenbay_ai_evaluator.services.market_price_service import (
            combine_new_price_signals,
        )
        return combine_new_price_signals(g, s)

    def test_agreement_is_the_geometric_mean(self):
        price, how = self._combine(40_000, 44_000)
        assert price == pytest.approx((40_000 * 44_000) ** 0.5, abs=0.01)
        assert "agree" in how

    def test_conflict_never_takes_the_lower(self):
        # 136,999 against 50,000 is a variant mix-up. The lower one used to be
        # taken; now the figure is only an indication and a person decides.
        price, how = self._combine(136_999, 50_000)
        assert price > 50_000 and price == pytest.approx((136_999 * 50_000) ** 0.5, abs=0.01)
        assert "lower" not in how and "person" in how

    def test_a_moderate_gap_is_flagged_not_cut(self):
        price, how = self._combine(40_000, 58_000)   # 45% apart: the old rule returned 40,000
        assert price == pytest.approx((40_000 * 58_000) ** 0.5, abs=0.01) and "flagged" in how

    def test_single_source_passthrough(self):
        assert self._combine(38_000, None)[0] == 38_000
        assert self._combine(None, 41_000)[0] == 41_000

    def test_no_sources(self):
        assert self._combine(None, None)[0] is None
        assert self._combine(0, 0)[0] is None


# ---------------------------------------------------------------------------
# Calibrated acquisition ratios — learned from the team's own evaluations
# ---------------------------------------------------------------------------
class TestCalibratedRatios:
    """These ratios are for the dashboard only since Nov 2026: the engine pays
    one approved constant (test_pricing_policy_engine.py::TestValueFormula)."""

    def test_calibrated_ratio_preferred_when_learned(self):
        from greenbay_ai_evaluator.services import reference_data_service as rds
        rds._calibrated_ratios["tv_monitor"] = {
            "ratio": 0.62, "raw_median": 0.60, "static_prior": 0.81, "n": 30,
        }
        try:
            assert get_category_acquisition_ratio("tv") == 0.62
            assert get_category_acquisition_ratio("tv_monitor") == 0.62
        finally:
            rds._calibrated_ratios.clear()

    def test_fallback_to_static_without_calibration(self):
        from greenbay_ai_evaluator.services import reference_data_service as rds
        rds._calibrated_ratios.clear()
        assert get_category_acquisition_ratio("tv") == 0.81

    def test_shrinkage_math_is_sane(self):
        # With n samples and prior k=5, blended = (n*raw + k*prior)/(n+k):
        # few samples stay near the prior, many samples converge to the data.
        from greenbay_ai_evaluator.services.reference_data_service import (
            _CALIB_SHRINK_K,
        )
        prior, raw = 0.81, 0.50
        few = (4 * raw + _CALIB_SHRINK_K * prior) / (4 + _CALIB_SHRINK_K)
        many = (60 * raw + _CALIB_SHRINK_K * prior) / (60 + _CALIB_SHRINK_K)
        assert abs(few - prior) < abs(few - raw)    # 4 samples: closer to prior
        assert abs(many - raw) < 0.03               # 60 samples: data wins


# ---------------------------------------------------------------------------
# The 60% new-price floor is gone (Nov 2026)
# It rescued an under-sourced base value (the "microwave priced at 1,000 vs new
# 17,000" bug) to 60% of the right answer. With the new price as the only base
# there is nothing to rescue: the formula gives the right answer directly.
# ---------------------------------------------------------------------------
class TestNoNewPriceFloor:
    def _inputs(self, policy, **over):
        base = dict(
            category="microwave",
            brand="Samsung",
            model="ME731K-B",
            age_years=2.0,
            condition_grade="B",
            condition_score=70.0,
            defects=[],
            seller_asking_price=None,
            image_quality_score=85.0,
            risk_score=20.0,
            comparables=[],
            pricing_policy=policy,
            retail_price=15_000.0,
            price_verification={
                "reconciled_price": 17_000,
                "new_price_verified": True,
                "num_real_sources": 2,
                "num_sources": 2,
                "sources": [{"source": "internet_lookup", "price": 17_000}],
            },
        )
        base.update(over)
        return base

    def test_a_verified_new_price_is_priced_in_full_not_rescued(self, policy):
        result = compute_valuation(**self._inputs(policy))
        # 17,000 x 0.32 x exp(-0.15 x 1.5) x (17,000 / 11,000)^-0.30 = 3,812
        assert result.opening_offer == 3_800
        assert result.new_price_floor_applied is False
        assert result.decision != "review"

    def test_a_tiny_stock_figure_cannot_collapse_the_offer(self, policy):
        plain = compute_valuation(**self._inputs(policy))
        inputs = self._inputs(policy, reference_resale_value=1_000.0, reference_source="sales_stock_exact")
        assert compute_valuation(**inputs).opening_offer == plain.opening_offer

    def test_an_unverified_figure_is_never_shown_as_an_offer(self, policy):
        inputs = self._inputs(policy, price_verification=None, retail_price=50_000.0)
        result = compute_valuation(**inputs)
        assert result.new_price_floor_applied is False
        assert result.decision == "review"


# ---------------------------------------------------------------------------
# New-price estimate selection + Gemini/matrix cross-check — Jul 2026
# (the "136,999 for an 8kg washer" class of bug)
# ---------------------------------------------------------------------------
class TestSelectNewPriceEstimate:
    def test_gemini_preferred_when_sane(self):
        price, src = select_new_price_estimate(50_000, 48_000, 30_000, 35_000)
        assert price == 50_000
        assert src == "gemini"

    def test_gemini_outlier_high_rejected_for_matrix(self):
        # Gemini returns a premium washer-dryer (136,999) for an 8kg washer the
        # matrix knows retails at ~50k -> matrix must win.
        price, src = select_new_price_estimate(136_999, 50_000, 30_000, 35_000)
        assert price == 50_000
        assert "outlier" in src

    def test_gemini_outlier_low_rejected_for_matrix(self):
        price, src = select_new_price_estimate(9_000, 50_000, 30_000, 35_000)
        assert price == 50_000
        assert "outlier" in src

    def test_matrix_when_no_gemini(self):
        price, src = select_new_price_estimate(0, 48_000, 30_000, 35_000)
        assert price == 48_000
        assert src == "matrix"

    def test_reconciled_then_frontend_fallbacks(self):
        assert select_new_price_estimate(0, 0, 30_000, 35_000)[0] == 30_000
        assert select_new_price_estimate(0, 0, 0, 35_000)[0] == 35_000

    def test_no_matrix_keeps_gemini(self):
        # Without a matrix reference there is nothing to cross-check against.
        price, src = select_new_price_estimate(136_999, 0, 30_000, 35_000)
        assert price == 136_999
        assert src == "gemini"

    def test_garbage_inputs_are_safe(self):
        price, src = select_new_price_estimate("abc", None, 0, "", 0)
        assert price == 0.0
        assert src == "last_resort"


# ---------------------------------------------------------------------------
# Tracker header detection — write path must not depend on the human-managed
# "Internal Team Price" column (renaming it silently killed appends before).
# ---------------------------------------------------------------------------
class TestTrackerHeaderDetection:
    HEADER_FULL = ["Date", "Item", "Model", "Condition", "Age",
                   "New Price", "AI Price", "Confidence",
                   "Customer Selling Price", "Internal Team Price",
                   "Final Price Offered", "Accepted", "Notes"]
    HEADER_NO_INTERNAL = ["Date", "Item", "Model", "Condition", "Age",
                          "New Price", "AI Price", "Confidence",
                          "Customer Selling Price", "Accepted", "Notes"]

    def test_read_requires_internal_column(self):
        from greenbay_ai_evaluator.services.reference_data_service import (
            _find_header_index,
        )
        hidx, cmap = _find_header_index([self.HEADER_FULL])
        assert hidx == 0 and "internal_price" in cmap
        hidx, _ = _find_header_index([self.HEADER_NO_INTERNAL])
        assert hidx == -1  # strict read contract unchanged

    def test_write_tolerates_missing_internal_column(self):
        from greenbay_ai_evaluator.services.reference_data_service import (
            _find_header_index,
        )
        hidx, cmap = _find_header_index(
            [self.HEADER_NO_INTERNAL], require_internal=False
        )
        assert hidx == 0
        assert cmap["item"] == 1
        assert cmap["ai_price"] == 6

    def test_blank_date_header_maps_first_column(self):
        # The LIVE tracker's date column header is a blank cell (" "), which
        # can never match by name — this silently dropped dates from every
        # machine-appended row. The unlabeled first column before Item must
        # be treated as the date column.
        from greenbay_ai_evaluator.services.reference_data_service import (
            _find_header_index,
        )
        live_header = [" ", "Item", "Model", "Condition (1-5)", "Age",
                       "New price (estimate)", "Customer wants to trade in?",
                       "AI Price", "Al Confidence Score",
                       "Customer Selling Price", "Internal Team Price",
                       "Final Price Offered", "Variance",
                       "Accepted / Rejected", "Notes", "Rationale"]
        hidx, cmap = _find_header_index([live_header])
        assert hidx == 0
        assert cmap.get("date") == 0
        assert cmap["rationale"] == 15

    def test_named_date_header_still_wins(self):
        from greenbay_ai_evaluator.services.reference_data_service import (
            _find_header_index,
        )
        hidx, cmap = _find_header_index([self.HEADER_FULL])
        assert cmap.get("date") == 0  # named "Date" at position 0


# ---------------------------------------------------------------------------
# Test/probe row purge pattern — must catch every probe variant and must
# NEVER match a real customer (the deploy pipeline auto-purges matches).
# ---------------------------------------------------------------------------
class TestProbeRowPattern:
    def _pat(self):
        from greenbay_ai_evaluator.services.reference_data_service import (
            TEST_ROW_PATTERN,
        )
        return TEST_ROW_PATTERN

    def test_matches_all_probe_variants(self):
        pat = self._pat()
        for s in ("Samsung ZZSMOKE-CI tv_monitor", "ZZDIAG-JUL7", "ZZTEST",
                  "ZZ PROBE", "ZZSELFTEST probe row", "zzsmoke-ci"):
            assert pat.search(s), s

    def test_never_matches_real_customers(self):
        pat = self._pat()
        for s in ("Buzz Test Kitchen", "Jazz Probe Ltd", "Muzz Testing",
                  "Frizz Smoke House", "Abuzz Diagnostics",
                  "Samsung UA43T5300 tv_monitor", "John Mwangi"):
            assert not pat.search(s), s


# ---------------------------------------------------------------------------
# Acquisition ratios — tuned small/low-value appliances
# ---------------------------------------------------------------------------
class TestAcquisitionRatios:
    def test_small_appliances_trimmed(self):
        assert get_category_acquisition_ratio("microwave") == 0.55
        assert get_category_acquisition_ratio("iron_box") == 0.55
        assert get_category_acquisition_ratio("kettle") == 0.60
        assert get_category_acquisition_ratio("blender") == 0.50

    def test_large_appliances_unchanged(self):
        assert get_category_acquisition_ratio("refrigerator") == 0.73
        assert get_category_acquisition_ratio("tv") == 0.81

    def test_separator_insensitive(self):
        assert get_category_acquisition_ratio("iron box") == 0.55

    def test_unknown_uses_default(self):
        assert get_category_acquisition_ratio("spaceship") == DEFAULT_ACQUISITION_RATIO
