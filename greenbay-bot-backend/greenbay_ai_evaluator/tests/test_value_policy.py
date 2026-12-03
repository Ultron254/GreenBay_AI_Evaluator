"""The buy-offer policy on its own (engine/value_policy.py): pure functions, no engine.

The first block is the research's own test file (pricing_research/test_policy.py)
ported as assertions. The rest pins the numbers the owner is approving, so a
change to any of them shows up as a failing test with the proposal's line beside it.
"""

from __future__ import annotations

import inspect
import itertools
import math

import pytest

from greenbay_ai_evaluator.engine import value_policy as vp
from greenbay_ai_evaluator.engine.value_policy import (
    PRESETS,
    combine_new_prices,
    greenbay_offer,
    price_item,
    round_offer,
    value_target,
)

CATS = ["refrigerator", "freezer", "tv_monitor", "washing_machine", "cooker_oven", "microwave",
        "water_dispenser", "audio", "small_kitchen", "other", "unknown_cat"]
AGES = [0, 0.25, 0.5, 1, 1.5, 2, 3, 4, 5, 6.5, 10, 15]
PRICES = [2500, 7000, 11000, 20000, 35000, 60000, 100000, 215000, 400000]


# ---------------------------------------------------------------------------
# Ported from the reference file's own tests: monotonicity, 0 violations
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("preset", list(PRESETS))
class TestReferenceMonotonicity:
    def test_value_never_rises_with_age(self, preset):
        for c, g, n in itertools.product(CATS, "ABC", PRICES):
            prev = None
            for a in AGES:
                v = value_target(c, n, a, g, preset)[0]
                assert prev is None or v <= prev + 1e-6, (c, g, n, a)
                prev = v

    def test_a_dearer_item_is_never_offered_less(self, preset):
        for c, g, a in itertools.product(CATS, "ABC", AGES):
            prev = None
            for n in PRICES:
                v = value_target(c, n, a, g, preset)[0]
                assert prev is None or v >= prev - 1e-6, (c, g, n, a)
                prev = v

    def test_a_worse_grade_never_pays_more(self, preset):
        for c, n, a in itertools.product(CATS, PRICES, AGES):
            va, vb, vc = (value_target(c, n, a, g, preset)[0] for g in "ABC")
            assert va >= vb >= vc, (c, n, a)

    def test_never_above_the_ask_never_falls_as_the_ask_rises_never_above_the_ceiling(self, preset):
        for c, n, a, g in itertools.product(CATS[:6], PRICES, [0.5, 2, 6.5], "ABC"):
            prev = None
            v = value_target(c, n, a, g, preset)[0]
            for k in range(1, 60):
                ask = v * k / 15.0
                o = greenbay_offer(c, n, a, g, asking=ask, preset=preset)["offer"]
                assert o <= ask + 1e-6, ("above ask", c, n, a, g, ask, o)
                assert prev is None or o >= prev - 500, ("ask monotone", c, n, a, g, ask, o, prev)
                assert o <= 1.31 * v + 500, ("ceiling", c, n, a, g, ask, o, v)
                prev = o


class TestReferenceExamples:
    """The example calls at the foot of the reference files."""

    def test_no_new_price_gives_only_the_asking_rule_as_an_indication(self):
        out = greenbay_offer("refrigerator", None, 2, "B", asking=20000)
        assert out["offer"] is None and out["decision"] == "review"
        assert out["indicative"] == 15500  # 0.77 x 20,000 = 15,400, to the nearest 500

    def test_no_age_is_priced_as_one_year(self):
        assert greenbay_offer("refrigerator", 60000, None, "B")["offer"] == \
            greenbay_offer("refrigerator", 60000, 1.0, "B")["offer"]

    def test_grade_d_and_a_functional_fault_get_no_price(self):
        for out in (greenbay_offer("tv_monitor", 60000, 2, "D"),
                    greenbay_offer("tv_monitor", 60000, 2, "B", functional_fault=True)):
            assert out["offer"] is None and out["decision"] == "review"

    def test_matrix_model_row(self):
        out = greenbay_offer("refrigerator", 60000, 1.5, "B", asking=30000, matrix_price=33500,
                             matrix_match="model", matrix_age=1.5, matrix_grade="B")
        plain = greenbay_offer("refrigerator", 60000, 1.5, "B", asking=30000)
        assert out["value_target"] > plain["value_target"]
        assert out["value_target"] <= plain["value_target"] * 1.07  # one past deal moves it about 6%

    def test_one_missing_accessory(self):
        with_part = greenbay_offer("microwave", 9000, 1, "C")["value_target"]
        without = greenbay_offer("microwave", 9000, 1, "C", missing_accessories=1)["value_target"]
        assert without == pytest.approx(with_part * 0.95, abs=100)

    def test_the_three_printed_examples(self):
        # pricing_policy_reference.py __main__
        a = greenbay_offer("refrigerator", 46750, 0.5, "B", asking=35000)
        assert (a["offer"], a["value_target"], a["resale_estimate"]) == (23500, 19500, 27500)
        b = greenbay_offer("refrigerator", 214999, 4, "B", asking=90000)
        assert (b["offer"], b["value_target"]) == (51500, 43000)
        c = greenbay_offer("tv_monitor", 91900, 0.5, "A")
        assert (c["offer"], c["value_target"]) == (51500, 51500)


