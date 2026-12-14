"""The engine under the Nov 2026 value policy: one test class per rule of the
research's verdict table (pricing_policy_proposal.md, section 6), plus the
switches the owner can change without a code change.

Deterministic: no network, database or LLM calls.
"""

from __future__ import annotations

import inspect
import math

import pytest

from greenbay_ai_evaluator.engine import offer_engine as oe
from greenbay_ai_evaluator.engine import pricing_settings
from greenbay_ai_evaluator.engine import value_policy as vp
from greenbay_ai_evaluator.engine.offer_engine import PricingPolicyData, compute_valuation
from greenbay_ai_evaluator.engine.pricing_settings import PricingSettings
from greenbay_ai_evaluator.partners import rules as partner_rules
from greenbay_ai_evaluator.partners.config import get_partner
from greenbay_ai_evaluator.services import reference_data_service as rds
from greenbay_ai_evaluator.services.improved_offer import improved_offer, improved_offer_cap

EM_DASH = "—"
DECISIONS = {"accept", "negotiate", "decline", "review"}


@pytest.fixture
def policy() -> PricingPolicyData:
    # The brand table production carries. It must no longer move anything.
    return PricingPolicyData(
        category="refrigerator", margin_pct=0.15, max_offer_pct=0.70, walkaway_pct=0.45,
        brand_premium_json={"Samsung": 1.10, "LG": 1.08, "Mika": 0.82, "Von": 0.85, "Roch": 0.80},
        condition_multiplier_json={"A": 1.0, "B": 0.85, "C": 0.65, "D": 0.45},
    )


def verified(price: float, agreement: str = "agree") -> dict:
    return {"num_real_sources": 2, "num_sources": 2, "reconciled_price": price, "new_price_verified": True,
            "new_price_agreement": agreement, "sources": [{"source": "internet_lookup", "price": price}]}


def run(policy, **over):
    base = dict(
        category="refrigerator", brand="Hisense", model="REF205DR", age_years=2.0, condition_grade="B",
        condition_score=75.0, defects=[], seller_asking_price=None, image_quality_score=85.0,
        risk_score=20.0, comparables=[], pricing_policy=policy, retail_price=65_000.0,
        price_verification=verified(60_000),
    )
    base.update(over)
    return compute_valuation(**base)


# ---------------------------------------------------------------------------
# Rule 1 and 4: the value formula, one constant, no learned ratio
# ---------------------------------------------------------------------------
class TestValueFormula:
    def test_the_offer_is_the_policy_value_rounded(self, policy):
        r = run(policy)
        v = vp.value_target("refrigerator", 60_000, 2.0, "B")[0]
        assert r.value_target == pytest.approx(v, abs=0.01)
        assert r.opening_offer == vp.round_offer(v) == 21_000
        assert r.base_value_source == "new_price_formula"
        assert r.decision == "negotiate" and r.instant_offer is True

    def test_one_constant_in_place_of_the_learned_ratios(self, policy):
        assert run(policy).acquisition_ratio == 0.72
        assert run(policy, category="tv_monitor").acquisition_ratio == 0.72

    def test_a_learned_ratio_cannot_move_an_offer(self, policy, monkeypatch):
        before = run(policy).opening_offer
        monkeypatch.setattr(rds, "_calibrated_ratios", {
            "refrigerator": {"ratio": 0.30, "raw_median": 0.30, "static_prior": 0.73, "n": 99},
        })
        assert rds.get_category_acquisition_ratio("refrigerator") == 0.30   # still there for the dashboard
        assert run(policy).opening_offer == before

    def test_the_engine_no_longer_reads_the_ratio_service(self):
        import ast

        imported = set()
        for node in ast.walk(ast.parse(inspect.getsource(oe))):
            if isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
        assert not any("reference_data_service" in name for name in imported)
        assert "get_category_acquisition_ratio" not in imported
        assert "get_category_acquisition_ratio(" not in inspect.getsource(oe)

    def test_the_calibrator_stays_callable_for_the_dashboard(self):
        assert callable(rds.compute_calibrated_ratios) and callable(rds.get_calibrated_ratios)

    def test_expected_list_price_is_value_over_072(self, policy):
        r = run(policy)
        assert r.estimated_resale_value == vp.round_offer(r.value_target / 0.72)

    def test_the_breakdown_is_recorded(self, policy):
        b = run(policy).policy_breakdown
        assert (b["S"], b["k"], b["e"], b["reference_price"]) == (0.46, 0.07, 0.30, 35_000)
        assert b["age_factor"] == pytest.approx(math.exp(-0.07 * 1.5), abs=1e-4)
        assert b["condition"] == 1.0 and 0 < b["share_of_new"] < 0.70


# ---------------------------------------------------------------------------
# Rule 6: brand multipliers are all 1.00
# ---------------------------------------------------------------------------
class TestBrand:
    @pytest.mark.parametrize("brand", ["Samsung", "LG", "Mika", "Von", "Roch", "Hisense", "NoBrand", ""])
    def test_the_policy_tables_brand_premiums_no_longer_move_the_offer(self, policy, brand):
        assert run(policy, brand=brand).opening_offer == run(policy, brand="NoBrand").opening_offer

    def test_brand_adjusted_value_is_the_base_value(self, policy):
        r = run(policy, brand="Mika")
        assert r.brand_adjusted_value == r.base_value


