"""The outcome ledger (v6.5): offer-time snapshot, shadow offer, event capture,
customer decisions, staff actions, the engine versus team summary, and the
Airtable AI price that is no longer overwritten.

Offline and deterministic: in-memory SQLite, the real /evaluate, accept-offer
and rejection-choice handlers with every network service replaced (the
fixtures from test_markets and test_partners), and FastAPI's TestClient for
the new routes. Nothing here calls production, sends email, or writes to
Airtable or Google Sheets.
"""

from __future__ import annotations

import importlib.util
import inspect
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import greenbay_ai_evaluator.api.router as router
from greenbay_ai_evaluator.api import outcome_router
from greenbay_ai_evaluator.api.security import verify_admin_key
from greenbay_ai_evaluator.config import get_currency_config
from greenbay_ai_evaluator.engine import offer_engine
from greenbay_ai_evaluator.engine.offer_engine import PricingPolicyData, compute_valuation
from greenbay_ai_evaluator.models.evaluator_models import ValuationSession
from greenbay_ai_evaluator.models.outcome_models import EvaluationOutcome, OfferEvent
from greenbay_ai_evaluator.models.partner_models import PartnerCredit
from greenbay_ai_evaluator.services import airtable_service
from greenbay_ai_evaluator.services import outcome_service as svc
from greenbay_ai_evaluator.services import reference_data_service as rds
from greenbay_ai_evaluator.services.market_price_service import InternetPriceResult
from greenbay_ai_evaluator.services.stage_timer import StageTimer
from greenbay_ai_evaluator.tests.test_markets import calls, db  # noqa: F401 (fixtures)
from greenbay_ai_evaluator.tests.test_partners import (  # noqa: F401 (fixtures)
    _req,
    engine_offers,
    kenya,
    sent_emails,
)

_BACKEND = Path(__file__).resolve().parents[2]
_FRONTEND = _BACKEND / "frontend"
_VERSIONS = _BACKEND / "alembic" / "versions"
_ADMIN = "admin-key-for-tests-0123456789"
_READONLY = "readonly-key-for-tests-9876543210"
_EM_DASH = "\u2014"
# The real function, kept before the autouse recorder below replaces it.
_REAL_PATCH_RECORD_FIELDS = airtable_service.patch_record_fields
_KEY = "11111111-2222-3333-4444-555555555555"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def airtable_patches(monkeypatch):
    """No test ever reaches Airtable: every patch is recorded here instead."""
    box: list[tuple[str, dict]] = []
    monkeypatch.setattr(airtable_service, "patch_record_fields",
                        lambda session_id, fields: box.append((session_id, dict(fields))) or True)
    return box


@pytest.fixture
def evidence(kenya, monkeypatch):  # noqa: F811
    """Every price source answers, so the snapshot has something to freeze."""
    def internet(**k):
        return InternetPriceResult(
            launch_price=65000, confidence=85, currency="KES", status="ok", sources=[],
            providers={"gemini": {"status": "ok", "detail": ""}, "sonar": {"status": "ok", "detail": ""}},
            provider_prices={"gemini": 64000.0, "sonar": 66000.0},
            provider_ms={"gemini": 1200.0, "sonar": 900.0},
            # 64,000 and 66,000 are within 25%: what the real lookup reports for
            # them. Over KES 60,000 new the engine needs this to price on its own.
            agreement="agree",
        )

    monkeypatch.setattr(rds, "_calibrated_ratios", {})  # the static ratio table, whatever ran before
    monkeypatch.setattr(router, "search_internet_price", internet)
    monkeypatch.setattr(router, "lookup_matrix", lambda **k: {
        "new_price": 70000, "recommended_min": 18000, "recommended_max": 22000,
        "age_mid_years": 2.5, "grade_letter": "B"})
    monkeypatch.setattr(router, "lookup_sales_stock", lambda **k: {
        "match_type": "exact_model", "median_selling_price": 30000, "count": 4})
    return kenya


def _evaluate(db, **kw):  # noqa: F811
    return router.evaluate_trade_in(_req(brand="Samsung", **kw), db)


def _outcome(db, session_id) -> EvaluationOutcome:  # noqa: F811
    db.expire_all()
    return db.query(EvaluationOutcome).filter_by(valuation_session_id=session_id).one()


def _events(db, session_id) -> list[OfferEvent]:  # noqa: F811
    return (db.query(OfferEvent).filter_by(valuation_session_id=session_id)
            .order_by(OfferEvent.id).all())


@pytest.fixture
def ops(db, monkeypatch):  # noqa: F811
    from app.database.db import get_db

    monkeypatch.setenv("DASHBOARD_KEY", _ADMIN)
    monkeypatch.setenv("READONLY_DASHBOARD_KEY", _READONLY)
    app = FastAPI()
    app.include_router(outcome_router.outcome_admin_router, prefix="/tradein")
    app.include_router(outcome_router.outcome_public_router, prefix="/tradein")
    app.include_router(router.evaluator_router, prefix="/tradein")
    app.dependency_overrides[get_db] = lambda: db
    c = TestClient(app)
    c.admin = {"X-Admin-Key": _ADMIN}
    c.ro = {"X-Admin-Key": _READONLY}
    return c


@pytest.fixture
def inline_threads(monkeypatch):
    import threading

    class _Inline:
        def __init__(self, target=None, daemon=None, **k):
            self._t = target

        def start(self):
            if self._t:
                self._t()

    monkeypatch.setattr(threading, "Thread", _Inline)