# ---------------------------------------------------------------------------
# The numbers being approved
# ---------------------------------------------------------------------------
# Proposal 4.2: offer as a share of new, standard condition, at the reference new
# price, at 6 months, 1, 2, 3, 4, 6.5 and 10 years (whole percent).
RECOMMENDED_TABLE = {
    "refrigerator":    (35000, [46, 44, 41, 39, 33, 23, 14]),   # P1
    "tv_monitor":      (40000, [53, 50, 44, 39, 34, 23, 14]),   # P3
    "washing_machine": (60000, [44, 41, 37, 33, 28, 19, 11]),   # P4
    "cooker_oven":     (35000, [41, 38, 33, 28, 24, 17, 10]),   # P5
    "microwave":       (11000, [32, 30, 26, 22, 19, 13, 8]),    # P6
}
TABLE_AGES = (0.5, 1, 2, 3, 4, 6.5, 10)


class TestRecommendedShareTable:
    @pytest.mark.parametrize("category", list(RECOMMENDED_TABLE))
    def test_share_of_new_by_age_matches_the_proposal(self, category):
        new, expected = RECOMMENDED_TABLE[category]
        for age, pct in zip(TABLE_AGES, expected):
            share = value_target(category, new, age, "B", "recommended")[0] / new
            assert round(share * 100) == pct, (category, age, share)

    def test_freezer_follows_the_fridge_shape_from_fifty_percent(self):
        # P2: 50% at six months; "freezers follow the fridge row shape".
        fridge = [value_target("refrigerator", 35000, a)[0] / 35000 for a in TABLE_AGES]
        freezer = [value_target("freezer", 30000, a)[0] / 30000 for a in TABLE_AGES]
        assert round(freezer[0] * 100) == 50
        for f, z in zip(fridge, freezer):
            assert z / freezer[0] == pytest.approx(f / fridge[0], rel=1e-9)

    def test_dispenser_and_the_small_categories(self):
        # P7: 22 / 20 / 18 / 15 at 6 months, 1, 2 and 3 years; 30 / 25 / 35 at six months.
        assert [round(value_target("water_dispenser", 10000, a)[0] / 100) for a in (0.5, 1, 2, 3)] == [22, 20, 18, 15]
        assert round(value_target("audio", 8000, 0.5)[0] / 80) == 30
        assert round(value_target("small_kitchen", 5000, 0.5)[0] / 50) == 25
        assert round(value_target("other", 30000, 0.5)[0] / 300) == 35

    def test_pay_share_table_helper_agrees(self):
        rows = vp.pay_share_table("recommended")
        assert [round(x * 100) for x in rows["refrigerator"][1]] == RECOMMENDED_TABLE["refrigerator"][1]

    def test_price_level_table_for_fridges(self):
        # Proposal 4.3: six months, standard: share and offer by new price.
        expected = {15000: (59, 8900), 25000: (51, 12700), 35000: (46, 16100), 60000: (39, 23500),
                    100000: (34, 33600), 200000: (28, 55200)}
        for new, (pct, kes) in expected.items():
            v = value_target("refrigerator", new, 0.5, "B")[0]
            assert round(v / new * 100) == pct, new
            assert v == pytest.approx(kes, abs=100), new

    def test_tvs_barely_move_with_price(self):
        assert round(value_target("tv_monitor", 14000, 0.5)[0] / 140) == 56
        assert round(value_target("tv_monitor", 165000, 0.5)[0] / 1650) == 49

    def test_the_named_cases_of_the_audit(self):
        # Proposal 4.10: (category, new, age, grade, asked) -> (no ask, with the ask)
        cases = [
            ("refrigerator", 46750, 0.5, "B", 37000, 19500, 23500),   # MIKA 202 L; staff paid 25,500
            ("refrigerator", 32495, 1.5, "B", 20000, 14500, 15000),   # Hisense 154 L; staff paid 15,000
            ("refrigerator", 36495, 0.5, "B", 25000, 16500, 18000),   # Hisense 205 L
            ("refrigerator", 21000, 1.5, "B", 10000, 10500, 10000),   # MIKA 90 L: the ask is paid in full
            ("refrigerator", 26199, 0.5, "B", 17000, 13000, 13000),   # Nunix 138 L
            ("refrigerator", 43999, 2.5, "B", 25000, 16500, 18000),   # Ramtons 196 L
            ("refrigerator", 99994, 2.5, "B", 60000, 29000, 35000),   # Samsung 302 L
            ("refrigerator", 214999, 4, "B", 90000, 43000, 51500),    # Samsung 697 L side-by-side
            ("tv_monitor", 60900, 0.5, "B", 35000, 31500, 31500),     # LG 55 inch; staff paid 30,000
            ("tv_monitor", 91900, 0.5, "A", None, 51500, 51500),      # Samsung 65 inch
            ("tv_monitor", 138000, 2.5, "B", 95000, 54000, 65000),    # TCL 75 inch
            ("tv_monitor", 165899, 1.5, "B", None, 72500, 72500),     # Samsung 75 inch
        ]
        for category, new, age, grade, ask, no_ask, with_ask in cases:
            assert round_offer(value_target(category, new, age, grade)[0]) == no_ask, (category, new)
            assert greenbay_offer(category, new, age, grade, asking=ask)["offer"] == with_ask, (category, new)


