"""
Deterministic offer engine for GreenBay trade-in valuations (v7).

This module contains PURE COMPUTATION: no LLM calls, no network calls.
All data gathering (comparables, image scores, risk scores, reference data)
must happen before calling ``compute_valuation()``.

Every intermediate value is returned in the ``ValuationResult`` so it can
be stored for full auditability.

v7 (Nov 2026) prices from the value policy in ``engine/value_policy.py``,
which carries the numbers and the evidence for each:

    value target = new price x share of new x age factor x price level x condition
    offer        = value target, taken with the asking price, capped, rounded

  - one approved constant (0.72 of the expected list price) in place of the
    learned acquisition ratios, which no longer touch an offer
  - every brand multiplier is 1.00
  - a pricing-matrix row is a BUY price: weak evidence on a model match, never a base
  - the stock sheet (a frozen copy from 23 May 2026) is never a base value
  - condition 1.10 / 1.00 / 0.80 applied once; age is charged by the curve only
  - no shilling deductions for cosmetic wear, 5% per missing part (at most 10%),
    a functional fault goes to a person
  - no image-quality multiplier, no closed-deal floor or ceiling, no 60%
    new-price floor, no margin backstop
  - the engine shows a figure on its own only when the new price is verified
    (one source up to KES 60,000 new, two agreeing sources above that), the
    item is 5 years old or younger, there is no functional fault and the
    offer is at or under the auto-offer limit; everything else is "review"

7.2.1 (3 Dec 2026, owner's decisions from the WhatsApp group analysis):
  - dents, rust or stains, from the seller or seen in the photos at medium or
    high severity, go to a person; the guide figure is priced at grade C
  - grade N, "new, never used", at 1.25 x the standard figure, capped at 75%
    of new; an unused item over 2 years old goes to a person
"""

from __future__ import annotations

# Bump by hand whenever pricing behaviour changes. The outcome ledger stamps
# every evaluation with it (services/outcome_service.engine_version), so
# outcomes can be compared engine by engine.
ENGINE_VERSION = "7.2.1-2026-12-03"

from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from greenbay_ai_evaluator.engine import pricing_settings
from greenbay_ai_evaluator.engine import value_policy as vp
from greenbay_ai_evaluator.engine.pricing_settings import PricingSettings


# ---------------------------------------------------------------------------
# LEGACY depreciation curve and condition factors. Offers no longer use them:
# the value policy has its own age curve per category (this one was too steep
# for fridges) and its own condition multipliers. They are kept only because
# the dashboard's ratio calibrator (reference_data_service.
# compute_calibrated_ratios) is defined against them.
# Tuples of (age_years_midpoint, remaining_value_fraction).
# ---------------------------------------------------------------------------
_DEPRECIATION_CURVE: list[tuple[float, float]] = [
    (0.0, 1.00),
    (0.5, 0.85),   # 0–12 months midpoint
    (1.5, 0.72),   # 1–2 years midpoint
    (2.5, 0.60),   # 2–3 years
    (3.5, 0.50),   # 3–4 years
    (4.5, 0.42),   # 4–5 years
    (7.5, 0.35),   # 5–10 years midpoint
    (12.0, 0.22),  # 10+ years
]

# Category-specific depreciation modifiers (multiplied onto the curve value)
_CATEGORY_DEPRECIATION_MODIFIERS: dict[str, float] = {
    "tv": 1.10,
    "tv_monitor": 1.10,
    "refrigerator": 1.00,
    "fridge": 1.00,
    "freezer": 1.00,
    "chiller": 1.00,
    "washing_machine": 0.97,
    "washer": 0.97,
    "cooker": 0.95,
    "cooker_oven": 0.95,
    "microwave": 0.90,
}

# LEGACY condition multipliers (see the note above). The live ones are
# value_policy's 1.25 / 1.10 / 1.00 / 0.80. These know A to C only, so grade
# N (new, never used, Dec 2026) is read here as A: it reaches the calibrator
# from the tracker sheet's Condition column.
CONDITION_FACTORS: dict[str, float] = {
    "N": 1.00,
    "A": 1.00,
    "B": 0.85,
    "C": 0.70,
}

# Hard consistency ceiling: a used trade-in offer may never approach the price
# of a brand-new unit. Kept as a safety net (it catches both an offer that is
# too high and a sourced new price that is too low): 0.70 for fridges,
# freezers, TVs and washers, 0.60 for cookers, 0.50 for microwaves and
# dispensers, 0.45 for anything else. Staff paid over 0.70 of new on 3 of 57
# purchases. The table itself lives with the rest of the policy.
DEFAULT_MAX_TRADEIN_TO_NEW: float = vp.DEFAULT_NEW_PRICE_CEILING
MAX_TRADEIN_TO_NEW: dict[str, float] = vp.NEW_PRICE_CEILING


def _max_tradein_to_new(category: str) -> float:
    """Resolve the max offer-to-new ratio for a category (separator-insensitive)."""
    return vp.new_price_ceiling_share(category)


def select_new_price_estimate(
    gemini_new: float,
    matrix_new: float,
    reconciled: float,
    frontend_new: float,
    last_resort: float = 0.0,
) -> tuple[float, str]:
    """Choose the "New Price (Estimate)" from the available signals.

    Priority: Gemini grounded launch price -> pricing-matrix new price ->
    reconciled blend -> frontend guess. BUT Gemini grounding can occasionally
    return the wrong variant/bundle (e.g. a premium washer-dryer priced at
    136,999 for a plain 8kg washer). When the curated matrix also has a new
    price and Gemini deviates by more than 2x in either direction, the matrix
    wins — its rows are size/spec-specific and human-curated.

    Returns (price, source_label). Pure function so it is unit-testable.
    """
    def _pos(v) -> float:
        try:
            return float(v) if v and float(v) > 0 else 0.0
        except (TypeError, ValueError):
            return 0.0

    g, m, r, f = _pos(gemini_new), _pos(matrix_new), _pos(reconciled), _pos(frontend_new)
    if g and m and (g > m * 2.0 or g < m * 0.5):
        return m, "matrix (gemini outlier rejected)"
    if g:
        return g, "gemini"
    if m:
        return m, "matrix"
    if r:
        return r, "reconciled"
    if f:
        return f, "frontend"
    return _pos(last_resort), "last_resort"


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------
@dataclass
class PricingPolicyData:
    """Flat representation of a PricingPolicy row (no ORM dependency)."""

    category: str
    margin_pct: float
    max_offer_pct: float
    walkaway_pct: float
    depreciation_year1: float = 0.25
    depreciation_year2_3: float = 0.15
    depreciation_year4_5: float = 0.10
    depreciation_year6_plus: float = 0.07
    round_step_pct: float = 0.05
    max_negotiation_rounds: int = 3
    brand_premium_json: dict[str, float] = field(default_factory=dict)
    condition_multiplier_json: dict[str, float] = field(default_factory=dict)


