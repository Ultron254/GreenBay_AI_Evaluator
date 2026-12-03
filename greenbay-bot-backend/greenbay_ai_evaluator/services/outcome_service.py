"""The outcome ledger: what happened to an evaluation after the offer.

Why this exists (audit 2026-11-22, roadmap 5.4, 5.5 and 7.1): the engine
could not learn, because almost nothing after the offer was recorded. No
counter-offers, no inspection results, no purchase or resale prices, and the
team stopped writing its own price in the tracker sheet on 27 Sep 2026.

Two tables (models/outcome_models.py):

* ``offer_events``         append-only, one row per thing that happened
* ``evaluation_outcomes``  one row per evaluation, filled in stages

Three kinds of caller, three behaviours:

* The customer routes (evaluate, accept-offer, rejection-choice, the public
  event ping) call ``open_outcome``, ``record_event``,
  ``record_customer_decision`` and ``record_rejection_choice``. These NEVER
  raise: a failure is logged and swallowed, exactly as partner bookkeeping
  is, because record-keeping must not cost a customer their evaluation.
* The staff routes call ``record_team_price``, ``record_inspection``,
  ``record_purchase`` and ``record_resale``. These refuse bad input with an
  ``OutcomeError`` so the person at the keyboard sees why, and every one
  needs the operator's name, which is stored with the event.
* Reads: ``queue``, ``timeline``, ``summary`` and, for the ratio calibrator,
  ``team_priced_rows_for_calibration``.

The SHADOW asking-aware offer is computed here, on every evaluation, and only
stored. Nothing in the engine or the routes reads it back.
"""

from __future__ import annotations

import math
import os
import statistics
from datetime import date, datetime, timedelta, timezone
from typing import Any

from loguru import logger
from sqlalchemy.orm import Session

from greenbay_ai_evaluator.config import get_currency_config, normalise_country
from greenbay_ai_evaluator.engine import pricing_settings
from greenbay_ai_evaluator.engine import value_policy as vp
from greenbay_ai_evaluator.engine.offer_engine import (
    ENGINE_VERSION,
    _max_tradein_to_new,
)
from greenbay_ai_evaluator.models.evaluator_models import ValuationSession
from greenbay_ai_evaluator.models.outcome_models import EvaluationOutcome, OfferEvent
from greenbay_ai_evaluator.services.stage_timer import StageTimer  # noqa: F401 (re-exported for the routes)

# ---------------------------------------------------------------------------
# Versions
# ---------------------------------------------------------------------------
# The pricing policy in force. There is one today (engine/value_policy.py at
# the preset and asking-price mode set in the environment), shown to everyone,
# so the arm is "live" and the propensity 1.0. When an offer is ever
# randomised, log the real probability of the arm shown so the data can
# evaluate other policies later.
POLICY_VERSION = "value-v1"


def policy_label(result: Any = None) -> str:
    """The policy an evaluation was priced under, for example
    ``value-v1/recommended/cap_only`` (at most 40 characters). Taken from the
    engine's own result when it says, else from the settings in force."""
    preset = str(getattr(result, "pricing_preset", "") or "")
    mode = str(getattr(result, "asking_price_mode", "") or "")
    if preset and mode:
        tv = str(getattr(result, "pricing_tv_preset", "") or "")
        return pricing_settings.PricingSettings(
            preset=preset, tv_preset=tv, asking_price_mode=mode).label()
    return pricing_settings.current().label()
_GIT_SHA_ENV = ("GIT_SHA", "GIT_COMMIT", "COMMIT_SHA", "SOURCE_COMMIT")


def engine_version() -> str:
    """ENGINE_VERSION (bumped by hand in the engine) plus the git short SHA
    when the deploy puts it in the environment (GIT_SHA). At most 40 chars."""
    sha = ""
    for name in _GIT_SHA_ENV:
        sha = "".join(ch for ch in (os.environ.get(name) or "").strip() if ch.isalnum())[:7]
        if sha:
            break
    return (f"{ENGINE_VERSION}+{sha}" if sha else ENGINE_VERSION)[:40]


# ---------------------------------------------------------------------------
# SHADOW offer: the asking-price rule that is NOT live
# ---------------------------------------------------------------------------
# There are two ways to use the customer's asking price (ASKING_PRICE_MODE in
# engine/pricing_settings.py). One is live and prices the offer; the other is
# computed here on every evaluation and only stored, so the two can be compared
# against team and purchase prices.
#
#   WHICH FIGURE EACH STORED FIELD HOLDS (the field names never changed)
#
#     evaluation_outcomes.shadow_offer, snapshot["shadow"]["offer"]
#         the figure of the mode that was NOT live for that evaluation:
#           blend live (the default since the owner's decision of 30 Nov 2026)
#               -> the CAP ONLY figure: never above the ask, an ask at or below
#                  our value paid in full, a high ask never lifts the offer
#           cap_only live (every evaluation before that decision)
#               -> the BLEND figure, the rule below
#     snapshot["shadow"]["holds"]            "cap_only" or "blend": which one
#     snapshot["shadow"]["blend_offer"]      always the blend figure
#     snapshot["shadow"]["cap_only_offer"]   always the cap-only figure
#     evaluation_outcomes.policy_version     ends in the mode that was live
#                                            ("value-v1/recommended/blend")
#
# The blend, the research's FULL asking-price rule:
#
#     blend figure = min( max(blend, min(value, ask)), 1.20 x value, ask )
#     blend        = value^0.4 x (0.77 x ask)^0.6
#
# "value" is the engine's own value for the item (new price x share x age x
# price level x condition, after any matrix evidence and deductions). 0.77 is
# what staff pay as a share of the asking price (63 purchases, 90% interval 73
# to 80%), and a high ask may lift the offer by at most 20%. On 164 records the
# rule cut the median error against staff prices from 18% to 12%.
#
# It replaces the first shadow formula (0.25 x engine offer + 0.75 x 0.75 x
# ask, from a backtest on tracker rows before 29 Sep 2026), which blended a
# figure that was itself wrong.
#
# The shadow figure is stored beside every evaluation and compared with team
# and purchase prices in the summary route. It is never shown to a customer and
# never changes a decision. Going back to cap only is one setting,
# ASKING_PRICE_MODE=cap_only; the shadow then holds the blend again.
_SHADOW_PRESET = vp.PRESETS[vp.DEFAULT_PRESET]
SHADOW_VALUE_WEIGHT = round(1.0 - _SHADOW_PRESET["ask_weight"], 2)   # 0.40 on our own value
SHADOW_ASKING_WEIGHT = _SHADOW_PRESET["ask_weight"]                  # 0.60 on the asking-price anchor
SHADOW_ASK_RATIO = _SHADOW_PRESET["ask_share"]                       # the anchor: 0.77 of what was asked
SHADOW_CEILING = _SHADOW_PRESET["ceiling"]                           # never above 1.20 x our value


