"""Shared test setup.

The four pricing switches (engine/pricing_settings.py) are read from the
environment and then from the app's .env file. Every test starts from the
documented defaults, so a developer's own .env can never change what a pricing
test asserts. A test that wants another value sets it with ``monkeypatch.setenv``.
"""

from __future__ import annotations

import pytest

PRICING_DEFAULTS = {
    "PRICING_PRESET": "recommended",
    "PRICING_TV_PRESET": "",              # empty: TVs follow PRICING_PRESET
    "ASKING_PRICE_MODE": "blend",
    "AUTO_OFFER_MAX_KES": "40000",
}


@pytest.fixture(autouse=True)
def pricing_switches_at_their_defaults(monkeypatch):
    for name, value in PRICING_DEFAULTS.items():
        monkeypatch.setenv(name, value)


@pytest.fixture
def plain_mika(monkeypatch):
    """Mika with no swap flow: the plain partner path (no figure on review,
    credit only on an automatic accept). Mika has had the Vision Plus flow
    since 14 Dec 2026; these tests keep the plain path covered."""
    from greenbay_ai_evaluator.partners.config import get_partner

    monkeypatch.setattr(get_partner("mika"), "flow", {})