# ---------------------------------------------------------------------------
# tables and migration
# ---------------------------------------------------------------------------
class TestTablesAndMigration:
    def _load(self):
        path = _VERSIONS / "v6_5_0_add_outcome_ledger.py"
        spec = importlib.util.spec_from_file_location("v650", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _run_upgrade(self, engine):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        mod = self._load()
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                mod.upgrade()
        return mod

    def test_models_are_registered_with_the_evaluator_models(self):
        from app.database.db import Base

        assert {"offer_events", "evaluation_outcomes"} <= set(Base.metadata.tables)
        cols = set(Base.metadata.tables["valuation_sessions"].columns.keys())
        assert {"engine_version", "valuation_snapshot"} <= cols

    def test_migration_imports_and_chains_from_the_partner_revision(self):
        pytest.importorskip("alembic")
        mod = self._load()
        assert mod.revision == "v650_outcomes"
        assert mod.down_revision == "v650_listing_requests"

    def test_one_alembic_head(self):
        """The deploy runs `alembic upgrade head`, which refuses two heads. A
        second migration chained from v640_partners needs a merge revision."""
        revisions: dict[str, set[str]] = {}
        for path in _VERSIONS.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            rev = re.search(r'^revision\s*(?::[^=]+)?=\s*["\']([^"\']+)["\']', text, re.M)
            down = re.search(r"^down_revision\s*(?::[^=]+)?=\s*(.+)$", text, re.M)
            if rev:
                revisions[rev.group(1)] = set(re.findall(r'["\']([^"\']+)["\']', down.group(1) if down else ""))
        parents = set().union(*revisions.values())
        # v660_listing_digest (the weekly listing check-in email's once-a-week
        # record, 30 Nov 2026) chains from v650_outcomes and is now the head.
        # v670_partner_swap (Vision Plus swap decision and shop pick, 10 Dec 2026)
        # chains from v660_listing_digest and is now the head.
        assert set(revisions) - parents == {"v670_partner_swap"}

    def test_adds_columns_and_tables_and_is_idempotent(self):
        pytest.importorskip("alembic")
        from sqlalchemy import inspect as sa_inspect, text

        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE valuation_sessions (id VARCHAR(36) PRIMARY KEY, brand VARCHAR(100))"))
        self._run_upgrade(engine)
        self._run_upgrade(engine)  # a second run is a no-op, not an error
        insp = sa_inspect(engine)
        assert {"engine_version", "valuation_snapshot"} <= {c["name"] for c in insp.get_columns("valuation_sessions")}
        assert {"offer_events", "evaluation_outcomes"} <= set(insp.get_table_names())

    def test_migration_matches_the_models(self):
        pytest.importorskip("alembic")
        from sqlalchemy import inspect as sa_inspect, text

        from app.database.db import Base

        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE valuation_sessions (id VARCHAR(36) PRIMARY KEY)"))
        self._run_upgrade(engine)
        insp = sa_inspect(engine)
        for table in ("offer_events", "evaluation_outcomes"):
            model_cols = set(Base.metadata.tables[table].columns.keys())
            assert model_cols == {c["name"] for c in insp.get_columns(table)}, table
            model_idx = {i.name for i in Base.metadata.tables[table].indexes}
            assert model_idx == {i["name"] for i in insp.get_indexes(table)}, table

    def test_downgrade_removes_only_its_own(self):
        pytest.importorskip("alembic")
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from sqlalchemy import inspect as sa_inspect, text

        engine = create_engine("sqlite://")
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE valuation_sessions (id VARCHAR(36) PRIMARY KEY, brand VARCHAR(100))"))
        mod = self._run_upgrade(engine)
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                mod.downgrade()
        insp = sa_inspect(engine)
        assert {c["name"] for c in insp.get_columns("valuation_sessions")} == {"id", "brand"}
        assert "offer_events" not in insp.get_table_names()


# ---------------------------------------------------------------------------
# the shadow asking-aware offer
# ---------------------------------------------------------------------------
class TestShadowOffer:
    def test_the_constants_are_the_researched_ones(self):
        # Nov 2026: the research's full asking-price rule replaced the first
        # linear blend (0.25 x engine + 0.75 x 0.75 x ask).
        assert (svc.SHADOW_VALUE_WEIGHT, svc.SHADOW_ASKING_WEIGHT, svc.SHADOW_ASK_RATIO,
                svc.SHADOW_CEILING) == (0.40, 0.60, 0.77, 1.20)
        src = inspect.getsource(svc)
        assert "SHADOW" in src and "63 purchases" in src and "ASKING_PRICE_MODE" in src

    def test_blend(self):
        # value^0.4 x (0.77 x ask)^0.6 = 10,000^0.4 x 12,320^0.6 = 11,333.6, under the
        # 1.20 x value ceiling of 12,000, to the nearest 500
        out = svc.shadow_offer(engine_offer=10000, asking_price=16000, new_price=None,
                               category="refrigerator", round_step=500, value=10000)
        assert out["blend"] == pytest.approx(11333.6, abs=0.1) and out["offer"] == 11500
        assert out["capped_by"] == [] and out["basis"] == "asking_blend"
        assert out["cap_only_offer"] == 10000 and out["value"] == 10000
        assert out["weights"] == {"value": 0.4, "asking": 0.6, "ask_ratio": 0.77, "ceiling": 1.2}

    def test_the_lift_is_at_most_twenty_percent_of_our_value(self):
        out = svc.shadow_offer(engine_offer=10000, asking_price=90000, new_price=None,
                               category="refrigerator", round_step=500, value=10000)
        assert out["offer"] == 12000 and out["capped_by"] == ["value_ceiling"]

    def test_stays_at_our_value_until_077_of_the_ask_passes_it(self):
        out = svc.shadow_offer(engine_offer=10000, asking_price=12500, new_price=None,   # 0.77 x 12,500 = 9,625
                               category="refrigerator", round_step=500, value=10000)
        assert out["offer"] == 10000 == out["cap_only_offer"]

    def test_a_low_ask_is_paid_in_full(self):
        out = svc.shadow_offer(engine_offer=7000, asking_price=7000, new_price=None,
                               category="refrigerator", round_step=500, value=10000)
        assert out["offer"] == 7000 and "asking_price" in out["capped_by"]

    def test_without_a_value_the_engine_offer_stands_in(self):
        # An evaluation made before the value policy has no value figure.
        old = svc.shadow_offer(engine_offer=10000, asking_price=16000, new_price=None,
                               category="refrigerator", round_step=500)
        assert old["offer"] == 11500 and old["value"] == 10000

    def test_it_is_the_engines_own_rule(self):
        from greenbay_ai_evaluator.engine import value_policy as vp

        for value, ask in ((20846.0, 25000.0), (20846.0, 40000.0), (9000.0, 30000.0), (30000.0, 12000.0)):
            mine = svc.shadow_offer(engine_offer=None, asking_price=ask, new_price=65000,
                                    category="refrigerator", round_step=500, value=value)["offer"]
            priced = vp.apply_asking_price(value, ask, mode="blend")["offer"]
            assert mine == vp.finish_offer(priced, asking=ask, cap=65000 * 0.70, round_step=None,
                                           kes_scale=1.0)[0]

    def test_no_asking_price_is_the_engine_offer(self):
        for asking in (None, 0, -5):
            out = svc.shadow_offer(engine_offer=8200.0, asking_price=asking, new_price=60000,
                                   category="refrigerator", round_step=500)
            assert out["offer"] == 8200.0 and out["basis"] == "engine_offer"

    def test_capped_by_the_engines_new_price_ceiling(self):
        # microwave: at most 50% of new. 0.50 x 20,000 = 10,000 < blend 11,334.
        assert offer_engine._max_tradein_to_new("microwave") == 0.50
        out = svc.shadow_offer(engine_offer=10000, asking_price=16000, new_price=20000,
                               category="microwave", round_step=500, value=10000)
        assert out["offer"] == 10000 and out["new_price_cap"] == 10000
        assert out["capped_by"] == ["new_price_ceiling"]

    def test_never_above_the_asking_price(self):
        # our value 30,000 is above the 10,000 asked: the ask is paid in full
        out = svc.shadow_offer(engine_offer=30000, asking_price=10000, new_price=None,
                               category="refrigerator", round_step=500)
        assert out["offer"] == 10000 and "asking_price" in out["capped_by"]

    def test_rounding_never_lifts_it_above_the_asking_price(self):
        out = svc.shadow_offer(engine_offer=30000, asking_price=10300, new_price=None,
                               category="refrigerator", round_step=500)
        assert out["offer"] == 10300  # the ask, to the shilling: not 10,500 and not 10,000
        near = svc.shadow_offer(engine_offer=None, asking_price=10400, new_price=None,
                                category="refrigerator", round_step=500, value=10300)
        assert near["offer"] == 10400  # 10,300 rounds to 10,500, held at the ask
        tiny = svc.shadow_offer(engine_offer=1000, asking_price=300, new_price=None,
                                category="kettle", round_step=500)
        assert tiny["offer"] == 300  # smaller than one step: the asking price itself

    def test_never_below_zero(self):
        out = svc.shadow_offer(engine_offer=-9000, asking_price=4000, new_price=None,
                               category="refrigerator", round_step=500)
        assert out["offer"] >= 0
        assert svc.shadow_offer(engine_offer=-1, asking_price=None, new_price=None,
                                category="x", round_step=500)["offer"] == 0

    def test_rounds_to_the_markets_step(self):
        step = int(get_currency_config("UG")["round_step"])
        out = svc.shadow_offer(engine_offer=400000, asking_price=600000, new_price=None,
                               category="refrigerator", round_step=step)
        # 400,000^0.4 x (0.77 x 600,000)^0.6 = 436,100, to the nearest 10,000
        assert out["blend"] == pytest.approx(436100, abs=100) and out["offer"] == 440000
        assert out["offer"] % step == 0

    def test_stored_in_the_snapshot_and_the_outcome_row(self, db, evidence):  # noqa: F811
        out = _evaluate(db, seller_asking_price=25000)
        vs = db.query(ValuationSession).one()
        row = _outcome(db, out.session_id)
        shadow = vs.valuation_snapshot["shadow"]
        # value 20,846; 0.77 x 25,000 = 19,250 is under it, so the offer stays at
        # the value: 21,000 to the nearest 500
        assert shadow["value"] == pytest.approx(20846, abs=1) and shadow["blend"] == pytest.approx(19873, abs=1)
        assert shadow["offer"] == 21000 == row.shadow_offer
        assert shadow["new_price_cap"] == 45500  # 70% of the 65,000 anchor
        # Blend is live (30 Nov 2026), so the stored shadow is the cap-only figure.
        assert shadow["live_mode"] == "blend" and shadow["preset"] == "recommended"
        assert shadow["holds"] == "cap_only" and shadow["basis"] == "asking_cap_only"
        assert (shadow["cap_only_offer"], shadow["blend_offer"]) == (21000, 21000)

    def test_never_shown_and_never_changes_the_decision(self, db, evidence, monkeypatch):  # noqa: F811
        with_ledger = _evaluate(db, seller_asking_price=40000)
        monkeypatch.setattr(svc, "open_outcome", lambda *a, **k: None)
        without = _evaluate(db, seller_asking_price=40000)
        for field in ("opening_offer", "decision", "confidence_score", "acquisition_ceiling", "walkaway_limit"):
            assert getattr(with_ledger, field) == getattr(without, field), field
        assert "shadow" not in with_ledger.model_dump_json().lower()
        # The engine works out both asking-price figures (one setting switches
        # which is live), but it never reads the stored one back.
        assert "shadow" not in inspect.getsource(offer_engine).lower()

    def test_differs_from_the_engine_offer_when_the_customer_asks_more(self, db, evidence):  # noqa: F811
        out = _evaluate(db, seller_asking_price=40000)
        row = _outcome(db, out.session_id)
        # value 20,846; 0.77 x 40,000 = 30,800 lifts the blend to 26,347, held at
        # 1.20 x value = 25,015 -> 25,000, which is the live offer. The shadow is
        # the cap-only figure: the offer stays at our value, 21,000.
        assert row.engine_offer == 25000 and row.shadow_offer == 21000

    def test_blend_is_live_and_the_shadow_holds_cap_only(self, db, evidence):  # noqa: F811
        out = _evaluate(db, seller_asking_price=40000)
        row = _outcome(db, out.session_id)
        shadow = db.query(ValuationSession).one().valuation_snapshot["shadow"]
        assert out.opening_offer == 25000 == row.engine_offer
        assert row.shadow_offer == 21000 == shadow["offer"] == shadow["cap_only_offer"]
        assert shadow["live_mode"] == "blend" and shadow["holds"] == "cap_only"
        assert shadow["blend_offer"] == 25000
        assert row.policy_version == "value-v1/recommended/blend"

    def test_the_setting_that_goes_back_to_cap_only(self, db, evidence, monkeypatch):  # noqa: F811
        monkeypatch.setenv("ASKING_PRICE_MODE", "cap_only")
        out = _evaluate(db, seller_asking_price=40000)
        row = _outcome(db, out.session_id)
        shadow = db.query(ValuationSession).one().valuation_snapshot["shadow"]
        assert out.opening_offer == 21000 == row.engine_offer
        assert row.shadow_offer == 25000 == shadow["offer"] == shadow["blend_offer"]
        assert shadow["live_mode"] == "cap_only" and shadow["holds"] == "blend"
        assert shadow["basis"] == "asking_blend" and shadow["cap_only_offer"] == 21000
        assert row.policy_version == "value-v1/recommended/cap_only"


# ---------------------------------------------------------------------------
# the offer-time snapshot
# ---------------------------------------------------------------------------
class TestSnapshot:
    def test_freezes_what_the_engine_knew(self, db, evidence):  # noqa: F811
        out = _evaluate(db, seller_asking_price=25000, size_value=250, size_unit="litre")
        vs = db.query(ValuationSession).one()
        s = vs.valuation_snapshot
        # The value comes from the new price; the stock figure is not a base.
        assert s["base_value"]["source"] == "new_price_formula"
        assert s["base_value"]["value"] == pytest.approx(20846, abs=1)
        assert s["reference"] == {"resale_value": 20000.0, "source": "matrix"}   # the matrix row, evidence only
        src = s["price_sources"]
        assert src["gemini"] == {"new_price": 64000.0, "status": "ok"}
        assert src["sonar"] == {"new_price": 66000.0, "status": "ok"}
        assert src["matrix"]["new_price"] == 70000 and src["matrix"]["recommended_max"] == 22000
        assert src["stock"] == {"median_selling_price": 30000.0, "count": 4, "match_type": "exact_model"}
        assert src["new_price_estimate"] == 65000 and src["new_price_estimate_source"]
        assert src["wizard_retail_source"] == "category_default"
        assert s["acquisition_ratio"]["used"] == 0.72 and s["acquisition_ratio"]["source"] == "policy_constant"
        pol = s["policy"]
        assert (pol["preset"], pol["tv_preset"], pol["asking_price_mode"]) == ("recommended", "", "blend")
        assert pol["value_target"] == pytest.approx(20846, abs=1) and pol["instant_offer"] is True
        assert (pol["offer_cap_only"], pol["offer_asking_blend"]) == (21000, 21000)
        assert pol["review_reasons"] == [] and pol["auto_offer_limit"] == 40000
        assert pol["breakdown"]["S"] == 0.46 and pol["breakdown"]["list_price_known"] == 30000
        assert s["policy_version"] == "value-v1/recommended/blend"
        assert s["engine"]["confidence"] == out.confidence_score
        assert s["engine"]["decision"] == out.decision
        assert s["engine"]["opening_offer"] == out.opening_offer
        assert s["item"]["brand"] == "Samsung" and s["item"]["model"] == "MRNF202XDMV"
        assert (s["item"]["size_value"], s["item"]["size_unit"], s["item"]["size_source"]) == (250, "litre", "user")
        assert s["market"] == {"country": "KE", "currency": "KES", "round_step": 500, "kes_reference_data": True}
        assert isinstance(s["guardrails_fired"], list)
        assert s["offer"]["asking_price"] == 25000

    def test_timings_per_stage(self, db, evidence):  # noqa: F811
        _evaluate(db)
        db.expire_all()
        t = db.query(ValuationSession).one().valuation_snapshot["timings_ms"]
        for stage in ("vision", "gemini", "sonar", "lens", "reference_lookups", "engine", "persistence",
                      "after_commit", "total"):
            assert isinstance(t[stage], (int, float)) and t[stage] >= 0, stage
        assert (t["gemini"], t["sonar"]) == (1200.0, 900.0)  # measured inside the lookup itself
        assert t["total"] >= t["total_to_snapshot"]

    def test_final_timings_do_not_touch_the_requests_session(self, db, evidence):  # noqa: F811
        """The response is built from the session row after this runs, so it
        must not expire that row or leave anything pending."""
        from sqlalchemy import inspect as sa_inspect

        _evaluate(db)
        vs = db.query(ValuationSession).one()
        assert vs.valuation_snapshot["engine"]["opening_offer"] == vs.opening_offer  # loaded
        timer = StageTimer()
        svc.close_timings(db, vs, timer)
        state = sa_inspect(vs)
        assert not state.expired_attributes and not state.modified and not db.dirty
        db.expire_all()
        assert db.query(ValuationSession).one().valuation_snapshot["timings_ms"]["total"] == pytest.approx(
            timer.total_ms(), abs=50)

    def test_engine_version_is_stamped(self, db, evidence, monkeypatch):  # noqa: F811
        for name in ("GIT_SHA", "GIT_COMMIT", "COMMIT_SHA", "SOURCE_COMMIT"):
            monkeypatch.delenv(name, raising=False)
        out = _evaluate(db)
        vs = db.query(ValuationSession).one()
        assert vs.engine_version == offer_engine.ENGINE_VERSION == _outcome(db, out.session_id).engine_version
        monkeypatch.setenv("GIT_SHA", "abc1234def5678")
        assert svc.engine_version() == f"{offer_engine.ENGINE_VERSION}+abc1234"
        monkeypatch.setenv("GIT_SHA", "x" * 80)
        assert len(svc.engine_version()) <= 40

    def test_outcome_row_carries_the_offer_time_figures(self, db, evidence):  # noqa: F811
        out = _evaluate(db, seller_asking_price=25000)
        row = _outcome(db, out.session_id)
        assert (row.engine_offer, row.asking_price, row.reference_new_price) == (21000, 25000, 65000)
        assert (row.category, row.portal, row.country, row.currency) == ("refrigerator", "greenbay-ke", "KE", "KES")
        assert (row.policy_arm, row.offer_propensity, row.is_test) == ("live", 1.0, False)
        assert row.reference_level == "new_price_formula" and row.engine_decision == out.decision
        assert row.policy_version == "value-v1/recommended/blend"

    def test_an_evaluation_sent_to_a_person_shows_no_offer(self, db, evidence):  # noqa: F811
        out = _evaluate(db, age_years=7)   # over 5 years: a person decides
        assert out.decision == "review" and out.opening_offer is None   # no figure for the customer
        row = _outcome(db, out.session_id)
        stored = db.query(ValuationSession).one().opening_offer
        assert row.offer_shown is None and row.engine_offer == stored > 0   # staff keep the figure
        assert [e.event_type for e in _events(db, out.session_id)] == ["evaluate_submit"]

    def test_an_offer_on_screen_is_recorded_with_its_figure(self, db, kenya, engine_offers):  # noqa: F811
        out = _evaluate(db)
        row = _outcome(db, out.session_id)
        assert row.offer_shown == 8200 == out.opening_offer
        made = [e for e in _events(db, out.session_id) if e.event_type == "offer_made"]
        assert len(made) == 1 and made[0].amount == 8200 and made[0].actor == "system"

    def test_partner_site_records_the_credit_shown(self, db, kenya):  # noqa: F811
        out = router.evaluate_trade_in(_req(partner={"slug": "mika", "qr_code": "MK-WEB1"}, age_years=13), db)
        row = _outcome(db, out.session_id)
        assert row.portal == "mika" and row.offer_shown == out.partner["credit_offer"] == 500
        assert db.query(ValuationSession).one().valuation_snapshot["offer"]["shown_basis"] == "partner_credit"

    def test_local_market_is_in_its_own_currency(self, db, calls):  # noqa: F811
        from greenbay_ai_evaluator.tests.test_markets import _req as market_req

        out = router.evaluate_trade_in(market_req("UG", seller_asking_price=900000), db)
        row = _outcome(db, out.session_id)
        s = db.query(ValuationSession).one().valuation_snapshot
        assert (row.country, row.currency, row.portal) == ("UG", "UGX", "greenbay-ug")
        assert row.shadow_offer % get_currency_config("UG")["round_step"] == 0
        assert "local_market_always_reviewed" in s["route_overrides"]
        assert s["price_sources"]["matrix"]["new_price"] is None  # Kenyan sheets were never read

    def test_test_rows_are_flagged(self, db, kenya):  # noqa: F811
        out = _evaluate(db, model="ZZTEST-1")
        assert _outcome(db, out.session_id).is_test is True

    def test_guardrails_that_fired_are_named(self, monkeypatch):
        monkeypatch.setattr(rds, "_calibrated_ratios", {})
        policy = PricingPolicyData(category="refrigerator", margin_pct=0.3, max_offer_pct=0.7, walkaway_pct=0.8)
        base = dict(category="refrigerator", brand="Samsung", model="RT34", age_years=2, condition_grade="B",
                    condition_score=70, defects=[], image_quality_score=80, risk_score=10, comparables=[],
                    pricing_policy=policy, retail_price=60000)
        verified = {"reconciled_price": 60000, "new_price_verified": True, "num_real_sources": 2, "sources": []}
        base["price_verification"] = verified
        plain = compute_valuation(seller_asking_price=None, **base)
        assert plain.guardrails_fired == [] and plain.acquisition_ratio == 0.72 and plain.new_price_anchor == 60000
        capped = compute_valuation(seller_asking_price=15000, **base)
        assert "asking_cap" in capped.guardrails_fired and capped.opening_offer == 15000
        risky = compute_valuation(seller_asking_price=None, **{**base, "risk_score": 60, "image_quality_score": 40})
        assert risky.guardrails_fired == ["risk_ceiling_cut", "poor_photos"]   # no image-quality price penalty
        row = compute_valuation(seller_asking_price=None, **{**base, "reference_resale_value": 26000,
                                                           "reference_source": "matrix",
                                                           "reference_match_type": "model"})
        assert row.guardrails_fired == ["matrix_evidence"]
        old = compute_valuation(seller_asking_price=None, **{**base, "age_years": 9, "price_verification": None,
                                                           "retail_price_is_guess": True})
        assert old.guardrails_fired == ["category_guess_confidence_cap", "age_over_limit"]
        dear = compute_valuation(seller_asking_price=None, **{**base, "stock_list_price": 20000})
        assert dear.guardrails_fired == ["list_price_alert"]

    def test_snapshot_survives_odd_values(self):
        odd = svc._jsonable({"nan": float("nan"), "inf": float("inf"), "when": datetime(2026, 11, 30),
                             "obj": object(), "deep": {"a": [1, (2, 3), {4}]}, "long": "x" * 5000})
        assert odd["nan"] is None and odd["inf"] is None and odd["when"].startswith("2026-11-30")
        assert isinstance(odd["obj"], str) and len(odd["long"]) == 2000

    def test_engine_version_reaches_airtable_as_an_optional_column(self, db, evidence):  # noqa: F811
        _evaluate(db)
        vs = db.query(ValuationSession).one()
        assert router._pulse_airtable_fields(vs)["Engine Version"] == offer_engine.ENGINE_VERSION
        assert router._build_airtable_payload_from_session(vs)["Engine Version"] == vs.engine_version
        assert "Engine Version" not in router._pulse_airtable_fields(ValuationSession(id="x"))


class TestStageTimer:
    def test_context_manager_and_laps_add_up(self):
        t = StageTimer()
        with t.stage("a"):
            pass
        with t.stage("a"):
            pass
        t.lap("b")
        t.merge({"gemini": 12.34, "bad": "x"})
        snap = t.snapshot()
        assert set(snap) == {"a", "b", "gemini", "total"} and snap["gemini"] == 12.3
        assert snap["total"] >= snap["a"] + snap["b"] - 0.2

    def test_a_stage_is_timed_even_when_its_block_raises(self):
        t = StageTimer()
        with pytest.raises(ValueError):
            with t.stage("boom"):
                raise ValueError("x")
        assert "boom" in t.ms

    def test_costs_nothing_a_customer_could_notice(self):
        import time

        t = StageTimer()
        start = time.perf_counter()
        for _ in range(10_000):
            t.lap("x")
        per_call = (time.perf_counter() - start) / 10_000
        # An evaluation makes about a dozen of these and takes tens of seconds.
        assert per_call < 0.0001


# ---------------------------------------------------------------------------
# recording must never break an evaluation
# ---------------------------------------------------------------------------
class TestRecordingNeverBreaksTheCustomer:
    def _boom(self, *a, **k):
        raise RuntimeError("ledger is broken")

    def test_snapshot_failure(self, db, evidence, monkeypatch):  # noqa: F811
        monkeypatch.setattr(svc, "build_snapshot", self._boom)
        out = _evaluate(db)
        vs = db.query(ValuationSession).one()
        assert out.session_id == vs.id and vs.opening_offer == out.opening_offer
        assert vs.valuation_snapshot is None
        assert _outcome(db, out.session_id).engine_offer == out.opening_offer  # the row has its own savepoint

    def test_shadow_failure(self, db, evidence, monkeypatch):  # noqa: F811
        monkeypatch.setattr(svc, "shadow_offer", self._boom)
        out = _evaluate(db)
        assert db.query(ValuationSession).one().id == out.session_id
        assert db.query(EvaluationOutcome).count() == 0

    def test_outcome_row_failure_keeps_everything_else(self, db, kenya, monkeypatch):  # noqa: F811
        monkeypatch.setattr(svc, "EvaluationOutcome", self._boom)
        out = router.evaluate_trade_in(_req(partner={"slug": "mika", "qr_code": "MK-WEB1"}, age_years=13), db)
        db.expire_all()
        assert db.query(EvaluationOutcome).count() == 0
        assert db.query(PartnerCredit).one().valuation_session_id == out.session_id  # outer transaction intact
        # A 13-year-old item is a person's call for the engine (the customer is
        # offered the partner's nominal credit), so the response has no engine
        # figure; the snapshot is checked against the stored row.
        vs = db.query(ValuationSession).one()
        assert vs.valuation_snapshot["engine"]["opening_offer"] == vs.opening_offer > 0
        assert out.opening_offer is None and out.partner["credit_offer"] == 500

    def test_timings_failure(self, db, evidence, monkeypatch):  # noqa: F811
        monkeypatch.setattr(StageTimer, "total_ms", self._boom)
        out = _evaluate(db)
        assert out.session_id and db.query(ValuationSession).one().opening_offer == out.opening_offer

    def test_open_outcome_never_raises_on_garbage(self, db):  # noqa: F811
        assert svc.open_outcome(db, object(), object()) is None
        assert svc.open_outcome(None, None, None) is None

    def test_accept_and_reject_still_work_when_the_ledger_fails(self, db, kenya, engine_offers, monkeypatch):  # noqa: F811
        first = _evaluate(db)
        second = _evaluate(db)
        monkeypatch.setattr(svc, "_ensure_outcome", self._boom)
        res = router.accept_offer(first.session_id, {"accepted_amount": 8200}, db)
        assert res.decision == "accepted" and res.final_offer == 8200
        from greenbay_ai_evaluator.api.schemas import RejectionChoiceRequest

        rej = router.rejection_choice(second.session_id, RejectionChoiceRequest(option="A"), db)
        assert rej.option == "A"
        assert db.query(ValuationSession).filter_by(id=second.session_id).one().final_decision == "rejected_option_A"

    def test_customer_side_functions_swallow_a_dead_database(self):
        class _Dead:
            def begin_nested(self):
                raise RuntimeError("connection lost")

            def rollback(self):
                raise RuntimeError("still lost")

            def query(self, *a, **k):
                raise RuntimeError("connection lost")

        dead = _Dead()
        assert svc.record_event(dead, session_key=_KEY, event_type="wizard_start", commit=True) is False
        assert svc.record_customer_decision(dead, _KEY, decision="accepted", amount=1) is False
        assert svc.record_rejection_choice(dead, _KEY, option="B") is False
        svc.close_timings(dead, object(), StageTimer())
        svc.inspection_from_partner(dead, object(), actor="Tech", passed=True)

    def test_works_on_a_session_that_does_not_autoflush(self, kenya, engine_offers):  # noqa: F811
        """Production sessions are made with autoflush=False."""
        from app.database.db import Base
        import greenbay_ai_evaluator.models.evaluator_models as em

        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(engine)
        s = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
        try:
            s.add(em.PricingPolicy(category="refrigerator", margin_pct=0.3, max_offer_pct=0.7, walkaway_pct=0.8,
                                   is_active=True, brand_premium_json={}, condition_multiplier_json={}))
            s.commit()
            out = _evaluate(s, session_key=_KEY)
            router.accept_offer(out.session_id, {"accepted_amount": 8200}, s)
            svc.record_team_price(s, out.session_id, price=9000, actor="CX Achieng")
            s.commit()
            row = _outcome(s, out.session_id)
            assert (row.customer_decision, row.accepted_amount, row.team_price) == ("accepted", 8200, 9000)
            assert s.query(ValuationSession).one().valuation_snapshot["timings_ms"]["total"] >= 0
        finally:
            s.close()


# ---------------------------------------------------------------------------
# the public event route
# ---------------------------------------------------------------------------
class TestPublicEvents:
    def _post(self, ops, **body):
        return ops.post("/tradein/events", json=body)

    def test_whitelist(self, ops, db):  # noqa: F811
        assert svc.PUBLIC_EVENTS == {"wizard_start", "wizard_step", "offer_shown", "counter_offer", "talk_to_team"}
        for refused in ("offer_accepted", "team_price", "purchase", "inspection", "no_response", "nonsense", ""):
            assert self._post(ops, type=refused, session_key=_KEY).status_code == 422, refused
        assert db.query(OfferEvent).count() == 0

    def test_wizard_pings_are_stored_and_say_nothing(self, ops, db):  # noqa: F811
        r = self._post(ops, type="wizard_start", session_key=_KEY)
        assert r.status_code == 204 and r.content == b""
        assert self._post(ops, type="wizard_step", session_key=_KEY, step=3, step_name="photos").status_code == 204
        rows = db.query(OfferEvent).order_by(OfferEvent.id).all()
        assert [(e.event_type, e.actor, e.step, e.valuation_session_id) for e in rows] == [
            ("wizard_start", "customer", None, None), ("wizard_step", "customer", 3, None)]
        assert rows[1].data == {"step_name": "photos"}

    def test_needs_no_key(self, ops):
        assert not any(d.call is verify_admin_key
                       for r in outcome_router.outcome_public_router.routes for d in r.dependant.dependencies)
        assert [(r.path, sorted(r.methods)) for r in outcome_router.outcome_public_router.routes] == [("/events", ["POST"])]

    def test_tiny_payload_only(self, ops, db):  # noqa: F811
        big = ops.post("/tradein/events", json={"type": "wizard_start", "session_key": _KEY, "screen": "x" * 4000})
        assert big.status_code == 413
        assert ops.post("/tradein/events", content=b"not json", headers={"Content-Type": "application/json"}).status_code == 422
        assert ops.post("/tradein/events", json=["wizard_start"]).status_code == 422
        assert self._post(ops, type="wizard_start").status_code == 422  # no key
        assert self._post(ops, type="wizard_start", session_key="a b").status_code == 422
        assert self._post(ops, type="wizard_step", session_key=_KEY, step=999).status_code == 422
        long = self._post(ops, type="wizard_step", session_key=_KEY, step=1, step_name="s" * 300)
        assert long.status_code == 204
        assert len(db.query(OfferEvent).one().data["step_name"]) == 60

    def test_a_visit_cannot_flood_the_table(self, ops, db, monkeypatch):  # noqa: F811
        monkeypatch.setattr(outcome_router, "MAX_EVENTS_PER_VISIT", 3)
        for _ in range(6):
            assert self._post(ops, type="wizard_step", session_key=_KEY, step=1).status_code == 204
        assert db.query(OfferEvent).count() == 3

    def test_wizard_pings_are_linked_once_the_evaluation_exists(self, ops, db, kenya, engine_offers):  # noqa: F811
        self._post(ops, type="wizard_start", session_key=_KEY)
        self._post(ops, type="wizard_step", session_key=_KEY, step=2)
        out = _evaluate(db, session_key=_KEY)
        types = [e.event_type for e in _events(db, out.session_id)]
        assert types == ["wizard_start", "wizard_step", "evaluate_submit", "offer_made"]
        assert {e.session_key for e in _events(db, out.session_id)} == {_KEY}

    def test_offer_on_screen(self, ops, db, kenya, engine_offers):  # noqa: F811
        out = _evaluate(db)
        assert self._post(ops, type="offer_shown", session_id=out.session_id, amount=8200).status_code == 204
        seen = [e for e in _events(db, out.session_id) if e.event_type == "offer_shown"]
        assert len(seen) == 1 and seen[0].amount == 8200 and seen[0].actor == "customer"
        assert self._post(ops, type="offer_shown", session_key=_KEY).status_code == 422  # which evaluation?

    def test_counter_offer(self, ops, db, kenya, engine_offers, airtable_patches, inline_threads):  # noqa: F811
        out = _evaluate(db)
        assert self._post(ops, type="counter_offer", session_id=out.session_id).status_code == 422  # no amount
        assert self._post(ops, type="counter_offer", session_id=out.session_id, amount=-5).status_code == 422
        assert self._post(ops, type="counter_offer", session_id=out.session_id, amount=9e12).status_code == 422
        assert self._post(ops, type="counter_offer", session_id=out.session_id, amount=12000,
                          screen="offer").status_code == 204
        row = _outcome(db, out.session_id)
        assert (row.customer_decision, row.counter_amount) == ("countered", 12000)
        assert airtable_patches == [(out.session_id, {"Counter Offer": 12000.0})]
        # The evaluation itself is untouched: a counter-offer is a record, not a negotiation.
        vs = db.query(ValuationSession).one()
        assert vs.final_decision is None and vs.opening_offer == 8200

    def test_talk_to_team(self, ops, db, kenya, engine_offers):  # noqa: F811
        out = _evaluate(db)
        assert self._post(ops, type="talk_to_team", session_id=out.session_id, screen="offer").status_code == 204
        assert _outcome(db, out.session_id).customer_decision == "talk_to_team"

    def test_unknown_evaluation_is_ignored_quietly(self, ops, db):  # noqa: F811
        ghost = "99999999-9999-4999-8999-999999999999"
        assert self._post(ops, type="counter_offer", session_id=ghost, amount=5000).status_code == 204
        assert self._post(ops, type="offer_shown", session_id=ghost[:8], amount=5000).status_code == 204
        assert db.query(OfferEvent).count() == 0 and db.query(EvaluationOutcome).count() == 0

    def test_mounted_before_the_wildcard(self):
        main = (_BACKEND / "app" / "main.py").read_text(encoding="utf-8")
        assert main.index("outcome_public_router, prefix") < main.index("app.include_router(evaluator_router")


# ---------------------------------------------------------------------------
# customer decisions and their precedence
# ---------------------------------------------------------------------------
class TestCustomerDecision:
    def test_accept_route_records_the_amount(self, db, kenya, engine_offers):  # noqa: F811
        out = _evaluate(db)
        router.accept_offer(out.session_id, {"accepted_amount": 8600}, db)
        row = _outcome(db, out.session_id)
        assert (row.customer_decision, row.accepted_amount) == ("accepted", 8600)
        assert row.decided_at is not None and row.offer_shown == 8200  # the shown figure stays frozen
        last = _events(db, out.session_id)[-1]
        assert (last.event_type, last.actor, last.amount) == ("offer_accepted", "customer", 8600)

    @pytest.mark.parametrize("option,decision", [("A", "rejected"), ("B", "rejected"), ("C", "talk_to_team")])
    def test_rejection_route_records_the_option(self, db, kenya, engine_offers, option, decision):  # noqa: F811
        from greenbay_ai_evaluator.api.schemas import RejectionChoiceRequest

        out = _evaluate(db)
        router.rejection_choice(out.session_id, RejectionChoiceRequest(option=option, customer_asking_price=15000), db)
        row = _outcome(db, out.session_id)
        assert (row.customer_decision, row.rejection_option) == (decision, option)
        last = _events(db, out.session_id)[-1]
        assert last.data == {"desired_price": 15000.0, "option": option}

    def test_nothing_replaces_accepted(self, db, kenya, engine_offers):  # noqa: F811
        out = _evaluate(db)
        sid = out.session_id
        assert svc.record_customer_decision(db, sid, decision="accepted", amount=8200)
        for later, kw in (("countered", {"amount": 15000}), ("rejected", {"option": "A"}),
                          ("talk_to_team", {}), ("no_response", {})):
            assert svc.record_customer_decision(db, sid, decision=later, **kw)
            assert _outcome(db, sid).customer_decision == "accepted", later
        row = _outcome(db, sid)
        assert row.accepted_amount == 8200 and row.rejection_option is None
        assert row.counter_amount == 15000  # the figure is still information
        # Append-only: every attempt is in the log, marked as not changing the decision.
        kinds = [e.event_type for e in _events(db, sid)]
        assert kinds[-5:] == ["offer_accepted", "counter_offer", "rejection_option", "talk_to_team", "no_response"]
        assert _events(db, sid)[-1].data == {"kept_decision": "accepted"}

    def test_accept_replaces_a_counter_offer_or_no_response(self, db, kenya, engine_offers):  # noqa: F811
        for first in ("countered", "no_response", "talk_to_team"):
            sid = _evaluate(db).session_id
            svc.record_customer_decision(db, sid, decision=first, amount=12000 if first == "countered" else None)
            assert _outcome(db, sid).customer_decision == first
            svc.record_customer_decision(db, sid, decision="accepted", amount=9000)
            row = _outcome(db, sid)
            assert (row.customer_decision, row.accepted_amount) == ("accepted", 9000), first

    def test_a_real_decision_replaces_no_response_but_not_the_other_way(self, db, kenya, engine_offers):  # noqa: F811
        sid = _evaluate(db).session_id
        svc.record_customer_decision(db, sid, decision="no_response")
        svc.record_customer_decision(db, sid, decision="countered", amount=11000)
        assert _outcome(db, sid).customer_decision == "countered"
        svc.record_customer_decision(db, sid, decision="rejected", option="B")
        assert _outcome(db, sid).customer_decision == "rejected"
        svc.record_customer_decision(db, sid, decision="countered", amount=13000)
        row = _outcome(db, sid)
        assert row.customer_decision == "rejected" and row.counter_amount == 13000

    def test_unknown_decision_or_evaluation_is_refused_quietly(self, db):  # noqa: F811
        assert svc.record_customer_decision(db, _KEY, decision="accepted", amount=1) is False
        assert svc.record_customer_decision(db, _KEY, decision="bribed") is False
        assert db.query(OfferEvent).count() == 0

    def test_no_response_sweep(self, db, kenya, engine_offers):  # noqa: F811
        old, fresh, decided = (_evaluate(db).session_id for _ in range(3))
        engine_offers["offer"] = 8200.0
        long_ago = datetime.now(timezone.utc) - timedelta(hours=60)
        for sid in (old, decided):
            db.query(EvaluationOutcome).filter_by(valuation_session_id=sid).update({"created_at": long_ago})
        db.commit()
        svc.record_customer_decision(db, decided, decision="rejected", option="A")
        assert svc.mark_no_response(db, older_than_hours=48) == 1
        db.commit()
        assert _outcome(db, old).customer_decision == "no_response"
        assert _outcome(db, fresh).customer_decision is None
        assert _outcome(db, decided).customer_decision == "rejected"
        assert svc.mark_no_response(db) == 0  # once only

    def test_an_evaluation_older_than_the_ledger_gets_a_row_on_first_use(self, db):  # noqa: F811
        db.add(ValuationSession(id="aaaaaaaa-0000-4000-8000-000000000001", category="tv_monitor", brand="LG",
                                model="43UQ", opening_offer=14000, seller_asking_price=20000, retail_price=45000,
                                country="KE", currency_code="KES", decision="negotiate"))
        db.commit()
        assert svc.record_customer_decision(db, "aaaaaaaa-0000-4000-8000-000000000001", decision="accepted", amount=14000)
        row = _outcome(db, "aaaaaaaa-0000-4000-8000-000000000001")
        assert (row.engine_version, row.engine_offer, row.asking_price, row.shadow_offer) == (
            "before-ledger", 14000, 20000, None)
        assert row.customer_decision == "accepted"


# ---------------------------------------------------------------------------
# staff side
# ---------------------------------------------------------------------------
def _gates(route) -> set:
    from greenbay_ai_evaluator.api.staff_auth import verify_staff

    return {d.call for d in route.dependant.dependencies if d.call in (verify_admin_key, verify_staff)}


class TestStaffRoutes:
    def test_every_ops_route_needs_a_staff_session_or_the_admin_key(self):
        # 30 Nov 2026: staff sign in with Google. The gate is verify_staff: the
        # admin key OR a staff session, never the read-only key (test_keys below).
        from greenbay_ai_evaluator.api.staff_auth import verify_staff

        routes = outcome_router.outcome_admin_router.routes
        assert len(routes) == 7
        for r in routes:
            assert _gates(r) == {verify_staff}, r.path
            assert r.path.startswith("/admin/outcomes/"), r.path

    def test_keys(self, ops, db, kenya):  # noqa: F811
        sid = _evaluate(db).session_id
        gets = ("/tradein/admin/outcomes/queue", "/tradein/admin/outcomes/summary", f"/tradein/admin/outcomes/{sid}")
        for path in gets:
            assert ops.get(path).status_code == 403, path
            assert ops.get(path, headers=ops.ro).status_code == 403, path  # the read-only key opens nothing here
            assert ops.get(path, headers={"X-Admin-Key": "wrong"}).status_code == 403, path
            assert ops.get(path, headers=ops.admin).status_code == 200, path
        for action, body in (("team-price", {"actor": "CX Achieng", "price": 9000}),
                             ("inspection", {"actor": "Tech Otieno", "result": "pass"}),
                             ("purchase", {"actor": "CX Achieng", "price": 9000}),
                             ("resale", {"actor": "CX Achieng", "list_price": 15000})):
            path = f"/tradein/admin/outcomes/{sid}/{action}"
            assert ops.post(path, json=body).status_code == 403, action
            assert ops.post(path, json=body, headers=ops.ro).status_code == 403, action
        assert _outcome(db, sid).team_price is None

    def test_no_name_no_action(self, ops, db, kenya):  # noqa: F811
        sid = _evaluate(db).session_id
        base = f"/tradein/admin/outcomes/{sid}"
        for action, body in (("team-price", {"price": 9000}), ("inspection", {"result": "pass"}),
                             ("purchase", {"price": 9000}), ("resale", {"list_price": 15000})):
            assert ops.post(f"{base}/{action}", headers=ops.admin, json=body).status_code == 422, action
            assert ops.post(f"{base}/{action}", headers=ops.admin, json={**body, "actor": " "}).status_code in (409, 422)
        row = _outcome(db, sid)
        assert row.team_price is None and row.inspection_result is None and row.purchase_price is None
        with pytest.raises(svc.OutcomeError) as e:
            svc.record_team_price(db, sid, price=9000, actor="  ")
        assert e.value.code == "actor_required"

    def test_team_price_stores_the_operators_name(self, ops, db, kenya):  # noqa: F811
        sid = _evaluate(db).session_id
        r = ops.post(f"/tradein/admin/outcomes/{sid}/team-price", headers=ops.admin,
                     json={"actor": "CX Achieng", "price": 21000, "note": "Clean unit, popular model"})
        assert r.status_code == 200
        body = r.json()
        assert body["outcome"]["team_price"] == 21000 and body["outcome"]["team_price_by"] == "CX Achieng"
        row = _outcome(db, sid)
        assert (row.team_price, row.team_price_by, row.team_price_note) == (21000, "CX Achieng", "Clean unit, popular model")
        event = _events(db, sid)[-1]
        assert (event.event_type, event.actor, event.amount) == ("team_price", "CX Achieng", 21000)
        # A correction keeps the trail: who changed it and from what.
        ops.post(f"/tradein/admin/outcomes/{sid}/team-price", headers=ops.admin, json={"actor": "Lead Wanjiru", "price": 19500})
        row = _outcome(db, sid)
        assert (row.team_price, row.team_price_by) == (19500, "Lead Wanjiru")
        assert _events(db, sid)[-1].data["previous"] == 21000
        assert ops.post(f"/tradein/admin/outcomes/{sid}/team-price", headers=ops.admin,
                        json={"actor": "CX Achieng", "price": 0}).status_code == 422

    def test_inspection_purchase_and_resale(self, ops, db, kenya, engine_offers):  # noqa: F811
        sid = _evaluate(db).session_id
        router.accept_offer(sid, {"accepted_amount": 8200}, db)
        base = f"/tradein/admin/outcomes/{sid}"
        r = ops.post(f"{base}/inspection", headers=ops.admin, json={
            "actor": "Tech Otieno", "result": "repriced", "grade": "C", "working": True,
            "defects": ["door_or_seal", "rust"], "model_confirmed": False, "final_price": 7000, "note": "Seal worn"})
        assert r.status_code == 200
        o = r.json()["outcome"]
        assert (o["inspection_result"], o["inspected_grade"], o["inspected_working"], o["model_confirmed"]) == (
            "repriced", "C", True, False)
        assert o["inspected_defects"] == ["door_or_seal", "rust"] and o["inspection_final_price"] == 7000
        assert o["inspected_by"] == "Tech Otieno"

        r = ops.post(f"{base}/purchase", headers=ops.admin, json={
            "actor": "CX Achieng", "price": 7000, "purchased_on": "2026-11-28", "stock_serial": "GB-FR-01234"})
        o = r.json()["outcome"]
        assert (o["purchase_price"], o["stock_serial"], o["purchase_by"]) == (7000, "GB-FR-01234", "CX Achieng")
        assert o["purchased_at"].startswith("2026-11-28")

        r = ops.post(f"{base}/resale", headers=ops.admin, json={"actor": "Shop Njeri", "refurb_cost": 1500, "list_price": 16000})
        o = r.json()["outcome"]
        assert (o["refurb_cost"], o["list_price"], o["sold_price"]) == (1500, 16000, None)
        r = ops.post(f"{base}/resale", headers=ops.admin, json={"actor": "Shop Njeri", "sold_price": 15000, "sold_on": "2026-11-29"})
        o = r.json()["outcome"]
        assert (o["sold_price"], o["list_price"], o["refurb_cost"], o["resale_by"]) == (15000, 16000, 1500, "Shop Njeri")
        assert o["sold_at"].startswith("2026-11-29")

        timeline = r.json()["events"]
        assert [(e["type"], e["actor"]) for e in timeline] == [
            ("evaluate_submit", "system"), ("offer_made", "system"), ("offer_accepted", "customer"),
            ("inspection", "Tech Otieno"), ("purchase", "CX Achieng"),
            ("refurbishment", "Shop Njeri"), ("resale", "Shop Njeri"), ("resale", "Shop Njeri")]

    def test_refusals_are_409_with_a_reason(self, ops, db, kenya):  # noqa: F811
        sid = _evaluate(db).session_id
        base = f"/tradein/admin/outcomes/{sid}"
        cases = (
            ("inspection", {"actor": "Tech", "result": "maybe"}, "bad_result"),
            ("inspection", {"actor": "Tech", "result": "repriced"}, "price_required"),
            ("inspection", {"actor": "Tech", "result": "pass", "grade": "Z"}, "bad_grade"),
            ("inspection", {"actor": "Tech", "result": "failed", "defects": ["haunted"]}, "bad_defect"),
            ("purchase", {"actor": "CX", "price": 5000, "purchased_on": "last week"}, "bad_date"),
            ("purchase", {"actor": "CX", "price": 5000, "purchased_on": "2999-01-01"}, "bad_date"),
            ("resale", {"actor": "CX"}, "nothing_to_record"),
        )
        for action, body, code in cases:
            r = ops.post(f"{base}/{action}", headers=ops.admin, json=body)
            assert r.status_code == 409 and r.json()["detail"]["code"] == code, (action, body)
            assert _EM_DASH not in r.json()["detail"]["message"]
        row = _outcome(db, sid)
        assert row.inspection_result is None and row.purchase_price is None
        # nothing half-written: only what the evaluation itself recorded
        assert [e.event_type for e in _events(db, sid)] == ["evaluate_submit", "offer_made"]

    def test_a_pass_confirms_the_agreed_figure_and_a_fail_has_none(self, db, kenya, engine_offers):  # noqa: F811
        sid = _evaluate(db).session_id
        router.accept_offer(sid, {"accepted_amount": 8600}, db)
        assert svc.record_inspection(db, sid, result="pass", actor="Tech Otieno").inspection_final_price == 8600
        assert svc.record_inspection(db, sid, result="failed", actor="Tech Otieno",
                                     final_price=5000).inspection_final_price is None

    def test_unknown_evaluation_is_404(self, ops):
        ghost = "99999999-9999-4999-8999-999999999999"
        assert ops.get(f"/tradein/admin/outcomes/{ghost}", headers=ops.admin).status_code == 404
        r = ops.post(f"/tradein/admin/outcomes/{ghost}/team-price", headers=ops.admin, json={"actor": "CX", "price": 5})
        assert r.status_code == 404 and r.json()["detail"]["code"] == "not_found"
        assert ops.get("/tradein/admin/outcomes/%25%25%25%25%25%25%25%25", headers=ops.admin).status_code == 404

    def test_timeline_has_snapshot_events_and_outcome(self, ops, db, evidence):  # noqa: F811
        sid = _evaluate(db, seller_asking_price=25000).session_id
        by_ref = ops.get(f"/tradein/admin/outcomes/{sid[:8]}", headers=ops.admin)  # the 8-character Ref works too
        assert by_ref.status_code == 200
        t = by_ref.json()
        assert t["evaluation"]["session_id"] == sid and t["evaluation"]["currency"] == "KES"
        assert t["snapshot"]["price_sources"]["gemini"]["new_price"] == 64000
        assert [e["type"] for e in t["events"]] == ["evaluate_submit", "offer_made"]
        assert t["outcome"]["shadow_offer"] == 21000 and t["outcome"]["engine_offer"] == 21000
        assert t["snapshot"]["policy"]["preset"] == "recommended"
        assert t["photos"] == [] and "rust" in t["defect_options"]

    def test_queue(self, ops, db, kenya, engine_offers):  # noqa: F811
        a, b, c = (_evaluate(db, seller_asking_price=20000).session_id for _ in range(3))
        _evaluate(db, model="ZZTEST-9")  # deploy-check rows never reach the queue
        router.accept_offer(b, {"accepted_amount": 8200}, db)
        svc.record_team_price(db, c, price=9000, actor="CX Achieng")
        router.accept_offer(c, {"accepted_amount": 8200}, db)
        db.commit()

        def ids(view):
            r = ops.get(f"/tradein/admin/outcomes/queue?view={view}", headers=ops.admin)
            assert r.status_code == 200
            return {i["session_id"] for i in r.json()["items"]}

        assert ids("awaiting") == {a, b}        # c has a price and a decision
        assert ids("needs_price") == {a, b}
        assert ids("undecided") == {a}
        assert ids("all") == {a, b, c}
        assert ops.get("/tradein/admin/outcomes/queue?view=nonsense", headers=ops.admin).status_code == 422
        d = ops.get("/tradein/admin/outcomes/queue?view=all", headers=ops.admin).json()
        item = next(i for i in d["items"] if i["session_id"] == c)
        assert (item["engine_offer"], item["asking_price"], item["team_price"], item["customer_decision"]) == (
            8200, 20000, 9000, "accepted")
        assert item["photos"] == 0 and item["currency"] == "KES" and item["age_hours"] < 1
        assert item["engine_decision"] == "negotiate"  # the engine's decision, not the later "accepted"
        assert {"country": "KE", "currency": "KES"} in d["markets"] and {"country": "UG", "currency": "UGX"} in d["markets"]

    def test_partner_inspection_is_mirrored(self, db, kenya, engine_offers, monkeypatch):  # noqa: F811
        from app.database.db import get_db
        from greenbay_ai_evaluator.partners import data_api

        monkeypatch.setenv("DASHBOARD_KEY", _ADMIN)
        app = FastAPI()
        app.include_router(data_api.partner_admin_router, prefix="/tradein")
        app.dependency_overrides[get_db] = lambda: db
        client = TestClient(app)
        out = router.evaluate_trade_in(_req(partner={"slug": "mika", "qr_code": "MK-WEB1"}), db)
        router.accept_offer(out.session_id, {"accepted_amount": 8200}, db)
        credit = db.query(PartnerCredit).one()
        base = f"/tradein/partners/admin/credits/{credit.id}"
        head = {"X-Admin-Key": _ADMIN}
        client.post(base + "/start-validation", headers=head, json={"actor": "Tech Otieno", "method": "technician"})
        r = client.post(base + "/validate", headers=head, json={"actor": "Tech Otieno", "agreed_amount": 7500, "note": "Seal worn"})
        assert r.status_code == 200 and r.json()["agreed_amount"] == 7500
        row = _outcome(db, out.session_id)
        assert (row.inspection_result, row.inspection_final_price, row.inspected_by) == ("repriced", 7500, "Tech Otieno")


# ---------------------------------------------------------------------------
# the engine versus team summary
# ---------------------------------------------------------------------------
def _seed(db, n, *, category="refrigerator", engine=None, shadow=None, team=None, paid=None,
          decision=None, country="KE", days_ago=1, is_test=False, shown=True):  # noqa: F811
    sid = f"{n:08d}-0000-4000-8000-000000000000"
    created = datetime.now(timezone.utc) - timedelta(days=days_ago)
    currency = str(get_currency_config(country)["code"])
    db.add(ValuationSession(id=sid, category=category, brand="Samsung", model=f"M{n}", age_years=2,
                            condition_grade="B", opening_offer=engine, retail_price=60000,
                            country=country, currency_code=currency, created_at=created))
    db.add(EvaluationOutcome(valuation_session_id=sid, engine_version="t", engine_offer=engine,
                             shadow_offer=shadow, offer_shown=engine if shown else None, team_price=team,
                             team_price_by="CX Achieng" if team else None, purchase_price=paid,
                             customer_decision=decision, category=category, country=country, currency=currency,
                             reference_new_price=60000, is_test=is_test, created_at=created))
    return sid


class TestSummary:
    @pytest.fixture
    def seeded(self, db):  # noqa: F811
        _seed(db, 1, engine=10000, shadow=12000, team=12000, paid=11000, decision="accepted", days_ago=1)
        _seed(db, 2, engine=20000, shadow=18000, team=16000, decision="rejected", days_ago=1)
        _seed(db, 3, engine=9000, shadow=9000, decision="countered", days_ago=9)
        _seed(db, 4, category="tv_monitor", engine=30000, shadow=27000, team=30000, paid=28000,
              decision="accepted", days_ago=9)
        _seed(db, 5, engine=5000, shadow=5000, days_ago=9, shown=False)
        _seed(db, 6, engine=1000, shadow=1000, team=99999, paid=99999, decision="accepted", is_test=True)
        _seed(db, 7, engine=400000, shadow=400000, team=500000, decision="accepted", country="UG")
        _seed(db, 8, engine=7000, shadow=7000, team=7000, days_ago=400)  # outside the period
        db.commit()
        return svc.summary(db, days=90, country="KE")

    def test_counts_by_customer_decision(self, seeded):
        o = seeded["overall"]
        assert o["decisions"] == {"accepted": 2, "rejected": 1, "countered": 1, "talk_to_team": 0,
                                  "no_response": 0, "undecided": 1}
        assert (o["evaluations"], o["offers_shown"], o["team_priced"], o["purchased"]) == (5, 4, 3, 2)
        assert (seeded["country"], seeded["currency"], seeded["days"]) == ("KE", "KES", 90)

    def test_engine_and_shadow_against_the_team_price(self, seeded):
        v = seeded["overall"]["vs_team_price"]
        assert (v["n"], v["median_team_price"], v["median_engine_offer"], v["median_shadow_offer"]) == (
            3, 16000, 20000, 18000)
        assert v["engine_to_target"] == 1.0 and v["shadow_to_target"] == 1.0
        assert v["engine_abs_error_pct"] == pytest.approx(16.7, abs=0.06)
        assert v["shadow_abs_error_pct"] == pytest.approx(10.0, abs=0.06)
        assert v["closer"] == "shadow"

    def test_engine_and_shadow_against_the_purchase_price(self, seeded):
        v = seeded["overall"]["vs_purchase_price"]
        assert (v["n"], v["median_purchase_price"], v["median_engine_offer"], v["median_shadow_offer"]) == (
            2, 19500, 20000, 19500)
        assert v["engine_to_target"] == pytest.approx(0.990, abs=0.002)
        assert v["shadow_to_target"] == pytest.approx(1.028, abs=0.002)

    def test_by_category(self, seeded):
        cats = {c["category"]: c for c in seeded["by_category"]}
        assert [c["category"] for c in seeded["by_category"]] == ["refrigerator", "tv_monitor"]  # most first
        fridge = cats["refrigerator"]
        assert fridge["evaluations"] == 4 and fridge["decisions"]["accepted"] == 1
        v = fridge["vs_team_price"]
        assert (v["n"], v["median_team_price"], v["median_engine_offer"], v["median_shadow_offer"]) == (
            2, 14000, 15000, 15000)
        assert v["engine_to_target"] == pytest.approx(1.042, abs=0.002)
        assert v["shadow_to_target"] == pytest.approx(1.0625, abs=0.002)
        tv = cats["tv_monitor"]["vs_team_price"]
        assert (tv["n"], tv["engine_to_target"], tv["shadow_to_target"], tv["closer"]) == (1, 1.0, 0.9, "engine")
        assert cats["tv_monitor"]["vs_purchase_price"]["median_purchase_price"] == 28000

    def test_by_week(self, seeded):
        def monday(days_ago):
            d = datetime.now(timezone.utc) - timedelta(days=days_ago)
            return (d - timedelta(days=d.weekday())).date().isoformat()

        weeks = {w["week_start"]: w for w in seeded["by_week"]}
        assert sum(w["evaluations"] for w in weeks.values()) == 5
        assert [w["week_start"] for w in seeded["by_week"]] == sorted(weeks, reverse=True)  # newest first
        recent, earlier = weeks[monday(1)], weeks[monday(9)]
        if monday(1) != monday(9):
            assert recent["evaluations"] == 2 and earlier["evaluations"] == 3
            assert recent["vs_team_price"]["n"] == 2 and recent["vs_team_price"]["median_team_price"] == 14000
            assert earlier["vs_team_price"]["median_team_price"] == 30000
            assert earlier["decisions"]["countered"] == 1

    def test_one_market_one_currency(self, db, seeded):  # noqa: F811
        ug = svc.summary(db, days=90, country="UG")
        assert ug["currency"] == "UGX" and ug["overall"]["evaluations"] == 1
        assert ug["overall"]["vs_team_price"]["median_team_price"] == 500000
        assert svc.summary(db, days=90, country="NG")["overall"]["vs_team_price"]["n"] == 0

    def test_route_returns_the_same_numbers(self, ops, seeded):
        r = ops.get("/tradein/admin/outcomes/summary?days=90&country=KE", headers=ops.admin)
        assert r.status_code == 200
        body = r.json()
        assert body["overall"]["vs_team_price"] == seeded["overall"]["vs_team_price"]
        assert body["shadow"]["value_weight"] == 0.40 and "never shown" in body["shadow"]["note"]
        assert (body["shadow"]["asking_weight"], body["shadow"]["ask_ratio"], body["shadow"]["ceiling"]) == (
            0.60, 0.77, 1.20)
        assert body["shadow"]["live_asking_price_mode"] == "blend"
        # The page labels the shadow column from this: cap only while blend is live.
        assert body["shadow"]["holds"] == "cap_only"
        assert set(body["shadow"]["rows_by_live_mode"]) == {"blend", "cap_only"}

    def test_empty_database_is_all_zeros_not_an_error(self, db):  # noqa: F811
        s = svc.summary(db)
        assert s["overall"]["evaluations"] == 0 and s["overall"]["vs_team_price"]["closer"] is None
        assert s["by_category"] == [] and s["by_week"] == []


# ---------------------------------------------------------------------------
# rows for the ratio calibrator (available, not yet used)
# ---------------------------------------------------------------------------
class TestCalibrationRows:
    def test_shape_matches_what_the_calibrator_reads_from_the_sheet(self, db):  # noqa: F811
        _seed(db, 1, engine=10000, shadow=12000, team=12000, paid=11000, decision="accepted")
        _seed(db, 2, category="washing_machine", engine=8000, shadow=8000, team=9500)
        _seed(db, 3, category="tv_monitor", engine=9000, shadow=9000)                    # no team price
        _seed(db, 4, engine=1000, shadow=1000, team=99999, is_test=True)                 # deploy check
        _seed(db, 5, engine=400000, shadow=400000, team=500000, country="UG")            # another market
        db.commit()
        rows = svc.team_priced_rows_for_calibration(db)
        assert [r["session_ref"] for r in rows] == ["00000001", "00000002"]
        first = rows[0]
        # The keys compute_calibrated_ratios looks up in a tracker row.
        assert {"item", "model", "age", "condition", "new_price", "internal_price", "final_price"} <= set(first)
        assert (first["internal_price"], first["final_price"], first["new_price"]) == (12000, 11000, 60000)
        assert (first["age"], first["condition"], first["category"]) == (2, "B", "refrigerator")
        assert first["priced_by"] == "CX Achieng" and first["source"] == "outcome_ledger"
        # The calibrator infers the category from the item text, as it does for a sheet row.
        for r in rows:
            assert rds._infer_category_from_text(r["item"]) == r["category"], r["item"]
            assert rds._safe_float(r["internal_price"]) == r["internal_price"]

    def test_the_calibrator_does_not_read_them_yet(self):
        src = inspect.getsource(rds.compute_calibrated_ratios)
        assert "TODO(ratio policy)" in src and "team_priced_rows_for_calibration" in src
        code = [line for line in src.splitlines() if line.strip() and not line.strip().startswith("#")]
        assert not any("outcome" in line for line in code)


# ---------------------------------------------------------------------------
# Airtable stays honest
# ---------------------------------------------------------------------------
class TestAirtableAiPrice:
    def test_accept_no_longer_overwrites_the_ai_price(self, db, kenya, engine_offers, airtable_patches):  # noqa: F811
        out = _evaluate(db)
        router.accept_offer(out.session_id, {"accepted_amount": 8600}, db)
        assert airtable_patches == [(out.session_id, {
            "Evaluation Status": "accepted", "Customer Decision": "accepted", "Accepted Amount": 8600.0})]

    def test_nothing_patches_the_ai_price_after_creation(self, db, kenya, engine_offers, airtable_patches):  # noqa: F811
        from greenbay_ai_evaluator.api.schemas import RejectionChoiceRequest

        first, second = _evaluate(db), _evaluate(db)
        router.accept_offer(first.session_id, {"accepted_amount": 8600}, db)
        router.rejection_choice(second.session_id, RejectionChoiceRequest(option="B"), db)
        assert len(airtable_patches) == 2
        assert not any("AI Evaluated Price (KES)" in fields for _, fields in airtable_patches)
        for handler in (router.accept_offer, router.rejection_choice):
            code = [line for line in inspect.getsource(handler).splitlines() if not line.strip().startswith("#")]
            assert not any("AI Evaluated Price" in line for line in code), handler.__name__

    def test_the_created_row_still_carries_the_ai_price(self, db, kenya, engine_offers):  # noqa: F811
        _evaluate(db)
        payload = router._build_airtable_payload_from_session(db.query(ValuationSession).one())
        assert payload["AI Evaluated Price (KES)"] == 8200

    def _airtable(self, monkeypatch, known, results):
        """The real patch_record_fields with the network replaced."""
        import requests

        sent: list[dict] = []

        class _Found:
            status_code = 200

            def json(self):
                return {"records": [{"id": "rec123"}]}

        def _patch(cfg, record_id, fields):
            sent.append(dict(fields))
            return results[min(len(sent), len(results)) - 1]

        monkeypatch.setattr(airtable_service, "_get_config", lambda: {"base_id": "b", "table": "t", "token": "x"})
        monkeypatch.setattr(airtable_service, "_get_known_fields", lambda cfg, force=False: known)
        monkeypatch.setattr(airtable_service, "_auth_headers", lambda cfg: {})
        monkeypatch.setattr(requests, "get", lambda *a, **k: _Found())
        monkeypatch.setattr(airtable_service, "_patch_record", _patch)
        return None, sent

    @pytest.fixture
    def real_patch(self):
        return _REAL_PATCH_RECORD_FIELDS

    def test_accepted_amount_is_dropped_when_the_column_does_not_exist(self, real_patch, monkeypatch):
        _, sent = self._airtable(monkeypatch, {"Evaluation Status", "Customer Decision"}, [(True, None)])
        ok = real_patch("abc12345", {"Evaluation Status": "accepted", "Customer Decision": "accepted",
                                     "Accepted Amount": 8600.0})
        assert ok is True and sent == [{"Evaluation Status": "accepted", "Customer Decision": "accepted"}]

    def test_accepted_amount_is_written_when_the_column_exists(self, real_patch, monkeypatch):
        _, sent = self._airtable(monkeypatch, {"Evaluation Status", "Customer Decision", "Accepted Amount"},
                                 [(True, None)])
        assert real_patch("abc12345", {"Evaluation Status": "accepted", "Accepted Amount": 8600.0}) is True
        assert sent == [{"Evaluation Status": "accepted", "Accepted Amount": 8600.0}]

    def test_unknown_column_is_dropped_when_the_schema_cannot_be_read(self, real_patch, monkeypatch):
        refusal = ('HTTP 422: {"error":{"type":"UNKNOWN_FIELD_NAME",'
                   '"message":"Unknown field name: \\"Accepted Amount\\""}}')
        _, sent = self._airtable(monkeypatch, None, [(False, refusal), (True, None)])
        ok = real_patch("abc12345", {"Evaluation Status": "accepted", "Accepted Amount": 8600.0})
        assert ok is True
        assert sent == [{"Evaluation Status": "accepted", "Accepted Amount": 8600.0}, {"Evaluation Status": "accepted"}]

    def test_unknown_field_error_is_read_with_or_without_escaped_quotes(self):
        rx = airtable_service._UNKNOWN_FIELD_RE
        assert rx.search('Unknown field name: "Accepted Amount"').group(1) == "Accepted Amount"
        assert rx.search('"message":"Unknown field name: \\"Engine Version\\""').group(1) == "Engine Version"


# ---------------------------------------------------------------------------
# resale sync from the stock sheet (not scheduled yet)
# ---------------------------------------------------------------------------
def test_resale_sync_fills_only_empty_fields(db):  # noqa: F811
    a = _seed(db, 1, engine=10000, shadow=10000, team=12000, paid=11000, decision="accepted")
    b = _seed(db, 2, engine=9000, shadow=9000, paid=8000, decision="accepted")
    db.commit()
    svc.record_purchase(db, a, price=11000, actor="CX Achieng", stock_serial="GB-FR-0001")
    svc.record_purchase(db, b, price=8000, actor="CX Achieng", stock_serial="GB-FR-0002")
    svc.record_resale(db, b, actor="Shop Njeri", list_price=17000)
    db.commit()
    rows = [{"Product Serial Number": "gb-fr-0001", "Selling Price": "21,000".replace(",", ""), "Sold Price": 20000,
             "Sold Date": "2026-11-20"},
            {"Product Serial Number": "GB-FR-0002", "Selling Price": 15000},
            {"Product Serial Number": "", "Selling Price": 1}]
    assert svc.sync_resale_from_stock_sheet(db, rows) == 1
    db.commit()
    first, second = _outcome(db, a), _outcome(db, b)
    assert (first.list_price, first.sold_price) == (21000, 20000) and first.sold_at is not None
    assert second.list_price == 17000  # a figure a person typed is never overwritten
    assert svc.sync_resale_from_stock_sheet(db, []) == 0


# ---------------------------------------------------------------------------
# the staff page
# ---------------------------------------------------------------------------
class TestOpsPage:
    html = (_FRONTEND / "evaluations-ops.html").read_text(encoding="utf-8")
    js = (_FRONTEND / "evaluations-ops.js").read_text(encoding="utf-8")
    css = (_FRONTEND / "evaluations-ops.css").read_text(encoding="utf-8")

    def test_key_never_goes_in_a_url(self):
        assert "key=" not in self.js and "'X-Admin-Key'" in self.js
        assert "sessionStorage" in self.js  # the key lives for the tab only

    def test_page_is_private_and_strict(self):
        assert 'name="robots" content="noindex, nofollow"' in self.html
        csp = re.search(r'Content-Security-Policy" content="([^"]+)"', self.html).group(1)
        # 30 Nov 2026: staff sign in with Google, so the page may also load
        # Google's sign-in script, and nothing wider (tests/test_staff_sign_in.py).
        assert "script-src 'self' https://accounts.google.com/gsi/client;" in csp
        assert "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
        assert "<script>" not in self.html  # no inline script at all
        assert 'name="viewport"' in self.html

    def test_every_rule_the_engine_can_name_has_a_label(self):
        names = set(re.findall(r'guardrails_fired\.append\("([a-z_0-9]+)"\)', inspect.getsource(offer_engine)))
        assert len(names) >= 12
        for name in names:
            assert f"{name}: '" in self.js, name
        assert "Why a person decides" in self.js and "Value target" in self.js and "Pricing level" in self.js
        assert _EM_DASH not in self.js

    def test_every_action_sends_a_name(self):
        # the quick price box, the drawer forms, and a listing check-in (30 Nov 2026)
        assert self.js.count("const who = actor();") == 3
        assert "json: { actor: who, price }" in self.js and "const json = { actor: who };" in self.js

    def test_the_four_staff_actions_and_three_reads_are_wired(self):
        for kind in ("team-price", "inspection", "purchase", "resale"):
            assert f'data-act="{kind}"' in self.js, kind
        assert "/admin/outcomes/queue" in self.js and "/admin/outcomes/summary" in self.js
        paths = {r.path for r in outcome_router.outcome_admin_router.routes}
        assert {f"/admin/outcomes/{{session_id}}/{k}" for k in ("team-price", "inspection", "purchase", "resale")} <= paths

    def test_team_price_is_one_box_and_enter_on_every_card(self):
        assert "data-price-form" in self.js and 'inputmode="numeric"' in self.js
        assert self.html.index('value="needs_price"') < self.html.index('value="awaiting"')  # the default view

    def test_currency_comes_from_the_server_never_hardcoded(self):
        for text in (self.js, self.html):
            assert "KES" not in text and "UGX" not in text and "NGN" not in text

    def test_copy_is_plain(self):
        for name, text in (("html", self.html), ("js", self.js), ("css", self.css)):
            assert _EM_DASH not in text and "\u2013" not in text, name

    def test_defect_labels_cover_the_fixed_list(self):
        for code in svc.INSPECTION_DEFECTS:
            assert f"{code}:" in self.js, code

    def test_staff_facing_messages_have_no_em_dashes(self):
        for path in ("services/outcome_service.py", "api/outcome_router.py", "services/stage_timer.py",
                     "models/outcome_models.py"):
            text = (_BACKEND / "greenbay_ai_evaluator" / path).read_text(encoding="utf-8")
            assert _EM_DASH not in text, path