class TestPresets:
    def test_three_presets_and_recommended_is_the_default(self):
        assert set(PRESETS) == {"recommended", "conservative", "generous"}
        assert vp.DEFAULT_PRESET == "recommended"
        assert vp.preset_name(None) == vp.preset_name("nonsense") == "recommended"
        assert vp.preset_name(" Generous ") == "generous"

    def test_level_is_eight_percent_either_side(self):
        for cat in ("refrigerator", "freezer", "washing_machine", "cooker_oven", "microwave"):
            s = PRESETS["recommended"][cat][0]
            assert PRESETS["conservative"][cat][0] == pytest.approx(s * 0.92, abs=0.001)
            assert PRESETS["generous"][cat][0] == pytest.approx(s * 1.08, abs=0.001)

    def test_tv_lines(self):
        assert PRESETS["conservative"]["tv_monitor"][0] == 0.49
        assert PRESETS["recommended"]["tv_monitor"][0] == 0.53
        assert PRESETS["generous"]["tv_monitor"][0] == 0.61   # what staff pay today

    def test_contested_parameters(self):
        # N, new and never used (3 Dec 2026), is the owner's 1.25 in every preset.
        assert PRESETS["recommended"]["grade"] == {"N": 1.25, "A": 1.10, "B": 1.00, "C": 0.80}
        assert PRESETS["conservative"]["grade"] == {"N": 1.25, "A": 1.05, "B": 1.00, "C": 0.75}
        assert PRESETS["generous"]["grade"] == {"N": 1.25, "A": 1.18, "B": 1.00, "C": 0.82}
        assert [PRESETS[p]["ceiling"] for p in ("conservative", "recommended", "generous")] == [1.10, 1.20, 1.30]
        assert [PRESETS[p]["k_old"] for p in ("conservative", "recommended", "generous")] == [0.18, 0.15, None]
        assert PRESETS["recommended"]["ask_share"] == 0.77 and PRESETS["recommended"]["ask_weight"] == 0.60

    def test_order_from_the_reference_price_upward(self):
        for cat, mult, age, grade in itertools.product(CATS[:7], (1.0, 1.7, 6.0), (0.5, 2, 4), "ABC"):
            new = PRESETS["recommended"][cat][3] * mult
            c, r, g = (value_target(cat, new, age, grade, p)[0] for p in ("conservative", "recommended", "generous"))
            assert c <= r <= g, (cat, new, age, grade)

    def test_below_the_reference_price_the_presets_cross(self):
        # The presets also differ in the price-level effect (conservative steeper,
        # generous flatter), so for an item much cheaper than the reference price
        # the order reverses. A 15,000 fridge at six months: conservative 8,905,
        # recommended 8,897, generous 8,465.
        c, r, g = (value_target("refrigerator", 15000, 0.5, "B", p)[0]
                   for p in ("conservative", "recommended", "generous"))
        assert c > r > g
        assert abs(c - r) / r < 0.01

    def test_generous_fridge_row_of_the_proposal(self):
        assert [round(value_target("refrigerator", 35000, a, "B", "generous")[0] / 350) for a in TABLE_AGES] == \
            [50, 48, 45, 42, 39, 33, 26]

    def test_tv_override_moves_tvs_only(self):
        plain = value_target("tv_monitor", 40000, 0.5, "B", "recommended")[0]
        staff = value_target("tv_monitor", 40000, 0.5, "B", "recommended", tv_preset="generous")[0]
        assert round(plain / 400) == 53 and round(staff / 400) == 61
        assert [round(value_target("tv_monitor", 40000, a, "B", "recommended", tv_preset="generous")[0] / 400)
                for a in TABLE_AGES] == [61, 58, 53, 48, 43, 33, 24]   # the proposal's generous TV row
        for cat in ("refrigerator", "washing_machine", "cooker_oven", "microwave"):
            assert value_target(cat, 40000, 2, "B", "recommended", tv_preset="generous") == \
                value_target(cat, 40000, 2, "B", "recommended")
        # the condition multipliers stay the main preset's
        a = value_target("tv_monitor", 40000, 2, "A", "recommended", tv_preset="generous")[0]
        b = value_target("tv_monitor", 40000, 2, "B", "recommended", tv_preset="generous")[0]
        assert a / b == pytest.approx(1.10)

    def test_one_constant_in_place_of_the_learned_ratios(self):
        assert vp.LIST_PRICE_SHARE == 0.72
        v, list_price = value_target("refrigerator", 35000, 0.5)
        assert v / list_price == pytest.approx(0.72)
        assert 1 / 0.72 == pytest.approx(1.39, abs=0.005)   # the mark-up staff apply


