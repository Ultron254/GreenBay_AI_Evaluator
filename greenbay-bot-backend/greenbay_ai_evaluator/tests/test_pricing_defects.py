"""The defects the 22 Nov 2026 audit found in how an item is matched and priced.

Each test names the production case it comes from. They guard against offers
that are too LOW; until now every pricing invariant was an upper bound.
"""

from __future__ import annotations

import pytest

from greenbay_ai_evaluator.api import router as rt
import math

from greenbay_ai_evaluator.engine.offer_engine import (
    PricingPolicyData,
    compute_valuation,
)
from greenbay_ai_evaluator.services import pricing_learner as pl
from greenbay_ai_evaluator.services import reference_data_service as ref

MATRIX = [
    {"brand": "Samsung", "model": "RT26HAR2DSA", "product_name": "Samsung Nofrost 208L",
     "category": "Refrigerator", "age_band": "1 to 2 years", "specification": "100 - 200 litres",
     "condition_grade": "Grade B", "recommended_min": 33020.0, "recommended_max": 33980.0},
    {"brand": "Samsung", "model": "RT31K3082S8-02", "product_name": "Double Door 253L",
     "category": "Refrigerator", "age_band": "2 to 3 years", "specification": "200 - 300 litres",
     "condition_grade": "Grade A", "recommended_min": 37010.0, "recommended_max": 38000.0},
    {"brand": "Samsung", "model": "UA88BU6000U", "product_name": "Samsung 55inch",
     "category": "TV", "age_band": "1 to 2 years", "specification": "55 Inch",
     "condition_grade": "Grade A", "recommended_min": 39010.0, "recommended_max": 40000.0},
    {"brand": "Samsung", "model": "UA55OLD", "product_name": "Samsung 55inch",
     "category": "TV", "age_band": "3 to 4 years", "specification": "55 Inch",
     "condition_grade": "Grade B", "recommended_min": 25000.0, "recommended_max": 27000.0},
]
SALES = [
    {"brand_name": "Haier", "model_number": "HRF-90", "product_name": "Haier fridge 90L",
     "product_category": "refrigerator", "selling_price": 12000.0, "purchase_cost": 8000.0},
    {"brand_name": "Haier", "model_number": "HRF-92", "product_name": "Haier single door 92 L",
     "product_category": "refrigerator", "selling_price": 14000.0, "purchase_cost": 9000.0},
    {"brand_name": "Haier", "model_number": "HRF-95", "product_name": "Haier 95 litres",
     "product_category": "refrigerator", "selling_price": 15000.0, "purchase_cost": 10000.0},
    {"brand_name": "Haier", "model_number": "HRF-355", "product_name": "Haier 355L double door",
     "product_category": "refrigerator", "selling_price": 52000.0, "purchase_cost": 38000.0},
]


@pytest.fixture
def sheets(monkeypatch):
    monkeypatch.setattr(ref, "_matrix_cache", [dict(r) for r in MATRIX])
    monkeypatch.setattr(ref, "_sales_cache", [dict(r) for r in SALES])


@pytest.fixture
def policy() -> PricingPolicyData:
    return PricingPolicyData(
        category="refrigerator", margin_pct=0.15, max_offer_pct=0.70, walkaway_pct=0.45,
        brand_premium_json={}, condition_multiplier_json={"A": 1.0, "B": 0.85, "C": 0.65, "D": 0.45},
    )


def _inputs(policy, **over):
    base = dict(
        category="refrigerator", brand="Hisense", model="REF205DR", age_years=2.0,
        condition_grade="B", condition_score=75.0, defects=[], seller_asking_price=None,
        image_quality_score=85.0, risk_score=20.0, comparables=[], pricing_policy=policy,
        retail_price=65_000.0,
    )
    base.update(over)
    return base


def _verified(price: float) -> dict:
    return {"num_real_sources": 2, "num_sources": 2, "reconciled_price": price,
            "internet_new_price": price, "new_price_verified": True, "sources": []}


