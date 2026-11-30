"""The four pricing switches the owner can change without a code change.

    PRICING_PRESET       recommended | conservative | generous   (default recommended)
    PRICING_TV_PRESET    "" | recommended | conservative | generous
                         (default "": TVs follow PRICING_PRESET. "generous" pays TVs at
                         what staff pay today, 61% of new at six months, and leaves
                         every other category alone)
    ASKING_PRICE_MODE    cap_only | blend                        (default blend)
                         blend: the research's full rule. An ask above our value may
                         lift the offer by at most 20% of our value, never above the
                         ask. cap_only: the offer is never above the asking price and
                         an ask at or below our value is paid in full; a high ask
                         never lifts it. Whichever is not live is stored as the
                         shadow offer.
    AUTO_OFFER_MAX_KES   the largest offer the engine may show on its own
                         (default 40000; other markets convert it at their rate)

Each is read from the process environment first, then from the app settings (the .env
file), then the default. ``current()`` reads all four together, once per evaluation, so
one evaluation can never mix two settings. A value that is not recognised falls back
to the default and is logged; it never fails an evaluation.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from loguru import logger

from greenbay_ai_evaluator.engine import value_policy as vp


@dataclass(frozen=True)
class PricingSettings:
    preset: str = vp.DEFAULT_PRESET
    tv_preset: str = ""                    # "" = the same preset as everything else
    asking_price_mode: str = vp.DEFAULT_ASKING_MODE
    auto_offer_max_kes: float = vp.DEFAULT_AUTO_OFFER_MAX_KES

    def label(self) -> str:
        """Short text for the outcome ledger's policy_version (at most 40 characters)."""
        tv = f"+tv-{self.tv_preset}" if self.tv_preset and self.tv_preset != self.preset else ""
        return f"value-v1/{self.preset}{tv}/{self.asking_price_mode}"[:40]


DEFAULTS = PricingSettings()


def _raw(name: str) -> str:
    """The setting as text: environment, then the app settings object, then ''.
    A variable that is present in the environment wins even when it is empty
    (empty means "the default")."""
    value = os.environ.get(name)
    if value is not None:
        return str(value).strip()
    try:
        from app.config import get_settings

        found = getattr(get_settings(), name.lower(), None)
        return "" if found is None else str(found).strip()
    except Exception:  # noqa: BLE001, settings must never fail an evaluation
        return ""


def _choice(name: str, allowed: tuple[str, ...], default: str) -> str:
    raw = _raw(name).lower()
    if not raw:
        return default
    if raw in allowed:
        return raw
    logger.warning(f"{name}={raw!r} is not one of {', '.join(allowed)}; using {default!r}")
    return default


def current() -> PricingSettings:
    """The settings in force right now. Never raises."""
    preset = _choice("PRICING_PRESET", vp.PRESET_NAMES, vp.DEFAULT_PRESET)
    tv_preset = _choice("PRICING_TV_PRESET", vp.PRESET_NAMES, "")
    mode = _choice("ASKING_PRICE_MODE", vp.ASKING_MODES, vp.DEFAULT_ASKING_MODE)
    limit = vp.DEFAULT_AUTO_OFFER_MAX_KES
    raw_limit = _raw("AUTO_OFFER_MAX_KES")
    if raw_limit:
        try:
            parsed = float(raw_limit.replace(",", ""))
            if parsed > 0:
                limit = parsed
            else:
                logger.warning(f"AUTO_OFFER_MAX_KES={raw_limit!r} must be above zero; using {limit:,.0f}")
        except ValueError:
            logger.warning(f"AUTO_OFFER_MAX_KES={raw_limit!r} is not a number; using {limit:,.0f}")
    return PricingSettings(preset=preset, tv_preset=tv_preset, asking_price_mode=mode,
                           auto_offer_max_kes=limit)