class TestFormulaParts:
    def test_age_is_flat_for_six_months_then_k_then_k_old(self):
        assert vp.age_factor(0, 0.07, 0.15) == vp.age_factor(0.5, 0.07, 0.15) == 1.0
        assert vp.age_factor(1.5, 0.07, 0.15) == pytest.approx(math.exp(-0.07))
        assert vp.age_factor(3, 0.07, 0.15) == pytest.approx(math.exp(-0.07 * 2.5))
        assert vp.age_factor(5, 0.07, 0.15) == pytest.approx(math.exp(-0.07 * 2.5 - 0.15 * 2))
        assert vp.age_factor(40, 0.07, 0.15) == vp.age_factor(15, 0.07, 0.15)

    def test_fridges_age_slower_than_the_old_curve(self):
        # The old curve charged 16 to 18% a year; three sources say 0 to 8% for fridges.
        one, two = (value_target("refrigerator", 35000, a)[0] for a in (1.0, 2.0))
        assert 0.92 < two / one < 0.94

    def test_price_level_limits(self):
        assert vp.price_level_factor(35000, 35000, 0.30) == 1.0
        assert vp.price_level_factor(1000, 35000, 0.30) == 1.45
        assert vp.price_level_factor(10_000_000, 35000, 0.30) == 0.60
        assert vp.price_level_factor(70000, 35000, 0.30) == pytest.approx(2 ** -0.30)

    def test_condition_is_applied_once(self):
        a, b, c = (value_target("cooker_oven", 35000, 1, g)[0] for g in "ABC")
        assert a / b == pytest.approx(1.10) and c / b == pytest.approx(0.80)
        assert vp.condition_multiplier("D") == 0.80   # not priced: the indication uses visible wear

    def test_grade_cap_as_a_share_of_new(self):
        # cheap items get a high share from the price-level factor; held at 70 / 65 / 55%
        b = vp.value_breakdown("refrigerator", 3000, 0.5, "A")
        assert b.grade_cap_applied and b.share == 0.70

    def test_reference_price_is_converted_for_another_currency(self):
        ke = vp.value_breakdown("refrigerator", 60000, 2, "B")
        ug = vp.value_breakdown("refrigerator", 60000 * 28.0, 2, "B", kes_scale=28.0)
        assert ug.reference_price == pytest.approx(35000 * 28.0)
        assert ug.share == pytest.approx(ke.share) and ug.value == pytest.approx(ke.value * 28.0)
        # without the conversion a UGX price would look 28 times "dearer" and hit the 0.60 floor
        wrong = vp.value_breakdown("refrigerator", 60000 * 28.0, 2, "B")
        assert wrong.level_factor == 0.60 and wrong.share < ug.share

    def test_category_names(self):
        assert vp.canonical_category("TV Monitor") == vp.canonical_category("tv") == "tv_monitor"
        assert vp.canonical_category("fridge") == "refrigerator"
        assert vp.canonical_category("cooker") == "cooker_oven"
        assert vp.canonical_category("kettle") == "small_kitchen"
        assert vp.canonical_category("spaceship") == vp.canonical_category(None) == "other"

    def test_no_brand_anywhere_in_the_policy(self):
        src = inspect.getsource(vp.value_breakdown) + inspect.getsource(vp.price_item)
        assert "brand" not in src.lower()