# ---------------------------------------------------------------------------
# Rule 2: the matrix holds buy prices
# ---------------------------------------------------------------------------
class TestMatrix:
    def test_model_match_is_blended_at_a_quarter_weight(self, policy):
        plain = run(policy)
        r = run(policy, reference_resale_value=26_000.0, reference_source="matrix",
                reference_match_type="model", reference_age_years=2.0, reference_grade="B",
                has_matrix_match=True)
        v = plain.value_target
        expected = math.exp(0.75 * math.log(v) + 0.25 * math.log(26_000))
        assert r.policy_value == pytest.approx(expected, abs=0.01)
        assert r.base_value_source == "formula+matrix_model" and "matrix_evidence" in r.guardrails_fired

    def test_the_row_is_never_multiplied_by_a_ratio(self, policy):
        # Production: a "1 to 2 years, grade B" row of 33,500 was multiplied by depreciation,
        # condition and the ratio, 0.42 of a figure that was already the price to pay.
        r = run(policy, age_years=1.5, reference_resale_value=33_500.0, reference_source="matrix",
                reference_match_type="model", reference_age_years=1.5, reference_grade="B")
        assert r.opening_offer > run(policy, age_years=1.5).opening_offer
        assert r.policy_breakdown["matrix"]["moved"] == 33_500

    def test_moved_to_the_items_age_and_grade(self, policy):
        r = run(policy, age_years=2.5, condition_grade="C", reference_resale_value=20_000.0,
                reference_source="matrix", reference_match_type="model", reference_age_years=1.5,
                reference_grade="A")
        assert r.policy_breakdown["matrix"]["moved"] == pytest.approx(
            20_000 * math.exp(-0.07) * 0.80 / 1.10, abs=0.01)

    def test_one_past_deal_cannot_move_the_value_far(self, policy):
        plain = run(policy).value_target
        for row in (500.0, 5_000_000.0):
            r = run(policy, reference_resale_value=row, reference_source="matrix",
                    reference_match_type="model", reference_age_years=2.0, reference_grade="B")
            assert 0.93 * plain <= r.policy_value <= 1.06 * plain

    @pytest.mark.parametrize("kind", ["brand_size", "", "brand"])
    def test_a_size_band_match_contributes_confidence_only(self, policy, kind):
        plain = run(policy)
        r = run(policy, reference_resale_value=90_000.0, reference_source="matrix",
                reference_match_type=kind, has_matrix_match=True)
        assert r.opening_offer == plain.opening_offer and r.policy_value == plain.policy_value
        assert r.evidence_score > plain.evidence_score
        assert "matrix_evidence" not in r.guardrails_fired

    def test_the_trace_says_what_the_row_did(self, policy):
        model = run(policy, reference_resale_value=26_000.0, reference_source="matrix",
                    reference_match_type="model", reference_age_years=2.0, reference_grade="B")
        size = run(policy, reference_resale_value=26_000.0, reference_source="matrix",
                   reference_match_type="brand_size")
        assert "blended at a quarter weight" in model.pricing_justification
        assert "does not change the price" in size.pricing_justification


# ---------------------------------------------------------------------------
# Rule 3: sales stock is not a base value
# ---------------------------------------------------------------------------
class TestSalesStock:
    @pytest.mark.parametrize("source", ["sales_stock_exact", "sales_stock_category"])
    def test_a_stock_median_never_prices_the_item(self, policy, source):
        plain = run(policy)
        for median in (5_000.0, 500_000.0):
            r = run(policy, reference_resale_value=median, reference_source=source,
                    has_sales_stock_match=True)
            assert r.opening_offer == plain.opening_offer and r.base_value == plain.base_value

    def test_it_is_corroboration(self, policy):
        assert run(policy, has_sales_stock_match=True).evidence_score > run(policy).evidence_score


# ---------------------------------------------------------------------------
# Rule 5 and 18: condition once, grade is condition only
# ---------------------------------------------------------------------------
class TestCondition:
    def test_multipliers_are_110_100_080(self, policy):
        a, b, c = (run(policy, condition_grade=g).value_target for g in "ABC")
        assert a / b == pytest.approx(1.10, rel=1e-4) and c / b == pytest.approx(0.80, rel=1e-4)

    def test_applied_once_whatever_evidence_is_passed(self, policy):
        for extra in ({}, {"reference_resale_value": 30_000.0, "reference_source": "sales_stock_exact"}):
            a = run(policy, condition_grade="A", **extra).policy_value
            b = run(policy, condition_grade="B", **extra).policy_value
            assert a / b == pytest.approx(1.10, rel=1e-4)

    def test_age_does_not_cap_the_grade_in_the_engine(self, policy):
        # A clean ten-year-old item keeps grade A; the curve charges the age.
        old_a = run(policy, age_years=10, condition_grade="A")
        old_b = run(policy, age_years=10, condition_grade="B")
        assert old_a.condition_grade == "A"
        assert old_a.value_target / old_b.value_target == pytest.approx(1.10, rel=1e-4)

    def test_grade_d_goes_to_a_person(self, policy):
        r = run(policy, condition_grade="D")
        assert r.decision == "review" and "functional_fault" in r.guardrails_fired


class TestGradeAndAgeInTheRouteAndThePrompt:
    def test_the_route_has_no_age_based_grade_cap(self):
        from greenbay_ai_evaluator.api import router as rt

        src = inspect.getsource(rt.evaluate_trade_in)
        assert "Condition capped to" not in src
        assert 'grade = "C"' not in src and 'grade = "B"' not in src
        assert "reconcile_grade(" in src

    def test_the_vision_prompt_has_no_age_rules(self):
        from greenbay_ai_evaluator.services import vision_service as vs

        prompt = vs.VISION_SYSTEM_PROMPT
        assert "AGE-BASED" not in prompt and "years old must be Grade" not in prompt
        assert "Do NOT lower the grade because the item is old" in prompt
        src = inspect.getsource(vs.analyze_images)
        assert "Maximum grade" not in src


# ---------------------------------------------------------------------------
# Rule 7: defects
# ---------------------------------------------------------------------------
class TestDefects:
    def test_cosmetic_wear_is_not_deducted(self, policy):
        plain = run(policy)
        r = run(policy, defects=[{"type": "cosmetic_scratch", "description": "Scratches", "severity": "medium"},
                                 {"type": "cosmetic_scratch"}])
        assert r.defect_deduction_total == 0 and r.opening_offer == plain.opening_offer
        assert r.decision == plain.decision
        # Dents and rust are not deducted either. Since 3 Dec 2026 they send the
        # item to a person, priced at grade C (tests/test_visible_wear_and_unused.py).
        worn = run(policy, defects=[{"type": "cosmetic_dent", "description": "Dents", "severity": "medium"},
                                    {"type": "rust", "description": "Rust"}])
        assert worn.defect_deduction_total == 0 and worn.decision == "review"

    def test_no_flat_shilling_deductions(self, policy):
        # The old table took KES 300 to 5,000 per line, 14% of a cheap item.
        cheap = run(policy, category="microwave", price_verification=verified(9_000),
                    defects=[{"type": "cosmetic_scratch"}] * 6)
        assert cheap.defect_deduction_total == 0

    def test_five_percent_per_missing_part_at_most_ten(self, policy):
        plain = run(policy)
        one = run(policy, defects=[{"type": "missing_parts", "description": "Missing parts"}])
        two = run(policy, defects=[{"type": "missing_shelf"}, {"type": "missing_tray"}])
        five = run(policy, defects=[{"type": "missing_shelf"}] * 5)
        assert one.policy_value == pytest.approx(plain.policy_value * 0.95, abs=0.01)
        assert two.policy_value == pytest.approx(plain.policy_value * 0.90, abs=0.01)
        assert five.policy_value == two.policy_value
        assert one.defect_deduction_total == pytest.approx(plain.policy_value * 0.05, abs=0.01)
        assert one.defect_details[0]["class"] == "missing_part" and one.defect_details[0]["deduction"] > 0
        assert one.decision != "review"

    def test_deductions_are_capped_at_a_quarter(self, policy):
        assert vp.MAX_DEDUCTION_SHARE == 0.25
        r = run(policy, defects=[{"type": "missing_shelf"}] * 20)
        assert r.defect_deduction_total <= r.condition_adjusted_value * 0.25 + 0.01

    @pytest.mark.parametrize("defect", [
        {"type": "not_cooling_heating", "description": "Not cooling / heating", "severity": "medium"},
        {"type": "noisy", "description": "Noisy", "severity": "medium"},
        {"type": "water_leak", "description": "Leaks", "severity": "medium"},
        {"type": "user_reported", "description": "The compressor is faulty", "severity": "medium"},
        {"type": "seal", "description": "Torn door seal", "severity": "high", "source": "vision"},
    ])
    def test_a_functional_fault_gets_no_instant_price(self, policy, defect):
        r = run(policy, defects=[defect])
        assert r.decision == "review" and r.instant_offer is False
        assert "functional_fault" in r.guardrails_fired and r.functional_faults
        assert r.confidence_score < 80
        assert "a faulty item is priced by a person" in r.decision_reason

    def test_a_faulty_item_shows_the_guide_figure_not_the_working_value(self, policy):
        working = run(policy)
        faulty = run(policy, defects=[{"type": "not_cooling_heating"}])
        assert faulty.opening_offer == vp.round_offer(working.opening_offer * 0.50)
        tv = run(policy, category="tv_monitor", defects=[{"type": "dead_pixels"}])
        tv_ok = run(policy, category="tv_monitor")
        assert tv.opening_offer == vp.round_offer(tv_ok.opening_offer * 0.25)
        assert faulty.acquisition_ceiling == faulty.opening_offer

    def test_vision_free_text_is_never_a_deduction(self, policy):
        plain = run(policy)
        seen = [{"type": "surface_wear", "description": "Light scratches on the door", "severity": "low",
                 "source": "vision"},
                {"type": "missing_shelf", "description": "A shelf appears to be missing", "severity": "medium",
                 "source": "vision"},
                {"type": "dust", "description": "Dusty condenser coils", "severity": "medium", "source": "vision"}]
        r = run(policy, defects=seen)
        assert r.defect_deduction_total == 0 and r.opening_offer == plain.opening_offer
        assert r.decision == plain.decision

    def test_the_old_deduction_table_is_not_read(self):
        assert "DEFECT_DEDUCTIONS" not in inspect.getsource(oe)