@dataclass
class Comparable:
    """A single market comparable."""

    resale_price: float
    weight: float = 1.0


@dataclass
class ValuationResult:
    """Full output of ``compute_valuation()`` — every field is auditable."""

    # Core outputs
    estimated_resale_value: float
    acquisition_ceiling: float
    opening_offer: float
    walkaway_limit: float
    confidence_score: float
    decision: str  # accept | negotiate | decline | review
    decision_reason: str

    # Intermediates
    base_value: float
    base_value_source: str
    brand_adjusted_value: float
    condition_adjusted_value: float
    defect_deduction_total: float
    defect_details: list[dict[str, Any]]
    image_quality_penalty_applied: bool
    risk_adjustment_applied: bool

    # Pass-through inputs for snapshot
    condition_grade: str
    risk_score: float

    # Multi-source price verification
    price_verification: dict[str, Any] = field(default_factory=dict)

    # Pricing justification trace (human-readable breakdown)
    pricing_justification: str = ""

    # Guardrail info
    floor_applied: bool = False
    ceiling_applied: bool = False
    guardrail_note: str = ""
    new_price_ceiling_applied: bool = False
    new_price_floor_applied: bool = False

    # For the outcome ledger snapshot (v6.5). Record-keeping only: nothing
    # reads these to price or to decide.
    acquisition_ratio: float = 0.0
    new_price_anchor: float = 0.0          # what the new-price ceiling was measured against
    new_price_anchor_verified: bool = False
    guardrails_fired: list[str] = field(default_factory=list)  # in the order they fired

    # Value policy (v7). Added beside the fields above; nothing was renamed.
    value_target: float = 0.0              # new price x share x age x level x condition
    policy_value: float = 0.0              # after matrix evidence and missing-part deductions
    indicative_offer: float = 0.0          # the figure staff see when a person decides
    instant_offer: bool = False            # True when the engine may show the figure itself
    review_reasons: list[str] = field(default_factory=list)  # why a person decides
    pricing_preset: str = ""               # PRICING_PRESET in force
    pricing_tv_preset: str = ""            # PRICING_TV_PRESET in force ("" = same preset)
    asking_price_mode: str = ""            # ASKING_PRICE_MODE in force
    offer_cap_only: float = 0.0            # the asking price used only as a cap
    offer_asking_blend: float = 0.0        # the research's full asking-price rule (live by default)
    auto_offer_limit: float = 0.0          # in the evaluation's currency
    evidence_score: float = 0.0            # the evidence count, before the policy gate
    new_price_agreement: str = ""          # how the new-price sources agreed
    functional_faults: list[str] = field(default_factory=list)
    policy_breakdown: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Depreciation helper (v6 — linear interpolation)
# ---------------------------------------------------------------------------
def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def depreciation_factor(age_years: float, category: str = "") -> float:
    """Return remaining-value fraction after *age_years* of use.

    Uses linear interpolation between band midpoints from the pricing matrix,
    then applies a category-specific modifier. Result clamped to [0.15, 0.90].
    """
    if age_years <= 0:
        return min(0.90, 1.00)

    curve = _DEPRECIATION_CURVE

    # Interpolate
    if age_years <= curve[0][0]:
        base = curve[0][1]
    elif age_years >= curve[-1][0]:
        base = curve[-1][1]
    else:
        for i in range(len(curve) - 1):
            x0, y0 = curve[i]
            x1, y1 = curve[i + 1]
            if x0 <= age_years <= x1:
                t = (age_years - x0) / (x1 - x0) if (x1 - x0) > 0 else 0
                base = y0 + t * (y1 - y0)
                break
        else:
            base = curve[-1][1]

    cat_key = category.lower().strip() if category else ""
    modifier = _CATEGORY_DEPRECIATION_MODIFIERS.get(cat_key, 1.00)
    result = base * modifier

    return max(0.15, min(0.90, result))


# ---------------------------------------------------------------------------
# Condition factor helper
# ---------------------------------------------------------------------------
def condition_factor(grade: str) -> float | None:
    """Return the condition multiplier for a grade, or None for Grade D (route to human)."""
    g = grade.upper().strip() if grade else "C"
    if g == "D":
        return None
    return CONDITION_FACTORS.get(g, 0.70)


# ---------------------------------------------------------------------------
# Confidence score helper (v6 — matrix + sales-stock aware)
# ---------------------------------------------------------------------------
# The price sources reconcile_retail_price can count: internet lookup, frontend,
# historical sheet, expert feedback, database comparables, marketplace, Shopify.
PRICE_VERIFICATION_SOURCE_COUNT = 7
# Outages beyond this many are ignored by the scaling. With more than three of
# seven sources down the evaluation is simply short of evidence, and the
# scaling must not grow with the size of the outage (uncapped, six down would
# add 18 points). The evaluate route can report two today.
MAX_RENORMALISED_OUTAGES = 3
_VERIFICATION_TIERS = (4, 3, 2, 1)  # sources needed for 30 / 25 / 20 / 12 points


def _verification_tier_thresholds(unavailable: int = 0) -> tuple[int, int, int, int]:
    """Source counts needed for the 30/25/20/12-point verification tiers.

    With no outage these are the fixed 4/3/2/1. With *unavailable* sources
    down they shrink in proportion to the sources that could answer, rounded
    UP (so a partial source never earns a tier) and never below 1. One source
    down of seven changes nothing (4*6/7 = 3.43 -> 4); it takes two down for
    three answers to earn the top tier. The count is clamped to
    MAX_RENORMALISED_OUTAGES, which keeps the gain at 5 points or less.
    Deliberately mild: fewer answers is less evidence, and an outage must not
    manufacture confidence.
    """
    import math

    down = max(0, min(int(unavailable or 0), MAX_RENORMALISED_OUTAGES))
    if down == 0:
        return _VERIFICATION_TIERS
    share = (PRICE_VERIFICATION_SOURCE_COUNT - down) / PRICE_VERIFICATION_SOURCE_COUNT
    return tuple(max(1, math.ceil(t * share - 1e-9)) for t in _VERIFICATION_TIERS)  # type: ignore[return-value]