def shadow_offer(
    *,
    engine_offer: float | None,
    asking_price: float | None,
    new_price: float | None,
    category: str | None,
    round_step: int = 500,
    value: float | None = None,
    currency: str | None = "KES",
    preset: str | None = None,
    live_mode: str | None = None,
    kes_scale: float = 1.0,
) -> dict[str, Any]:
    """The offer under the asking-price rule that is NOT live, for the record only.

    ``offer`` is the cap-only figure when *live_mode* is "blend", and the blend
    figure otherwise (cap_only live, or a caller that names no mode). ``holds``
    says which; ``blend_offer`` and ``cap_only_offer`` always carry both.

    *value* is the engine's value for the item (``ValuationResult.policy_value``).
    Without one (an evaluation made before the value policy) the engine's
    offer stands in for it. With no asking price the figure is the engine
    offer, unchanged.

    Never above the asking price, never above the new-price ceiling for the
    category, rounded as the engine rounds (KES: 500 from 5,000 upward and 100
    below, halves up; another market: its own step).

    Pure: no I/O, and nothing here can reach the customer's offer.
    """
    engine = max(0.0, _num(engine_offer) or 0.0)
    asking = _num(asking_price)
    step = int(round_step) if round_step and round_step > 0 else 500
    pre = vp.preset_name(preset)
    p = vp.PRESETS[pre]
    weights = {"value": round(1.0 - p["ask_weight"], 2), "asking": p["ask_weight"],
               "ask_ratio": p["ask_share"], "ceiling": p["ceiling"]}
    base = max(0.0, _num(value) or 0.0) or engine
    # The shadow is whichever rule is not live.
    holds = "cap_only" if str(live_mode or "").strip().lower() == "blend" else "blend"
    basis = "asking_cap_only" if holds == "cap_only" else "asking_blend"
    common = {"value": base or None, "preset": pre, "live_mode": live_mode, "weights": weights,
              "holds": holds}
    if not asking or asking <= 0:
        return {"offer": engine, "basis": "engine_offer", "asking_price": None, "blend": None,
                "new_price_cap": None, "capped_by": [], "cap_only_offer": engine,
                "blend_offer": engine, **common,
                "note": "No asking price, so the shadow offer is the engine offer."}
    if base <= 0:
        return {"offer": 0.0, "basis": basis, "asking_price": asking, "blend": None,
                "new_price_cap": None, "capped_by": [], "cap_only_offer": 0.0,
                "blend_offer": 0.0, **common,
                "note": "Shadow only. No value to work from."}

    policy_step = None if (currency or "KES") == "KES" and step == 500 else float(step)
    anchor = _num(new_price)
    cap = float(anchor * _max_tradein_to_new(category or "")) if anchor and anchor > 0 else 0.0
    blended = vp.apply_asking_price(base, asking, preset=pre, mode="blend")
    capped = vp.apply_asking_price(base, asking, preset=pre, mode="cap_only")
    offer, hit_cap = vp.finish_offer(blended["offer"], asking=asking, cap=cap,
                                     round_step=policy_step, kes_scale=kes_scale)
    cap_only, _ = vp.finish_offer(capped["offer"], asking=asking, cap=cap,
                                  round_step=policy_step, kes_scale=kes_scale)
    capped_by: list[str] = []
    if hit_cap:
        capped_by.append("new_price_ceiling")
    if blended["offer"] >= asking - 1e-9 or offer >= asking:
        capped_by.append("asking_price")
    elif blended["offer"] >= p["ceiling"] * base - 1e-9:
        capped_by.append("value_ceiling")
    blend_offer = float(max(0.0, offer))
    cap_only_offer = float(max(0.0, cap_only))
    return {"offer": cap_only_offer if holds == "cap_only" else blend_offer,
            "basis": basis, "asking_price": asking,
            "blend": round(blended["blend"], 2) if blended.get("blend") else None,
            # capped_by describes what limited the BLEND figure, whichever one "offer" holds.
            "new_price_cap": round(cap, 2) if cap > 0 else None, "capped_by": capped_by,
            "cap_only_offer": cap_only_offer, "blend_offer": blend_offer, **common,
            "note": "Shadow only. Not shown to the customer and not used to decide."}


# ---------------------------------------------------------------------------
# Events and decisions
# ---------------------------------------------------------------------------
# Pings the browser may send (POST /tradein/events). Everything else is
# written by the server itself, from the route that did the thing.
PUBLIC_EVENTS = frozenset({"wizard_start", "wizard_step", "offer_shown", "counter_offer", "talk_to_team"})
SERVER_EVENTS = frozenset({
    "evaluate_submit", "offer_made", "offer_accepted", "rejection_option", "no_response",
    "team_price", "inspection", "purchase", "refurbishment", "resale", "cx_contacted", "cx_outcome",
})
EVENT_TYPES = PUBLIC_EVENTS | SERVER_EVENTS

ACCEPTED = "accepted"
REJECTED = "rejected"
COUNTERED = "countered"
TALK_TO_TEAM = "talk_to_team"
NO_RESPONSE = "no_response"

# Precedence. A decision replaces the stored one only when it ranks higher,
# so nothing replaces "accepted", a real decision replaces the sweep's
# "no_response", and a later accept or rejection replaces a counter-offer.
_DECISION_RANK = {NO_RESPONSE: 0, TALK_TO_TEAM: 1, COUNTERED: 2, REJECTED: 3, ACCEPTED: 4}
_DECISION_EVENT = {
    ACCEPTED: "offer_accepted", REJECTED: "rejection_option", COUNTERED: "counter_offer",
    TALK_TO_TEAM: "talk_to_team", NO_RESPONSE: "no_response",
}

# Engine decisions that put a figure on the customer's screen, and the
# confidence the wizard needs before it shows one (frontend showResults).
_SHOWN_DECISIONS = frozenset({"accept", "negotiate", "decline"})
CUSTOMER_FACING_MIN_CONFIDENCE = 80.0

INSPECTION_RESULTS = ("pass", "repriced", "failed")
INSPECTION_GRADES = ("N", "A", "B", "C", "D")   # N: new, never used
# Fixed list, so inspections can be counted (roadmap 5.5). "other" plus the
# note covers anything unusual.
INSPECTION_DEFECTS = (
    "does_not_power_on", "not_cooling", "not_heating", "compressor_fault", "motor_fault",
    "leak", "noise", "screen_damage", "dead_pixels", "control_panel", "door_or_seal",
    "rust", "dents_scratches", "missing_parts", "other",
)


class OutcomeError(Exception):
    """A refused staff action. ``code`` is stable for API callers."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; treat them as UTC."""
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


def _num(value: Any) -> float | None:
    """A finite float, or None."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _jsonable(value: Any, depth: int = 0) -> Any:
    """Make *value* safe for a JSON column: plain types only, no NaN, bounded
    depth and length, so a strange object in the evidence can never fail the
    write."""
    if value is None or isinstance(value, (bool, int, str)):
        return value[:2000] if isinstance(value, str) else value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if depth > 6:
        return str(value)[:200]
    if isinstance(value, dict):
        return {str(k)[:80]: _jsonable(v, depth + 1) for k, v in list(value.items())[:80]}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(v, depth + 1) for v in list(value)[:50]]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)[:200]


def _actor(actor: str | None) -> str:
    a = (actor or "").strip()
    if len(a) < 2:
        raise OutcomeError("actor_required", "Add your name first. Every action is recorded with it.")
    return a[:100]


def _money(value: Any, what: str = "Amount") -> float:
    v = _num(value)
    if v is None:
        raise OutcomeError("bad_amount", f"{what} must be a number.")
    if v <= 0:
        raise OutcomeError("bad_amount", f"{what} must be more than zero.")
    return round(v, 2)


def _when(value: Any, what: str = "Date") -> datetime | None:
    """A date typed on the staff page (YYYY-MM-DD) as a UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return _aware(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(value).strip()[:10])
    except ValueError:
        raise OutcomeError("bad_date", f"{what} must look like 2026-11-30.")
    d = d.replace(tzinfo=timezone.utc)
    if d > _now() + timedelta(days=1):
        raise OutcomeError("bad_date", f"{what} cannot be in the future.")
    return d


def is_test_row(*texts: str | None) -> bool:
    """ZZSMOKE / ZZTEST deploy-check rows (the same rule as the partner reports)."""
    from greenbay_ai_evaluator.services.reference_data_service import TEST_ROW_PATTERN

    return bool(TEST_ROW_PATTERN.search(" ".join(t or "" for t in texts)))