class TestRounding:
    def test_500_from_5000_upward_and_100_below_half_up(self):
        assert round_offer(4949) == 4900 and round_offer(4950) == 5000
        assert round_offer(5249) == 5000 and round_offer(5250) == 5500
        assert round_offer(2250) == 2300 and round_offer(2750) == 2800    # halves go up
        assert round_offer(12250) == 12500 and round_offer(12750) == 13000  # banker's gave 12,000 and 13,000
        assert round_offer(3040) == 3000   # a 500 step was up to 8% of a 3,000 microwave offer
        assert round_offer(0) == round_offer(-5) == 0

    def test_never_decreasing(self):
        prev = 0.0
        for x in range(0, 20000, 7):
            r = round_offer(float(x))
            assert r >= prev
            prev = r

    def test_another_market_keeps_its_step(self):
        assert round_offer(554_999, 10000) == 550_000 and round_offer(555_000, 10000) == 560_000
        assert round_offer(337_500, 5000) == 340_000

    def test_minimum_offer(self):
        assert vp.minimum_offer() == 300
        assert vp.minimum_offer(10000, 28.0) == 10000    # KES 300 is UGX 8,400: one step
        assert vp.minimum_offer(5000, 11.76) == 5000


class TestMatrixEvidence:
    def test_model_match_is_a_quarter_weight_blend(self):
        v = 20000.0
        out, info = vp.blend_matrix(v, 24000, "model", k=0.07, item_age=1.5, row_age=1.5,
                                    item_grade="B", row_grade="B")
        assert info["used"] and info["weight"] == 0.25
        assert out == pytest.approx(math.exp(0.75 * math.log(20000) + 0.25 * math.log(24000)))

    def test_the_row_is_never_multiplied_by_a_ratio_or_depreciated_from_scratch(self):
        # same age band, same grade: the row is used as it stands
        assert vp.move_matrix_row(33500, k=0.07, item_age=1.5, row_age=1.5, item_grade="B", row_grade="B") == 33500

    def test_moved_to_the_items_age_and_grade(self):
        fridge = vp.move_matrix_row(10000, k=0.07, item_age=2.5, row_age=1.5, item_grade="A", row_grade="A")
        tv = vp.move_matrix_row(10000, k=0.12, item_age=2.5, row_age=1.5, item_grade="A", row_grade="A")
        cooker = vp.move_matrix_row(10000, k=0.15, item_age=2.5, row_age=1.5, item_grade="A", row_grade="A")
        assert [round(x / 10000, 2) for x in (fridge, tv, cooker)] == [0.93, 0.89, 0.86]
        a_to_b = vp.move_matrix_row(10000, k=0.07, item_age=1.5, row_age=1.5, item_grade="B", row_grade="A")
        a_to_c = vp.move_matrix_row(10000, k=0.07, item_age=1.5, row_age=1.5, item_grade="C", row_grade="A")
        assert a_to_b == pytest.approx(10000 / 1.10) and a_to_c == pytest.approx(10000 * 0.80 / 1.10)
        # a row with no stated grade is taken as grade A (201 of 231 rows are)
        assert vp.move_matrix_row(10000, k=0.07, item_age=1.5, row_age=1.5, item_grade="B", row_grade=None) == a_to_b

    def test_bounded_to_within_a_quarter_of_the_value(self):
        high, _ = vp.blend_matrix(20000, 90000, "model", k=0.07, item_age=1, row_age=1, item_grade="B", row_grade="B")
        low, _ = vp.blend_matrix(20000, 2000, "model", k=0.07, item_age=1, row_age=1, item_grade="B", row_grade="B")
        assert high == pytest.approx(20000 * 1.25 ** 0.25) and low == pytest.approx(20000 * 0.75 ** 0.25)
        assert low >= vp.MIN_PATH_SHARE * 20000   # no path lands below 0.85 x the value target

    @pytest.mark.parametrize("kind", ["brand_size", "size_band", "", None, "brand"])
    def test_anything_but_a_model_match_changes_nothing(self, kind):
        out, info = vp.blend_matrix(20000, 90000, kind, k=0.07, item_age=1, row_age=1, item_grade="B", row_grade="B")
        assert out == 20000 and not info["used"]

    def test_min_path_share_holds_on_every_priced_item(self):
        for cat, new, age, grade, row in itertools.product(CATS[:7], (9000, 40000, 150000), (0.5, 3, 7), "ABC",
                                                           (1.0, 500.0, 5_000_000.0)):
            p = price_item(cat, new, age, grade, matrix_price=row, matrix_match="model", matrix_age=1.5,
                           matrix_grade="A")
            assert p.value_evidence >= vp.MIN_PATH_SHARE * p.value_formula - 1e-6