def _compute_confidence(
    comparables_count: int,
    image_quality_score: float,
    has_seller_asking: bool,
    has_age: bool,
    has_brand: bool,
    price_verification_sources: int = 0,
    has_model: bool = False,
    has_vision_analysis: bool = False,
    has_historical_data: bool = False,
    has_matrix_match: bool = False,
    has_sales_stock_match: bool = False,
    unavailable_verification_sources: int = 0,
    renormalise_unavailable_sources: bool = False,
) -> float:
    """Deterministic confidence score in [0, 100].

    Hard caps based on available evidence (v6):
      - No historical/matrix data + no market lookup       = MAX 35%
      - Only internet retail price (no comparables)        = MAX 50%
      - Matrix match OR 1-2 comparables                    = MAX 70%
      - Matrix match + 3+ comparables                      = MAX 85%
      - Matrix + comparables + sales-stock match           = up to 97%

    Source outages (Sep 2026). *unavailable_verification_sources* is how many
    of the PRICE_VERIFICATION_SOURCE_COUNT price sources were DOWN for this
    evaluation (infrastructure failure, not "no data found"). It is ignored
    unless *renormalise_unavailable_sources* is True (setting
    CONFIDENCE_RENORMALISE_UNAVAILABLE_SOURCES, default False = score exactly
    as before). When on, the price-verification tiers below are scaled to the
    sources that could answer; a dead source is never counted as evidence, the
    other blocks are untouched and every hard cap still applies, so the most
    this can add is 5 points.
    """
    score = 0.0

    # Data completeness (max 20 pts)
    if has_brand:
        score += 5.0
    if has_age:
        score += 5.0
    if has_seller_asking:
        score += 3.0
    if has_model:
        score += 4.0
    if has_vision_analysis:
        score += 3.0

    # Image quality (max 10 pts)
    score += (image_quality_score / 100.0) * 10.0

    # Historical / comparable evidence (max 35 pts)
    if has_sales_stock_match:
        score += 35.0
    elif comparables_count >= 5:
        score += 35.0
    elif comparables_count >= 3:
        score += 25.0
    elif has_matrix_match:
        score += 20.0
    elif comparables_count >= 1:
        score += 15.0
    elif has_historical_data:
        score += 10.0

    # Price verification from market sources (max 30 pts)
    t4, t3, t2, t1 = _verification_tier_thresholds(
        unavailable_verification_sources if renormalise_unavailable_sources else 0
    )
    if price_verification_sources >= t4:
        score += 30.0
    elif price_verification_sources >= t3:
        score += 25.0
    elif price_verification_sources >= t2:
        score += 20.0
    elif price_verification_sources >= t1:
        score += 12.0

    # Hard caps based on evidence quality
    if has_sales_stock_match and has_matrix_match and comparables_count >= 1:
        score = min(score, 97.0)
    elif has_matrix_match and comparables_count >= 3:
        score = min(score, 85.0)
    elif has_matrix_match or (1 <= comparables_count <= 2):
        score = min(score, 70.0)
    elif comparables_count == 0 and not has_matrix_match and price_verification_sources >= 1 and not has_historical_data:
        score = min(score, 50.0)
    elif comparables_count == 0 and not has_matrix_match and price_verification_sources == 0 and not has_historical_data:
        score = min(score, 35.0)

    return min(97.0, round(score, 1))


# ---------------------------------------------------------------------------
# Round price to nearest step (multi-currency)
# ---------------------------------------------------------------------------
def _round_price(value: float, round_step: int = 500) -> float:
    """Round a price to the nearest *round_step*, halves up (Python's round()
    sends 2,250 to 2,000 and 2,750 to 3,000, which surprised everyone)."""
    if value <= 0:
        return 0.0
    return vp.round_half_up(value, round_step)


def _round_kes_500(value: float) -> float:
    """Backward-compatible alias."""
    return _round_price(value, 500)


# ---------------------------------------------------------------------------
# Multi-source price reconciliation (60% human intelligence / 40% AI market)
# ---------------------------------------------------------------------------
def _tier_weighted_average(entries: list[tuple[float, float]]) -> float | None:
    if not entries:
        return None
    tw = sum(w for _, w in entries)
    if tw <= 0:
        return None
    return sum(p * w for p, w in entries) / tw


def reconcile_retail_price(
    *,
    frontend_price: float,
    internet_price: float | None = None,
    marketplace_avg: float | None = None,
    shopify_avg: float | None = None,
    expert_avg: float | None = None,
    historical_avg: float | None = None,
    comparables_avg: float | None = None,
    frontend_source: str = "",
) -> dict[str, Any]:
    """Reconcile retail price from multiple independent signals.

    *frontend_source* lets the caller flag that the frontend price is merely a
    hardcoded category-default estimate (e.g. "category_default"). When it is,
    that price is NOT counted as a real verification source — so a fabricated
    guess can never masquerade as a verified market price, and confidence does
    not get inflated by it.

    CRITICAL CONTRACT (Jul 2026 rewrite): ``reconciled_price`` is the NEW-retail
    price. Only genuine new-price signals may enter the blend:
      - internet_lookup (Gemini/Sonar grounded launch price)
      - frontend, when it is a real user/db-sourced retail price

    Trade-in-level signals — historical closed-deal prices, expert trade-in
    feedback, past resale comparables — are recorded for transparency and still
    count toward corroboration (num_real_sources), but are EXCLUDED from the
    blend. Mixing them in was the root cause of systematic under-pricing: a
    team trade-in price (~50% of new) dragged the "new price" down to trade-in
    level, the genuine Gemini new price was then discarded as a >2x "outlier",
    and the trade-in-to-new ceiling squashed the offer to ~25% of fair value
    (e.g. Roch RCF-300-G offered at 5,000 vs a 38,000 new price). Trade-in
    history keeps its proper channel: the historical floor/ceiling guardrail
    (STEP 11) anchored on ``historical_team_avg``.
    """
    sources: list[dict[str, Any]] = []
    # "google_lens"/"vision_estimate" are a vision model's guess at retail read
    # off a photo, not a retail listing. Counting them as verified armed the
    # 11c floor against the curated matrix and pinned confidence to 75, which
    # routed the evaluation to human review.
    _frontend_is_estimate = frontend_source.lower().strip() in (
        "category_default", "whatsapp_category_estimate", "default", "",
        "google_lens", "vision_estimate", "vision", "ai_estimate",
    )

    # Trade-in / resale-level intel: listed + counted for corroboration, never
    # blended into the NEW price.
    tradein_specs: list[tuple[str, float | None, float, str]] = [
        ("historical_sheet", historical_avg, 8.0,
         "closed-deal trade-in price, not a new-price signal"),
        ("expert_feedback", expert_avg, 7.0,
         "expert trade-in feedback, not a new-price signal"),
        ("database_comparables", comparables_avg, 5.0,
         "past resale comparables, not a new-price signal"),
        ("marketplace_jiji_jumia", marketplace_avg, 2.5,
         "used-listing price, not a new-price signal"),
        ("shopify_inventory", shopify_avg, 2.0,
         "refurbished inventory price, not a new-price signal"),
    ]
    tradein_entries: list[tuple[float, float]] = []
    for key, price, w, reason in tradein_specs:
        if price is not None and price > 0:
            tradein_entries.append((price, w))
            sources.append({
                "source": key, "price": price, "weight": w,
                "tier": "tradein_intelligence",
                "excluded_from_blend": True,
                "exclusion_reason": reason,
            })

    # Genuine NEW-price signals — the only inputs to the blend.
    new_specs: list[tuple[str, float | None, float]] = [
        ("internet_lookup", internet_price, 3.0),
        ("frontend", frontend_price if frontend_price > 0 else None, 1.0),
    ]
    new_entries: list[tuple[float, float]] = []
    for key, price, w in new_specs:
        if price is not None and price > 0:
            is_estimate = key == "frontend" and _frontend_is_estimate
            if not is_estimate:
                new_entries.append((price, w))
            src_entry = {
                "source": key, "price": price, "weight": w,
                "tier": "new_price_signal",
            }
            if is_estimate:
                src_entry["is_estimate"] = True
                src_entry["excluded_from_blend"] = True
            sources.append(src_entry)

    tradein_avg = _tier_weighted_average(tradein_entries)
    new_avg = _tier_weighted_average(new_entries)

    if new_avg is not None:
        reconciled = new_avg
    else:
        # No genuine new-price signal: fall back to the frontend estimate so
        # downstream always has *something*, but new_price_verified stays False.
        reconciled = frontend_price if frontend_price > 0 else 0.0

    num_sources = len(sources)
    # Real sources exclude the frontend category-default estimate. Trade-in
    # intel still corroborates that the item/valuation is grounded in data.
    num_real_sources = sum(1 for s in sources if not s.get("is_estimate"))
    # Verified only when a genuine NEW-price signal drove the blend.
    new_price_verified = new_avg is not None

    return {
        "reconciled_price": _round_kes_500(reconciled),
        "sources": sources,
        "num_sources": num_sources,
        "num_real_sources": num_real_sources,
        "new_price_verified": new_price_verified,
        # Canonical names post-rewrite; the legacy keys are kept as aliases so
        # anything reading the raw dict keeps working, but note their meaning:
        # "human_intelligence_avg" is the TRADE-IN-level average (excluded from
        # the blend) and "ai_market_research_avg" is the NEW-price signal avg.
        "tradein_intelligence_avg": round(tradein_avg, 2) if tradein_avg is not None else None,
        "new_price_signal_avg": round(new_avg, 2) if new_avg is not None else None,
        "human_intelligence_avg": round(tradein_avg, 2) if tradein_avg is not None else None,
        "ai_market_research_avg": round(new_avg, 2) if new_avg is not None else None,
        "confidence": min(100.0, num_real_sources * 20.0 + 10.0),
        "frontend_price": frontend_price,
    }


