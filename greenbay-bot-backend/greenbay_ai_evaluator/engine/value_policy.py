"""GreenBay buy-offer policy (research of 30 Nov 2026). Pure: no I/O, no settings, no imports from the app.

    value target = new price x S x age factor x price-level factor x condition
    offer        = value target, combined with the seller's asking price, capped, rounded

    S       share of the typical new retail price paid for a six-month-old item in
            standard condition ("used, works well") whose new price is the category's
            reference price
    age     1.00 up to six months, then exp(-k x (age - 0.5)) to year 3, then k_old a year
    level   (new price / reference price) ^ -e, limited to 0.60 .. 1.45: the dearer the
            item, the smaller the share of new it is paid
    cond    like new 1.10, standard 1.00, visible wear 0.80 (grade A / B / C);
            new and never used 1.25 (grade N, owner's decision of 3 Dec 2026)

In the old engine's terms this is "resale value x acquisition ratio" with ONE ratio,
0.72 of the expected list price (the 1.39 mark-up staff already apply), for every
category. The category differences live in S, k and e, where they belong.

WHERE THE NUMBERS COME FROM (audit-2026-11-22/pricing_policy_proposal.md, sections 2 to 6)

  What staff pay, all year, before and after 29 Sep 2026: 77% of the asking price
  (63 purchases, 90% interval 73 to 80%) and 48% of new for items up to a year old
  (57 purchases with a verified new price, interval 43 to 52%). Then they list at
  cost x 1.39.

  Line  Category          S     k     e     ref new   Evidence (confidence)
  P1    refrigerator      0.46  0.07  0.30  35,000    purchases pooled 0.46 [0.41, 0.51] n 27;
                                                      tracker 0.48 n 32; 93% sold in 90 days (high
                                                      to 2 years and 60,000 new). Slope: staff 0% a
                                                      year [-5, +6] n 61, asks 6 to 8%, service life
                                                      13 to 15 years (medium)
  P2    freezer           0.50  0.07  0.30  30,000    one purchase (0.62); fastest seller (low, by
                                                      analogy with fridges)
  P3    tv_monitor        0.53  0.12  0.05  40,000    staff pay 0.58 to 0.62 (n 38), which is a 1.20
                                                      mark-up; 0.53 is the level the standard 1.39
                                                      mark-up carries (medium). No price-level
                                                      effect in staff TV prices (-0.04, se 0.07)
  P4    washing_machine   0.44  0.12  0.30  60,000    tracker 0.51 n 16, purchases 0.41 n 2 (low to
                                                      medium)
  P5    cooker_oven       0.41  0.15  0.15  35,000    purchases 0.44 n 11, tracker 0.36 n 14 (medium)
  P6    microwave         0.32  0.15  0.30  11,000    purchases 0.33 n 3, tracker 0.27 to 0.34 n 9
  P7    water_dispenser   0.22  0.15  0.30  10,000    purchases 0.13 to 0.67 n 3; 1 of 9 sold (low)
        audio / small kitchen / other: 0.30 / 0.25 / 0.35 at six months (no purchase data)

  After year 3: 15% a year. Seven human prices exist over 3 years, so the data does not
  decide this; anything over 5 years goes to a person (see offer_engine).
  Price level: purchases -0.32 (se 0.11), tracker -0.24, fridges -0.42, Jiji asks -0.06.
  Staff practice says pay much less for dear items, the market says nearly the same
  share; 0.30 is the middle and is not decided by the data.
  Condition 1.10 / 1.00 / 0.80: staff pay 80% of asking for like-new against 73% (n 19
  and 110); worn x 0.95 [0.74, 1.20] on 7 records; IKEA's schedule is 22 to 29% a grade.
  Low confidence: GreenBay has almost no priced records of worn items.
  New and never used x 1.25 (owner, 3 Dec 2026): of 14 new and unused items in the
  team's WhatsApp group the team bought 8, paying 58 to 70% of new, far above what
  like new earns (audit-2026-11-22/whatsapp_pricing_analysis.md, sections 2.6 and 4).
  In the same group 15 of 26 items with dents, rust or stains were refused and 3
  bought, so visible wear goes to a person (offer_engine); C prices the guide figure.
  Brand: every multiplier 1.00. Mika x 0.98 [0.84, 1.14] and Von x 1.01 against the old
  0.82 and 0.85; Samsung x 0.95 against the old 1.10. A budget brand's new price is
  already low; discounting it again charged the customer twice.

Three presets differ only in level and in the contested parameters:
  conservative  S x 0.92, e + 0.10 (staff practice), 18% a year after year 3
  recommended   the table above
  generous      S x 1.08, e - 0.15 (market evidence), no steepening after year 3, TVs at
                what staff pay today (0.61)
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------
DEFAULT_PRESET = "recommended"

PRESETS: dict[str, dict[str, Any]] = {
    "recommended": {
        #                  S     k     e     reference new price in KES (typical for the category)
        "refrigerator":    (0.46, 0.07, 0.30, 35000),
        "freezer":         (0.50, 0.07, 0.30, 30000),
        "tv_monitor":      (0.53, 0.12, 0.05, 40000),
        "washing_machine": (0.44, 0.12, 0.30, 60000),
        "cooker_oven":     (0.41, 0.15, 0.15, 35000),
        "microwave":       (0.32, 0.15, 0.30, 11000),
        "water_dispenser": (0.22, 0.15, 0.30, 10000),
        "audio":           (0.30, 0.15, 0.30, 8000),
        "small_kitchen":   (0.25, 0.15, 0.30, 5000),
        "other":           (0.35, 0.12, 0.30, 30000),
        "k_old": 0.15,          # yearly loss after year 3 (None = same as k)
        # N: new, never used (still boxed or never installed). The same 1.25 in
        # every preset: it is the owner's figure, not a contested parameter.
        "grade": {"N": 1.25, "A": 1.10, "B": 1.00, "C": 0.80},
        "ask_share": 0.77,      # what staff pay as a share of the asking price
        "ask_weight": 0.60,     # weight of the asking-price signal in the blend
        "low_ask_share": 1.00,  # share of the ask paid when the ask is at or below our value
        "ceiling": 1.20,        # offer never above this multiple of the value target
        "matrix_weight_model": 0.25, "matrix_weight_size": 0.0,
    },
}
# conservative: 8% lower level, steeper price-level effect (staff practice), smaller like-new premium
PRESETS["conservative"] = dict(PRESETS["recommended"])
PRESETS["conservative"].update({
    c: (round(v[0] * 0.92, 3), v[1], min(v[2] + 0.10, 0.40) if c != "tv_monitor" else v[2], v[3])
    for c, v in PRESETS["recommended"].items() if isinstance(v, tuple)
})
PRESETS["conservative"].update(
    {"grade": {"N": 1.25, "A": 1.05, "B": 1.00, "C": 0.75}, "ceiling": 1.10, "low_ask_share": 0.90, "k_old": 0.18}
)
PRESETS["conservative"]["tv_monitor"] = (0.49, 0.15, 0.05, 40000)
# generous: 8% higher level, weaker price-level effect (market evidence), TVs at what staff pay today
PRESETS["generous"] = dict(PRESETS["recommended"])
PRESETS["generous"].update({
    c: (round(v[0] * 1.08, 3), v[1], max(v[2] - 0.15, 0.05), v[3])
    for c, v in PRESETS["recommended"].items() if isinstance(v, tuple)
})
PRESETS["generous"].update({"grade": {"N": 1.25, "A": 1.18, "B": 1.00, "C": 0.82}, "ceiling": 1.30, "k_old": None})
PRESETS["generous"]["tv_monitor"] = (0.61, 0.10, 0.05, 40000)

PRESET_NAMES: tuple[str, ...] = tuple(PRESETS)

# The one "acquisition ratio": the offer as a share of the expected list price. 0.72 is
# the mark-up staff already apply (list = cost x 1.39). It replaces the learned
# per-category ratios, which moved at run time (fridges 0.90 to 0.685 on 6 Oct 2026 with
# no decision by anyone) and were calibrated on a frozen copy of the stock sheet.
LIST_PRICE_SHARE: float = 0.72

# Limits on the price-level factor.
LEVEL_MIN, LEVEL_MAX = 0.60, 1.45

# Ceiling on the value target as a share of new, by grade, any category.
# N (new, never used): 0.75. The team paid 58 to 70% of new for the 8 new and
# unused items it bought out of 14 offered (WhatsApp group analysis, 22 Nov 2026,
# sections 2.6 and 4); 0.75 leaves room above the top of that range and no more.
# The per-category ceiling on the offer (NEW_PRICE_CEILING) still applies on top.
NEW_PRICE_CAP: dict[str, float] = {"N": 0.75, "A": 0.70, "B": 0.65, "C": 0.55}

# Grade N over this age goes to a person: an unused item that old is unusual.
UNUSED_MAX_AGE_YEARS: float = 2.0

# Final safety net: the offer as a share of new, whatever the asking price says. Staff
# paid over 0.70 of new on 3 of 57 purchases; under this policy the ceiling binds on 3 of
# 166 records. The small-appliance entries below 0.45 are the engine's earlier values.
DEFAULT_NEW_PRICE_CEILING: float = 0.45
NEW_PRICE_CEILING: dict[str, float] = {
    "tv": 0.70, "tv_monitor": 0.70,
    "refrigerator": 0.70, "fridge": 0.70, "freezer": 0.70, "chiller": 0.70,
    "washing_machine": 0.70, "dishwasher": 0.70,
    "cooker": 0.60, "cooker_oven": 0.60, "oven": 0.60,
    "microwave": 0.50, "water_dispenser": 0.50,
    "air_fryer": 0.45,
    "soundbar": 0.40, "woofer": 0.40, "speaker": 0.40, "home_theatre": 0.40,
    "fan": 0.35, "iron_box": 0.30, "kettle": 0.30, "blender": 0.30,
}

# KES constants. In another market they are converted with the market's configured rate.
MIN_OFFER_KES: float = 300.0
ROUND_TIER_KES: float = 5000.0      # rounding: 500 from here upward, 100 below
DEFAULT_AUTO_OFFER_MAX_KES: float = 40000.0   # GreenBay has never paid more than 38,000 for one item
UNCERTAIN_PRICE_REVIEW_KES: float = 15000.0   # a flagged new price goes to a person above this offer
MAX_AUTO_AGE_YEARS: float = 5.0     # seven human prices exist over 3 years, none over 5
# The dearest item GreenBay has a purchase for cost about 107,000 new (one item;
# nine in ten were under 62,000). Above this the formula's figure is an
# extrapolation: a 128,000 washing machine came out at 36,000, half of what the
# old engine quoted, with nothing bought to say which is right. A person decides.
AUTO_OFFER_MAX_NEW_PRICE_KES: float = 100000.0
# How many new-price sources an offer needs before the engine may show it
# (owner's decision of 30 Nov 2026). Up to this new price ONE source that
# matched the item is enough. Above it BOTH sources must have answered and
# agree within 25% (AGREE_WITHIN below), otherwise a person decides.
# Why 60,000: nine in ten of GreenBay's purchases cost under about 62,000 new,
# so below it the formula is checked against real purchases and a new price
# that is 20% out moves the offer by about 5,500 at most. Above it there are
# few purchases to check against and the same error costs more, so one
# source alone is not enough. Items over 100,000 new go to a person whatever
# the sources say (AUTO_OFFER_MAX_NEW_PRICE_KES); this covers 60,000 to 100,000.
ONE_SOURCE_MAX_NEW_PRICE_KES: float = 60000.0

# Categories GreenBay has bought often enough to check the formula against
# (63 purchases: fridges, TVs, washing machines, cookers, microwaves). Anything
# else is priced by a person: the replay had the engine quoting 24,000 to 26,500
# on phones filed under "other", with no purchase behind the figure.
AUTO_OFFER_CATEGORIES: frozenset[str] = frozenset({
    "refrigerator", "tv_monitor", "washing_machine", "cooker_oven", "microwave",
})

# Matrix rows are BUY prices (base_max equals a recorded purchase cost in 85% of rows), each
# one past deal. A model match is weak evidence; a size-band match is none.
MATRIX_BOUND: float = 0.25          # a moved row is held within 25% of the value target
MATRIX_DEFAULT_GRADE = "A"          # 201 of 231 rows are grade A

# No surviving path may land below this share of the formula's value target. It replaces
# the old "60% of the right answer" new-price floor.
MIN_PATH_SHARE: float = 0.85

# Defects (proposal 4.7).
MISSING_PART_SHARE: float = 0.05    # each missing part that is cheap to replace
MISSING_PARTS_MAX: float = 0.10
MAX_DEDUCTION_SHARE: float = 0.25   # every deduction together
# Guide for staff when an item has a fault: white goods about half the working value
# (LG's exchange table pays 50 to 61% for a non-working fridge), TVs very little (17 to 31%).
FAULT_GUIDE_SHARE: float = 0.50
FAULT_GUIDE_SHARE_TV: float = 0.25

# Alert only: an offer above this share of a known list price leaves less than the
# standard margin.
LIST_PRICE_ALERT_SHARE: float = 0.80

# Two new-price sources (proposal section 6, rule 22).
AGREE_WITHIN: float = 1.25          # within 25%: geometric mean
VARIANT_MIXUP_BEYOND: float = 1.60  # more than 60% apart: two different variants
OUTLIER_FROM_MEDIAN: float = 1.60   # three or more: drop anything this far from the log median

ASKING_MODES: tuple[str, ...] = ("cap_only", "blend")
# Owner's decision of 30 Nov 2026: the full asking-price rule is live. An asking
# price above our value may lift the offer by at most 20% of our value, and the
# offer is never above the ask. "cap_only" (the ask can only hold the offer down)
# is now the figure recorded beside each evaluation for comparison.
DEFAULT_ASKING_MODE = "blend"

_CATEGORY_ALIASES: dict[str, str] = {
    "tv": "tv_monitor", "television": "tv_monitor", "monitor": "tv_monitor",
    "fridge": "refrigerator", "chiller": "refrigerator",
    "washer": "washing_machine", "dishwasher": "washing_machine",
    "cooker": "cooker_oven", "oven": "cooker_oven",
    "soundbar": "audio", "woofer": "audio", "speaker": "audio", "home_theatre": "audio",
    "air_fryer": "small_kitchen", "kettle": "small_kitchen", "blender": "small_kitchen",
    "iron_box": "small_kitchen", "fan": "small_kitchen",
}


def canonical_category(category: str | None) -> str:
    """The policy row for a category name ('TV Monitor', 'fridge', 'cooker' ...)."""
    key = re.sub(r"[\s\-/]+", "_", str(category or "").lower().strip())
    key = _CATEGORY_ALIASES.get(key, key)
    return key if isinstance(PRESETS[DEFAULT_PRESET].get(key), tuple) else "other"


def preset_name(name: str | None) -> str:
    """A known preset name, or the default."""
    key = str(name or "").strip().lower()
    return key if key in PRESETS else DEFAULT_PRESET


def new_price_ceiling_share(category: str | None) -> float:
    """The most an offer may be as a share of the new price (separator-insensitive)."""
    if not category:
        return DEFAULT_NEW_PRICE_CEILING
    key = re.sub(r"[\s\-/]+", "_", str(category).lower().strip())
    if key in NEW_PRICE_CEILING:
        return NEW_PRICE_CEILING[key]
    for k, v in NEW_PRICE_CEILING.items():
        if k in key or key in k:
            return v
    return DEFAULT_NEW_PRICE_CEILING


def category_row(category: str | None, preset: str = DEFAULT_PRESET,
                 tv_preset: str | None = None) -> tuple[float, float, float, float, float]:
    """(S, k, e, reference new price in KES, k after year 3) for a category.

    *tv_preset* prices TVs from another preset's TV line (the owner's separate P3
    decision: 0.53 recommended, 0.61 to keep paying what staff pay), leaving every
    other category and every other parameter on *preset*.
    """
    p = PRESETS[preset_name(preset)]
    cat = canonical_category(category)
    source = p
    if cat == "tv_monitor" and tv_preset and str(tv_preset).strip().lower() in PRESETS:
        source = PRESETS[str(tv_preset).strip().lower()]
    S, k, e, ref = source.get(cat, source["other"])
    k_old = source["k_old"] if source["k_old"] is not None else k
    return float(S), float(k), float(e), float(ref), float(max(k, k_old))


def condition_multiplier(grade: str | None, preset: str = DEFAULT_PRESET) -> float:
    """1.25 / 1.10 / 1.00 / 0.80 for N / A / B / C. Grade D is not priced: the
    visible-wear figure is used for the indication a person sees."""
    grades = PRESETS[preset_name(preset)]["grade"]
    return float(grades.get(str(grade or "").upper().strip(), grades["C"]))


def age_factor(age_years: float | None, k: float, k_old: float) -> float:
    """Flat for six months (the drop on leaving the shop is inside S), then k a year to
    year 3, then k_old a year. Age is charged here and nowhere else."""
    age = min(max(float(age_years) if age_years is not None else 1.0, 0.0), 15.0)
    return math.exp(-k * max(min(age, 3.0) - 0.5, 0.0) - k_old * max(age - 3.0, 0.0))


def price_level_factor(new_price: float, reference_price: float, e: float) -> float:
    """(new price / reference price) ^ -e, limited to 0.60 .. 1.45."""
    if new_price <= 0 or reference_price <= 0:
        return 1.0
    return min(max((new_price / reference_price) ** (-e), LEVEL_MIN), LEVEL_MAX)


# ---------------------------------------------------------------------------
# Rounding
# ---------------------------------------------------------------------------
def round_half_up(value: float, step: float) -> float:
    """Nearest multiple of *step*, halves up (never banker's rounding)."""
    if value <= 0 or step <= 0:
        return 0.0
    return float(math.floor(value / step + 0.5 + 1e-9) * step)


def round_offer(value: float, round_step: float | None = None) -> float:
    """KES: nearest 500 from 5,000 upward, nearest 100 below, halves up (a step of 500
    was up to 8% of a 3,000 microwave offer). Another market passes its own configured
    *round_step* and keeps it."""
    if value is None or value <= 0:
        return 0.0
    if round_step:
        return round_half_up(value, float(round_step))
    return round_half_up(value, 500.0 if value >= ROUND_TIER_KES else 100.0)


def minimum_offer(round_step: float | None = None, kes_scale: float = 1.0) -> float:
    """KES 300, carried into the market's currency and up to its rounding step."""
    scale = kes_scale if kes_scale and kes_scale > 0 else 1.0
    if not round_step:
        return MIN_OFFER_KES * scale
    step = float(round_step)
    return float(max(math.ceil(MIN_OFFER_KES * scale / step - 1e-9) * step, step))


# ---------------------------------------------------------------------------
# The value target
# ---------------------------------------------------------------------------
@dataclass
class ValueBreakdown:
    """Every factor of the value target, for the justification staff read."""

    category: str
    preset: str
    new_price: float
    S: float
    k: float
    k_old: float
    e: float
    reference_price: float      # in the evaluation's currency
    age_years: float
    age_factor: float
    level_factor: float
    grade: str
    condition: float
    share: float                # of the new price, after the grade cap
    grade_cap: float
    grade_cap_applied: bool
    value: float                # new price x share
    list_price_estimate: float  # value / 0.72


def value_breakdown(category: str | None, new_price: float, age_years: float | None,
                    grade: str = "B", preset: str = DEFAULT_PRESET, *,
                    tv_preset: str | None = None, kes_scale: float = 1.0) -> ValueBreakdown:
    """The value target and how it was reached.

    *kes_scale* is local currency units per KES (1.0 in Kenya). The reference prices in
    the price-level factor are KES, so they are converted with it.
    """
    pre = preset_name(preset)
    S, k, e, ref_kes, k_old = category_row(category, pre, tv_preset)
    scale = kes_scale if kes_scale and kes_scale > 0 else 1.0
    ref = ref_kes * scale
    price = max(float(new_price or 0.0), 0.0)
    g = str(grade or "").upper().strip() or "C"
    age = min(max(float(age_years) if age_years is not None else 1.0, 0.0), 15.0)
    dep = age_factor(age, k, k_old)
    level = price_level_factor(price, ref, e)
    cond = condition_multiplier(g, pre)
    raw = S * dep * level * cond
    cap = NEW_PRICE_CAP.get(g, NEW_PRICE_CAP["C"])
    share = min(raw, cap)
    value = price * share
    return ValueBreakdown(
        category=canonical_category(category), preset=pre, new_price=price, S=S, k=k, k_old=k_old,
        e=e, reference_price=ref, age_years=age, age_factor=dep, level_factor=level, grade=g,
        condition=cond, share=share, grade_cap=cap, grade_cap_applied=raw > cap, value=value,
        list_price_estimate=value / LIST_PRICE_SHARE,
    )


def value_target(category: str | None, new_price: float, age_years: float | None,
                 grade: str = "B", preset: str = DEFAULT_PRESET, *,
                 tv_preset: str | None = None, kes_scale: float = 1.0) -> tuple[float, float]:
    """Value-based offer before the asking price is considered.
    Returns (target, expected list price at the standard 1.39 mark-up)."""
    b = value_breakdown(category, new_price, age_years, grade, preset,
                        tv_preset=tv_preset, kes_scale=kes_scale)
    return b.value, b.list_price_estimate


# ---------------------------------------------------------------------------
# Pricing-matrix evidence
# ---------------------------------------------------------------------------
def move_matrix_row(row_price: float, *, k: float, item_age: float | None, row_age: float | None,
                    item_grade: str, row_grade: str | None, preset: str = DEFAULT_PRESET) -> float:
    """A matrix row moved to the customer's age and grade.

    The row is already a buy price for its own age band and grade, so it is never
    depreciated from scratch and never multiplied by a ratio: only the DIFFERENCE is
    applied. Age: exp(-k x (item age - row mid-age)) with the category's own k (one band
    older is x 0.93 for a fridge, x 0.89 for a TV or washer, x 0.86 for a cooker).
    Grade: the ratio of the condition multipliers (an A row for a B item x 1/1.10).
    """
    m = float(row_price)
    if row_age is not None and item_age is not None:
        m *= math.exp(-k * (max(float(item_age), 0.5) - max(float(row_age), 0.5)))
    m *= condition_multiplier(item_grade, preset) / condition_multiplier(row_grade or MATRIX_DEFAULT_GRADE, preset)
    return m


def blend_matrix(value: float, row_price: float | None, match_type: str | None, *, k: float,
                 item_age: float | None, row_age: float | None, item_grade: str,
                 row_grade: str | None, preset: str = DEFAULT_PRESET) -> tuple[float, dict[str, Any]]:
    """(value after the matrix evidence, what was done).

    Model match: geometric blend at weight 0.25, the moved row first held within 25% of
    the value target, so one past deal cannot move the value by more than about 7%.
    Size-band match ("brand_size" / "size_band"): weight 0, confidence only.
    On 27 human-priced records the row used directly was 34% off; the formula 12%.
    """
    info: dict[str, Any] = {"used": False, "match_type": match_type or "", "weight": 0.0}
    if not row_price or row_price <= 0 or value <= 0:
        return value, info
    kind = str(match_type or "").strip().lower()
    p = PRESETS[preset_name(preset)]
    if kind == "model":
        weight = float(p["matrix_weight_model"])
    elif kind in ("size_band", "brand_size"):
        weight = float(p["matrix_weight_size"])
    else:
        return value, info
    moved = move_matrix_row(row_price, k=k, item_age=item_age, row_age=row_age,
                            item_grade=item_grade, row_grade=row_grade, preset=preset)
    bounded = min(max(moved, (1.0 - MATRIX_BOUND) * value), (1.0 + MATRIX_BOUND) * value)
    info.update({"row_price": float(row_price), "moved": moved, "bounded": bounded, "weight": weight})
    if weight <= 0:
        return value, info
    blended = math.exp((1.0 - weight) * math.log(value) + weight * math.log(bounded))
    info["used"] = True
    info["blended"] = blended
    return blended, info


# ---------------------------------------------------------------------------
# Defects
# ---------------------------------------------------------------------------
COSMETIC = "cosmetic"
MISSING_PART = "missing_part"
FUNCTIONAL_FAULT = "functional_fault"

# Defect type keys that mean a part is missing and cheap to replace (D2).
_MISSING_TYPES = frozenset({
    "missing_parts", "missing_part", "missing_remote", "missing_shelf", "missing_tray", "missing_knob",
    "missing_hoses", "missing_attachment", "missing_lid", "missing_back_cover", "no_turntable",
    "missing_crisper", "missing_grid", "missing_stand", "missing_accessories", "no_interior_light",
})
# Defect type keys that mean the item does not work as it should (D3): the wizard's
# fault chips and the fault keys of the old KES deduction table.
_FUNCTIONAL_TYPES = frozenset({
    "not_working", "not_cooling_heating", "noisy", "water_leak",
    "broken_seal", "missing_seal", "broken_thermostat", "compressor_noise",
    "noisy_drum", "moldy_seal", "broken_door_lock", "broken_control_panel",
    "dead_pixels", "screen_crack", "no_sound", "backlight_issue",
    "non_working_burner", "broken_oven", "broken_glass_top", "broken_hinge",
    "broken_door", "display_fault", "magnetron_weak",
    "low_cooling", "refrigerant_leak", "no_cooling", "no_heating", "broken_tap",
    "motor_fault", "broken_blade", "cracked_jug", "broken_louver",
    "cracked_screen", "battery_degraded", "charging_port_fault", "speaker_fault", "camera_fault",
    "water_damage", "power_fault", "damaged_screen", "broken", "shattered",
})

_NEGATOR = r"(?:no|not|none|without|free of|free from|zero|never|isn't|is not|aren't|n't)"
_NEGATED_BEFORE = re.compile(rf"\b{_NEGATOR}\b[^.;,]{{0,40}}$")
# "not cooling", "does not power on", "won't spin": the negation IS the fault.
_FAULT_VERB = re.compile(
    r"\b(?:not|no longer|doesn'?t|does not|don'?t|won'?t|will not|cannot|can'?t|stopped|fails? to|unable to)\s+"
    r"(?:properly\s+|really\s+|always\s+)?"
    r"(?:cool\w*|heat\w*|freez\w*|spin\w*|drain\w*|power\w*|turn\w*(?:\s+on)?|switch\w*(?:\s+on)?|"
    r"start\w*|work\w*|ignit\w*|display\w*|close\w*|seal\w*|rotat\w*)\b"
)
_PART = (r"(?:compressor|motor|thermostat|magnetron|control (?:panel|board)|pcb|heating element|burners?|"
         r"drum|pump|backlight|door seal|gasket)")
# "noisy compressor", "burnt heating element": the symptom comes first.
_FAULT_PART_REVERSED = re.compile(
    rf"\b(nois\w*|faulty|broken|dead|damaged|leaking|cracked|torn|burnt|blown|weak|failing|failed)\s+{_PART}\b"
)
_FAULT_PART = re.compile(
    r"\b(compressor|motor|thermostat|magnetron|control (?:panel|board)|pcb|heating element|burners?|"
    r"drum|pump|backlight|panel|screen|display|door seal|gasket|fan)\b"
    r"([^.;,]{0,40}?)\b(fault\w*|fail\w*|broken|dead|nois\w*|damag\w*|not working|defect\w*|"
    r"problems?|issues?|burnt|blown|leak\w*|crack\w*|torn|lines?)\b"
)
_FAULT_PHRASE = re.compile(
    r"\b(leak\w*|dead pixels?|lines? (?:on|across) (?:the )?(?:screen|display|panel)|"
    r"crack(?:ed)? (?:screen|panel|display|glass top)|torn (?:door )?(?:seal|gasket)|"
    r"broken (?:seal|gasket|door|hinge|oven|burner|thermostat|screen)|flicker\w*|"
    r"short circuit|sparks?|burning smell|faulty|malfunction\w*|needs? repair\w*|"
    r"no (?:sound|display|picture|power|cooling|heating))\b"
)


def describes_functional_fault(text: str | None) -> bool:
    """True when free text reports a fault: "not cooling well", "lines on the screen",
    "noisy compressor". Negations ("no leaks", "compressor is not noisy") do not count."""
    blob = str(text or "").lower().replace("_", " ")
    if not blob.strip():
        return False
    if _FAULT_VERB.search(blob):
        return True
    for hit in _FAULT_PART.finditer(blob):
        gap = hit.group(2) or ""
        symptom = hit.group(3) or ""
        negated_gap = re.search(rf"\b{_NEGATOR}\b", gap) and symptom != "not working"
        if not negated_gap and not _NEGATED_BEFORE.search(blob[:hit.start()]):
            return True
    for hit in _FAULT_PART_REVERSED.finditer(blob):
        if not _NEGATED_BEFORE.search(blob[:hit.start()]):
            return True
    for hit in _FAULT_PHRASE.finditer(blob):
        if hit.group(1).startswith("no "):
            return True
        if not _NEGATED_BEFORE.search(blob[:hit.start()]):
            return True
    return False


def classify_defect(defect: dict[str, Any]) -> str:
    """cosmetic | missing_part | functional_fault for one defect entry.

    Entries the seller ticked or typed are classified by their type key, and a typed
    note by what it says. Entries with ``source == "vision"`` are the vision model's
    free text: they can raise a functional fault (medium or high severity only) and
    are otherwise cosmetic, which is what grade B or C already means. They are never
    a missing part and so never a deduction.
    """
    dtype = re.sub(r"[\s\-]+", "_", str(defect.get("type") or "").lower().strip())
    text = f"{dtype} {defect.get('description') or ''}"
    severity = str(defect.get("severity") or "").lower().strip()
    if str(defect.get("source") or "").lower() == "vision":
        if severity != "low" and (dtype in _FUNCTIONAL_TYPES or describes_functional_fault(text)):
            return FUNCTIONAL_FAULT
        return COSMETIC
    if dtype in _FUNCTIONAL_TYPES:
        return FUNCTIONAL_FAULT
    if dtype in _MISSING_TYPES or dtype.startswith("missing_"):
        return MISSING_PART
    if describes_functional_fault(text):
        return FUNCTIONAL_FAULT
    return COSMETIC


def missing_parts_share(count: int) -> float:
    """5% of the value for each missing part, at most 10%."""
    return min(MISSING_PART_SHARE * max(int(count or 0), 0), MISSING_PARTS_MAX)


def fault_guide_share(category: str | None) -> float:
    """The guide figure staff see for an item with a fault, as a share of its working value."""
    return FAULT_GUIDE_SHARE_TV if canonical_category(category) == "tv_monitor" else FAULT_GUIDE_SHARE


# ---------------------------------------------------------------------------
# Visible wear: dents, rust or stains (owner's decision of 3 Dec 2026)
# ---------------------------------------------------------------------------
# The team refused 15 of 26 such items and bought 3 (WhatsApp group analysis,
# 22 Nov 2026), so the engine makes no offer on its own: a person decides, and
# the guide figure is priced at grade C. Light scratches alone are not wear here.
VISIBLE_WEAR = "visible_wear"
# Type keys a seller (or an older client's chip) sends for dents, rust or stains.
_WEAR_TYPES = frozenset({
    VISIBLE_WEAR, "cosmetic_dent", "dent", "dents", "heavy_dent", "rust", "rusted", "rusty",
    "corrosion", "stain", "stains", "staining",
})
# "stainless" and "trusted" do not match: the word must end where the pattern ends.
_WEAR_WORD = re.compile(r"\b(dent(?:s|ed)?|rust(?:s|ed|y|ing)?|corro(?:sion|ded)|stain(?:s|ed|ing)?)\b")
# A clause ends at a full stop, a semicolon, or a word that turns the sentence round.
_CLAUSE_BREAK = re.compile(
    r"[.;!?\n]|\b(?:but|however|although|though|except|apart from|other than|yet|whereas|while)\b"
)
_WEAR_NEGATOR = re.compile(
    r"\b(?:no|not|none|without|free of|free from|zero|never|nor|isn't|is not|aren't|are not|"
    r"doesn't|does not|n't)\b"
)
_SEEN = r"(?:visible|present|seen|found|observed|detected|noted|evident|apparent)"
# The rest of a negated list after the word: ", scratches, rust or discoloration
# are visible". A word followed by anything else ("rust on the base") is a new
# statement, not the next item of the list.
_LIST_TAIL = r"(?:\s*(?:,|\bor\b|\band\b|\bnor\b)\s*(?:any\s+)?[a-z]+(?:\s[a-z]+)?)*"
_ENDS_NEGATED_LIST = re.compile(rf"^{_LIST_TAIL}\s*(?:(?:is|are|was|were)\s+)?(?:{_SEEN}\b|$)")
# A negation straight after the word: "rust-free", "dents: none", "rust is not visible".
_WEAR_NEGATED_AFTER = re.compile(
    rf"^(?:\s*-?\s*free\b|{_LIST_TAIL}\s*(?::\s*none\b|none\s+{_SEEN}\b|"
    rf"(?:is|are|was|were)\s+not\s+{_SEEN}\b|(?:isn't|aren't|wasn't|weren't)\s+{_SEEN}\b))"
)
_NEGATION_REACH = 60    # characters back from the word, within its clause


def _clause_around(blob: str, start: int, end: int) -> tuple[str, str]:
    """(the clause before the word, the clause after it)."""
    before = blob[:start]
    breaks = list(_CLAUSE_BREAK.finditer(before))
    before = before[breaks[-1].end():] if breaks else before
    after = blob[end:]
    stop = _CLAUSE_BREAK.search(after)
    return before[-_NEGATION_REACH:], (after[:stop.start()] if stop else after)


def mentions_visible_wear(text: str | None) -> bool:
    """True when free text reports a dent, rust or a stain that is not negated.

    "Dent on the left door" and "rust spots near the hinge" count; "no dents,
    scratches, rust or discoloration are visible", "free of rust", "rust-free",
    "dents: none" and "stainless steel" do not. A negation reaches across commas
    only along a list: in "no handle, rust on the base" the rust is reported."""
    blob = str(text or "").lower().replace("_", " ")
    for hit in _WEAR_WORD.finditer(blob):
        before, after = _clause_around(blob, hit.start(), hit.end())
        negators = list(_WEAR_NEGATOR.finditer(before))
        if negators:
            between = before[negators[-1].end():]
            if "," not in between or _ENDS_NEGATED_LIST.search(after):
                continue
        if _WEAR_NEGATED_AFTER.search(after):
            continue
        return True
    return False


def reports_visible_wear(defect: dict[str, Any]) -> bool:
    """True when one defect entry reports dents, rust or stains.

    The seller's own entries count by their type key (the wizard's "Any dents, rust
    or stains?" answer, an older client's Dents or Rust chip) or by what a typed note
    says. The vision model's entries count only at medium or high severity, by what
    the description says, or by the type key when the description names no wear.
    """
    dtype = re.sub(r"[\s\-]+", "_", str(defect.get("type") or "").lower().strip())
    text = str(defect.get("description") or "")
    if str(defect.get("source") or "").lower() == "vision":
        if str(defect.get("severity") or "").lower().strip() not in ("medium", "high"):
            return False
        if _WEAR_WORD.search(text.lower().replace("_", " ")):
            return mentions_visible_wear(text)
        return dtype in _WEAR_TYPES
    return dtype in _WEAR_TYPES or mentions_visible_wear(text)


# ---------------------------------------------------------------------------
# Condition grade: the seller's and the photos'
# ---------------------------------------------------------------------------
# N is "new, never used" (still boxed or never installed), above A.
_GRADE_RANK = {"N": -1, "A": 0, "B": 1, "C": 2, "D": 3}
GRADES: tuple[str, ...] = ("N", "A", "B", "C", "D")
GRADE_WORDS: dict[str, str] = {
    "N": "new, never used", "A": "like new", "B": "used, works well",
    "C": "visible wear, fully working", "D": "not working",
}


def legacy_grade(grade: str | None) -> str:
    """The grade as a letter from A to D, for a consumer that knows no other:
    N (new, never used) is read as A. Anything unknown is returned as it came."""
    g = str(grade or "").upper().strip()
    return "A" if g == "N" else g


def grade_label(grade: str | None) -> str:
    """'N (new, never used)', 'B (used, works well)': the letter with its words.
    Anything that is not a grade letter is returned as it came."""
    raw = str(grade or "").strip()
    g = raw.upper()
    return f"{g} ({GRADE_WORDS[g]})" if g in GRADE_WORDS else raw


def reconcile_grade(seller_grade: str | None, vision_grade: str | None) -> tuple[str, bool, str]:
    """(grade to price at, a person must look, why).

    The seller's grade stands unless the photos are TWO grades worse; then the photo
    grade is used for the indication and a person decides. "The worse of two noisy
    opinions" always lowered. The grade is condition only: age is charged by the curve.

    New, never used (N): the photos cannot show that an item was never used, but they
    can show that it was. When they show any sign of use (a grade below A) the item is
    priced as like new (A) at most, and the two-grade rule is applied to A. *why* then
    says so, without a person being needed for that alone.
    """
    seller = str(seller_grade or "").upper().strip()
    vision = str(vision_grade or "").upper().strip()
    if seller not in _GRADE_RANK:
        seller = "C"
    if vision not in _GRADE_RANK:
        return seller, False, ""
    claimed_new = seller == "N"
    if claimed_new and _GRADE_RANK[vision] > _GRADE_RANK["A"]:
        seller = "A"
    if _GRADE_RANK[vision] - _GRADE_RANK[seller] >= 2:
        if claimed_new:
            return vision, True, (f"the seller says new and never used, but the photos look like "
                                  f"grade {vision}, two grades below like new")
        return vision, True, f"the photos look like grade {vision}, two grades below the seller's {seller}"
    if claimed_new and seller == "A":
        return "A", False, ("the seller says new and never used, but the photos show signs of use, "
                            "so it is priced as like new")
    return seller, False, ""


# ---------------------------------------------------------------------------
# The asking price
# ---------------------------------------------------------------------------
def apply_asking_price(value: float, asking: float | None, *, preset: str = DEFAULT_PRESET,
                       mode: str = DEFAULT_ASKING_MODE) -> dict[str, Any]:
    """The offer once the seller's asking price is taken into account (unrounded).

    cap_only  never above the ask; an ask at or below our value is paid in full.
    blend     the research's full rule (A1):
                  offer = min(max(blend, min(value, ask)), 1.20 x value, ask)
                  blend = value^0.4 x (0.77 x ask)^0.6
              the offer stays at our value until 0.77 x ask exceeds it, then follows the
              ask up, to at most 20% above our value. On 164 records using the ask cut
              the median error against staff from 18% to 12%.

    An ask under half our value is a warning (wrong item, hidden fault): pay no more
    than the ask and have a person check.
    """
    p = PRESETS[preset_name(preset)]
    out: dict[str, Any] = {"offer": value, "basis": "value", "blend": None, "mode": mode,
                           "ask_under_half_value": False}
    ask = float(asking) if asking and asking > 0 else 0.0
    if ask <= 0 or value <= 0:
        return out
    out["ask_under_half_value"] = ask < 0.5 * value
    if mode == "blend" and p["ask_weight"] > 0:
        w = float(p["ask_weight"])
        blend = math.exp((1.0 - w) * math.log(value) + w * math.log(p["ask_share"] * ask))
        offer = min(max(blend, min(value, p["low_ask_share"] * ask)), p["ceiling"] * value, ask)
        out["blend"] = blend
    else:
        offer = min(value, ask)
    out["offer"] = offer
    if offer >= ask - 1e-9:
        out["basis"] = "asking_price_paid_in_full"
    elif offer > value + 1e-9:
        out["basis"] = "lifted_by_asking_price"
    return out


def acquisition_ceiling(value: float, asking: float | None, preset: str = DEFAULT_PRESET) -> float:
    """The most GreenBay will pay for the item: min(1.20 x value target, asking price)
    (1.10 conservative, 1.30 generous). The one improved offer is held under it."""
    ceiling = PRESETS[preset_name(preset)]["ceiling"] * value
    if asking and asking > 0:
        ceiling = min(ceiling, float(asking))
    return ceiling


# ---------------------------------------------------------------------------
# One item, start to finish
# ---------------------------------------------------------------------------
@dataclass
class PolicyPrice:
    """Everything the policy worked out for one item."""

    breakdown: ValueBreakdown
    value_formula: float            # new x S x age x level x condition
    value_evidence: float           # after the matrix evidence (never below 0.85 x formula)
    value: float                    # after missing-part deductions: "our value"
    matrix: dict[str, Any]
    deduction_share: float
    deduction_amount: float
    offer_cap_only: float           # rounded, every limit applied
    offer_blend: float              # rounded, every limit applied (the shadow figure)
    offer: float                    # the one for *asking_mode*
    asking_mode: str
    asking: dict[str, Any]          # apply_asking_price() for the live mode
    asking_blend: dict[str, Any]    # apply_asking_price() for the blend
    ceiling: float                  # acquisition ceiling, rounded, never below the offer
    new_price_cap: float
    new_price_ceiling_applied: bool
    min_path_floor_applied: bool
    list_price_estimate: float
    notes: list[str] = field(default_factory=list)


def _round_down_to_cap(rounded: float, cap: float, round_step: float | None) -> float:
    """*rounded* unless rounding up carried it over *cap*: then the step below the cap."""
    if cap <= 0 or rounded <= cap:
        return rounded
    step = float(round_step) if round_step else (500.0 if rounded > ROUND_TIER_KES else 100.0)
    return float(math.floor(cap / step + 1e-9) * step)


def finish_offer(raw: float, *, asking: float | None, cap: float, round_step: float | None,
                 kes_scale: float) -> tuple[float, bool]:
    """Safety ceiling, rounding, minimum, and never above the ask. Returns (offer, capped)."""
    capped = cap > 0 and raw > cap
    offer = min(raw, cap) if cap > 0 else raw
    if asking and asking > 0 and offer >= float(asking) - 1e-9:
        # The ask is paid in full, to the shilling: rounding 10,200 down to
        # 10,000 would not be "your price".
        return float(asking), bool(capped)
    lowest = minimum_offer(round_step, kes_scale)
    offer = max(round_offer(offer, round_step), lowest)
    # Rounding up must not lift the figure over the safety ceiling.
    offer = max(_round_down_to_cap(offer, cap, round_step), lowest)
    if asking and asking > 0:
        offer = min(offer, float(asking))
    return float(offer), bool(capped)


def price_item(category: str | None, new_price: float, age_years: float | None, grade: str = "B", *,
               asking: float | None = None, preset: str = DEFAULT_PRESET, tv_preset: str | None = None,
               asking_mode: str = DEFAULT_ASKING_MODE, matrix_price: float | None = None,
               matrix_match: str | None = None, matrix_age: float | None = None,
               matrix_grade: str | None = None, missing_parts: int = 0,
               other_deduction_share: float = 0.0, kes_scale: float = 1.0,
               round_step: float | None = None, new_price_ceiling: float | None = None) -> PolicyPrice:
    """Price one working item with a known new price.

    Who may be shown the figure (verified new price, age, faults, the auto-offer limit)
    is the engine's business, not this function's. *round_step* None means KES rounding.
    """
    pre = preset_name(preset)
    mode = asking_mode if asking_mode in ASKING_MODES else DEFAULT_ASKING_MODE
    b = value_breakdown(category, new_price, age_years, grade, pre, tv_preset=tv_preset, kes_scale=kes_scale)
    notes: list[str] = []
    value_formula = b.value

    value_evidence, matrix = blend_matrix(
        value_formula, matrix_price, matrix_match, k=b.k, item_age=age_years, row_age=matrix_age,
        item_grade=b.grade, row_grade=matrix_grade, preset=pre,
    )
    floor_applied = False
    if value_formula > 0 and value_evidence < MIN_PATH_SHARE * value_formula:
        value_evidence = MIN_PATH_SHARE * value_formula
        floor_applied = True
        notes.append("held at 0.85 x the value target")

    deduction_share = min(missing_parts_share(missing_parts) + max(float(other_deduction_share or 0.0), 0.0),
                          MAX_DEDUCTION_SHARE)
    value = value_evidence * (1.0 - deduction_share)

    live = apply_asking_price(value, asking, preset=pre, mode=mode)
    blend = live if mode == "blend" else apply_asking_price(value, asking, preset=pre, mode="blend")
    cap_only = live if mode == "cap_only" else apply_asking_price(value, asking, preset=pre, mode="cap_only")

    share = new_price_ceiling if new_price_ceiling is not None else new_price_ceiling_share(category)
    cap = max(float(new_price or 0.0), 0.0) * share
    offer_cap_only, capped_a = finish_offer(cap_only["offer"], asking=asking, cap=cap,
                                            round_step=round_step, kes_scale=kes_scale)
    offer_blend, capped_b = finish_offer(blend["offer"], asking=asking, cap=cap,
                                         round_step=round_step, kes_scale=kes_scale)
    offer = offer_blend if mode == "blend" else offer_cap_only
    capped = capped_b if mode == "blend" else capped_a

    ceiling_raw = acquisition_ceiling(value, asking, pre)
    if cap > 0:
        ceiling_raw = min(ceiling_raw, cap)
    # Rounded like an offer, and like an offer never rounded up over the
    # new-price ceiling: the improved offer is held under this figure.
    ceiling = _round_down_to_cap(round_offer(ceiling_raw, round_step), cap, round_step)
    if asking and asking > 0:
        ceiling = min(ceiling, float(asking))
    ceiling = max(ceiling, offer)

    return PolicyPrice(
        breakdown=b, value_formula=value_formula, value_evidence=value_evidence, value=value,
        matrix=matrix, deduction_share=deduction_share, deduction_amount=value_evidence * deduction_share,
        offer_cap_only=offer_cap_only, offer_blend=offer_blend, offer=offer, asking_mode=mode,
        asking=live, asking_blend=blend, ceiling=float(ceiling), new_price_cap=cap,
        new_price_ceiling_applied=capped, min_path_floor_applied=floor_applied,
        list_price_estimate=value_evidence / LIST_PRICE_SHARE, notes=notes,
    )


def greenbay_offer(category, new_price, age_years, grade="B", asking=None, preset=DEFAULT_PRESET,
                   matrix_price=None, matrix_match=None, matrix_age=None, matrix_grade="A",
                   functional_fault=False, missing_accessories=0, new_price_verified=True,
                   asking_mode="blend"):
    """The reference function of the research (pricing_policy_reference.py), on the same
    code the engine runs. Returns a dict with the offer and how it was reached.

    Its default is the research's full asking-price rule ("blend"), which is also
    the live engine's default since 30 Nov 2026.
    """
    p = PRESETS[preset_name(preset)]
    if grade == "D" or functional_fault:
        return {"offer": None, "decision": "review",
                "notes": ["not working or functional fault: priced by a person"]}
    if new_price is None or new_price <= 0:
        if asking:
            return {"offer": None, "decision": "review", "indicative": round_offer(p["ask_share"] * asking),
                    "notes": ["no new price: no instant offer; indicative figure is the asking-price rule only"]}
        return {"offer": None, "decision": "review", "notes": ["no new price and no asking price"]}
    priced = price_item(
        category, new_price, age_years, grade, asking=asking, preset=preset, asking_mode=asking_mode,
        matrix_price=matrix_price, matrix_match=matrix_match, matrix_age=matrix_age,
        matrix_grade=matrix_grade, missing_parts=missing_accessories,
    )
    notes = list(priced.notes)
    if priced.matrix.get("row_price"):
        notes.append(f"matrix row ({matrix_match}) blended at weight {priced.matrix['weight']}")
    if asking and asking > 0:
        notes.append("asking price considered")
        if priced.asking["ask_under_half_value"]:
            notes.append("ask is under half our value: check identification and faults before paying")
    if priced.new_price_ceiling_applied:
        notes.append("capped at the new-price ceiling")
    if not new_price_verified:
        notes.append("new price not verified: route to a person")
    return {"offer": priced.offer, "value_target": round_offer(priced.value),
            "value_low": round_offer(priced.value * 0.80),
            "value_high": round_offer(priced.value * p["ceiling"]),
            "resale_estimate": round_offer(priced.breakdown.list_price_estimate),
            "decision": "offer" if new_price_verified else "review", "notes": notes}


def pay_share_table(preset: str = DEFAULT_PRESET, grade: str = "B") -> dict[str, tuple[float, list[float]]]:
    """Offer as a share of new price by age, at each category's reference new price."""
    rows = {}
    for c in ("refrigerator", "freezer", "tv_monitor", "washing_machine", "cooker_oven", "microwave",
              "water_dispenser"):
        n = PRESETS[preset_name(preset)][c][3]
        rows[c] = (n, [value_target(c, n, a, grade, preset)[0] / n for a in (0.5, 1, 2, 3, 4, 6.5, 10)])
    return rows


# ---------------------------------------------------------------------------
# Combining new-price sources
# ---------------------------------------------------------------------------
# Agreement tokens.
PRICE_NONE = "none"
PRICE_SINGLE = "single_source"
PRICE_AGREE = "agree"                # two within 25%
PRICE_UNCERTAIN = "uncertain"        # two that differ by 25 to 60%
PRICE_CONFLICT = "conflict"          # more than 60% apart: two different variants
PRICE_MEDIAN = "median"              # three or more

# A person looks at these whatever the offer.
PRICE_NEEDS_PERSON = frozenset({PRICE_CONFLICT})


def _geo_mean(values: list[float]) -> float:
    return math.exp(sum(math.log(v) for v in values) / len(values))


def _log_median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    return ordered[mid] if n % 2 else math.sqrt(ordered[mid - 1] * ordered[mid])


def combine_new_prices(candidates: dict[str, float | None] | list[float | None]) -> dict[str, Any]:
    """One new price from every source that answered. Never the lower of two.

    Taking the lower of two unbiased estimates with 15 to 20% noise understates by 8
    to 11% on average, and applied only on disagreement it assumes the outlier is
    always the high one (promotional prices and classified listings quoted as retail
    are low outliers).

      three or more   the median in log terms, dropping anything more than 1.6x from it
      two within 25%  the geometric mean
      two, 25 to 60%  the geometric mean, flagged uncertain (lower confidence; a person
                      looks when the offer is over KES 15,000)
      two, over 60%   almost certainly two different variants: the geometric mean is
                      kept only as an indication and a person decides
      one             that price
    """
    if isinstance(candidates, dict):
        items = [(str(k), v) for k, v in candidates.items()]
    else:
        items = [(f"source_{i + 1}", v) for i, v in enumerate(candidates)]
    used: dict[str, float] = {}
    for name, v in items:
        try:
            f = float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            f = 0.0
        if f > 0 and math.isfinite(f):
            used[name] = f
    dropped: dict[str, float] = {}
    out: dict[str, Any] = {"price": None, "agreement": PRICE_NONE, "how": "none", "used": used,
                           "dropped": dropped, "spread": None}
    if not used:
        return out
    if len(used) >= 3:
        median = _log_median(list(used.values()))
        for name, v in list(used.items()):
            if max(v, median) / min(v, median) > OUTLIER_FROM_MEDIAN:
                dropped[name] = used.pop(name)
    values = list(used.values())
    if len(values) >= 3:
        out.update({"price": round(_log_median(values), 2), "agreement": PRICE_MEDIAN,
                    "how": f"median of {len(values)} sources", "spread": round(max(values) / min(values), 3)})
        return out
    if len(values) == 1:
        how = f"{next(iter(used))} only" + (" (outliers dropped)" if dropped else "")
        out.update({"price": values[0], "agreement": PRICE_SINGLE, "how": how})
        return out
    spread = max(values) / min(values)
    names = "+".join(used)
    price = round(_geo_mean(values), 2)
    if spread <= AGREE_WITHIN:
        agreement, how = PRICE_AGREE, f"{names} agree"
    elif spread <= VARIANT_MIXUP_BEYOND:
        agreement, how = PRICE_UNCERTAIN, f"{names} differ by 25 to 60% -> geometric mean, flagged"
    else:
        agreement, how = PRICE_CONFLICT, f"{names} conflict (over 60% apart) -> a person decides"
    out.update({"price": price, "agreement": agreement, "how": how, "spread": round(spread, 3)})
    return out