def find_session(db: Session, session_id: str) -> ValuationSession | None:
    """An evaluation by its full id, or by the 8-character Ref staff see in
    Airtable and the tracker sheet (when exactly one matches)."""
    sid = (session_id or "").strip()
    # Letters, digits and hyphens only, so the prefix search below can never
    # carry a LIKE wildcard.
    if not sid or len(sid) > 36 or any(not (ch.isalnum() or ch == "-") for ch in sid):
        return None
    vs = db.query(ValuationSession).filter(ValuationSession.id == sid).first()
    if vs is not None or len(sid) < 8 or len(sid) >= 36:
        return vs
    hits = db.query(ValuationSession).filter(ValuationSession.id.like(f"{sid.lower()}%")).limit(2).all()
    return hits[0] if len(hits) == 1 else None


# ---------------------------------------------------------------------------
# The offer-time snapshot
# ---------------------------------------------------------------------------
def acquisition_ratio_source(category: str | None) -> dict[str, Any]:
    """Where the engine's acquisition ratio comes from: since the Nov 2026
    value policy it is one approved constant, 0.72 of the expected list price,
    for every category. The ratio the dashboard calibrator would have learned
    is recorded beside it for comparison; it no longer touches an offer."""
    from greenbay_ai_evaluator.services import reference_data_service as rds

    out: dict[str, Any] = {"source": "policy_constant", "value": vp.LIST_PRICE_SHARE}
    cat_c = rds._collapse(category or "")
    if cat_c:
        for key, info in rds.get_calibrated_ratios().items():
            key_c = rds._collapse(key)
            if key_c in cat_c or cat_c in key_c:
                out["calibrated_not_used"] = {"value": info.get("ratio"), "key": key, "n": info.get("n")}
                break
    return out


def _portal(vs: ValuationSession, ev: dict[str, Any]) -> str:
    if getattr(vs, "partner_id", None):
        return str(vs.partner_id)[:40]
    source = str(getattr(ev.get("req"), "retail_price_source", "") or "").strip().lower()
    surface = "whatsapp" if source == "whatsapp_category_estimate" else "greenbay"
    return f"{surface}-{normalise_country(getattr(vs, 'country', None)).lower()}"


def engine_figure_is_shown(decision: Any, confidence: Any) -> bool:
    """True when the customer is shown the engine's figure for this evaluation.

    The ONE rule for it, in every market (30 Nov 2026): the engine decided to
    make an offer (accept, negotiate or decline) at a confidence of 80 or more.
    Anything else goes to a person and the customer sees NO figure: not on the
    screen, not in the chat panel and not in any field the browser receives.
    The evaluate route, GET /tradein/{id}, the accept route and the 10/90 split
    all ask this function, so they cannot disagree.
    """
    return (str(decision or "").strip().lower() in _SHOWN_DECISIONS
            and (_num(confidence) or 0.0) >= CUSTOMER_FACING_MIN_CONFIDENCE)


def engine_figure_was_shown(db: Session, vs: ValuationSession) -> bool:
    """The same question for a stored evaluation, asked later (accept, the
    10/90 split, a read-back). ``vs.decision`` is overwritten when the customer
    accepts or turns the offer down, so the answer comes from the outcome row,
    which is frozen at offer time. An evaluation older than the ledger has no
    row; its own decision and confidence are used."""
    row = None
    try:
        row = _outcome(db, vs.id)
    except Exception as e:  # noqa: BLE001, never fail a customer route on the ledger
        logger.warning(f"outcome ledger: outcome row unreadable for {str(vs.id)[:8]}: {e}")
    if row is not None and row.engine_decision:
        return engine_figure_is_shown(row.engine_decision, row.confidence)
    return engine_figure_is_shown(vs.decision, vs.confidence_score)


def offer_shown_for(vs: ValuationSession, result: Any) -> tuple[float | None, str]:
    """The figure the customer was shown, and why. None when the evaluation
    was routed to a person. On a partner site the credit is what is shown."""
    if getattr(vs, "partner_id", None):
        credit = _num(getattr(vs, "partner_offer", None))
        return (credit, "partner_credit") if credit is not None else (None, "routed_to_person")
    offer = _num(getattr(result, "opening_offer", None))
    if offer is not None and engine_figure_is_shown(
            getattr(result, "decision", None), getattr(result, "confidence_score", None)):
        return offer, "engine_offer"
    return None, "routed_to_person"