# ---------------------------------------------------------------------------
# Main entry point (v7 value policy)
# ---------------------------------------------------------------------------
_GRADE_WORDS: dict[str, str] = vp.GRADE_WORDS

# Confidence the wizard and the outcome ledger read as "the engine priced this
# on its own" (frontend showResults and outcome_service both test >= 80).
AUTO_OFFER_CONFIDENCE: float = 80.0
# A person confirms: the score is held under the gate, as every forced review was.
REVIEW_CONFIDENCE_CAP: float = 75.0
# The wizard's category guess is not a price for this item.
GUESS_CONFIDENCE_CAP: float = 60.0
# Photos scoring under this are too poor to judge condition from. There is no
# price penalty for poor photos any more: less information widens the range, it
# does not lower the price, so the evaluation goes to a person.
POOR_PHOTO_SCORE: float = 50.0


def _fnum(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def compute_valuation(
    *,
    category: str,
    brand: str,
    model: str,
    age_years: float,
    condition_grade: str,
    condition_score: float,
    defects: list[dict[str, Any]],
    seller_asking_price: float | None,
    image_quality_score: float,
    risk_score: float,
    comparables: list[Comparable],
    pricing_policy: PricingPolicyData,
    retail_price: float,
    price_verification: dict[str, Any] | None = None,
    # Same-model closed-deal average. Recorded as evidence in the trace and the
    # confidence score; it no longer floors or caps the offer.
    historical_team_avg: float | None = None,
    # A pricing-matrix row for this item (reference_source == "matrix") or the
    # stock sheet's list price for this model ("sales_stock_exact"). Neither is
    # a base value any more: see reference_match_type and stock_list_price.
    reference_resale_value: float | None = None,
    reference_source: str = "",
    # The age (years) and grade the matrix row itself is priced at, when the
    # sheet states them. The row is a buy price for that age and grade, so only
    # the DIFFERENCE between the row and the customer's item is applied.
    reference_age_years: float | None = None,
    reference_grade: str | None = None,
    # True when retail_price is the wizard's per-category guess and not a
    # price anyone looked up or typed for this item.
    retail_price_is_guess: bool = False,
    has_matrix_match: bool = False,
    has_sales_stock_match: bool = False,
    round_step: int = 500,
    # Sep 2026: price sources that were DOWN (infrastructure failure) while this
    # evaluation ran, e.g. ["internet_lookup"]. Always named in the trace and
    # the review reason so an outage is never silent; they change the score
    # only when renormalise_unavailable_sources is True (default False).
    unavailable_sources: list[str] | None = None,
    renormalise_unavailable_sources: bool = False,
    # Local currency units per KES (1.0 for Kenya, which leaves every Kenyan
    # price unchanged). Every KES constant of the policy is converted with it:
    # the reference prices of the price-level factor, the minimum offer, the
    # auto-offer limit. The name is from when it only scaled defect deductions.
    defect_scale: float = 1.0,
    currency: str = "KES",
    # Nov 2026 value policy.
    # How the matrix row matched: "model" (weak evidence, blended at a quarter
    # weight) or "brand_size" (confidence only). Anything else: confidence only.
    reference_match_type: str = "",
    # The list price of this exact model in the stock sheet, when known. Used
    # only to raise an alert when the offer is above 80% of it.
    stock_list_price: float | None = None,
    # Reasons found before the engine ran for which a person must look (for
    # example the photos showing a grade two below the seller's).
    person_reasons: list[str] | None = None,
    # PRICING_PRESET, PRICING_TV_PRESET, ASKING_PRICE_MODE and
    # AUTO_OFFER_MAX_KES. None reads them now, all four together.
    settings: PricingSettings | None = None,
    # Dec 2026. The seller's answer to "Any dents, rust or stains?". Entries in
    # *defects* that report them (a Dents or Rust chip, a typed note, the
    # photos at medium or high severity) count as well.
    visible_wear: bool = False,
    # The grade the seller chose, before the photos were compared with it.
    # None means *condition_grade* is the seller's. Read for grade N only:
    # an unused item over 2 years old goes to a person whatever the photos say.
    seller_grade: str | None = None,
) -> ValuationResult:
    """Deterministic valuation (v7): the value policy of engine/value_policy.py.

        value target = new price x share of new for the category x age factor
                       x price-level factor x condition
        offer        = value target, taken with the asking price, capped, rounded

    One formula path. A pricing-matrix row for the same model is weak evidence
    (a quarter weight, held within 25% of the value target); the stock sheet,
    closed-deal history, brand and photo quality no longer move the price.

    The engine shows the figure on its own only when the new price is verified,
    the item is 5 years old or younger, no functional fault and no dents, rust
    or stains are reported, and the offer is at or under the auto-offer limit.
    Everything else comes back as decision "review" with the figure attached
    as an indication for staff.
    """
    cfg = settings or pricing_settings.current()
    preset = vp.preset_name(cfg.preset)
    scale = defect_scale if defect_scale and defect_scale > 0 else 1.0
    cur = (currency or "KES").strip() or "KES"
    # Kenya rounds 500 from 5,000 upward and 100 below; another market keeps
    # its own configured step.
    policy_step: float | None = None if cur == "KES" else float(round_step or 0) or None
    guardrails_fired: list[str] = []  # outcome ledger snapshot; never read here
    reasons: list[str] = []           # why a person must decide, in plain words
    pv = price_verification or {}
    brand_key = brand.strip() if brand else ""
    grade_upper = condition_grade.upper().strip() if condition_grade else "C"
    if grade_upper not in vp.GRADES:
        grade_upper = "C"
    seller_upper = str(seller_grade or "").upper().strip() or grade_upper
    age = max(_fnum(age_years), 0.0)
    asking = _fnum(seller_asking_price) if seller_asking_price else 0.0

    def money(v: float) -> str:
        return f"KES {v:,.0f}"

    # -- STEP 1: the new price, and whether anyone verified it ---------------
    internet_new = 0.0
    for s in (pv.get("sources") or []):
        if s.get("source") == "internet_lookup" and not s.get("discarded"):
            internet_new = max(internet_new, _fnum(s.get("price")))
    reconciled = _fnum(pv.get("reconciled_price"))
    new_price = reconciled if reconciled > 0 else (internet_new if internet_new > 0 else _fnum(retail_price))
    # Verified only when a genuine new-price signal exists. The reconciled value
    # can be the wizard's category guess carried through, which is not one.
    anchor_verified = bool(pv) and (internet_new > 0 or bool(pv.get("new_price_verified")))
    agreement = str(pv.get("new_price_agreement") or "").strip().lower()

    # -- STEP 2: defects -----------------------------------------------------
    # Cosmetic wear is what grade B or C already means: no deduction. A missing
    # part costs 5% (at most 10%). A functional fault is never priced here.
    defect_details: list[dict[str, Any]] = []
    missing_parts = 0
    faults: list[str] = []
    # Dents, rust or stains (Dec 2026): never priced on the engine's own. The
    # seller's word is enough; the photos count at medium or high severity.
    wear_by_seller = bool(visible_wear)
    wear_in_photos: list[str] = []
    for defect in defects or []:
        defect_type = str(defect.get("type", "unknown")).lower().replace(" ", "_")
        kind = vp.classify_defect(defect)
        if kind == vp.MISSING_PART:
            missing_parts += 1
        elif kind == vp.FUNCTIONAL_FAULT:
            label = str(defect.get("description") or defect_type).strip()[:80] or defect_type
            if label not in faults:
                faults.append(label)
        if vp.reports_visible_wear(defect):
            if str(defect.get("source") or "").lower() == "vision":
                seen = str(defect.get("description") or defect_type).strip()[:80] or defect_type
                seen = seen[:1].lower() + seen[1:]
                if seen not in wear_in_photos:
                    wear_in_photos.append(seen)
            else:
                wear_by_seller = True
        defect_details.append({
            "type": defect_type, "class": kind,
            "source": str(defect.get("source") or "seller"),
            "deduction_share": 0.0, "deduction": 0.0,
        })
    wear_found = wear_by_seller or bool(wear_in_photos)
    wear_told = " and ".join(
        (["the seller reports dents, rust or stains"] if wear_by_seller else [])
        + (["the photos show " + "; ".join(wear_in_photos[:2])] if wear_in_photos else [])
    )
    grade_before_wear = grade_upper
    if wear_found and grade_upper in ("N", "A", "B"):
        # Staff see the guide figure at the visible-wear multiplier.
        grade_upper = "C"

    # -- STEP 3: the policy --------------------------------------------------
    matrix_price = None
    matrix_kind = ""
    if reference_resale_value and reference_resale_value > 0 and reference_source == "matrix":
        matrix_price = float(reference_resale_value)
        matrix_kind = (reference_match_type or "").strip().lower()
    list_price_known = _fnum(stock_list_price)
    if list_price_known <= 0 and reference_source == "sales_stock_exact":
        list_price_known = _fnum(reference_resale_value)

    priced = vp.price_item(
        category, new_price, age, grade_upper,
        asking=asking or None, preset=preset, tv_preset=cfg.tv_preset or None,
        asking_mode=cfg.asking_price_mode,
        matrix_price=matrix_price, matrix_match=matrix_kind,
        matrix_age=reference_age_years, matrix_grade=reference_grade,
        missing_parts=missing_parts, kes_scale=scale, round_step=policy_step,
    )
    b = priced.breakdown
    per_part = priced.value_evidence * vp.MISSING_PART_SHARE
    left = priced.deduction_amount
    for d in defect_details:
        if d["class"] == vp.MISSING_PART and left > 0:
            amount = min(per_part, left)
            d["deduction_share"] = round(amount / priced.value_evidence, 4) if priced.value_evidence else 0.0
            d["deduction"] = round(amount, 2)
            left -= amount

    base_value = priced.value_formula
    base_value_source = "new_price_formula" if anchor_verified else "formula_unverified_price"
    if priced.matrix.get("used"):
        base_value_source = "formula+matrix_model"
        guardrails_fired.append("matrix_evidence")
    if priced.min_path_floor_applied:
        guardrails_fired.append("min_path_floor")
    opening_offer = priced.offer
    acquisition_ceiling = priced.ceiling
    if new_price <= 0:
        # No new price of any kind: there is no value to compute. The only
        # indication staff get is the asking-price rule (77% of the ask).
        base_value_source = "asking_rule_only"
        opening_offer = (
            min(vp.round_offer(vp.PRESETS[preset]["ask_share"] * asking, policy_step), asking)
            if asking else 0.0
        )
        acquisition_ceiling = opening_offer
    estimated_resale_value = vp.round_offer(priced.list_price_estimate, policy_step)
    new_price_ceiling_applied = priced.new_price_ceiling_applied
    if new_price_ceiling_applied:
        guardrails_fired.append("new_price_ceiling")
    if asking and opening_offer >= asking - 1e-6 and priced.value > asking:
        guardrails_fired.append("asking_cap")
    if asking and priced.asking.get("basis") == "lifted_by_asking_price":
        guardrails_fired.append("asking_lift")

    # -- STEP 4: the trace staff read ----------------------------------------
    t: list[str] = []
    t.append(f"HOW THIS PRICE WAS WORKED OUT (value policy, {preset} level)")
    t.append("=" * 50)
    t.append(
        f"Item: {brand} {model} {category}, {age:.1f} years old, "
        f"grade {grade_upper} ({_GRADE_WORDS.get(grade_upper, '')})"
    )
    t.append("")
    if anchor_verified:
        how = {
            vp.PRICE_AGREE: "verified, two sources agree",
            vp.PRICE_MEDIAN: "verified, the middle of three or more sources",
            vp.PRICE_UNCERTAIN: "two sources differ by 25 to 60%, the figure is their geometric mean",
            vp.PRICE_CONFLICT: "two sources are more than 60% apart, probably two different variants",
        }.get(agreement, "verified from a live market source")
    elif retail_price_is_guess:
        how = "NOT VERIFIED, this is the wizard's guess for the category, not a price for this item"
    else:
        how = "NOT VERIFIED, no live market source returned a price"
    t.append(f"1. New price: {money(new_price)} ({how}).")
    t.append(
        f"2. Share of new: {b.S:.0%}. That is what GreenBay pays for a six-month-old "
        f"{b.category.replace('_', ' ')} in standard condition whose new price is "
        f"{money(b.reference_price)}."
    )
    t.append(
        f"3. Age {b.age_years:.1f} years: x {b.age_factor:.2f} (no loss in the first six months, then "
        f"{b.k:.0%} a year to year 3, then {b.k_old:.0%} a year)."
    )
    if b.new_price > 0 and b.reference_price > 0:
        t.append(
            f"4. Price level: x {b.level_factor:.2f} (a dearer item is paid a smaller share of new; "
            f"this one costs {b.new_price / b.reference_price:.2f} times the reference price)."
        )
    gm = vp.PRESETS[preset]["grade"]
    t.append(
        f"5. Condition grade {grade_upper}: x {b.condition:.2f} "
        f"(new and never used {gm['N']:.2f}, like new {gm['A']:.2f}, used and working {gm['B']:.2f}, "
        f"visible wear {gm['C']:.2f}). Brand: no adjustment."
    )
    if seller_upper == "N" and grade_before_wear == "A":
        t.append("   The seller says new and never used. The photos show signs of use, so it is priced as like new.")
    if wear_found:
        t.append(
            f"   Visible wear: {wear_told}. "
            + (f"Priced at grade C, not {grade_before_wear}, for the guide figure. "
               if grade_before_wear != grade_upper else "")
            + "A person decides."
        )
    cap_note = (
        f" Held at {b.grade_cap:.0%} of new, the most paid for grade {b.grade}." if b.grade_cap_applied else ""
    )
    t.append(
        f"   Value target: {money(b.new_price)} x {b.S:.2f} x {b.age_factor:.2f} x {b.level_factor:.2f} "
        f"x {b.condition:.2f} = {money(priced.value_formula)} ({b.share:.0%} of new).{cap_note}"
    )
    m = priced.matrix
    if m.get("used"):
        t.append(
            f"6. Pricing matrix: a row for this model, {money(m['row_price'])} (a past buy price"
            + (f" at {reference_age_years:.1f} years" if reference_age_years is not None else "")
            + (f", grade {reference_grade}" if reference_grade else "")
            + f"). Moved to this item's age and grade: {money(m['moved'])}; held within 25% of the "
            f"value target: {money(m['bounded'])}; blended at a quarter weight: {money(priced.value_evidence)}."
        )
    elif m.get("row_price"):
        t.append(
            f"6. Pricing matrix: a row for the same brand and size ({money(m['row_price'])}), not this "
            f"model. It supports the identification and does not change the price."
        )
    else:
        t.append("6. Pricing matrix: no row for this model. The value target stands.")
    if priced.min_path_floor_applied:
        t.append(
            f"   Held at 85% of the value target ({money(priced.value_evidence)}): no other evidence "
            f"may pull the value further down."
        )
    if missing_parts:
        t.append(
            f"7. Missing parts: {missing_parts}, minus {priced.deduction_share:.0%} "
            f"({money(priced.deduction_amount)}; 5% each, at most 10%). Cosmetic wear is not deducted: "
            f"the grade already covers it."
        )
    else:
        t.append("7. Deductions: none. Cosmetic wear is already in the grade; only missing parts are deducted.")
    t.append(f"   Our value: {money(priced.value)}.")
    if asking:
        if priced.value >= asking:
            ask_line = "at or below our value, so it is paid in full"
        elif cfg.asking_price_mode == "blend" and priced.asking.get("basis") == "lifted_by_asking_price":
            ask_line = (
                "above our value. 77% of it is more than our value, so the offer follows it up, "
                "to at most 20% above our value"
            )
        else:
            ask_line = "above our value, so the offer stays at our value"
        t.append(f"8. Asking price: {money(asking)}, {ask_line}.")
        if priced.asking.get("ask_under_half_value"):
            t.append("   The asking price is under half our value: check the item and its faults before paying.")
        other = priced.offer_blend if cfg.asking_price_mode == "cap_only" else priced.offer_cap_only
        other_name = (
            "the full asking-price rule (not live)" if cfg.asking_price_mode == "cap_only"
            else "using the asking price only as a cap (not live)"
        )
        t.append(f"   For comparison, {other_name} would offer {money(other)}.")
    else:
        t.append("8. Asking price: none given.")
    ceiling_share = vp.new_price_ceiling_share(category)
    t.append(
        f"9. Limits: never above {ceiling_share:.0%} of new ({money(priced.new_price_cap)})"
        + (", which capped this offer" if new_price_ceiling_applied else ", not reached")
        + (". Rounded to the nearest 500 (100 under 5,000)." if policy_step is None
           else f". Rounded to the nearest {policy_step:,.0f}.")
    )
    if new_price > 0:
        t.append(f"Figure: {money(opening_offer)} ({opening_offer / new_price:.0%} of the new price).")
    else:
        t.append(f"Figure: {money(opening_offer)}.")
    t.append(
        f"The most we would pay after one improvement: {money(acquisition_ceiling)}. "
        f"Expected list price at the usual 1.39 mark-up: {money(estimated_resale_value)}."
    )
    if historical_team_avg and historical_team_avg > 0:
        t.append(
            f"Closed deals for this model average {money(historical_team_avg)}. "
            f"Recorded as evidence; it does not change the figure."
        )

    # -- STEP 5: list-price alert (never changes the price) ------------------
    guardrail_note = ""
    if new_price_ceiling_applied:
        guardrail_note = (
            f"New-price ceiling: the offer was held at {ceiling_share:.0%} of the new price "
            f"({money(new_price)}), {money(priced.new_price_cap)}."
        )
    if list_price_known > 0 and opening_offer > vp.LIST_PRICE_ALERT_SHARE * list_price_known:
        alert = (
            f"List-price alert: the offer of {money(opening_offer)} is "
            f"{opening_offer / list_price_known:.0%} of this model's list price in the stock sheet "
            f"({money(list_price_known)}). Above {vp.LIST_PRICE_ALERT_SHARE:.0%} leaves less than the "
            f"usual margin. The price was not changed."
        )
        logger.warning(alert)
        t.append(f"ALERT: {alert}")
        guardrails_fired.append("list_price_alert")
        guardrail_note = (guardrail_note + " " + alert).strip()

    # -- STEP 6: evidence score ----------------------------------------------
    # Use REAL sources only (a frontend category-default guess must not inflate
    # confidence or make a fabricated price look verified).
    num_pv_sources = pv.get("num_real_sources", pv.get("num_sources", 0)) if pv else 0
    has_vision = bool(pv and (pv.get("google_lens_data") or pv.get("vision_analysis")))
    has_historical = bool(historical_team_avg and historical_team_avg > 0)
    evidence_score = _compute_confidence(
        comparables_count=len(comparables),
        image_quality_score=image_quality_score,
        has_seller_asking=seller_asking_price is not None,
        has_age=age_years > 0,
        has_brand=bool(brand_key),
        price_verification_sources=num_pv_sources,
        has_model=bool(model),
        has_vision_analysis=has_vision,
        has_historical_data=has_historical,
        has_matrix_match=has_matrix_match,
        has_sales_stock_match=has_sales_stock_match,
        unavailable_verification_sources=len(unavailable_sources or []),
        renormalise_unavailable_sources=renormalise_unavailable_sources,
    )

    # -- STEP 7: risk --------------------------------------------------------
    risk_adjustment_applied = False
    if risk_score > 50:
        acquisition_ceiling = max(
            vp.round_offer(acquisition_ceiling * 0.90, policy_step), opening_offer,
        )
        risk_adjustment_applied = True
        guardrails_fired.append("risk_ceiling_cut")
        t.append(f"Risk score {risk_score:.0f}: the most we would pay is trimmed to {money(acquisition_ceiling)}.")

    # -- STEP 8: who decides -------------------------------------------------
    auto_limit = cfg.auto_offer_max_kes * scale
    uncertain_limit = vp.UNCERTAIN_PRICE_REVIEW_KES * scale
    premium_limit = vp.AUTO_OFFER_MAX_NEW_PRICE_KES * scale
    one_source_limit = vp.ONE_SOURCE_MAX_NEW_PRICE_KES * scale
    fault_found = bool(faults) or grade_upper == "D"
    if not anchor_verified:
        if retail_price_is_guess:
            reasons.append(
                "no verified new price: the figure rests on the wizard's guess for the category"
            )
            guardrails_fired.append("category_guess_confidence_cap")
        else:
            reasons.append("no verified new price for this item")
        if unavailable_sources:
            reasons.append(
                "price source(s) down during this evaluation: " + ", ".join(unavailable_sources)
            )
    elif agreement == vp.PRICE_CONFLICT:
        reasons.append(
            "the two new-price sources are more than 60% apart, which usually means two "
            "different variants of the item"
        )
        guardrails_fired.append("new_price_conflict")
    elif agreement == "needs_second_source":
        reasons.append(
            "the new price is unusually high for the category and only one source gave it"
        )
        guardrails_fired.append("new_price_needs_second_source")
    elif new_price > one_source_limit and agreement not in (vp.PRICE_AGREE, vp.PRICE_MEDIAN):
        # One source is enough up to the limit. Above it both must have
        # answered and agree within 25% (value_policy.ONE_SOURCE_MAX_NEW_PRICE_KES).
        if agreement == vp.PRICE_UNCERTAIN:
            why = "the two price sources differ by more than 25%"
        else:
            why = "only one price source found it"
        reasons.append(
            f"the item costs over {money(one_source_limit)} new and {why}: above that price "
            f"two sources must agree before an offer is shown without a person"
        )
        guardrails_fired.append("new_price_two_sources_required")
    elif agreement == vp.PRICE_UNCERTAIN and opening_offer > uncertain_limit:
        reasons.append(
            f"the two new-price sources differ by 25 to 60% and the figure is over {money(uncertain_limit)}"
        )
        guardrails_fired.append("new_price_uncertain")
    if vp.canonical_category(category) not in vp.AUTO_OFFER_CATEGORIES:
        reasons.append(
            "GreenBay has no purchase history for this kind of item, so a person sets the price"
        )
        guardrails_fired.append("category_without_evidence")
    if age > vp.MAX_AUTO_AGE_YEARS:
        reasons.append(
            f"the item is {age:.1f} years old: over {vp.MAX_AUTO_AGE_YEARS:.0f} years there is "
            f"no purchase evidence behind the figure"
        )
        guardrails_fired.append("age_over_limit")
    if fault_found:
        what = "; ".join(faults[:3]) if faults else "the item is reported as not working"
        reasons.append(f"a functional fault is reported ({what}): a faulty item is priced by a person")
        guardrails_fired.append("functional_fault")
    if wear_found:
        reasons.append(f"{wear_told}: a person decides on an item with visible wear")
        guardrails_fired.append("visible_wear")
    if seller_upper == "N" and age > vp.UNUSED_MAX_AGE_YEARS:
        reasons.append(
            f"the seller says it is new and never used, but it is {age:g} years old: an unused item "
            f"over {vp.UNUSED_MAX_AGE_YEARS:g} years old is unusual, so a person checks it"
        )
        guardrails_fired.append("unused_over_two_years")
    for extra in person_reasons or []:
        if extra and extra not in reasons:
            reasons.append(str(extra))
    if image_quality_score < POOR_PHOTO_SCORE:
        reasons.append(
            f"the photos are too poor to judge the condition (quality {image_quality_score:.0f} of 100)"
        )
        guardrails_fired.append("poor_photos")
    if risk_score > 70:
        reasons.append(f"high risk score ({risk_score:.0f} of 100)")
    if priced.asking.get("ask_under_half_value"):
        reasons.append(
            "the asking price is under half our value, which can mean a wrong item or a hidden fault"
        )
        guardrails_fired.append("ask_under_half_value")
    if opening_offer > auto_limit:
        reasons.append(
            f"the figure is over the {money(auto_limit)} limit for offers made without a person"
        )
        guardrails_fired.append("auto_offer_limit")
    if new_price > premium_limit:
        reasons.append(
            f"the item costs over {money(premium_limit)} new, dearer than anything GreenBay "
            f"has a purchase for, so a person sets the price"
        )
        guardrails_fired.append("premium_item")

    # A faulty item is not worth its working value. Staff see the guide figure
    # (white goods about half, TVs about a quarter), never the working one.
    indicative_offer = opening_offer
    if fault_found and opening_offer > 0:
        guide = vp.fault_guide_share(category)
        indicative_offer = max(
            vp.round_offer(opening_offer * guide, policy_step), vp.minimum_offer(policy_step, scale),
        )
        if asking:
            indicative_offer = min(indicative_offer, asking)
        t.append(
            f"Fault guide: a faulty {b.category.replace('_', ' ')} is worth about {guide:.0%} of its "
            f"working value, so the indication is {money(indicative_offer)} (working value "
            f"{money(opening_offer)})."
        )
        opening_offer = indicative_offer
        acquisition_ceiling = indicative_offer

    instant = not reasons
    if instant:
        confidence_score = max(evidence_score, AUTO_OFFER_CONFIDENCE)
        if agreement == vp.PRICE_UNCERTAIN:
            confidence_score = AUTO_OFFER_CONFIDENCE
    else:
        confidence_score = min(evidence_score, REVIEW_CONFIDENCE_CAP)
        if not anchor_verified and retail_price_is_guess:
            confidence_score = min(confidence_score, GUESS_CONFIDENCE_CAP)

    t.append("")
    if instant:
        sources_ok = (
            "two sources agree on it" if agreement in (vp.PRICE_AGREE, vp.PRICE_MEDIAN)
            else f"one source is enough up to {money(one_source_limit)} new"
        )
        t.append(
            f"WHO DECIDES: the engine. The new price is verified ({sources_ok}), the item is "
            f"{vp.MAX_AUTO_AGE_YEARS:.0f} years old or younger, no fault and no dents, rust or stains are "
            f"reported, and the offer is "
            f"at or under the {money(auto_limit)} limit."
        )
    else:
        t.append("WHO DECIDES: a person. The figure above is an indication for staff, not an offer.")
        for r in reasons:
            t.append(f"  - {r}")
    t.append(f"Confidence: {confidence_score:.0f}%")
    if unavailable_sources:
        t.append(
            "SOURCE OUTAGE: " + ", ".join(unavailable_sources) + " unavailable during "
            "this evaluation (infrastructure failure, not missing data); confidence "
            + ("was scaled to the sources that could answer."
               if renormalise_unavailable_sources
               else "reflects fewer sources than usual.")
        )

    pricing_justification = "\n".join(t)

    # -- STEP 9: decision ----------------------------------------------------
    value_ceiling = vp.acquisition_ceiling(priced.value, None, preset)
    if priced.new_price_cap > 0:
        value_ceiling = min(value_ceiling, priced.new_price_cap)
    if not instant:
        decision = "review"
        decision_reason = (
            "Flagged for manual review: " + "; ".join(reasons)
            + f". Indicative figure for staff: {money(opening_offer)}."
        )
    elif not asking:
        decision = "negotiate"
        decision_reason = f"No seller asking price provided. Opening offer at {money(opening_offer)}."
    elif asking <= opening_offer:
        decision = "accept"
        decision_reason = (
            f"Seller asking {money(asking)} is at or below our value of {money(priced.value)}, "
            f"so it is paid in full."
        )
    elif asking <= value_ceiling:
        decision = "negotiate"
        decision_reason = (
            f"Seller asking {money(asking)} is between the opening offer ({money(opening_offer)}) "
            f"and the most we would pay ({money(value_ceiling)}). Opening negotiation at "
            f"{money(opening_offer)}."
        )
    elif asking > value_ceiling * 1.5:
        decision = "decline"
        decision_reason = (
            f"Seller asking {money(asking)} is more than 150% of the most we would pay "
            f"({money(value_ceiling)}). Our offer is {money(opening_offer)}."
        )
    else:
        decision = "negotiate"
        decision_reason = (
            f"Seller asking {money(asking)} is above the most we would pay ({money(value_ceiling)}). "
            f"Opening negotiation at {money(opening_offer)}."
        )

    # The trace and reasons are written with the Kenyan label throughout; a
    # local-currency evaluation must not tell anyone its UGX/NGN figures are KES.
    if cur != "KES":
        pricing_justification = pricing_justification.replace("KES ", f"{cur} ")
        decision_reason = decision_reason.replace("KES ", f"{cur} ")
        guardrail_note = guardrail_note.replace("KES ", f"{cur} ")
        reasons = [r.replace("KES ", f"{cur} ") for r in reasons]

    return ValuationResult(
        estimated_resale_value=estimated_resale_value,
        acquisition_ceiling=acquisition_ceiling,
        opening_offer=opening_offer,
        # No walkaway figure below the offer: the offer is the offer.
        walkaway_limit=opening_offer,
        confidence_score=confidence_score,
        decision=decision,
        decision_reason=decision_reason,
        base_value=round(base_value, 2),
        base_value_source=base_value_source,
        # Every brand multiplier is 1.00, so this equals the base value.
        brand_adjusted_value=round(base_value, 2),
        condition_adjusted_value=round(priced.value_evidence, 2),
        defect_deduction_total=round(priced.deduction_amount, 2),
        defect_details=defect_details,
        image_quality_penalty_applied=False,
        risk_adjustment_applied=risk_adjustment_applied,
        condition_grade=grade_upper,
        risk_score=risk_score,
        price_verification=price_verification or {},
        pricing_justification=pricing_justification,
        floor_applied=False,
        ceiling_applied=False,
        guardrail_note=guardrail_note,
        new_price_ceiling_applied=new_price_ceiling_applied,
        new_price_floor_applied=False,
        acquisition_ratio=vp.LIST_PRICE_SHARE,
        new_price_anchor=round(new_price, 2),
        new_price_anchor_verified=anchor_verified,
        guardrails_fired=guardrails_fired,
        value_target=round(priced.value_formula, 2),
        policy_value=round(priced.value, 2),
        indicative_offer=indicative_offer,
        instant_offer=instant,
        review_reasons=reasons,
        pricing_preset=preset,
        pricing_tv_preset=cfg.tv_preset or "",
        asking_price_mode=cfg.asking_price_mode,
        offer_cap_only=priced.offer_cap_only,
        offer_asking_blend=priced.offer_blend,
        auto_offer_limit=round(auto_limit, 2),
        evidence_score=evidence_score,
        new_price_agreement=agreement,
        functional_faults=faults,
        policy_breakdown={
            "category": b.category, "S": b.S, "k": b.k, "k_old": b.k_old, "e": b.e,
            "reference_price": round(b.reference_price, 2), "age_years": b.age_years,
            "age_factor": round(b.age_factor, 4), "level_factor": round(b.level_factor, 4),
            "condition": b.condition, "share_of_new": round(b.share, 4),
            "grade_cap_applied": b.grade_cap_applied,
            "value_formula": round(priced.value_formula, 2),
            "value_after_evidence": round(priced.value_evidence, 2),
            "matrix": {k: (round(v, 2) if isinstance(v, float) else v) for k, v in priced.matrix.items()},
            "missing_parts": missing_parts, "deduction_share": priced.deduction_share,
            "new_price_cap": round(priced.new_price_cap, 2),
            "list_price_known": round(list_price_known, 2) if list_price_known > 0 else None,
            "same_model_closed_deal_avg": round(float(historical_team_avg), 2) if has_historical else None,
        },
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _build_review_reason(
    confidence: float,
    risk: float,
    image_review: bool,
    unavailable_sources: list[str] | None = None,
) -> str:
    """Kept for callers outside the engine; the engine builds its own reason
    from the policy's list of reasons."""
    parts: list[str] = []
    if confidence < 80:
        parts.append(f"confidence {confidence:.0f}% is below the 80% needed to show an offer")
        if unavailable_sources:
            parts.append(
                "price source(s) down during this evaluation: " + ", ".join(unavailable_sources)
            )
    if risk > 70:
        parts.append(f"High risk score ({risk:.0f}/100)")
    if image_review:
        parts.append("Image quality below threshold, manual review required")
    return "Flagged for manual review: " + "; ".join(parts) + "."