# ---------------------------------------------------------------------------
# Rule 8: no image-quality multiplier
# ---------------------------------------------------------------------------
class TestImageQuality:
    def test_poor_photos_do_not_lower_the_price(self, policy):
        good, bad = run(policy, image_quality_score=85.0), run(policy, image_quality_score=30.0)
        assert bad.opening_offer == good.opening_offer and bad.estimated_resale_value == good.estimated_resale_value
        assert bad.image_quality_penalty_applied is False

    def test_poor_photos_go_to_a_person(self, policy):
        bad = run(policy, image_quality_score=49.0)
        assert bad.decision == "review" and "poor_photos" in bad.guardrails_fired
        assert run(policy, image_quality_score=50.0).decision != "review"


# ---------------------------------------------------------------------------
# Rule 10: closed-deal history is evidence only
# ---------------------------------------------------------------------------
class TestHistory:
    @pytest.mark.parametrize("avg", [1_000.0, 8_500.0, 500_000.0])
    def test_history_neither_floors_nor_caps(self, policy, avg):
        plain = run(policy)
        r = run(policy, historical_team_avg=avg)
        assert r.opening_offer == plain.opening_offer
        assert r.floor_applied is False and r.ceiling_applied is False

    def test_it_is_recorded(self, policy):
        r = run(policy, historical_team_avg=18_000.0)
        assert "Closed deals for this model average KES 18,000" in r.pricing_justification
        assert r.policy_breakdown["same_model_closed_deal_avg"] == 18_000


# ---------------------------------------------------------------------------
# Rule 11, 12 and 14: ceilings kept, the 60% floor and the backstop gone
# ---------------------------------------------------------------------------
class TestCeilingsAndFloors:
    def test_ceiling_shares(self):
        assert oe._max_tradein_to_new("refrigerator") == oe._max_tradein_to_new("tv") == 0.70
        assert oe._max_tradein_to_new("cooker_oven") == 0.60
        assert oe._max_tradein_to_new("microwave") == oe._max_tradein_to_new("water_dispenser") == 0.50
        assert oe.DEFAULT_MAX_TRADEIN_TO_NEW == 0.45

    def test_the_offer_never_exceeds_the_new_price_ceiling(self, policy, monkeypatch):
        monkeypatch.setenv("ASKING_PRICE_MODE", "blend")
        # A cheap grade A microwave with a very high ask: value x 1.20 passes 50% of new.
        r = run(policy, category="microwave", age_years=0.2, condition_grade="A",
                price_verification=verified(4_000), seller_asking_price=50_000.0)
        assert r.opening_offer <= 0.50 * 4_000
        assert r.new_price_ceiling_applied and "new_price_ceiling" in r.guardrails_fired
        assert "New-price ceiling" in r.guardrail_note
        assert r.acquisition_ceiling <= 0.50 * 4_000

    def test_the_sixty_percent_floor_is_gone(self, policy):
        assert not hasattr(oe, "NEW_PRICE_FLOOR_SAFETY")
        for kw in ({}, {"reference_resale_value": 100.0, "reference_source": "sales_stock_exact"},
                   {"historical_team_avg": 100.0}):
            assert run(policy, **kw).new_price_floor_applied is False

    def test_no_surviving_path_lands_below_085_of_the_value_target(self, policy):
        for row in (1.0, 100.0, 10_000_000.0):
            r = run(policy, reference_resale_value=row, reference_source="matrix",
                    reference_match_type="model", reference_age_years=0.5, reference_grade="A")
            assert r.condition_adjusted_value >= 0.85 * r.value_target - 0.01

    def test_the_margin_backstop_no_longer_changes_the_price(self, policy):
        assert not hasattr(oe, "MAX_OFFER_TO_RESALE")
        assert "Margin backstop" not in inspect.getsource(oe.compute_valuation)

    def test_a_list_price_alert_is_raised_and_the_price_is_kept(self, policy):
        plain = run(policy)
        logged: list[str] = []
        from loguru import logger

        sink = logger.add(lambda m: logged.append(str(m)), level="WARNING")
        try:
            r = run(policy, stock_list_price=plain.opening_offer / 0.90)   # the offer is 90% of list
            quiet = run(policy, stock_list_price=plain.opening_offer / 0.79)
        finally:
            logger.remove(sink)
        assert r.opening_offer == plain.opening_offer and r.decision == plain.decision
        assert "list_price_alert" in r.guardrails_fired and "List-price alert" in r.guardrail_note
        assert any("List-price alert" in m for m in logged)
        assert "list_price_alert" not in quiet.guardrails_fired

    def test_no_alert_without_a_known_list_price(self, policy):
        assert "list_price_alert" not in run(policy).guardrails_fired


