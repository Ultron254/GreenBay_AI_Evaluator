"""The real /evaluate handler under the Nov 2026 value policy, offline: what
reaches the engine from the lookups, the switches, the two other markets, and
the route's side of the condition rules (the seller's grade against the
photos, and what the vision model's observations may and may not do).
"""

from __future__ import annotations

import pytest

from greenbay_ai_evaluator.api import router
from greenbay_ai_evaluator.engine import value_policy as vp
from greenbay_ai_evaluator.models.evaluator_models import ValuationSession
from greenbay_ai_evaluator.services.market_price_service import InternetPriceResult
from greenbay_ai_evaluator.tests.test_markets import _req as market_req, calls, db  # noqa: F401 (fixtures)
from greenbay_ai_evaluator.tests.test_partners import kenya  # noqa: F401 (fixture)


def _stored(db, out) -> ValuationSession:  # noqa: F811
    """The evaluation as staff see it. An item that goes to a person carries no
    figure and no engine reason in the customer's response (30 Nov 2026), so
    those are read from the stored row."""
    return db.query(ValuationSession).filter(ValuationSession.id == out.session_id).one()


def _internet(price, agreement="", **extra):
    def fn(**k):
        return InternetPriceResult(launch_price=price, confidence=70, currency="KES", status="ok",
                                   sources=[], providers={}, agreement=agreement, **extra)
    return fn