# --------------------------------------------------------------------------
# "Unknown" is not a brand or a model
# --------------------------------------------------------------------------
@pytest.mark.parametrize("value", ["", None, "Unknown", " unknown ", "N/A", "none", "Other"])
def test_placeholder_identity_values_are_blank(value):
    assert rt.identity_blank(value)


@pytest.mark.parametrize("value", ["Samsung", "RT22HAR4DSA", "LG"])
def test_real_identity_values_are_not_blank(value):
    assert not rt.identity_blank(value)


# --------------------------------------------------------------------------
# Size
# --------------------------------------------------------------------------
@pytest.mark.parametrize("model,inches", [
    ("UA55TU8000", 55), ("43A4K", 43), ("HTC4388FS", 43), ("VP8843S", 43),
    ("L3260KN", 32), ("UA65M70HAU", 65), ("UA75TU8000", 75), ("55A71KEN", 55),
])
def test_tv_size_is_read_from_the_model_code(model, inches):
    assert rt._infer_size_from_text("tv_monitor", model, code_texts=(model,)) == (float(inches), "inch")


def test_tv_size_is_not_invented_from_ordinary_sentences():
    notes = "Panel refresh 60Hz. 100% functional, 2 HDMI ports, bought in 2019."
    assert rt._infer_size_from_text("tv_monitor", "Unknown", "", notes, "", code_texts=("Unknown", "")) == (None, None)


def test_an_explicit_size_in_the_notes_is_still_used():
    assert rt._infer_size_from_text("tv_monitor", "Unknown", "", "A 55 inch smart TV", "",
                                    code_texts=("Unknown", "")) == (55.0, "inch")


def test_vision_size_is_used_only_for_the_right_unit_and_range():
    assert rt._vision_size({"size_value": 208, "size_unit": "litres"}, "refrigerator") == (208.0, "litre")
    assert rt._vision_size({"size_value": 55, "size_unit": "inch"}, "tv_monitor") == (55.0, "inch")
    assert rt._vision_size({"size_value": 55, "size_unit": "inch"}, "refrigerator") is None
    assert rt._vision_size({"size_value": 5000, "size_unit": "litre"}, "refrigerator") is None
    assert rt._vision_size({"size_value": None}, "tv_monitor") is None


# --------------------------------------------------------------------------
# Pricing matrix: a row for THIS item or nothing
# --------------------------------------------------------------------------
def test_brand_and_category_alone_match_no_matrix_row(sheets):
    # Production 7 Nov: a 697-litre Samsung RS62R5001M9 was priced from the
    # 208-litre RT26 row at KES 33,500.
    assert ref.lookup_matrix(brand="Samsung", model="RS62R5001M9", category="refrigerator",
                             size_value=697, size_unit="litre") is None
    assert ref.lookup_matrix(brand="Samsung", model="Unknown", category="refrigerator") is None


def test_the_same_model_matches_with_or_without_a_suffix(sheets):
    row = ref.lookup_matrix(brand="Samsung", model="RT26HAR2DSA/UT", category="refrigerator")
    assert row and row["match_type"] == "model" and row["model"] == "RT26HAR2DSA"
    assert row["age_mid_years"] == 1.5 and row["grade_letter"] == "B"


def test_brand_category_and_size_band_match(sheets):
    row = ref.lookup_matrix(brand="Samsung", model="Unknown", category="refrigerator",
                            size_value=253, size_unit="litre")
    assert row and row["match_type"] == "brand_size" and row["model"] == "RT31K3082S8-02"


def test_the_row_nearest_the_items_age_is_chosen(sheets):
    young = ref.lookup_matrix(brand="Samsung", model="", category="tv_monitor",
                              size_value=55, size_unit="inch", age_years=1.0)
    old = ref.lookup_matrix(brand="Samsung", model="", category="tv_monitor",
                            size_value=55, size_unit="inch", age_years=4.0)
    assert young["age_band"] == "1 to 2 years" and old["age_band"] == "3 to 4 years"