# ---------------------------------------------------------------------------
# Rule 16: no instant offer without a verified new price
# ---------------------------------------------------------------------------
class TestVerifiedNewPrice:
    def test_the_wizards_category_guess_goes_to_a_person(self, policy):
        r = run(policy, price_verification={"num_real_sources": 0, "num_sources": 0,
                                            "reconciled_price": 65_000, "sources": []},
                retail_price_is_guess=True)
        assert r.decision == "review" and r.confidence_score <= 60
        assert "category_guess_confidence_cap" in r.guardrails_fired
        assert r.base_value_source == "formula_unverified_price"

    @pytest.mark.parametrize("pv", [
        None,
        {"num_real_sources": 0, "num_sources": 0, "reconciled_price": 65_000, "sources": []},
        {"num_real_sources": 3, "num_sources": 3, "reconciled_price": 65_000, "new_price_verified": False,
         "sources": [{"source": "historical_sheet", "price": 20_000}]},
    ])
    def test_any_unverified_figure_goes_to_a_person(self, policy, pv):
        r = run(policy, price_verification=pv, retail_price_is_guess=False)
        assert r.decision == "review" and r.instant_offer is False and r.confidence_score < 80
        assert "no verified new price" in r.decision_reason

    def test_strong_other_evidence_does_not_stand_in_for_a_new_price(self, policy):
        from greenbay_ai_evaluator.engine.offer_engine import Comparable

        r = run(policy, price_verification={"num_real_sources": 4, "num_sources": 4,
                                            "reconciled_price": 65_000, "sources": []},
                comparables=[Comparable(resale_price=20_000) for _ in range(6)],
                has_matrix_match=True, has_sales_stock_match=True)
        assert r.evidence_score >= 80 and r.decision == "review" and r.confidence_score < 80

    def test_the_indication_is_still_attached(self, policy):
        r = run(policy, price_verification=None)
        assert r.opening_offer > 0 and r.indicative_offer == r.opening_offer
        assert "Indicative figure for staff" in r.decision_reason


# ---------------------------------------------------------------------------
# Rule 19 and decision 3: what the engine may price on its own
# ---------------------------------------------------------------------------
class TestWhoDecides:
    def test_verified_young_working_and_small_is_priced_by_the_engine(self, policy):
        r = run(policy)
        assert r.instant_offer and r.decision in ("negotiate", "accept", "decline")
        assert r.confidence_score >= 80 and r.review_reasons == []
        assert "WHO DECIDES: the engine" in r.pricing_justification

    def test_no_comparables_or_matrix_row_are_needed(self, policy):
        # The old score capped a verified price with no comparables at 50%, so only
        # items that happened to be in a frozen sheet ever got an instant offer.
        r = run(policy)
        assert r.evidence_score < 80 <= r.confidence_score

    def test_over_five_years_goes_to_a_person(self, policy):
        assert run(policy, age_years=5.0).decision != "review"
        old = run(policy, age_years=5.5)
        assert old.decision == "review" and "age_over_limit" in old.guardrails_fired
        assert old.opening_offer > 0

    def test_over_the_auto_offer_limit_goes_to_a_person(self, policy):
        big = run(policy, category="tv_monitor", age_years=0.5, price_verification=verified(165_000))
        assert big.opening_offer > 40_000 and big.decision == "review"
        assert "auto_offer_limit" in big.guardrails_fired and big.auto_offer_limit == 40_000
        assert "over the KES 40,000 limit" in big.decision_reason

    def test_at_the_limit_is_still_the_engines(self, policy, monkeypatch):
        r = run(policy)
        monkeypatch.setenv("AUTO_OFFER_MAX_KES", str(int(r.opening_offer)))
        assert run(policy).decision != "review"
        monkeypatch.setenv("AUTO_OFFER_MAX_KES", str(int(r.opening_offer) - 1))
        assert run(policy).decision == "review"

    def test_high_risk_goes_to_a_person(self, policy):
        assert run(policy, risk_score=80.0).decision == "review"

    def test_reasons_found_before_the_engine_are_kept(self, policy):
        r = run(policy, person_reasons=["the photos look like grade D, two grades below the seller's B"])
        assert r.decision == "review" and "two grades below" in r.decision_reason

    def test_a_person_never_gets_a_score_of_80_or_more(self, policy):
        for kw in ({"age_years": 7}, {"defects": [{"type": "noisy"}]}, {"image_quality_score": 10.0},
                   {"price_verification": None}, {"risk_score": 90.0}):
            r = run(policy, has_matrix_match=True, has_sales_stock_match=True, **kw)
            assert r.decision == "review" and r.confidence_score <= 75, kw

    def test_every_reason_is_listed(self, policy):
        r = run(policy, age_years=8, defects=[{"type": "water_leak", "description": "Leaks"}],
                price_verification=None, image_quality_score=20.0)
        assert len(r.review_reasons) == 4
        for part in ("no verified new price", "8.0 years old", "functional fault", "photos are too poor"):
            assert part in r.decision_reason


# ---------------------------------------------------------------------------
# Rule 22: how well the new-price sources agreed
# ---------------------------------------------------------------------------
class TestNewPriceAgreement:
    def test_a_variant_mix_up_goes_to_a_person(self, policy):
        r = run(policy, price_verification=verified(60_000, "conflict"))
        assert r.decision == "review" and "new_price_conflict" in r.guardrails_fired
        assert "more than 60% apart" in r.decision_reason

    def test_an_uncertain_price_goes_to_a_person_above_15000(self, policy):
        big = run(policy, price_verification=verified(60_000, "uncertain"))
        assert big.opening_offer > 15_000 and big.decision == "review"
        assert "new_price_uncertain" in big.guardrails_fired

    def test_an_uncertain_price_under_15000_is_shown_with_lower_confidence(self, policy):
        small = run(policy, price_verification=verified(25_000, "uncertain"), has_matrix_match=True,
                    has_sales_stock_match=True)
        sure = run(policy, price_verification=verified(25_000, "agree"), has_matrix_match=True,
                   has_sales_stock_match=True)
        assert small.opening_offer <= 15_000 and small.decision != "review"
        assert small.confidence_score == 80 and small.confidence_score <= sure.confidence_score

    def test_a_high_price_from_one_source_goes_to_a_person(self, policy):
        r = run(policy, price_verification=verified(350_000, "needs_second_source"))
        assert r.decision == "review" and "new_price_needs_second_source" in r.guardrails_fired

    @pytest.mark.parametrize("agreement", ["agree", "median", "single_source", ""])
    def test_an_accepted_price_is_priced_by_the_engine(self, policy, agreement):
        assert run(policy, price_verification=verified(60_000, agreement)).decision != "review"