class TestDefects:
    @pytest.mark.parametrize("dtype", ["cosmetic_dent", "cosmetic_scratch", "rust", "discolouration", "unknown"])
    def test_cosmetic_wear_is_not_a_deduction(self, dtype):
        assert vp.classify_defect({"type": dtype, "description": "Dents", "severity": "medium"}) == vp.COSMETIC

    @pytest.mark.parametrize("dtype", ["missing_parts", "missing_remote", "missing_shelf", "no_turntable",
                                       "Missing Knob", "missing_something_new"])
    def test_missing_parts(self, dtype):
        assert vp.classify_defect({"type": dtype}) == vp.MISSING_PART

    @pytest.mark.parametrize("dtype", ["not_cooling_heating", "noisy", "water_leak", "not_working",
                                       "compressor_noise", "dead_pixels", "screen_crack", "broken_seal",
                                       "non_working_burner", "magnetron_weak"])
    def test_the_wizards_fault_chips_and_the_old_fault_keys(self, dtype):
        assert vp.classify_defect({"type": dtype}) == vp.FUNCTIONAL_FAULT

    @pytest.mark.parametrize("text", [
        "Fridge is not cooling well", "does not power on", "Noisy compressor", "lines on the screen",
        "torn door seal", "one burner not working", "the drum is broken", "small water leak at the back",
        "screen has dead pixels", "needs repair", "won't spin",
    ])
    def test_a_typed_note_that_reports_a_fault(self, text):
        assert vp.describes_functional_fault(text)
        assert vp.classify_defect({"type": "user_reported", "description": text}) == vp.FUNCTIONAL_FAULT

    @pytest.mark.parametrize("text", [
        "No leaks, works perfectly", "compressor is not noisy", "no dead pixels", "a few scratches on the door",
        "light surface rust on the back panel", "bought in 2021, very clean", "", "screen is clear, no lines",
    ])
    def test_wear_and_negations_are_not_faults(self, text):
        assert not vp.describes_functional_fault(text)

    def test_vision_text_never_becomes_a_deduction(self):
        seen = {"type": "missing_shelf", "description": "One shelf appears to be missing",
                "severity": "medium", "source": "vision"}
        assert vp.classify_defect(seen) == vp.COSMETIC
        assert vp.classify_defect({**seen, "source": "seller"}) == vp.MISSING_PART

    def test_vision_can_raise_a_fault_but_not_at_low_severity(self):
        fault = {"type": "seal_damage", "description": "Torn door seal on the freezer door", "source": "vision"}
        assert vp.classify_defect({**fault, "severity": "high"}) == vp.FUNCTIONAL_FAULT
        assert vp.classify_defect({**fault, "severity": "low"}) == vp.COSMETIC

    def test_missing_part_shares(self):
        assert [vp.missing_parts_share(n) for n in (0, 1, 2, 3, 9)] == [0, 0.05, 0.10, 0.10, 0.10]

    def test_total_deduction_is_capped_at_a_quarter(self):
        p = price_item("refrigerator", 40000, 1, "B", missing_parts=5, other_deduction_share=0.90)
        assert p.deduction_share == vp.MAX_DEDUCTION_SHARE == 0.25
        assert p.value == pytest.approx(p.value_evidence * 0.75)

    def test_fault_guide(self):
        assert vp.fault_guide_share("refrigerator") == 0.50 and vp.fault_guide_share("tv") == 0.25


class TestGrade:
    @pytest.mark.parametrize("seller,vision,expected", [
        ("A", "A", ("A", False)), ("A", "B", ("A", False)), ("B", "C", ("B", False)),
        ("B", "A", ("B", False)), ("A", "C", ("C", True)), ("B", "D", ("D", True)),
        ("A", "", ("A", False)), ("A", None, ("A", False)), ("C", "D", ("C", False)),
    ])
    def test_the_sellers_grade_stands_unless_the_photos_are_two_grades_worse(self, seller, vision, expected):
        grade, person, why = vp.reconcile_grade(seller, vision)
        assert (grade, person) == expected
        assert bool(why) is person

    def test_no_age_in_the_grade(self):
        assert "age" not in inspect.signature(vp.reconcile_grade).parameters