def test_a_different_tv_size_does_not_match(sheets):
    assert ref.lookup_matrix(brand="Samsung", model="", category="tv_monitor",
                             size_value=75, size_unit="inch") is None


# --------------------------------------------------------------------------
# Sales stock
# --------------------------------------------------------------------------
def test_brand_wide_stock_median_is_labelled_as_not_this_item(sheets):
    # Production 21 Nov: the Haier fridge median (14,000) priced a six-month-old
    # fridge at 7,000 against a 35,000 ask.
    res = ref.lookup_sales_stock(brand="Haier", model="Unknown", category="refrigerator")
    assert res["match_type"] == "brand_category"


def test_same_size_stock_rows_are_a_usable_match(sheets):
    res = ref.lookup_sales_stock(brand="Haier", model="", category="refrigerator",
                                 size_value=92, size_unit="litre")
    assert res["match_type"] == "brand_category_size" and res["count"] == 3
    assert res["median_selling_price"] == 14000.0


def test_too_few_same_size_rows_fall_back_to_the_unusable_label(sheets):
    res = ref.lookup_sales_stock(brand="Haier", model="", category="refrigerator",
                                 size_value=355, size_unit="litre")
    assert res["match_type"] == "brand_category"


def test_unknown_brand_matches_nothing(sheets):
    assert ref.lookup_sales_stock(brand="Unknown", model="Unknown", category="refrigerator") is None


def test_the_calibrator_only_counts_the_same_model_as_sold_price(sheets):
    assert ref._sales_stock_median_for("Haier fridge", "HRF-355", "refrigerator") == 52000.0
    assert ref._sales_stock_median_for("Haier fridge", "", "refrigerator") is None


# --------------------------------------------------------------------------
# Closed-deal anchor
# --------------------------------------------------------------------------
@pytest.fixture
def deals(monkeypatch):
    entry = {"prices": [8500.0], "weights": [1.0], "conditions": [3], "ages": ["1"], "count": 1}
    monkeypatch.setattr(pl, "_price_cache", {"mika mrdcs92ds fridge": entry})


def test_one_brand_deal_no_longer_anchors_every_item_of_that_brand(deals):
    # Production 13 Oct: a Mika 202-litre fridge was cut from 22,500 to 13,500 by
    # 150% of an 8,500 deal on a 92-litre Mika. Staff then bought it for 25,500.
    assert pl.get_historical_price(brand="Mika", model="MRNF202DS", category="refrigerator") is None
    assert pl.get_historical_price(brand="Mika", model="Unknown", category="cooker_oven") is None


def test_the_same_model_still_anchors(deals):
    hit = pl.get_historical_price(brand="Mika", model="MRDCS92DS", category="refrigerator")
    assert hit and hit["price"] == 8500.0


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------
def test_a_matrix_row_is_not_depreciated_a_second_time(policy):
    # Nov 2026: a matrix row is a BUY price for its own age band and grade. For the
    # same age and grade it is used as it stands (and only as weak evidence): it is
    # not depreciated, not multiplied by a condition factor, not by a ratio.
    kw = _inputs(policy, brand="Samsung", model="RT26HAR2DSA", age_years=1.5, condition_grade="B",
                 reference_resale_value=33_500.0, reference_source="matrix", reference_match_type="model",
                 reference_age_years=1.5, reference_grade="B", has_matrix_match=True,
                 price_verification=_verified(70_000))
    result = compute_valuation(**kw)
    assert result.policy_breakdown["matrix"]["moved"] == 33_500
    plain = compute_valuation(**_inputs(policy, age_years=1.5, price_verification=_verified(70_000)))
    # the row is above the value target, so it can only lift the offer, and only a little
    assert plain.opening_offer <= result.opening_offer <= plain.opening_offer * 1.07


def test_a_matrix_row_is_adjusted_for_an_older_or_more_worn_item(policy):
    older = compute_valuation(**_inputs(
        policy, age_years=3.5, condition_grade="C", reference_resale_value=33_500.0,
        reference_source="matrix", reference_match_type="model", reference_age_years=1.5,
        reference_grade="B", price_verification=_verified(70_000)))
    # only the DIFFERENCE is applied: two years at the fridge rate, and B to C
    expected = 33_500 * math.exp(-0.07 * 2.0) * 0.80 / 1.00
    assert older.policy_breakdown["matrix"]["moved"] == pytest.approx(expected, abs=0.01)


