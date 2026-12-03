"""The new-price lookup under the Nov 2026 policy: how Gemini and Sonar are
combined (never the lower of two) and the widened sanity bands.

The rule itself (thresholds, three or more candidates) is tested as a pure
function in test_value_policy.py; here it is the lookup that uses it.
"""

from __future__ import annotations

import math

import pytest

from greenbay_ai_evaluator.engine import value_policy as vp
from greenbay_ai_evaluator.services import market_price_service as mps
from greenbay_ai_evaluator.services.market_price_service import InternetPriceResult


def _providers(monkeypatch, gemini, sonar, g_conf=60.0, s_conf=60.0):
    monkeypatch.setattr(mps, "gemini_price_research", lambda **kw: InternetPriceResult(
        launch_price=gemini, confidence=g_conf if gemini else 0.0,
        status=mps.LOOKUP_OK if gemini else mps.LOOKUP_NULL_PRICE, sources=[{"title": "g", "url": "https://g"}]))
    monkeypatch.setattr(mps, "sonar_price_research", lambda **kw: InternetPriceResult(
        launch_price=sonar, confidence=s_conf if sonar else 0.0,
        status=mps.LOOKUP_OK if sonar else mps.LOOKUP_NULL_PRICE, sources=[{"title": "s", "url": "https://s"}]))


def _lookup(category="refrigerator", country="KE"):
    return mps.search_internet_price(brand="Samsung", model="RT34", category=category, country=country)


# ---------------------------------------------------------------------------
# Two sources
# ---------------------------------------------------------------------------
class TestCombination:
    def test_within_25_percent_is_the_geometric_mean_and_more_certain(self, monkeypatch):
        _providers(monkeypatch, 64_000, 66_000)
        res = _lookup()
        assert res.launch_price == pytest.approx(math.sqrt(64_000 * 66_000), abs=0.01)
        assert res.agreement == vp.PRICE_AGREE and res.confidence == 75.0
        assert res.provider_prices == {"gemini": 64_000, "sonar": 66_000}
        assert len(res.sources) == 2

    def test_25_to_60_percent_apart_is_flagged_with_lower_confidence(self, monkeypatch):
        _providers(monkeypatch, 40_000, 58_000, g_conf=70.0, s_conf=55.0)
        res = _lookup()
        assert res.launch_price == pytest.approx(math.sqrt(40_000 * 58_000), abs=0.01)
        assert res.launch_price > 40_000      # the old rule took 40,000, the lower one
        assert res.agreement == vp.PRICE_UNCERTAIN and res.confidence == 55.0

    def test_beyond_60_percent_is_a_variant_mix_up(self, monkeypatch):
        # A premium washer-dryer (136,999) against a plain 8 kg washer (50,000).
        _providers(monkeypatch, 136_999, 50_000)
        res = _lookup("washing_machine")
        assert res.agreement == vp.PRICE_CONFLICT and res.confidence <= 30.0
        assert 50_000 < res.launch_price < 136_999
        assert res.combination["spread"] > 1.6 and "person" in res.combination["how"]

    def test_never_the_lower_of_the_two(self, monkeypatch):
        for g, s in ((40_000, 44_000), (40_000, 57_000), (40_000, 90_000), (90_000, 40_000)):
            _providers(monkeypatch, g, s)
            assert _lookup().launch_price > min(g, s), (g, s)

    def test_one_source(self, monkeypatch):
        _providers(monkeypatch, 40_000, None)
        res = _lookup()
        assert (res.launch_price, res.agreement) == (40_000, vp.PRICE_SINGLE)
        _providers(monkeypatch, None, 41_000)
        assert (_lookup().launch_price, _lookup().agreement) == (41_000, vp.PRICE_SINGLE)

    def test_no_source(self, monkeypatch):
        _providers(monkeypatch, None, None)
        res = _lookup()
        assert res.launch_price is None and res.agreement == vp.PRICE_NONE


# ---------------------------------------------------------------------------
# Sanity bands
# ---------------------------------------------------------------------------
class TestSanityBands:
    def test_upper_limits(self):
        assert mps._PRICE_SANITY["refrigerator"][1] == mps._PRICE_SANITY["fridge"][1] == 600_000
        assert mps._PRICE_SANITY["tv"][1] == mps._PRICE_SANITY["tv_monitor"][1] == 800_000
        assert mps._PRICE_SANITY["washing_machine"][1] == 300_000
        assert mps._PRICE_SANITY["cooker"][1] == mps._PRICE_SANITY["cooker_oven"][1] == 350_000
        assert mps._PRICE_SANITY["microwave"][1] == 80_000

    def test_a_side_by_side_fridge_is_no_longer_thrown_away(self):
        # They retail at 227,000 to 395,000 in Kenya; the old limit was 300,000.
        lo, hi = mps._sanity_band_for("refrigerator", "KES")
        assert lo <= 395_000 <= hi

    def test_bands_are_converted_for_other_currencies(self):
        _, hi = mps._sanity_band_for("refrigerator", "UGX")
        assert hi == pytest.approx(600_000 / 0.0357)
        assert mps._two_source_limit_for("refrigerator", "UGX") == pytest.approx(300_000 / 0.0357)
        assert mps._two_source_limit_for("microwave", "KES") is None

    def test_above_the_old_limit_two_agreeing_sources_are_required(self, monkeypatch):
        _providers(monkeypatch, 390_000, 395_000)
        agreed = _lookup()
        assert agreed.agreement == vp.PRICE_AGREE and agreed.launch_price > 300_000

        _providers(monkeypatch, 390_000, None)
        alone = _lookup()
        assert alone.launch_price == 390_000                     # kept as an indication
        assert alone.agreement == mps.NEEDS_SECOND_SOURCE and alone.confidence <= 30.0

        _providers(monkeypatch, 390_000, 290_000)                # 34% apart: flagged, not agreed
        assert _lookup().agreement == mps.NEEDS_SECOND_SOURCE

    def test_under_the_old_limit_one_source_is_enough(self, monkeypatch):
        _providers(monkeypatch, 290_000, None)
        assert _lookup().agreement == vp.PRICE_SINGLE
        _providers(monkeypatch, 600_000, None)
        assert _lookup("tv_monitor").agreement == mps.NEEDS_SECOND_SOURCE   # TVs: above 500,000
