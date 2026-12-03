"""The one improved offer (Nov 2026).

A customer who is not happy with the price may be offered more, once. The
rule, decided by the owner:

    improved offer = the customer's own figure, when it is within the cap
                     the cap, when their figure is above it
    cap            = min(1.10 x opening offer, acquisition ceiling),
                     rounded DOWN to the market's rounding step

Rounding down is deliberate: rounding to the nearest step could pay more than
10% above the first offer (KES 8,000 x 1.10 = 8,800, nearest 500 is 9,000,
which is 12.5%). The cap is never below the opening offer, so a small offer
whose 10% is less than one step simply has no room to improve.

The browser works the same figure out to show it (frontend/app.js,
improvedOfferCap and improvedOfferFor: CHANGE BOTH TOGETHER), but the browser
is never trusted: the accept route clamps what it stores with
``clamp_accepted_amount`` below.

Pure functions, no I/O, so every rule here is tested directly.
"""

from __future__ import annotations

import math
from typing import Any

# The most the app may add to its first offer, as a fraction of that offer.
IMPROVED_OFFER_MAX_UPLIFT: float = 0.10


def _num(value: Any) -> float:
    """A finite float, or 0.0 for anything that is not one."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0.0
    return n if math.isfinite(n) else 0.0


def round_step_for(country: str | None) -> float:
    """The market's price granularity (KES 500, UGX 10,000, NGN 5,000)."""
    from greenbay_ai_evaluator.config import get_currency_config

    return float(get_currency_config(country or "KE")["round_step"])


def improved_offer_cap(
    opening_offer: Any,
    acquisition_ceiling: Any = None,
    round_step: Any = 1,
) -> float:
    """The most the app may pay after its one improvement.

    Never above 1.10 x the opening offer, never above the acquisition
    ceiling, and never below the opening offer itself.
    """
    base = _num(opening_offer)
    if base <= 0:
        return 0.0
    # Two decimals first: 15000 * 1.1 is 16500.000000000002 in binary floats.
    raw = round(base * (1.0 + IMPROVED_OFFER_MAX_UPLIFT), 2)
    ceiling = _num(acquisition_ceiling)
    if ceiling > 0:
        raw = min(raw, ceiling)
    step = _num(round_step)
    if step <= 0:
        step = 1.0
    cap = math.floor(raw / step + 1e-9) * step
    return float(max(cap, base))


def improved_offer(
    customer_price: Any,
    opening_offer: Any,
    acquisition_ceiling: Any = None,
    round_step: Any = 1,
) -> float | None:
    """What the app offers once the customer has named a price.

    Their own figure when it is within the cap, otherwise the cap. None when
    there is nothing to improve: no figure, no offer, or a figure the opening
    offer already covers.
    """
    asked = _num(customer_price)
    base = _num(opening_offer)
    if asked <= 0 or base <= 0 or asked <= base:
        return None
    return float(min(asked, improved_offer_cap(base, acquisition_ceiling, round_step)))


def clamp_accepted_amount(
    accepted_amount: Any,
    *,
    opening_offer: Any,
    acquisition_ceiling: Any = None,
    round_step: Any = 1,
    customer_price: Any = None,
    floor_amount: Any = None,
) -> float:
    """The amount the accept route may store for what the browser sent.

    *customer_price* is the figure the customer asked for (the one sent with
    the accept, else the asking price stored at evaluation). The improvement
    never goes above it. It can only lower the limit, never raise it, so a
    browser gains nothing by inventing one.

    *floor_amount* is a figure the customer was shown that can sit above the
    engine's own numbers (a partner credit floor). Accepting it is always
    allowed.

    An amount at or below the opening offer is stored as sent.
    """
    raw = _num(accepted_amount)
    if raw <= 0:
        return 0.0
    base = _num(opening_offer)
    if base > 0:
        limit = improved_offer_cap(base, acquisition_ceiling, round_step)
        asked = _num(customer_price)
        if asked > 0:
            limit = max(base, min(limit, asked))
    else:
        # No opening offer on the row: the ceiling is the only figure the
        # engine issued (unchanged from before the 10% rule).
        limit = _num(acquisition_ceiling)
    floor = _num(floor_amount)
    if floor > 0:
        limit = max(limit, floor)
    return float(min(raw, limit)) if limit > 0 else float(raw)


def listing_split(customer_price: Any, commission_pct: Any) -> tuple[float, float]:
    """(what the customer receives, GreenBay's platform fee) for a listing
    that sells at *customer_price*. The fee is taken only when it sells."""
    price = _num(customer_price)
    pct = _num(commission_pct)
    fee = round(price * pct / 100.0, 2)
    return round(price - fee, 2), fee