class TestAskingPrice:
    def test_cap_only(self):
        assert vp.apply_asking_price(20000, None, mode="cap_only")["offer"] == 20000
        assert vp.apply_asking_price(20000, 15000, mode="cap_only")["offer"] == 15000   # paid in full
        assert vp.apply_asking_price(20000, 90000, mode="cap_only")["offer"] == 20000   # never lifted

    def test_blend_formula(self):
        v, ask = 20000.0, 40000.0
        out = vp.apply_asking_price(v, ask, mode="blend")
        blend = v ** 0.4 * (0.77 * ask) ** 0.6
        assert out["blend"] == pytest.approx(blend)
        assert out["offer"] == pytest.approx(min(max(blend, min(v, ask)), 1.20 * v, ask))
        assert out["basis"] == "lifted_by_asking_price"

    def test_blend_stays_at_value_until_077_of_the_ask_exceeds_it(self):
        v = 20000.0
        assert vp.apply_asking_price(v, 25000, mode="blend")["offer"] == v     # 0.77 x 25,000 = 19,250
        assert vp.apply_asking_price(v, 26000, mode="blend")["offer"] > v      # 0.77 x 26,000 = 20,020

    def test_blend_lift_is_at_most_twenty_percent(self):
        for ask in (40000, 100000, 10_000_000):
            assert vp.apply_asking_price(20000, ask, mode="blend")["offer"] <= 24000 + 1e-6
        assert vp.apply_asking_price(20000, 10_000_000, mode="blend")["offer"] == pytest.approx(24000)

    def test_a_low_ask_is_paid_in_full_in_both_modes(self):
        for mode in vp.ASKING_MODES:
            out = vp.apply_asking_price(20000, 12000, mode=mode)
            assert out["offer"] == 12000 and out["basis"] == "asking_price_paid_in_full"

    def test_an_ask_under_half_our_value_is_flagged(self):
        assert vp.apply_asking_price(20000, 9999, mode="cap_only")["ask_under_half_value"]
        assert not vp.apply_asking_price(20000, 10000, mode="cap_only")["ask_under_half_value"]

    def test_never_above_the_ask_in_either_mode(self):
        for mode, v, k in itertools.product(vp.ASKING_MODES, (800, 5300, 20000, 90000), range(1, 60)):
            ask = v * k / 15.0
            assert vp.apply_asking_price(v, ask, mode=mode)["offer"] <= ask + 1e-9

    def test_the_ask_is_paid_to_the_shilling(self):
        p = price_item("refrigerator", 46750, 0.5, "B", asking=10200)
        assert p.offer == 10200   # not rounded down to 10,000

    def test_acquisition_ceiling(self):
        assert vp.acquisition_ceiling(20000, None) == 24000
        assert vp.acquisition_ceiling(20000, 22000) == 22000
        assert vp.acquisition_ceiling(20000, None, "conservative") == pytest.approx(22000)
        assert vp.acquisition_ceiling(20000, None, "generous") == 26000

    def test_price_item_reports_both_modes_whichever_is_live(self):
        a = price_item("refrigerator", 46750, 0.5, "B", asking=37000, asking_mode="cap_only")
        b = price_item("refrigerator", 46750, 0.5, "B", asking=37000, asking_mode="blend")
        assert (a.offer, a.offer_cap_only, a.offer_blend) == (19500, 19500, 23500)
        assert (b.offer, b.offer_cap_only, b.offer_blend) == (23500, 19500, 23500)
        assert a.ceiling == b.ceiling == 23500   # min(1.20 x value, ask), rounded

    def test_unknown_mode_is_the_default(self):
        assert vp.DEFAULT_ASKING_MODE == "blend"
        assert price_item("refrigerator", 46750, 0.5, "B", asking=37000, asking_mode="banana").asking_mode == "blend"