def build_snapshot(vs: ValuationSession, result: Any, evidence: dict[str, Any] | None,
                   shadow: dict[str, Any], shown: tuple[float | None, str]) -> dict[str, Any]:
    """Freeze what the engine knew when it priced this item.

    *evidence* is the evaluate handler's ``locals()``: every name is read with
    ``.get`` so a source that was skipped (a Uganda evaluation never looks at
    the Kenyan sheets) or a renamed variable costs one field, never the row.
    tests/test_outcome_ledger.py runs the real handler and checks the fields,
    so a rename in the handler shows up as a failing test.
    """
    ev = evidence or {}
    pv = getattr(result, "price_verification", None) or ev.get("price_verification") or {}
    internet = ev.get("internet_result")
    matrix = ev.get("matrix_result") or {}
    stock = ev.get("sales_result") or {}
    vision = ev.get("vision_result") or {}
    lens = ev.get("lens_result")
    vertex = ev.get("vertex_result") or {}
    req = ev.get("req")
    providers = getattr(internet, "providers", None) or {}
    provider_prices = getattr(internet, "provider_prices", None) or {}

    def provider(name: str) -> dict[str, Any]:
        return {"new_price": _num(provider_prices.get(name)),
                "status": (providers.get(name) or {}).get("status")}

    timer = ev.get("timer")
    timings: dict[str, Any] = dict(getattr(timer, "ms", None) or {})
    for name, ms in (getattr(internet, "provider_ms", None) or {}).items():
        timings[name] = ms
    if timer is not None:
        timings["total_to_snapshot"] = timer.total_ms()

    overrides = []
    if ev.get("vision_unavailable"):
        overrides.append("vision_unavailable")
    if ev.get("kes_reference") is False:
        overrides.append("local_market_always_reviewed")
    if ev.get("is_hard_reject"):
        overrides.append("hard_reject")
    if ev.get("redirect_info"):
        overrides.append("redirect_to_agents")
    if ev.get("is_review_flag"):
        overrides.append("review_flag")

    snapshot = {
        "schema": 1,
        "engine_version": engine_version(),
        "policy_version": policy_label(result),
        "item": {
            # Brand and model as resolved: typed by the seller, else read off
            # the photos or by product recognition.
            "category": vs.category, "brand": vs.brand, "model": vs.model,
            "age_years": vs.age_years, "condition_grade": vs.condition_grade,
            "seller_condition": getattr(req, "condition_grade", None),
            # The seller's "Any dents, rust or stains?" answer (Dec 2026).
            "visible_wear": bool(getattr(req, "visible_wear", False)),
            "size_value": vs.size_value, "size_unit": vs.size_unit, "size_source": vs.size_source,
            "vision_brand": vision.get("brand_detected"), "vision_model": vision.get("model_detected"),
            "vision_grade": vision.get("condition_grade"),
            "lens_brand": getattr(lens, "brand", None), "lens_model": getattr(lens, "model", None),
        },
        "market": {
            "country": vs.country, "currency": vs.currency_code, "round_step": ev.get("round_step"),
            "kes_reference_data": ev.get("kes_reference"),
        },
        "base_value": {"value": getattr(result, "base_value", None),
                       "source": getattr(result, "base_value_source", None)},
        "reference": {"resale_value": ev.get("reference_resale_value"), "source": ev.get("reference_source") or None},
        "price_sources": {
            "gemini": provider("gemini"),
            "sonar": provider("sonar"),
            "internet_new_price": _num(ev.get("internet_price")),
            "matrix": {"new_price": _num(ev.get("v6_matrix_new_price")),
                       "recommended_min": _num(matrix.get("recommended_min")),
                       "recommended_max": _num(matrix.get("recommended_max")),
                       "age_mid_years": _num(matrix.get("age_mid_years")),
                       "grade": matrix.get("grade_letter")},
            "stock": {"median_selling_price": _num(stock.get("median_selling_price")),
                      "count": stock.get("count"), "match_type": stock.get("match_type")},
            "marketplace_avg": _num(ev.get("marketplace_avg")),
            "shopify_avg": _num(ev.get("shopify_avg")),
            "expert_avg": _num(ev.get("expert_avg")),
            "tracker_historical_avg": _num(ev.get("historical_avg")),
            "vertex_price": _num(vertex.get("estimated_price_kes")) if isinstance(vertex, dict) else None,
            "lens_retail_price": _num(getattr(lens, "estimated_retail_price_kes", None)),
            "wizard_retail_price": _num(getattr(req, "retail_price", None)),
            "wizard_retail_source": getattr(req, "retail_price_source", None),
            "reconciled_price": _num(pv.get("reconciled_price")),
            "num_real_sources": pv.get("num_real_sources", pv.get("num_sources")),
            "new_price_verified": pv.get("new_price_verified"),
            "new_price_estimate": _num(ev.get("new_price_estimate")) or _num(vs.retail_price),
            "new_price_estimate_source": ev.get("_np_source"),
            "unavailable": list(ev.get("unavailable_sources") or []),
        },
        "acquisition_ratio": {**acquisition_ratio_source(vs.category),
                              "used": _num(getattr(result, "acquisition_ratio", None))},
        "guardrails_fired": list(getattr(result, "guardrails_fired", None) or []),
        "guardrail_note": getattr(result, "guardrail_note", "") or "",
        # The value policy's working: the preset and asking-price mode in force,
        # the value target and every factor behind it, the two asking-price
        # figures, and why a person was asked to decide.
        "policy": {
            "preset": getattr(result, "pricing_preset", None),
            "tv_preset": getattr(result, "pricing_tv_preset", None),
            "asking_price_mode": getattr(result, "asking_price_mode", None),
            "value_target": getattr(result, "value_target", None),
            "value": getattr(result, "policy_value", None),
            "offer_cap_only": getattr(result, "offer_cap_only", None),
            "offer_asking_blend": getattr(result, "offer_asking_blend", None),
            "indicative_offer": getattr(result, "indicative_offer", None),
            "instant_offer": getattr(result, "instant_offer", None),
            "review_reasons": list(getattr(result, "review_reasons", None) or []),
            "auto_offer_limit": getattr(result, "auto_offer_limit", None),
            "evidence_score": getattr(result, "evidence_score", None),
            "new_price_agreement": getattr(result, "new_price_agreement", None),
            "functional_faults": list(getattr(result, "functional_faults", None) or []),
            "breakdown": getattr(result, "policy_breakdown", None) or {},
        },
        "route_overrides": overrides,
        "engine": {
            "estimated_resale_value": getattr(result, "estimated_resale_value", None),
            "opening_offer": getattr(result, "opening_offer", None),
            "acquisition_ceiling": getattr(result, "acquisition_ceiling", None),
            "walkaway_limit": getattr(result, "walkaway_limit", None),
            "confidence": getattr(result, "confidence_score", None),
            "decision": getattr(result, "decision", None),
            "decision_reason": getattr(result, "decision_reason", None),
            "new_price_anchor": getattr(result, "new_price_anchor", None),
            "new_price_anchor_verified": getattr(result, "new_price_anchor_verified", None),
            "defect_deduction_total": getattr(result, "defect_deduction_total", None),
            "image_quality_score": vs.image_quality_score, "risk_score": vs.risk_score,
        },
        "offer": {"engine_offer": getattr(result, "opening_offer", None), "shown": shown[0],
                  "shown_basis": shown[1], "asking_price": vs.seller_asking_price},
        "shadow": shadow,
        "inputs": {"photos": len(getattr(req, "image_data", None) or []),
                   "photo_urls": len(getattr(req, "image_urls", None) or []),
                   "defects": len(vs.defects or [])},
        "timings_ms": timings,
    }
    return _jsonable(snapshot)


def _outcome(db: Session, session_id: str) -> EvaluationOutcome | None:
    return (db.query(EvaluationOutcome)
            .filter(EvaluationOutcome.valuation_session_id == session_id).first())


def _ensure_outcome(db: Session, session_id: str) -> EvaluationOutcome | None:
    """The outcome row, made from the stored session when the evaluation is
    older than the ledger, so staff can price old evaluations too."""
    row = _outcome(db, session_id)
    if row is not None:
        return row
    vs = db.query(ValuationSession).filter(ValuationSession.id == session_id).first()
    if vs is None:
        return None
    partner_credit = _num(vs.partner_offer) if vs.partner_id else None
    row = EvaluationOutcome(
        valuation_session_id=vs.id,
        engine_version=(vs.engine_version or "before-ledger")[:40],
        engine_offer=vs.opening_offer,
        offer_shown=partner_credit,
        shadow_offer=None,
        confidence=vs.confidence_score,
        reference_new_price=vs.retail_price,
        asking_price=vs.seller_asking_price,
        category=vs.category,
        portal=(vs.partner_id or f"greenbay-{normalise_country(vs.country).lower()}")[:40],
        country=normalise_country(vs.country),
        currency=vs.currency_code or str(get_currency_config(vs.country)["code"]),
        is_test=is_test_row(vs.model, vs.seller_name),
        created_at=vs.created_at,
    )
    db.add(row)
    db.flush()
    return row


def open_outcome(
    db: Session,
    vs: ValuationSession,
    result: Any,
    *,
    evidence: dict[str, Any] | None = None,
    policy_version: str | None = None,
    policy_arm: str = "live",
    propensity: float = 1.0,
) -> EvaluationOutcome | None:
    """Create the outcome row and the offer-time snapshot, and compute the
    shadow offer. Called once, in evaluate, before the commit.

    Never raises and never changes ``result``: each write runs in its own
    savepoint, so a failure here costs the record and nothing else.
    """
    try:
        ev = evidence or {}
        round_step = ev.get("round_step") or get_currency_config(getattr(vs, "country", None))["round_step"]
        shadow = shadow_offer(
            engine_offer=getattr(result, "opening_offer", None),
            asking_price=getattr(vs, "seller_asking_price", None),
            new_price=getattr(result, "new_price_anchor", None) or getattr(vs, "retail_price", None),
            category=getattr(vs, "category", None),
            round_step=int(round_step),
            value=getattr(result, "policy_value", None),
            currency=getattr(vs, "currency_code", None) or "KES",
            preset=getattr(result, "pricing_preset", None),
            live_mode=getattr(result, "asking_price_mode", None),
            kes_scale=float(ev.get("local_per_kes") or 1.0),
        )
        if policy_version is None:
            policy_version = policy_label(result)
        shown = offer_shown_for(vs, result)
        version = engine_version()
        session_key = str(getattr(ev.get("req"), "session_key", None) or vs.id)[:36]
    except Exception as e:  # noqa: BLE001, record-keeping never fails an evaluation
        logger.error(f"outcome ledger: could not prepare the outcome for {str(getattr(vs, 'id', ''))[:8]}: {e}")
        return None

    row: EvaluationOutcome | None = None
    try:
        with db.begin_nested():
            row = _outcome(db, vs.id)
            if row is None:
                row = EvaluationOutcome(
                    valuation_session_id=vs.id,
                    engine_version=version,
                    policy_version=policy_version,
                    policy_arm=policy_arm,
                    offer_propensity=propensity,
                    engine_decision=str(getattr(result, "decision", "") or "")[:24] or None,
                    engine_offer=_num(getattr(result, "opening_offer", None)),
                    offer_shown=shown[0],
                    shadow_offer=_num(shadow.get("offer")),
                    confidence=_num(getattr(result, "confidence_score", None)),
                    reference_new_price=_num(vs.retail_price),
                    reference_level=str(getattr(result, "base_value_source", "") or "")[:24] or None,
                    asking_price=_num(vs.seller_asking_price),
                    category=vs.category,
                    portal=_portal(vs, ev),
                    country=normalise_country(vs.country),
                    currency=vs.currency_code,
                    is_test=is_test_row(vs.model, vs.seller_name),
                )
                db.add(row)
            if session_key != vs.id:
                # Wizard pings sent before the evaluation existed now belong to it.
                (db.query(OfferEvent)
                 .filter(OfferEvent.session_key == session_key, OfferEvent.valuation_session_id.is_(None))
                 .update({OfferEvent.valuation_session_id: vs.id}, synchronize_session=False))
            db.add(OfferEvent(
                session_key=session_key, valuation_session_id=vs.id, event_type="evaluate_submit",
                actor="system", amount=_num(getattr(result, "opening_offer", None)),
                data={"decision": getattr(result, "decision", None), "shadow_offer": shadow.get("offer")},
            ))
            if shown[0] is not None:
                db.add(OfferEvent(
                    session_key=session_key, valuation_session_id=vs.id, event_type="offer_made",
                    actor="system", amount=shown[0], data={"basis": shown[1]},
                ))
    except Exception as e:  # noqa: BLE001
        logger.error(f"outcome ledger: outcome row not written for {str(vs.id)[:8]}: {e}")
        row = None

    try:
        with db.begin_nested():
            vs.engine_version = version
            vs.valuation_snapshot = build_snapshot(vs, result, ev, shadow, shown)
    except Exception as e:  # noqa: BLE001
        logger.error(f"outcome ledger: snapshot not written for {str(vs.id)[:8]}: {e}")
    return row