# ---------------------------------------------------------------------------
# One source up to KES 60,000 new, two agreeing sources above it (30 Nov 2026)
# ---------------------------------------------------------------------------
class TestSourcesNeededByNewPrice:
    def test_the_threshold_is_a_named_constant_with_its_reason(self):
        import inspect

        assert vp.ONE_SOURCE_MAX_NEW_PRICE_KES == 60_000
        assert vp.ONE_SOURCE_MAX_NEW_PRICE_KES < vp.AUTO_OFFER_MAX_NEW_PRICE_KES
        src = inspect.getsource(vp)
        assert "nine in ten of GreenBay's purchases" in src and "ONE_SOURCE_MAX_NEW_PRICE_KES" in src

    @pytest.mark.parametrize("price", [9_000, 35_000, 60_000])
    def test_one_matching_source_is_enough_up_to_the_limit(self, policy, price):
        r = run(policy, category="microwave" if price < 10_000 else "refrigerator",
                price_verification=verified(price, "single_source"))
        assert r.instant_offer and r.decision != "review"
        assert "one source is enough up to KES 60,000 new" in r.pricing_justification

    @pytest.mark.parametrize("price", [60_500, 75_000, 100_000])
    def test_above_the_limit_one_source_goes_to_a_person_with_a_plain_reason(self, policy, price):
        r = run(policy, price_verification=verified(price, "single_source"))
        assert r.decision == "review" and not r.instant_offer
        assert "new_price_two_sources_required" in r.guardrails_fired
        reason = " ".join(r.review_reasons)
        assert "costs over KES 60,000 new and only one price source found it" in reason
        assert "two sources must agree" in reason and EM_DASH not in reason
        assert r.opening_offer > 0   # the figure staff see is still worked out

    @pytest.mark.parametrize("price", [60_500, 75_000, 100_000])
    def test_above_the_limit_two_agreeing_sources_are_priced_by_the_engine(self, policy, price):
        for agreement in ("agree", "median"):
            r = run(policy, price_verification=verified(price, agreement))
            assert r.instant_offer and r.decision != "review", (price, agreement)
            assert "new_price_two_sources_required" not in r.guardrails_fired
            assert "two sources agree on it" in r.pricing_justification

    def test_above_the_limit_sources_25_to_60_percent_apart_go_to_a_person(self, policy):
        r = run(policy, price_verification=verified(75_000, "uncertain"))
        assert r.decision == "review" and "new_price_two_sources_required" in r.guardrails_fired
        assert "the two price sources differ by more than 25%" in " ".join(r.review_reasons)

    def test_above_the_limit_an_unknown_agreement_is_not_two_sources(self, policy):
        # A verified price with no word on how many sources gave it (a typed
        # price, an older caller) is not two agreeing sources.
        r = run(policy, price_verification=verified(75_000, ""))
        assert r.decision == "review" and "new_price_two_sources_required" in r.guardrails_fired

    def test_a_conflict_keeps_its_own_reason(self, policy):
        r = run(policy, price_verification=verified(75_000, "conflict"))
        assert "new_price_conflict" in r.guardrails_fired
        assert "new_price_two_sources_required" not in r.guardrails_fired

    def test_below_the_limit_sources_that_differ_keep_the_old_rule(self, policy):
        # 25 to 60% apart: priced by the engine while the figure is under 15,000.
        small = run(policy, category="microwave", price_verification=verified(12_000, "uncertain"))
        assert small.instant_offer and small.confidence_score == 80
        big = run(policy, price_verification=verified(58_000, "uncertain"))
        assert big.decision == "review" and "new_price_uncertain" in big.guardrails_fired

    def test_the_limit_is_converted_for_other_currencies(self, policy):
        ug = dict(currency="UGX", defect_scale=28.0, round_step=10_000)
        # 60,000 x 28 = 1,680,000 UGX
        under = run(policy, price_verification=verified(1_600_000, "single_source"), **ug)
        over = run(policy, price_verification=verified(1_800_000, "single_source"), **ug)
        agreed = run(policy, price_verification=verified(1_800_000, "agree"), **ug)
        assert under.instant_offer and agreed.instant_offer
        assert over.decision == "review" and "new_price_two_sources_required" in over.guardrails_fired
        assert "costs over UGX 1,680,000 new" in " ".join(over.review_reasons)
        assert "KES" not in " ".join(over.review_reasons)


# ---------------------------------------------------------------------------
# Rule 13: the asking price. The full rule (blend) is live since 30 Nov 2026;
# cap only is one setting away and is what the shadow figure records.
# ---------------------------------------------------------------------------
class TestAskingPrice:
    def test_blend_is_the_default(self, policy):
        assert vp.DEFAULT_ASKING_MODE == "blend"
        assert pricing_settings.current().asking_price_mode == "blend"
        assert run(policy).asking_price_mode == "blend"

    def test_with_no_setting_at_all_the_mode_is_blend(self, policy, monkeypatch):
        monkeypatch.setenv("ASKING_PRICE_MODE", "")
        assert pricing_settings.current().asking_price_mode == "blend"
        assert PricingSettings().asking_price_mode == "blend"

    def test_a_high_ask_lifts_the_offer_by_at_most_20_percent_never_above_the_ask(self, policy):
        plain = run(policy)
        v = plain.policy_value
        for ask in (30_000.0, 60_000.0, 500_000.0):
            r = run(policy, seller_asking_price=ask)
            assert plain.opening_offer < r.opening_offer <= ask
            assert r.opening_offer <= 1.20 * v + 250   # at most 20% of our value, plus rounding
            assert r.offer_cap_only == plain.opening_offer   # the other mode, kept for comparison

    def test_cap_only_a_high_ask_does_not_lift_the_offer(self, policy, monkeypatch):
        monkeypatch.setenv("ASKING_PRICE_MODE", "cap_only")
        plain = run(policy)
        for ask in (30_000.0, 60_000.0, 500_000.0):
            assert run(policy, seller_asking_price=ask).opening_offer == plain.opening_offer

    def test_an_ask_at_or_below_our_value_is_paid_in_full(self, policy):
        v = run(policy).policy_value
        for ask in (round(v * 0.6), round(v * 0.9), 20_300.0):
            r = run(policy, seller_asking_price=float(ask))
            assert r.opening_offer == ask and r.decision == "accept"
            assert "paid in full" in r.pricing_justification

    def test_never_above_the_ask(self, policy):
        for ask in (350.0, 4_900.0, 10_300.0, 22_100.0, 90_000.0):
            assert run(policy, seller_asking_price=ask).opening_offer <= ask

    def test_cap_only_the_full_rule_is_computed_and_carried_but_not_shown(self, policy, monkeypatch):
        monkeypatch.setenv("ASKING_PRICE_MODE", "cap_only")
        r = run(policy, seller_asking_price=40_000.0)
        v = r.policy_value
        blend = min(max(v ** 0.4 * (0.77 * 40_000) ** 0.6, v), 1.20 * v, 40_000)
        assert r.offer_asking_blend == vp.round_offer(blend)
        assert r.offer_cap_only == r.opening_offer < r.offer_asking_blend

    def test_the_full_rule_is_live(self, policy):
        r = run(policy, seller_asking_price=40_000.0)
        assert r.asking_price_mode == "blend"
        assert r.opening_offer == r.offer_asking_blend > r.offer_cap_only
        assert r.opening_offer <= 1.20 * r.policy_value + 250   # lifted by at most 20%, plus rounding
        assert "asking_lift" in r.guardrails_fired

    def test_the_full_rule_still_pays_a_low_ask_in_full_and_never_more(self, policy, monkeypatch):
        monkeypatch.setenv("ASKING_PRICE_MODE", "blend")
        assert run(policy, seller_asking_price=15_000.0).opening_offer == 15_000
        assert run(policy, seller_asking_price=23_000.0).opening_offer <= 23_000

    def test_an_ask_under_half_our_value_is_checked_by_a_person(self, policy):
        r = run(policy, seller_asking_price=8_000.0)
        assert r.opening_offer == 8_000 and r.decision == "review"
        assert "ask_under_half_value" in r.guardrails_fired

    def test_an_unknown_mode_falls_back_to_the_default(self, policy, monkeypatch):
        monkeypatch.setenv("ASKING_PRICE_MODE", "double-it")
        assert run(policy, seller_asking_price=40_000.0).asking_price_mode == "blend"

    def test_decisions(self, policy):
        v = run(policy).policy_value
        assert run(policy, seller_asking_price=None).decision == "negotiate"
        assert run(policy, seller_asking_price=v * 0.9).decision == "accept"
        assert run(policy, seller_asking_price=v * 1.1).decision == "negotiate"
        assert run(policy, seller_asking_price=v * 1.5).decision == "negotiate"
        assert run(policy, seller_asking_price=v * 2.5).decision == "decline"