class TestEvaluateRoute:
    def test_a_verified_price_is_priced_by_the_engine(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
        out = router.evaluate_trade_in(market_req("KE", defects=[]), db)
        # 65,000 x 0.46 x exp(-0.07 x 1.5) x (65,000 / 35,000)^-0.30 = 22,356
        assert out.opening_offer == 22_500 and out.decision == "negotiate" and out.confidence_score >= 80
        assert out.price_verification["new_price_agreement"] == "agree"
        assert out.acquisition_ceiling == 27_000 and out.walkaway_limit == out.opening_offer

    def test_cosmetic_chips_do_not_lower_the_offer(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
        # The request ticks "Scratches". Dents, rust or stains go to a person
        # since 3 Dec 2026 (TestVisibleWearGoesToAPerson).
        scratched = router.evaluate_trade_in(market_req("KE"), db)
        assert scratched.opening_offer == 22_500 and scratched.decision == "negotiate"

    def test_a_conflict_between_sources_goes_to_a_person(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_CONFLICT))
        out = router.evaluate_trade_in(market_req("KE"), db)
        assert out.decision == "review" and out.confidence_score < 80 and out.opening_offer is None
        row = _stored(db, out)
        assert row.opening_offer > 0 and "more than 60% apart" in row.decision_reason

    def test_over_60000_new_one_source_goes_to_a_person(self, db, kenya, monkeypatch):  # noqa: F811
        # 30 Nov 2026: one source is enough up to KES 60,000 new; above it both
        # must have answered and agree within 25%.
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_SINGLE))
        out = router.evaluate_trade_in(market_req("KE", defects=[]), db)
        row = db.query(ValuationSession).filter(ValuationSession.id == out.session_id).one()
        assert out.decision == "review" and out.confidence_score < 80
        assert "costs over KES 60,000 new and only one price source found it" in row.decision_reason
        assert row.opening_offer == 22_500   # the figure staff see is unchanged

    def test_up_to_60000_new_one_source_is_enough(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(58_000, vp.PRICE_SINGLE))
        out = router.evaluate_trade_in(market_req("KE", defects=[]), db)
        assert out.decision == "negotiate" and out.confidence_score >= 80 and out.opening_offer > 0

    def test_no_lookup_answer_is_a_guess_and_goes_to_a_person(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(None))
        out = router.evaluate_trade_in(market_req("KE"), db)
        assert out.decision == "review" and out.confidence_score <= 60
        assert out.opening_offer is None                  # nothing for the customer's browser
        row = _stored(db, out)
        assert row.opening_offer > 0                      # the deploy check reads this from the staff route
        assert "wizard's guess for the category" in row.decision_reason

    def test_over_the_auto_offer_limit_goes_to_a_person(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(215_000, vp.PRICE_AGREE))
        # This test is about the limit on the OFFER; lift the separate limit on
        # the item's new price (tested in TestPremiumItemsGoToAPerson).
        monkeypatch.setattr(vp, "AUTO_OFFER_MAX_NEW_PRICE_KES", 1_000_000.0)
        out = router.evaluate_trade_in(market_req("KE", age_years=0.5), db)
        assert out.decision == "review" and out.opening_offer is None
        assert _stored(db, out).opening_offer > 40_000
        monkeypatch.setenv("AUTO_OFFER_MAX_KES", "90000")
        assert router.evaluate_trade_in(market_req("KE", age_years=0.5), db).decision == "negotiate"

    def test_the_preset_switch_reaches_the_route(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
        offers = {}
        for preset in ("conservative", "recommended", "generous"):
            monkeypatch.setenv("PRICING_PRESET", preset)
            offers[preset] = router.evaluate_trade_in(market_req("KE"), db).opening_offer
        assert offers["conservative"] < offers["recommended"] < offers["generous"]

    def test_a_model_row_in_the_matrix_is_weak_evidence(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
        plain = router.evaluate_trade_in(market_req("KE"), db).opening_offer
        monkeypatch.setattr(router, "lookup_matrix", lambda **k: {
            "match_type": "model", "recommended_min": 32_000, "recommended_max": 34_000,
            "age_mid_years": 1.5, "grade_letter": "B"})
        with_row = router.evaluate_trade_in(market_req("KE"), db)
        assert plain < with_row.opening_offer <= plain * 1.07
        monkeypatch.setattr(router, "lookup_matrix", lambda **k: {
            "match_type": "brand_size", "recommended_min": 32_000, "recommended_max": 34_000,
            "age_mid_years": 1.5, "grade_letter": "B"})
        assert router.evaluate_trade_in(market_req("KE"), db).opening_offer == plain

    def test_a_stock_median_is_not_the_base(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
        plain = router.evaluate_trade_in(market_req("KE"), db).opening_offer
        for kind in ("exact_model", "brand_category_size", "brand_category"):
            monkeypatch.setattr(router, "lookup_sales_stock", lambda _k=kind, **k: {
                "match_type": _k, "median_selling_price": 9_000, "count": 5})
            assert router.evaluate_trade_in(market_req("KE"), db).opening_offer == plain, kind

    def test_closed_deals_do_not_cap_or_floor(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
        plain = router.evaluate_trade_in(market_req("KE"), db).opening_offer
        for avg in (4_000, 90_000):
            monkeypatch.setattr(router, "get_historical_price", lambda _a=avg, **k: {
                "price": _a, "confidence": 80, "data_points": 3})
            assert router.evaluate_trade_in(market_req("KE"), db).opening_offer == plain

    def test_the_brand_table_is_ignored(self, db, kenya, monkeypatch):  # noqa: F811
        from greenbay_ai_evaluator.models.evaluator_models import PricingPolicy

        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
        plain = router.evaluate_trade_in(market_req("KE"), db).opening_offer
        row = db.query(PricingPolicy).one()
        row.brand_premium_json = {"Samsung": 1.10, "Mika": 0.82}
        db.commit()
        assert router.evaluate_trade_in(market_req("KE"), db).opening_offer == plain

    def test_a_ten_year_old_grade_a_item_keeps_its_grade(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
        out = router.evaluate_trade_in(market_req("KE", age_years=10, condition_grade="A", defects=[]), db)
        assert out.condition_grade == "A"                 # was capped to C by the age rule
        assert out.decision == "review"                   # over 5 years: a person decides

    def test_uganda_and_nigeria_use_the_same_policy_and_show_the_offer_as_kenya_does(self, db, calls):  # noqa: F811
        # 30 Nov 2026: the same flow as Kenya. These meet the engine's own
        # conditions (verified new price, 2 years old, no fault, a bought
        # category, within the limits), so the customer is shown the offer.
        for country, new, step in (("UG", 1_800_000, 10_000), ("NG", 700_000, 5_000)):
            out = router.evaluate_trade_in(market_req(country, defects=[]), db)
            scale = router.local_units_per_kes(country)
            expected = vp.value_target("refrigerator", new, 2, "B", kes_scale=scale)[0]
            assert out.opening_offer == vp.round_offer(expected, step), country
            assert out.decision == "negotiate" and out.confidence_score >= 80
            # the same share of new as a Kenyan item of the same KES price
            ke_share = vp.value_target("refrigerator", new / scale, 2, "B")[0] / (new / scale)
            assert expected / new == pytest.approx(ke_share, rel=1e-9)


# ---------------------------------------------------------------------------
# Photos: the grade, and what the vision model's notes may do
# ---------------------------------------------------------------------------
@pytest.fixture
def photos(kenya, monkeypatch):  # noqa: F811
    """Run /evaluate with one photo and a scripted vision answer."""
    box = {"vision": {"condition_grade": "B", "condition_score": 75, "defects": [], "photo_quality_score": 85}}

    async def analyze(**k):
        box["asked"] = k
        return dict(box["vision"])

    async def vertex(**k):
        return None

    import concurrent.futures

    import greenbay_ai_evaluator.services.vertex_ai_service as vx

    class _InlinePool:
        """The handler reads photos on a worker thread; here the call runs inline
        (the shared fixture replaces threading.Thread, which a real pool needs)."""

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def submit(self, fn, *a, **k):
            value = fn(*a, **k)

            class _Done:
                def result(self, timeout=None):
                    return value

            return _Done()

    monkeypatch.setattr(concurrent.futures, "ThreadPoolExecutor", _InlinePool)
    monkeypatch.setattr(router, "analyze_images", analyze)
    monkeypatch.setattr(router, "identify_product_multi", lambda **k: None)
    monkeypatch.setattr(vx, "vertex_evaluate", vertex)
    monkeypatch.setattr(router, "search_internet_price", _internet(65_000, vp.PRICE_AGREE))
    return box


def _with_photo(**kw):
    return market_req("KE", image_data=["data:image/jpeg;base64,aGVsbG8="], defects=[], **kw)


class TestPhotosAndGrade:
    def test_the_sellers_grade_stands_when_the_photos_are_one_grade_worse(self, db, photos):  # noqa: F811
        photos["vision"]["condition_grade"] = "B"
        out = router.evaluate_trade_in(_with_photo(condition_grade="A"), db)
        assert out.condition_grade == "A" and out.decision == "negotiate"

    def test_visible_wear_no_longer_turns_a_into_b(self, db, photos):  # noqa: F811
        photos["vision"].update(condition_grade="A", defects=[
            {"type": "scratch", "description": "Scratches on the left side panel", "severity": "medium"}])
        out = router.evaluate_trade_in(_with_photo(condition_grade="A"), db)
        assert out.condition_grade == "A" and out.decision == "negotiate"

    def test_two_grades_worse_goes_to_a_person_at_the_photo_grade(self, db, photos):  # noqa: F811
        photos["vision"]["condition_grade"] = "C"
        out = router.evaluate_trade_in(_with_photo(condition_grade="A"), db)
        assert out.condition_grade == "C" and out.decision == "review"
        assert "two grades below the seller's A" in _stored(db, out).decision_reason

    def test_vision_notes_are_stored_but_never_deducted(self, db, photos):  # noqa: F811
        clean = router.evaluate_trade_in(_with_photo(), db).opening_offer
        photos["vision"]["defects"] = [
            {"type": "cosmetic_wear", "description": "Light scuffing on the door handle", "severity": "low"},
            {"type": "missing_shelf", "description": "One shelf appears to be missing", "severity": "medium"},
            {"type": "dust", "description": "Dust on the rear grille", "severity": "medium"},
        ]
        out = router.evaluate_trade_in(_with_photo(), db)
        assert out.opening_offer == clean and out.decision == "negotiate"
        stored = db.query(ValuationSession).filter_by(id=out.session_id).one().defects
        assert [d["source"] for d in stored] == ["vision"] * 3

    def test_a_fault_seen_in_the_photos_goes_to_a_person(self, db, photos):  # noqa: F811
        working = router.evaluate_trade_in(_with_photo(), db).opening_offer
        photos["vision"]["defects"] = [
            {"type": "seal_damage", "description": "Torn door seal on the freezer compartment", "severity": "high"}]
        out = router.evaluate_trade_in(_with_photo(), db)
        row = _stored(db, out)
        assert out.decision == "review" and "functional fault" in row.decision_reason
        assert row.opening_offer == vp.round_offer(working * 0.50) and out.opening_offer is None

    def test_poor_photos_go_to_a_person_at_the_same_figure(self, db, photos):  # noqa: F811
        good = router.evaluate_trade_in(_with_photo(), db)
        photos["vision"]["photo_quality_score"] = 35
        poor = router.evaluate_trade_in(_with_photo(), db)
        assert _stored(db, poor).opening_offer == good.opening_offer and poor.decision == "review"
        assert poor.opening_offer is None

    def test_the_vision_model_is_not_told_to_grade_by_age(self, db, photos):  # noqa: F811
        router.evaluate_trade_in(_with_photo(age_years=10), db)
        assert photos["asked"]["age_years"] == 10   # still passed, as context only