def close_timings(db: Session, vs: ValuationSession, timer: Any) -> None:
    """Add the after-commit stage and the full wall-clock total to the stored
    snapshot. One small UPDATE at the very end of evaluate. Never raises.

    It runs on its own connection and leaves the request's session alone: the
    evaluation is already committed, and nothing done here may expire the
    session row the response is about to be built from.
    """
    try:
        if timer is None or not isinstance(getattr(vs, "valuation_snapshot", None), dict):
            return
        timer.lap("after_commit")
        snap = dict(vs.valuation_snapshot)
        timings = dict(snap.get("timings_ms") or {})
        timings["after_commit"] = timer.ms.get("after_commit")
        timings["total"] = timer.total_ms()
        snap["timings_ms"] = timings
        table = ValuationSession.__table__
        bind = db.get_bind()
        with getattr(bind, "engine", bind).begin() as conn:
            conn.execute(table.update().where(table.c.id == vs.id).values(valuation_snapshot=_jsonable(snap)))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"outcome ledger: timings not stored for {str(getattr(vs, 'id', ''))[:8]}: {e}")


def airtable_fields(vs: Any) -> dict[str, Any]:
    """Outcome columns for the Airtable row (dropped if the base lacks them)."""
    version = getattr(vs, "engine_version", None)
    return {"Engine Version": str(version)} if version else {}


def _finish(db: Session, commit: bool) -> None:
    if commit:
        db.commit()


def record_event(
    db: Session,
    *,
    session_key: str,
    event_type: str,
    actor: str = "customer",
    valuation_session_id: str | None = None,
    amount: float | None = None,
    step: int | None = None,
    data: dict | None = None,
    commit: bool = False,
) -> bool:
    """Append one event. Never raises into the caller: analytics must not
    break an evaluation. Returns whether the event was stored."""
    try:
        if event_type not in EVENT_TYPES:
            logger.warning(f"outcome ledger: unknown event type {event_type!r} ignored")
            return False
        with db.begin_nested():
            db.add(OfferEvent(
                session_key=str(session_key or valuation_session_id or "")[:36],
                valuation_session_id=(str(valuation_session_id)[:36] if valuation_session_id else None),
                event_type=event_type,
                actor=(str(actor or "customer").strip() or "customer")[:100],
                amount=_num(amount),
                step=int(step) if step is not None else None,
                data=_jsonable(data) if data else None,
            ))
        _finish(db, commit)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"outcome ledger: {event_type} event not recorded: {e}")
        if commit:
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        return False


def record_customer_decision(
    db: Session,
    session_id: str,
    *,
    decision: str,
    amount: float | None = None,
    option: str | None = None,
    actor: str = "customer",
    data: dict | None = None,
    commit: bool = True,
) -> bool:
    """Record what the customer decided, and append the matching event.

    The event is always appended (the log is append-only). The decision on
    the outcome row changes only when the new one ranks higher: nothing
    replaces "accepted"; a later accept or rejection replaces a counter-offer
    or "no_response". A counter-offer's amount is kept whatever the decision.

    Never raises: it is called from the accept and rejection routes after
    their own commit, and a failure here must not undo or hide theirs.
    """
    try:
        if decision not in _DECISION_RANK:
            logger.warning(f"outcome ledger: unknown customer decision {decision!r} ignored")
            return False
        with db.begin_nested():
            row = _ensure_outcome(db, session_id)
            if row is None:
                return False
            value = _num(amount)
            event_data = dict(data or {})
            if option:
                event_data["option"] = option
            current = row.customer_decision
            replaced = current is None or _DECISION_RANK[decision] > _DECISION_RANK.get(current, -1)
            if not replaced and current != decision:
                event_data["kept_decision"] = current
            db.add(OfferEvent(
                session_key=session_id, valuation_session_id=session_id,
                event_type=_DECISION_EVENT[decision], actor=(actor or "customer")[:100],
                amount=value, data=_jsonable(event_data) or None,
            ))
            if decision == COUNTERED and value is not None:
                row.counter_amount = value
            if replaced or current == decision:
                row.customer_decision = decision
                row.decided_at = _now()
                if decision == ACCEPTED:
                    row.accepted_amount = value
                if decision in (REJECTED, TALK_TO_TEAM) and option:
                    row.rejection_option = str(option)[:4]
        _finish(db, commit)
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning(f"outcome ledger: customer decision not recorded for {str(session_id)[:8]}: {e}")
        if commit:
            try:
                db.rollback()
            except Exception:  # noqa: BLE001
                pass
        return False


def record_rejection_choice(db: Session, session_id: str, *, option: str,
                            desired_price: float | None = None, commit: bool = True) -> bool:
    """The rejection screen: A (we list it for you) and B (10/90 split) are
    rejections of the offer; C is "talk to our team". Never raises."""
    opt = str(option or "").strip().upper()[:1]
    data = {"desired_price": _num(desired_price)} if _num(desired_price) else None
    return record_customer_decision(
        db, session_id, decision=TALK_TO_TEAM if opt == "C" else REJECTED,
        option=opt or None, data=data, commit=commit,
    )


def mark_no_response(db: Session, *, older_than_hours: int = 48) -> int:
    """Offers shown more than *older_than_hours* ago with no decision are
    marked "no_response". Any real decision that arrives later replaces it."""
    cutoff = _now() - timedelta(hours=max(1, int(older_than_hours)))
    rows = (
        db.query(EvaluationOutcome)
        .filter(EvaluationOutcome.customer_decision.is_(None),
                EvaluationOutcome.offer_shown.isnot(None),
                EvaluationOutcome.created_at < cutoff)
        .all()
    )
    for row in rows:
        row.customer_decision = NO_RESPONSE
        row.decided_at = _now()
        db.add(OfferEvent(session_key=row.valuation_session_id, valuation_session_id=row.valuation_session_id,
                          event_type="no_response", actor="system",
                          data={"older_than_hours": int(older_than_hours)}))
    if rows:
        db.flush()
    return len(rows)


# ---------------------------------------------------------------------------
# Staff actions. Each needs a name and writes it into the event.
# ---------------------------------------------------------------------------
def _staff_outcome(db: Session, session_id: str) -> tuple[ValuationSession, EvaluationOutcome]:
    vs = find_session(db, session_id)
    if vs is None:
        raise OutcomeError("not_found", "No evaluation with that reference.")
    row = _ensure_outcome(db, vs.id)
    return vs, row