# ---------------------------------------------------------------------------
# Rule 23: the acquisition ceiling and the one improved offer
# ---------------------------------------------------------------------------
class TestCeilingAndImprovedOffer:
    def test_ceiling_is_120_percent_of_value_or_the_ask(self, policy):
        plain = run(policy)
        assert plain.acquisition_ceiling == vp.round_offer(1.20 * plain.policy_value)
        low = run(policy, seller_asking_price=plain.policy_value * 1.1)
        assert low.acquisition_ceiling == pytest.approx(plain.policy_value * 1.1, abs=0.01)
        high = run(policy, seller_asking_price=500_000.0)
        assert high.acquisition_ceiling == plain.acquisition_ceiling

    def test_no_walkaway_figure_below_the_offer(self, policy):
        r = run(policy)
        assert r.walkaway_limit == r.opening_offer

    def test_the_improved_offer_is_at_most_ten_percent_and_never_above_the_ceiling(self, policy, monkeypatch):
        for mode in ("cap_only", "blend"):
            monkeypatch.setenv("ASKING_PRICE_MODE", mode)
            for ask in (None, 24_000.0, 26_000.0, 60_000.0):
                for new in (20_000, 60_000, 110_000):
                    r = run(policy, seller_asking_price=ask, price_verification=verified(new))
                    cap = improved_offer_cap(r.opening_offer, r.acquisition_ceiling, 500)
                    assert r.opening_offer <= cap <= r.acquisition_ceiling, (mode, ask, new)
                    assert cap <= r.opening_offer * 1.10 + 1e-6, (mode, ask, new)
                    if ask:
                        assert cap <= ask
                        better = improved_offer(ask, r.opening_offer, r.acquisition_ceiling, 500)
                        assert better is None or better <= min(ask, r.acquisition_ceiling)

    def test_the_improved_offer_cannot_pass_the_new_price_ceiling(self, policy):
        r = run(policy, category="microwave", age_years=0.2, condition_grade="A",
                price_verification=verified(4_000))
        assert improved_offer_cap(r.opening_offer, r.acquisition_ceiling, 100) <= 0.50 * 4_000

    def test_risk_trims_the_ceiling_but_never_below_the_offer(self, policy):
        low, high = run(policy, risk_score=20.0), run(policy, risk_score=60.0)
        assert high.risk_adjustment_applied and high.acquisition_ceiling < low.acquisition_ceiling
        assert high.acquisition_ceiling >= high.opening_offer


# ---------------------------------------------------------------------------
# Rule 9: rounding
# ---------------------------------------------------------------------------
class TestRounding:
    def test_500_from_5000_upward(self, policy):
        for new in (30_000, 47_000, 61_500, 88_800):
            r = run(policy, price_verification=verified(new))
            assert r.opening_offer >= 5_000 and r.opening_offer % 500 == 0
            assert abs(r.opening_offer - r.policy_value) <= 250

    def test_100_below_5000(self, policy):
        r = run(policy, category="microwave", price_verification=verified(9_000))
        assert r.opening_offer < 5_000 and r.opening_offer % 100 == 0 and r.opening_offer % 500 != 0
        assert abs(r.opening_offer - r.policy_value) <= 50

    def test_halves_round_up(self):
        assert oe._round_price(2_250, 500) == 2_500 and oe._round_price(12_250, 500) == 12_500
        assert oe._round_price(15_000, 10_000) == 20_000

    def test_uganda_and_nigeria_keep_their_steps(self, policy):
        ug = run(policy, currency="UGX", defect_scale=28.0, round_step=10_000,
                 price_verification=verified(1_700_000))
        ng = run(policy, currency="NGN", defect_scale=11.76, round_step=5_000,
                 price_verification=verified(700_000))
        assert ug.opening_offer % 10_000 == 0 and ng.opening_offer % 5_000 == 0
        assert ug.acquisition_ceiling % 10_000 == 0 and ug.estimated_resale_value % 10_000 == 0