def test_a_dearer_item_is_never_offered_less_than_a_cheaper_one(policy):
    # The verified price was ignored above 5x the wizard's 65,000 fridge guess:
    # a 330,000 fridge was offered 76,000 and a 325,000 one 125,000.
    offers = [
        compute_valuation(**_inputs(policy, retail_price=65_000.0, price_verification=_verified(p),
                                    retail_price_is_guess=True)).opening_offer
        for p in (300_000, 325_000, 330_000, 400_000)
    ]
    assert offers == sorted(offers), offers
    assert offers[2] > offers[1] * 0.99


def test_an_offer_resting_on_the_category_guess_goes_to_a_person(policy):
    # Since 17 Nov a label that was not read meant no lookup answer, and the
    # 65,000 fridge guess became the new price at 80%+ confidence.
    guessed = compute_valuation(**_inputs(
        policy, brand="Unknown", model="Unknown", retail_price=65_000.0, retail_price_is_guess=True,
        price_verification={"num_real_sources": 0, "num_sources": 0, "reconciled_price": 65_000,
                            "sources": []}))
    assert guessed.decision == "review" and guessed.confidence_score <= 60


def test_a_verified_price_is_not_sent_to_review_by_that_rule(policy):
    verified = compute_valuation(**_inputs(policy, retail_price=65_000.0, retail_price_is_guess=True,
                                           price_verification=_verified(72_000)))
    assert "category guess" not in verified.pricing_justification


def test_a_stock_figure_and_a_closed_deal_no_longer_decide_the_offer(policy):
    # Production 1 Nov: a VON fridge (new 22,495, 4 years, grade C) was priced from a
    # 5,000 stock figure, raised to 8,500 by the closed-deal floor, then cut to 4,000
    # by the margin backstop. The floor and the backstop are both gone, because the
    # stock figure is no longer the base: the value comes from the new price.
    kw = _inputs(policy, brand="Von", model="VARM-11DHS", age_years=4.0, condition_grade="C",
                 retail_price=22_495.0, price_verification=_verified(22_495))
    plain = compute_valuation(**kw)
    with_both = compute_valuation(**{**kw, "reference_resale_value": 5_000.0,
                                     "reference_source": "sales_stock_exact",
                                     "historical_team_avg": 14_000.0})
    assert plain.opening_offer == with_both.opening_offer == 7_000   # 31% of new
    assert "list_price_alert" in with_both.guardrails_fired          # flagged, not changed
    assert not with_both.floor_applied and not with_both.ceiling_applied
    assert with_both.decision != "review"


# --------------------------------------------------------------------------
# "rust"
# --------------------------------------------------------------------------
# 3 Dec 2026: rust, corrosion and dents are no longer grounds to reject. They
# go to a person (tests/test_visible_wear_and_unused.py). A major crack still
# rejects.
@pytest.mark.parametrize("defect,expected", [
    ({"description": "No rust visible on the body", "severity": "medium"}, False),
    ({"description": "Clean interior, free of rust or corrosion", "severity": "medium"}, False),
    ({"description": "Light surface rust on the rear grille", "severity": "low"}, False),
    ({"description": "Rusted base panel with holes", "severity": "high"}, False),
    ({"description": "Corrosion around the door hinge", "severity": "medium"}, False),
    ({"description": "Heavy dent on the left side", "severity": "medium"}, False),
    ({"description": "Trusted brand, works well", "severity": "medium"}, False),
    ({"description": "Major crack across the glass top", "severity": "high"}, True),
    ({"description": "No major cracks seen", "severity": "medium"}, False),
])
def test_only_reported_serious_damage_is_grounds_to_reject(defect, expected):
    assert rt._reports_serious_damage(defect) is expected