def _staff_event(db: Session, vs: ValuationSession, event_type: str, actor: str,
                 amount: float | None, data: dict | None) -> None:
    db.add(OfferEvent(session_key=vs.id, valuation_session_id=vs.id, event_type=event_type,
                      actor=actor, amount=amount, data=_jsonable(data) if data else None))


def record_team_price(db: Session, session_id: str, *, price: Any, actor: str,
                      note: str | None = None) -> EvaluationOutcome:
    """What GreenBay staff would pay for this item, from the evaluation alone.
    This is the figure the ratio calibrator learns from."""
    who = _actor(actor)
    vs, row = _staff_outcome(db, session_id)
    amount = _money(price, "Team price")
    previous = row.team_price
    row.team_price = amount
    row.team_price_by = who
    row.team_price_at = _now()
    row.team_price_note = (note or "").strip()[:1000] or None
    _staff_event(db, vs, "team_price", who, amount,
                 {"note": row.team_price_note, "previous": previous, "engine_offer": row.engine_offer})
    db.flush()
    return row


def record_inspection(
    db: Session,
    session_id: str,
    *,
    result: str,
    actor: str,
    grade: str | None = None,
    working: bool | None = None,
    defects: list[str] | None = None,
    model_confirmed: bool | None = None,
    final_price: Any = None,
    note: str | None = None,
) -> EvaluationOutcome:
    """What the technician or shop found: pass, repriced or failed."""
    who = _actor(actor)
    vs, row = _staff_outcome(db, session_id)
    res = str(result or "").strip().lower()
    if res not in INSPECTION_RESULTS:
        raise OutcomeError("bad_result", "Result must be pass, repriced or failed.")
    g = str(grade or "").strip().upper() or None
    if g is not None and g not in INSPECTION_GRADES:
        raise OutcomeError("bad_grade", "Grade must be N, A, B, C or D.")
    found = [str(d).strip().lower() for d in (defects or []) if str(d).strip()]
    unknown = [d for d in found if d not in INSPECTION_DEFECTS]
    if unknown:
        raise OutcomeError("bad_defect", "Pick defects from the list. Use the note for anything else.")
    price = _money(final_price, "Final price") if final_price not in (None, "") else None
    if res == "repriced" and price is None:
        raise OutcomeError("price_required", "A repriced item needs the final price.")
    if res == "failed":
        price = None
    elif res == "pass" and price is None:
        # A pass confirms the figure already agreed.
        price = row.accepted_amount or row.offer_shown

    row.inspection_result = res
    row.inspected_grade = g
    row.inspected_working = working
    row.inspected_defects = found
    row.model_confirmed = model_confirmed
    row.inspection_final_price = price
    row.inspected_by = who
    row.inspected_at = _now()
    _staff_event(db, vs, "inspection", who, price, {
        "result": res, "grade": g, "working": working, "defects": found,
        "model_confirmed": model_confirmed, "note": (note or "").strip()[:1000] or None,
    })
    db.flush()
    return row


def record_purchase(db: Session, session_id: str, *, price: Any, actor: str,
                    purchased_on: Any = None, stock_serial: str | None = None,
                    note: str | None = None) -> EvaluationOutcome:
    """GreenBay bought the item: price paid, date, and the stock serial number
    that joins this evaluation to the stock sheet."""
    who = _actor(actor)
    vs, row = _staff_outcome(db, session_id)
    # Check everything before changing anything, so a refusal leaves no trace.
    amount = _money(price, "Purchase price")
    bought = _when(purchased_on, "Purchase date") or _now()
    serial = (stock_serial or "").strip()[:60] or None
    row.purchase_price = amount
    row.purchased_at = bought
    row.purchase_by = who
    if serial:
        row.stock_serial = serial
    _staff_event(db, vs, "purchase", who, amount,
                 {"purchased_at": _iso(row.purchased_at), "stock_serial": row.stock_serial,
                  "note": (note or "").strip()[:1000] or None})
    db.flush()
    return row


def record_resale(db: Session, session_id: str, *, actor: str, refurb_cost: Any = None,
                  list_price: Any = None, sold_price: Any = None, sold_on: Any = None,
                  note: str | None = None) -> EvaluationOutcome:
    """Refurbishment cost and resale: list price, sold price and date. Send
    what is known now; the rest can follow."""
    who = _actor(actor)
    vs, row = _staff_outcome(db, session_id)
    said = (note or "").strip()[:1000] or None
    given = {k: v for k, v in (("refurb_cost", refurb_cost), ("list_price", list_price),
                               ("sold_price", sold_price), ("sold_on", sold_on)) if v not in (None, "")}
    if not given:
        raise OutcomeError("nothing_to_record", "Enter at least one of refurbishment cost, list price or sold price.")
    # Check everything before changing anything, so a refusal leaves no trace.
    cost = _num(refurb_cost) if "refurb_cost" in given else None
    if "refurb_cost" in given and (cost is None or cost < 0):
        raise OutcomeError("bad_amount", "Refurbishment cost must be zero or more.")
    listed = _money(list_price, "List price") if "list_price" in given else None
    sold = _money(sold_price, "Sold price") if "sold_price" in given else None
    sold_date = _when(sold_on, "Sold date") if "sold_on" in given else None

    if "refurb_cost" in given:
        row.refurb_cost = round(cost, 2)
        _staff_event(db, vs, "refurbishment", who, row.refurb_cost, {"note": said} if said else None)
    if listed is not None:
        row.list_price = listed
    if sold is not None:
        row.sold_price = sold
    if "sold_on" in given or "sold_price" in given:
        row.sold_at = sold_date or row.sold_at or _now()
    if {"list_price", "sold_price", "sold_on"} & set(given):
        row.resale_by = who
        _staff_event(db, vs, "resale", who, row.sold_price if "sold_price" in given else row.list_price,
                     {"list_price": row.list_price, "sold_price": row.sold_price, "sold_at": _iso(row.sold_at),
                      "note": said})
    db.flush()
    return row