# ---------------------------------------------------------------------------
# Presets and the environment switch
# ---------------------------------------------------------------------------
class TestPresetSwitch:
    def test_default_is_recommended(self, policy):
        assert pricing_settings.current() == PricingSettings("recommended", "", "blend", 40_000.0)
        assert run(policy).pricing_preset == "recommended"

    def test_environment_variable_changes_the_level_with_no_code_change(self, policy, monkeypatch):
        offers = {}
        for name in ("conservative", "recommended", "generous"):
            monkeypatch.setenv("PRICING_PRESET", name)
            r = run(policy)
            assert r.pricing_preset == name
            offers[name] = r.opening_offer
        assert offers["conservative"] < offers["recommended"] < offers["generous"]
        assert offers["recommended"] == vp.round_offer(vp.value_target("refrigerator", 60_000, 2.0, "B")[0])
        assert offers["generous"] == vp.round_offer(
            vp.value_target("refrigerator", 60_000, 2.0, "B", "generous")[0])

    def test_tv_override_moves_tvs_and_nothing_else(self, policy, monkeypatch):
        tv = run(policy, category="tv_monitor", price_verification=verified(40_000), age_years=0.5)
        fridge = run(policy)
        monkeypatch.setenv("PRICING_TV_PRESET", "generous")
        tv_staff = run(policy, category="tv_monitor", price_verification=verified(40_000), age_years=0.5)
        assert (tv.opening_offer, tv_staff.opening_offer) == (21_000, 24_500)   # 53% and 61% of 40,000
        assert tv_staff.pricing_tv_preset == "generous" and tv_staff.pricing_preset == "recommended"
        assert run(policy).opening_offer == fridge.opening_offer

    def test_case_and_spaces_are_forgiven(self, policy, monkeypatch):
        monkeypatch.setenv("PRICING_PRESET", "  Generous ")
        assert run(policy).pricing_preset == "generous"

    @pytest.mark.parametrize("bad", ["", "aggressive", "0.9"])
    def test_an_unknown_preset_falls_back_to_recommended(self, policy, monkeypatch, bad):
        monkeypatch.setenv("PRICING_PRESET", bad)
        assert run(policy).pricing_preset == "recommended"

    @pytest.mark.parametrize("bad", ["", "lots", "-5", "0"])
    def test_a_bad_limit_falls_back_to_40000(self, monkeypatch, bad):
        monkeypatch.setenv("AUTO_OFFER_MAX_KES", bad)
        assert pricing_settings.current().auto_offer_max_kes == 40_000

    def test_limit_accepts_thousands_separators(self, monkeypatch):
        monkeypatch.setenv("AUTO_OFFER_MAX_KES", "25,000")
        assert pricing_settings.current().auto_offer_max_kes == 25_000

    def test_all_four_are_read_together_once_per_evaluation(self, policy, monkeypatch):
        seen = []
        real = pricing_settings.current

        def counting():
            seen.append(1)
            return real()

        monkeypatch.setattr(pricing_settings, "current", counting)
        run(policy, seller_asking_price=30_000.0)
        assert len(seen) == 1

    def test_explicit_settings_win_over_the_environment(self, policy, monkeypatch):
        monkeypatch.setenv("PRICING_PRESET", "generous")
        r = run(policy, settings=PricingSettings(preset="conservative"))
        assert r.pricing_preset == "conservative"

    def test_the_app_settings_carry_the_same_four(self):
        from app.config import Settings

        fields = Settings.model_fields
        for name in ("pricing_preset", "pricing_tv_preset", "asking_price_mode", "auto_offer_max_kes"):
            assert name in fields
        assert (fields["pricing_preset"].default, fields["asking_price_mode"].default) == ("recommended", "blend")
        assert fields["auto_offer_max_kes"].default == "40000" and fields["pricing_tv_preset"].default == ""

    def test_env_example_documents_them(self):
        import pathlib

        text = (pathlib.Path(oe.__file__).resolve().parents[2] / "env.example").read_text()
        for line in ("PRICING_PRESET=recommended", "PRICING_TV_PRESET=", "ASKING_PRICE_MODE=blend",
                     "AUTO_OFFER_MAX_KES=40000"):
            assert line in text

    def test_label_for_the_ledger(self):
        assert PricingSettings().label() == "value-v1/recommended/blend"
        long = PricingSettings("conservative", "generous", "cap_only").label()
        assert long == "value-v1/conservative+tv-generous/cap_only" or len(long) == 40
        assert len(long) <= 40


# ---------------------------------------------------------------------------
# Markets: the same policy, KES constants converted
# ---------------------------------------------------------------------------
class TestOtherMarkets:
    @pytest.mark.parametrize("currency,scale,step", [("UGX", 1 / 0.0357, 10_000), ("NGN", 1 / 0.085, 5_000)])
    def test_same_share_of_new_as_kenya(self, policy, currency, scale, step):
        ke = run(policy)
        local = run(policy, currency=currency, defect_scale=scale, round_step=step,
                    price_verification=verified(60_000 * scale))
        assert local.value_target == pytest.approx(ke.value_target * scale, rel=1e-6)
        assert local.policy_breakdown["reference_price"] == pytest.approx(35_000 * scale, rel=1e-6)
        assert local.policy_breakdown["share_of_new"] == ke.policy_breakdown["share_of_new"]

    def test_the_auto_offer_limit_is_converted(self, policy):
        scale = 1 / 0.0357
        r = run(policy, currency="UGX", defect_scale=scale, round_step=10_000,
                price_verification=verified(60_000 * scale))
        assert r.auto_offer_limit == pytest.approx(40_000 * scale, abs=0.01)
        assert r.opening_offer < r.auto_offer_limit and "auto_offer_limit" not in r.guardrails_fired
        big = run(policy, category="tv_monitor", age_years=0.5, currency="UGX", defect_scale=scale,
                  round_step=10_000, price_verification=verified(165_000 * scale))
        assert "auto_offer_limit" in big.guardrails_fired

    def test_the_minimum_offer_is_one_local_step(self, policy):
        r = run(policy, category="small_kitchen", age_years=10, condition_grade="C", currency="UGX",
                defect_scale=28.0, round_step=10_000, price_verification=verified(20_000))
        assert r.opening_offer == 10_000

    def test_text_never_calls_local_money_kes(self, policy):
        r = run(policy, currency="UGX", defect_scale=28.0, round_step=10_000,
                price_verification=verified(1_700_000), age_years=7)
        blob = r.pricing_justification + r.decision_reason + " ".join(r.review_reasons)
        assert "KES " not in blob and "UGX " in blob