class TestNewPriceCeiling:
    def test_shares(self):
        for cat in ("refrigerator", "freezer", "tv", "tv_monitor", "washing_machine"):
            assert vp.new_price_ceiling_share(cat) == 0.70
        assert vp.new_price_ceiling_share("cooker_oven") == 0.60
        assert vp.new_price_ceiling_share("microwave") == vp.new_price_ceiling_share("water_dispenser") == 0.50
        assert vp.new_price_ceiling_share("spaceship") == vp.new_price_ceiling_share("") == 0.45
        assert vp.new_price_ceiling_share("tv-monitor") == vp.new_price_ceiling_share("TV Monitor") == 0.70

    def test_the_offer_never_exceeds_it_after_rounding(self):
        for cat, new, age, grade, mode in itertools.product(CATS, PRICES, (0, 0.5, 3), "ABC", vp.ASKING_MODES):
            for ask in (None, new * 0.9, new * 5):
                p = price_item(cat, new, age, grade, asking=ask, asking_mode=mode)
                cap = new * vp.new_price_ceiling_share(cat)
                assert p.offer <= max(cap, vp.MIN_OFFER_KES) + 1e-6, (cat, new, age, grade, mode, ask)
                assert p.ceiling <= max(cap, p.offer) + 1e-6, (cat, new, age, grade, mode, ask)


# ---------------------------------------------------------------------------
# Two (or more) new-price sources
# ---------------------------------------------------------------------------
class TestCombineNewPrices:
    def test_two_within_25_percent_is_the_geometric_mean(self):
        out = combine_new_prices({"gemini": 40000, "sonar": 48000})
        assert out["agreement"] == vp.PRICE_AGREE
        assert out["price"] == pytest.approx(math.sqrt(40000 * 48000), abs=0.01)

    def test_exactly_25_percent_still_agrees(self):
        assert combine_new_prices([40000, 50000])["agreement"] == vp.PRICE_AGREE

    def test_25_to_60_percent_is_flagged_and_still_the_geometric_mean(self):
        out = combine_new_prices({"gemini": 40000, "sonar": 60000})
        assert out["agreement"] == vp.PRICE_UNCERTAIN
        assert out["price"] == pytest.approx(math.sqrt(40000 * 60000), abs=0.01)

    def test_beyond_60_percent_is_a_variant_mix_up_for_a_person(self):
        out = combine_new_prices({"gemini": 136999, "sonar": 50000})
        assert out["agreement"] == vp.PRICE_CONFLICT and out["agreement"] in vp.PRICE_NEEDS_PERSON
        assert 50000 < out["price"] < 136999   # an indication, and not the lower one

    def test_never_the_lower_of_two(self):
        for a, b in ((40000, 41000), (40000, 55000), (40000, 70000), (40000, 400000)):
            out = combine_new_prices([a, b])
            assert out["price"] > min(a, b)
            assert out["price"] == pytest.approx(math.sqrt(a * b), abs=0.01)

    def test_symmetric(self):
        assert combine_new_prices([40000, 60000])["price"] == combine_new_prices([60000, 40000])["price"]

    def test_one_source_or_none(self):
        one = combine_new_prices({"gemini": 38000, "sonar": None})
        assert (one["price"], one["agreement"]) == (38000, vp.PRICE_SINGLE)
        assert combine_new_prices({"gemini": None, "sonar": 0})["price"] is None
        assert combine_new_prices([])["agreement"] == vp.PRICE_NONE
        assert combine_new_prices(["abc", -5, float("nan")])["price"] is None

    def test_three_or_more_is_the_median_in_log_terms(self):
        out = combine_new_prices({"gemini": 40000, "sonar": 44000, "catalogue": 50000})
        assert (out["price"], out["agreement"], out["dropped"]) == (44000, vp.PRICE_MEDIAN, {})
        even = combine_new_prices([40000, 44000, 48000, 50000])
        assert even["price"] == pytest.approx(math.sqrt(44000 * 48000), abs=0.01)

    def test_three_or_more_drops_anything_over_1_6x_from_the_median(self):
        out = combine_new_prices({"gemini": 136999, "sonar": 50000, "catalogue": 52000, "earlier": 49000})
        assert out["dropped"] == {"gemini": 136999}
        assert out["price"] == 50000 and out["agreement"] == vp.PRICE_MEDIAN
        low = combine_new_prices({"a": 50000, "b": 52000, "listing": 20000})
        assert low["dropped"] == {"listing": 20000}   # low outliers go too
        assert low["agreement"] == vp.PRICE_AGREE and low["price"] == pytest.approx(math.sqrt(50000 * 52000), abs=0.01)

    def test_thresholds(self):
        assert (vp.AGREE_WITHIN, vp.VARIANT_MIXUP_BEYOND, vp.OUTLIER_FROM_MEDIAN) == (1.25, 1.60, 1.60)