def inspection_from_partner(db: Session, credit: Any, *, actor: str, passed: bool,
                            note: str | None = None) -> None:
    """A partner credit was inspected on the partner ops page: mirror it into
    the outcome ledger. Never raises; the partner action has already happened."""
    try:
        with db.begin_nested():
            offered = _num(getattr(credit, "offered_amount", None))
            agreed = _num(getattr(credit, "agreed_amount", None))
            if not passed:
                result = "failed"
            elif agreed is not None and offered is not None and agreed < offered:
                result = "repriced"
            else:
                result = "pass"
            record_inspection(db, credit.valuation_session_id, result=result, actor=actor,
                              final_price=agreed if passed else None, note=note)
        db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"outcome ledger: partner inspection not mirrored: {e}")
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def sync_resale_from_stock_sheet(db: Session, sales_rows: list[dict]) -> int:
    """Fill list price, sold price and sold date for outcomes whose stock
    serial appears in *sales_rows* (rows of the stock sheet as dicts). Only
    empty fields are filled, so a figure a person typed is never overwritten.

    Not scheduled yet: the stock sheet has no "Sold Price" column today
    (roadmap 5.5). Returns how many outcomes were updated.
    """
    def pick(row: dict, *names: str) -> Any:
        lowered = {str(k).strip().lower(): v for k, v in row.items()}
        for name in names:
            v = lowered.get(name)
            if v not in (None, ""):
                return v
        return None

    by_serial: dict[str, dict] = {}
    for r in sales_rows or []:
        serial = str(pick(r, "product serial number", "serial number", "stock_serial", "serial") or "").strip()
        if serial:
            by_serial[serial.lower()] = r
    if not by_serial:
        return 0
    updated = 0
    rows = db.query(EvaluationOutcome).filter(EvaluationOutcome.stock_serial.isnot(None)).all()
    for row in rows:
        r = by_serial.get(str(row.stock_serial).strip().lower())
        if r is None:
            continue
        changed = False
        list_price = _num(pick(r, "list price", "selling price", "selling_price", "list_price"))
        sold_price = _num(pick(r, "sold price", "sold_price"))
        sold_raw = pick(r, "sold date", "date sold", "sold_at")
        if row.list_price is None and list_price and list_price > 0:
            row.list_price, changed = list_price, True
        if row.sold_price is None and sold_price and sold_price > 0:
            row.sold_price, changed = sold_price, True
        if row.sold_at is None and sold_raw:
            try:
                row.sold_at, changed = _when(sold_raw, "Sold date"), True
            except OutcomeError:
                pass
        if changed:
            updated += 1
            db.add(OfferEvent(session_key=row.valuation_session_id, valuation_session_id=row.valuation_session_id,
                              event_type="resale", actor="system", amount=row.sold_price or row.list_price,
                              data={"source": "stock_sheet", "stock_serial": row.stock_serial}))
    if updated:
        db.flush()
    return updated


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
def outcome_dict(row: EvaluationOutcome | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {
        "engine_version": row.engine_version, "policy_version": row.policy_version,
        "policy_arm": row.policy_arm, "offer_propensity": row.offer_propensity,
        "engine_decision": row.engine_decision, "engine_offer": row.engine_offer,
        "offer_shown": row.offer_shown, "shadow_offer": row.shadow_offer,
        "confidence": row.confidence, "reference_new_price": row.reference_new_price,
        "reference_level": row.reference_level, "asking_price": row.asking_price,
        "category": row.category, "portal": row.portal, "country": row.country, "currency": row.currency,
        "is_test": bool(row.is_test),
        "customer_decision": row.customer_decision, "rejection_option": row.rejection_option,
        "accepted_amount": row.accepted_amount, "counter_amount": row.counter_amount,
        "decided_at": _iso(row.decided_at),
        "team_price": row.team_price, "team_price_by": row.team_price_by,
        "team_price_at": _iso(row.team_price_at), "team_price_note": row.team_price_note,
        "inspection_result": row.inspection_result, "inspected_grade": row.inspected_grade,
        "inspected_working": row.inspected_working, "inspected_defects": row.inspected_defects or [],
        "model_confirmed": row.model_confirmed, "inspection_final_price": row.inspection_final_price,
        "inspected_by": row.inspected_by, "inspected_at": _iso(row.inspected_at),
        "purchase_price": row.purchase_price, "purchased_at": _iso(row.purchased_at),
        "purchase_by": row.purchase_by, "stock_serial": row.stock_serial,
        "refurb_cost": row.refurb_cost, "list_price": row.list_price, "sold_price": row.sold_price,
        "sold_at": _iso(row.sold_at), "resale_by": row.resale_by,
        "updated_at": _iso(row.updated_at),
    }


def _currency(vs: ValuationSession, row: EvaluationOutcome | None) -> str:
    return ((row.currency if row is not None else None) or vs.currency_code
            or str(get_currency_config(vs.country)["code"]))


def _queue_item(vs: ValuationSession, row: EvaluationOutcome | None, now: datetime) -> dict[str, Any]:
    created = _aware(vs.created_at)
    snapshot = vs.valuation_snapshot if isinstance(vs.valuation_snapshot, dict) else {}
    photos = len(vs.image_s3_keys or []) or int((snapshot.get("inputs") or {}).get("photos") or 0)
    return {
        "session_id": vs.id, "session_ref": vs.id[:8],
        "created_at": _iso(created),
        "age_hours": round((now - created).total_seconds() / 3600.0, 1) if created else None,
        "category": vs.category, "brand": vs.brand, "model": vs.model,
        "age_years": vs.age_years, "condition_grade": vs.condition_grade,
        "size": f"{vs.size_value:g} {vs.size_unit}" if vs.size_value and vs.size_unit else None,
        "photos": photos,
        "currency": _currency(vs, row), "country": normalise_country(vs.country),
        "engine_offer": row.engine_offer if row is not None else vs.opening_offer,
        "offer_shown": row.offer_shown if row is not None else None,
        "shadow_offer": row.shadow_offer if row is not None else None,
        "asking_price": vs.seller_asking_price,
        "new_price": vs.retail_price,
        "confidence": vs.confidence_score,
        "engine_decision": (row.engine_decision if row is not None else None) or vs.decision,
        "customer_decision": row.customer_decision if row is not None else None,
        "team_price": row.team_price if row is not None else None,
        "team_price_by": row.team_price_by if row is not None else None,
        "inspection_result": row.inspection_result if row is not None else None,
        "purchase_price": row.purchase_price if row is not None else None,
        "partner": vs.partner_id,
        "customer_name": vs.seller_name, "customer_phone": vs.seller_phone,
    }


QUEUE_VIEWS = ("awaiting", "needs_price", "undecided", "all")


def queue(db: Session, *, view: str = "awaiting", days: int = 30, limit: int = 100,
          include_tests: bool = False) -> list[dict[str, Any]]:
    """Recent evaluations, newest first.

    awaiting     no team price yet, or no customer decision yet (the default)
    needs_price  no team price yet
    undecided    the customer has not decided (or only "no_response")
    all          everything in the period
    """
    if view not in QUEUE_VIEWS:
        raise OutcomeError("bad_view", "View must be awaiting, needs_price, undecided or all.")
    now = _now()
    since = now - timedelta(days=max(1, min(int(days or 30), 3650)))
    pairs = (
        db.query(ValuationSession, EvaluationOutcome)
        .outerjoin(EvaluationOutcome, EvaluationOutcome.valuation_session_id == ValuationSession.id)
        .filter(ValuationSession.created_at >= since)
        .order_by(ValuationSession.created_at.desc())
        .limit(max(1, min(int(limit or 100), 500)) * 4)
        .all()
    )
    out: list[dict[str, Any]] = []
    for vs, row in pairs:
        if not include_tests and is_test_row(vs.model, vs.seller_name):
            continue
        no_price = row is None or row.team_price is None
        undecided = row is None or row.customer_decision in (None, NO_RESPONSE)
        if view == "needs_price" and not no_price:
            continue
        if view == "undecided" and not undecided:
            continue
        if view == "awaiting" and not (no_price or undecided):
            continue
        out.append(_queue_item(vs, row, now))
        if len(out) >= max(1, min(int(limit or 100), 500)):
            break
    return out


def timeline(db: Session, session_id: str) -> dict[str, Any]:
    """One evaluation, start to finish: the item, the offer-time snapshot,
    every event in order, and the outcome so far."""
    vs = find_session(db, session_id)
    if vs is None:
        raise OutcomeError("not_found", "No evaluation with that reference.")
    row = _outcome(db, vs.id)
    events = (
        db.query(OfferEvent)
        .filter(OfferEvent.valuation_session_id == vs.id)
        .order_by(OfferEvent.created_at, OfferEvent.id)
        .all()
    )
    item = _queue_item(vs, row, _now())
    item.update({
        "decision_reason": vs.decision_reason, "defects": vs.defects or [],
        "risk_score": vs.risk_score, "image_quality_score": vs.image_quality_score,
        "partner_source": vs.partner_source, "engine_version": vs.engine_version,
    })
    return {
        "evaluation": item,
        "snapshot": vs.valuation_snapshot if isinstance(vs.valuation_snapshot, dict) else None,
        "events": [
            {"type": e.event_type, "actor": e.actor, "amount": e.amount, "step": e.step,
             "data": e.data, "at": _iso(e.created_at)}
            for e in events
        ],
        "outcome": outcome_dict(row),
        "defect_options": list(INSPECTION_DEFECTS),
    }


def _median(values: list[float]) -> float | None:
    vals = [v for v in values if v is not None]
    return round(statistics.median(vals), 2) if vals else None


def _versus(rows: list[EvaluationOutcome], target: str) -> dict[str, Any]:
    """Engine offer and shadow offer against *target* (team_price or
    purchase_price), on the evaluations that have all the figures needed."""
    pairs = [(r.engine_offer, r.shadow_offer, getattr(r, target)) for r in rows
             if (getattr(r, target) or 0) > 0 and (r.engine_offer or 0) > 0]
    n = len(pairs)
    out: dict[str, Any] = {"n": n, f"median_{target}": None, "median_engine_offer": None,
                           "median_shadow_offer": None, "engine_to_target": None, "shadow_to_target": None,
                           "engine_abs_error_pct": None, "shadow_abs_error_pct": None, "closer": None}
    if not n:
        return out
    out[f"median_{target}"] = _median([t for _, _, t in pairs])
    out["median_engine_offer"] = _median([e for e, _, _ in pairs])
    out["engine_to_target"] = round(statistics.median([e / t for e, _, t in pairs]), 3)
    out["engine_abs_error_pct"] = round(statistics.median([abs(e - t) / t for e, _, t in pairs]) * 100, 1)
    shadowed = [(s, t) for _, s, t in pairs if s is not None]
    if shadowed:
        out["median_shadow_offer"] = _median([s for s, _ in shadowed])
        out["shadow_to_target"] = round(statistics.median([s / t for s, t in shadowed]), 3)
        out["shadow_abs_error_pct"] = round(statistics.median([abs(s - t) / t for s, t in shadowed]) * 100, 1)
        e_err, s_err = out["engine_abs_error_pct"], out["shadow_abs_error_pct"]
        out["closer"] = "tie" if e_err == s_err else ("shadow" if s_err < e_err else "engine")
    return out


def _decision_counts(rows: list[EvaluationOutcome]) -> dict[str, int]:
    counts = {ACCEPTED: 0, REJECTED: 0, COUNTERED: 0, TALK_TO_TEAM: 0, NO_RESPONSE: 0, "undecided": 0}
    for r in rows:
        counts[r.customer_decision if r.customer_decision in counts else "undecided"] += 1
    return counts


def _block(rows: list[EvaluationOutcome]) -> dict[str, Any]:
    return {
        "evaluations": len(rows),
        "offers_shown": sum(1 for r in rows if r.offer_shown is not None),
        "team_priced": sum(1 for r in rows if (r.team_price or 0) > 0),
        "purchased": sum(1 for r in rows if (r.purchase_price or 0) > 0),
        "decisions": _decision_counts(rows),
        "vs_team_price": _versus(rows, "team_price"),
        "vs_purchase_price": _versus(rows, "purchase_price"),
    }


def summary(db: Session, *, days: int = 90, country: str = "KE") -> dict[str, Any]:
    """Engine versus team, for one market (figures in one currency only).

    Counts by customer decision; the median engine offer and the median
    shadow offer against the team price and against the purchase price;
    overall, by category and by week. Test rows are left out.
    """
    code = normalise_country(country)
    days = max(1, min(int(days or 90), 3650))
    since = _now() - timedelta(days=days)
    rows = (
        db.query(EvaluationOutcome)
        .filter(EvaluationOutcome.created_at >= since, EvaluationOutcome.country == code,
                EvaluationOutcome.is_test.is_(False))
        .order_by(EvaluationOutcome.created_at)
        .all()
    )
    live_mode = pricing_settings.current().asking_price_mode
    rows_by_mode = {"blend": 0, "cap_only": 0}
    by_category: dict[str, list[EvaluationOutcome]] = {}
    by_week: dict[str, list[EvaluationOutcome]] = {}
    for r in rows:
        # policy_version ends in the mode that was live ("value-v1/recommended/blend").
        mode = str(r.policy_version or "").rsplit("/", 1)[-1]
        if mode in rows_by_mode:
            rows_by_mode[mode] += 1
        by_category.setdefault(r.category or "unknown", []).append(r)
        created = _aware(r.created_at) or _now()
        monday = (created - timedelta(days=created.weekday())).date()
        by_week.setdefault(monday.isoformat(), []).append(r)
    return {
        "country": code,
        "currency": str(get_currency_config(code)["code"]),
        "days": days,
        "generated_at": _iso(_now()),
        "shadow": {"value_weight": SHADOW_VALUE_WEIGHT, "asking_weight": SHADOW_ASKING_WEIGHT,
                   "ask_ratio": SHADOW_ASK_RATIO, "ceiling": SHADOW_CEILING,
                   "live_asking_price_mode": live_mode,
                   # Which figure the shadow column holds for evaluations made
                   # now, and how many rows in the period were made under each
                   # live mode (their shadow holds the other one).
                   "holds": "cap_only" if live_mode == "blend" else "blend",
                   "rows_by_live_mode": rows_by_mode,
                   "note": "The shadow offer is measured only. It is never shown to a customer."},
        "overall": _block(rows),
        "by_category": [{"category": c, **_block(rs)}
                        for c, rs in sorted(by_category.items(), key=lambda kv: (-len(kv[1]), kv[0]))],
        "by_week": [{"week_start": w, **_block(rs)} for w, rs in sorted(by_week.items(), reverse=True)],
    }


# ---------------------------------------------------------------------------
# For the ratio calibrator
# ---------------------------------------------------------------------------
def team_priced_rows_for_calibration(db: Session, *, since_days: int = 365,
                                     country: str = "KE") -> list[dict[str, Any]]:
    """Team-priced evaluations in the shape ``compute_calibrated_ratios``
    (services/reference_data_service.py) reads from the tracker sheet: one
    dict per row with the same keys it looks up by header name.

        item            "Samsung RT34K refrigerator" (its category inference
                        reads this text, as it does for a sheet row)
        model           model code
        category        the category slug, already known here
        age             years, as a number
        condition       grade letter A to D
        new_price       the new price estimate stored at offer time
        internal_price  the team price
        final_price     the purchase price, when the item was bought

    The calibrator does NOT read these yet. It still learns only from the
    tracker sheet, which has had no team price since 27 Sep 2026. Whether and
    how these rows feed the ratios is a policy decision (a separate research
    task); see the TODO in compute_calibrated_ratios. Kenya only by default,
    because the ratios are Kenyan. Test rows are left out.
    """
    code = normalise_country(country)
    since = _now() - timedelta(days=max(1, int(since_days or 365)))
    pairs = (
        db.query(EvaluationOutcome, ValuationSession)
        .join(ValuationSession, ValuationSession.id == EvaluationOutcome.valuation_session_id)
        .filter(EvaluationOutcome.team_price.isnot(None), EvaluationOutcome.team_price > 0,
                EvaluationOutcome.is_test.is_(False), EvaluationOutcome.country == code,
                EvaluationOutcome.created_at >= since)
        .order_by(EvaluationOutcome.created_at)
        .all()
    )
    out: list[dict[str, Any]] = []
    for row, vs in pairs:
        label = str(vs.category or "").replace("_", " ").strip()
        out.append({
            "item": " ".join(p for p in ((vs.brand or "").strip(), (vs.model or "").strip(), label) if p),
            "model": vs.model or "",
            "category": vs.category or "",
            "age": vs.age_years,
            # The calibrator knows A to D only: N (new, never used) is sent as A.
            "condition": vp.legacy_grade(vs.condition_grade)[:1],
            "new_price": row.reference_new_price or vs.retail_price,
            "internal_price": row.team_price,
            "final_price": row.purchase_price,
            # Not sheet columns, kept so a row can be traced and filtered.
            "ai_price": row.engine_offer,
            "date": _iso(row.team_price_at or row.created_at),
            "session_ref": row.valuation_session_id[:8],
            "priced_by": row.team_price_by,
            "source": "outcome_ledger",
        })
    return out