# ---------------------------------------------------------------------------
# The contract with the wizard and the partner pages
# ---------------------------------------------------------------------------
class TestReviewContract:
    def test_decision_values_are_unchanged(self, policy):
        seen = set()
        for kw in ({}, {"seller_asking_price": 9_000.0}, {"seller_asking_price": 18_000.0},
                   {"seller_asking_price": 90_000.0}, {"age_years": 9}, {"price_verification": None}):
            seen.add(run(policy, **kw).decision)
        assert seen <= DECISIONS and {"negotiate", "accept", "decline", "review"} <= seen

    def test_a_review_carries_the_indicative_figure_for_staff(self, policy):
        r = run(policy, age_years=9)
        assert r.decision == "review" and r.opening_offer > 0
        assert r.opening_offer == r.indicative_offer
        assert "indication for staff, not an offer" in r.pricing_justification

    def test_the_wizard_gate_still_reads_review_and_confidence(self):
        import pathlib

        app_js = (pathlib.Path(oe.__file__).resolve().parents[2] / "frontend" / "app.js").read_text()
        assert "confidence < 80 || data.decision === 'review'" in app_js
        # 30 Nov 2026: a review shows the customer no figure at all, so the
        # label it used to carry is gone (tests/test_market_parity.py).
        assert "Preliminary estimate" not in app_js

    @pytest.mark.usefixtures("plain_mika")
    def test_a_partner_page_shows_no_credit_figure_on_review(self, policy):
        mika = get_partner("mika")
        review = run(policy, brand="Mika", age_years=8)
        instant = run(policy, brand="Mika", age_years=3)
        assert partner_rules.credit_offer(mika, decision=review.decision, opening_offer=review.opening_offer,
                                          age_years=8, risk_score=10) is None
        assert partner_rules.credit_offer(mika, decision=instant.decision, opening_offer=instant.opening_offer,
                                          age_years=3, risk_score=10) == instant.opening_offer

    def test_the_partner_nominal_and_floor_rules_still_work(self, policy):
        mika = get_partner("mika")
        old = run(policy, brand="Mika", age_years=13, condition_grade="C", price_verification=None,
                  retail_price=40_000.0, retail_price_is_guess=True)
        assert old.decision == "review" and old.opening_offer > 0
        # the deploy check: a 13-year-old Mika item gets the KES 500 nominal credit
        assert partner_rules.credit_offer(mika, decision=old.decision, opening_offer=old.opening_offer,
                                          age_years=13, risk_score=10) == 500
        assert partner_rules.credit_offer(mika, decision="accept", opening_offer=300, age_years=3,
                                          risk_score=10) == 500


# ---------------------------------------------------------------------------
# The justification staff read
# ---------------------------------------------------------------------------
class TestJustification:
    def test_step_by_step_with_the_numbers(self, policy):
        r = run(policy, brand="Mika", model="MRNF202DS", age_years=0.5, seller_asking_price=37_000.0,
                price_verification=verified(46_750))
        text = r.pricing_justification
        for part in (
            "1. New price: KES 46,750 (verified, two sources agree).",
            "2. Share of new: 46%.",
            "3. Age 0.5 years: x 1.00",
            "4. Price level: x 0.92",
            "5. Condition grade B: x 1.00",
            "Value target: KES 46,750 x 0.46 x 1.00 x 0.92 x 1.00 = KES 19,716 (42% of new).",
            "6. Pricing matrix: no row for this model.",
            "Our value: KES 19,716.",
            "8. Asking price: KES 37,000, above our value. 77% of it is more than our value, "
            "so the offer follows it up, to at most 20% above our value.",
            "using the asking price only as a cap (not live) would offer KES 19,500",
            "Figure: KES 23,500 (50% of the new price).",
            "WHO DECIDES: the engine.",
        ):
            assert part in text, part
        lines = text.splitlines()
        assert [ln[:2] for ln in lines if ln[:2] in {f"{i}." for i in range(1, 10)}] == \
            [f"{i}." for i in range(1, 10)]

    def test_plain_words_and_no_em_dashes(self, policy):
        for kw in ({}, {"age_years": 9, "defects": [{"type": "noisy"}], "price_verification": None},
                   {"seller_asking_price": 9_000.0}, {"stock_list_price": 10_000.0},
                   {"reference_resale_value": 26_000.0, "reference_source": "matrix",
                    "reference_match_type": "model"}):
            r = run(policy, **kw)
            for text in (r.pricing_justification, r.decision_reason, r.guardrail_note, *r.review_reasons):
                assert EM_DASH not in text
            assert "acquisition ratio" not in r.pricing_justification.lower()

    def test_an_unverified_price_is_called_that(self, policy):
        guess = run(policy, price_verification=None, retail_price_is_guess=True)
        assert "NOT VERIFIED, this is the wizard's guess for the category" in guess.pricing_justification
        assert "WHO DECIDES: a person." in guess.pricing_justification


class TestCategoriesWithoutPurchaseHistory:
    """GreenBay's 63 purchases are fridges, TVs, washing machines, cookers and
    microwaves. Anything else has no evidence behind the formula's figure (the
    replay had the engine quoting 24,000 on phones filed under "other")."""

    def _result(self, category):
        from greenbay_ai_evaluator.engine.offer_engine import PricingPolicyData, compute_valuation
        policy = PricingPolicyData(category=category, margin_pct=0.15, max_offer_pct=0.70,
                                   walkaway_pct=0.45, brand_premium_json={}, condition_multiplier_json={})
        return compute_valuation(
            category=category, brand="Samsung", model="X1", age_years=1.0, condition_grade="B",
            condition_score=75.0, defects=[], seller_asking_price=None, image_quality_score=85.0,
            risk_score=20.0, comparables=[], pricing_policy=policy, retail_price=30_000.0,
            price_verification={"reconciled_price": 30_000, "internet_new_price": 30_000,
                                "new_price_verified": True, "num_real_sources": 2,
                                "num_sources": 2, "sources": []},
        )

    def test_an_item_outside_the_bought_categories_goes_to_a_person(self):
        for category in ("other", "small_kitchen", "audio", "water_dispenser"):
            result = self._result(category)
            assert result.decision == "review", category
            assert "category_without_evidence" in result.guardrails_fired
            assert result.indicative_offer and result.indicative_offer > 0

    def test_the_bought_categories_and_their_aliases_still_get_an_instant_offer(self):
        for category in ("refrigerator", "tv_monitor", "tv", "washing_machine", "cooker_oven", "microwave"):
            result = self._result(category)
            assert "category_without_evidence" not in result.guardrails_fired, category
            assert result.decision != "review", category


class TestPremiumItemsGoToAPerson:
    """The dearest purchased item cost about 107,000 new. Above 100,000 the
    figure is an extrapolation (a 128,000 washer priced at 36,000)."""

    def _result(self, new_price, category="washing_machine"):
        from greenbay_ai_evaluator.engine.offer_engine import PricingPolicyData, compute_valuation
        policy = PricingPolicyData(category=category, margin_pct=0.15, max_offer_pct=0.70,
                                   walkaway_pct=0.45, brand_premium_json={}, condition_multiplier_json={})
        return compute_valuation(
            category=category, brand="LG", model="F4U9BDP2EE", age_years=1.0, condition_grade="B",
            condition_score=75.0, defects=[], seller_asking_price=None, image_quality_score=85.0,
            risk_score=20.0, comparables=[], pricing_policy=policy, retail_price=float(new_price),
            price_verification={"reconciled_price": new_price, "internet_new_price": new_price,
                                "new_price_verified": True, "num_real_sources": 2,
                                "num_sources": 2, "sources": []},
        )

    def test_an_item_over_the_limit_is_priced_by_a_person_with_a_guide_figure(self):
        result = self._result(128_000)
        assert result.decision == "review"
        assert "premium_item" in result.guardrails_fired
        assert result.indicative_offer and result.indicative_offer > 0

    def test_an_item_under_the_limit_is_not_caught_by_this_rule(self):
        result = self._result(60_000)
        assert "premium_item" not in result.guardrails_fired
        assert result.decision != "review"
