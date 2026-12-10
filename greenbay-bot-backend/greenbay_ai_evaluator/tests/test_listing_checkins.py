"""Weekly check-ins on listings (30 Nov 2026).

A listing ("list my item on GreenBay at my price") is due a check-in 7 days
after it is created and 7 days after each check-in. Two things remind the
vendor managers:

1. The Monday email. From 08:00 Nairobi time, once per ISO week and market,
   to that market's vendor managers, with the listings due that week. A
   restart cannot send it twice, a test record never appears in it, and a
   market with nothing due gets nothing.
2. The Listings tab on the evaluations staff page: what is open, what is due,
   and a button for each outcome the check-in route accepts.

Offline: SQLite in memory, the email transport replaced (fixtures from
test_rejection_options), a fixed clock.
"""

from __future__ import annotations

import importlib.util
import inspect
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError

from greenbay_ai_evaluator.models.listing_models import ListingDigestRun, ListingRequest
from greenbay_ai_evaluator.services import email_service
from greenbay_ai_evaluator.services import listing_digest_service as digest
from greenbay_ai_evaluator.services import listing_request_service as listings
from greenbay_ai_evaluator.services import monitor_service
from greenbay_ai_evaluator.tests.test_rejection_options import (  # noqa: F401 (fixtures)
    PHONES, _admin, _listing_body, _session, client, db, outbox, settings,
)

BACKEND = Path(__file__).resolve().parents[2]
FRONTEND = BACKEND / "frontend"
EM_DASH = "—"
EAT = timezone(timedelta(hours=3))

# Monday 7 December 2026, 08:05 in Nairobi (05:05 UTC). ISO week 2026-W50.
MONDAY = datetime(2026, 12, 7, 8, 5, tzinfo=EAT)


@pytest.fixture
def vm_lists(settings, monkeypatch):  # noqa: F811
    for market in ("ke", "ug", "ng"):
        monkeypatch.setattr(settings, f"vendor_manager_emails_{market}", f"vm-{market}@example.test")
    monkeypatch.delenv("LISTING_DIGEST_ENABLED", raising=False)
    return settings


def _utc(when: datetime) -> datetime:
    """Timestamps are stored in UTC, as the app writes them. (SQLite keeps the
    wall-clock digits and drops the offset, so a Nairobi-zoned value would be
    stored three hours out.)"""
    return when.astimezone(timezone.utc)


def _listing(db, *, country="KE", due: datetime | None = None, name="Wanjiku Kamau",  # noqa: F811
             price=14_000, status=listings.OPEN, **session_kw) -> ListingRequest:
    vs = _session(db, country=country, **session_kw)
    row, _created = listings.create_listing_request(
        db, vs, customer_price=price, contact_name=name, contact_phone=PHONES[country],
        contact_area="Kasarani", now=_utc(MONDAY - timedelta(days=10)),
    )
    row.next_checkin_due = _utc(due) if due else None
    row.status = status
    db.commit()
    return row


def _emails(outbox):  # noqa: F811
    return outbox["emails"]


# ---------------------------------------------------------------------------
# when
# ---------------------------------------------------------------------------
class TestMondayMorningNairobi:
    @pytest.mark.parametrize("when,expected", [
        (datetime(2026, 12, 7, 7, 59, tzinfo=EAT), False),      # Monday, before 08:00
        (datetime(2026, 12, 7, 8, 0, tzinfo=EAT), True),
        (datetime(2026, 12, 7, 13, 30, tzinfo=EAT), True),      # a restart at lunchtime still sends
        (datetime(2026, 12, 7, 23, 59, tzinfo=EAT), True),
        (datetime(2026, 12, 8, 8, 0, tzinfo=EAT), False),       # Tuesday
        (datetime(2026, 12, 6, 9, 0, tzinfo=EAT), False),       # Sunday
        (datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc), True),    # 05:00 UTC is 08:00 in Nairobi
        (datetime(2026, 12, 7, 4, 59, tzinfo=timezone.utc), False),
        (datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc), False),  # Monday 01:00 in Nairobi: too early
        (datetime(2026, 12, 7, 21, 30, tzinfo=timezone.utc), False), # already Tuesday in Nairobi
        (datetime(2026, 12, 7, 5, 0), True),                      # a naive time is read as UTC
    ])
    def test_the_send_window(self, when, expected):
        assert digest.in_send_window(when) is expected

    def test_the_week_is_the_iso_week_in_nairobi(self):
        assert digest.week_key(MONDAY) == "2026-W50"
        assert digest.week_key(MONDAY + timedelta(days=6)) == "2026-W50"
        assert digest.week_key(MONDAY + timedelta(days=7)) == "2026-W51"
        assert digest.week_key(datetime(2027, 1, 4, 9, 0, tzinfo=EAT)) == "2027-W01"
        # Sunday 22:00 UTC is already Monday in Nairobi: the new week.
        assert digest.week_key(datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc)) == "2026-W51"

    def test_nairobi_time_needs_no_time_zone_database(self):
        assert digest.NAIROBI.utcoffset(None) == timedelta(hours=3)
        assert "zoneinfo" not in inspect.getsource(digest)

    def test_outside_the_window_nothing_is_read_or_sent(self, db, outbox, vm_lists):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=2))
        tuesday = MONDAY + timedelta(days=1)
        out = digest.run_weekly_digest(db, now=tuesday)
        assert out["skipped"] and out["markets"] == {} and _emails(outbox) == []
        assert db.query(ListingDigestRun).count() == 0


# ---------------------------------------------------------------------------
# who and what
# ---------------------------------------------------------------------------
class TestTheEmail:
    def test_each_markets_vendor_managers_get_their_own_listings(self, db, outbox, vm_lists):  # noqa: F811
        ke = _listing(db, country="KE", due=MONDAY - timedelta(days=3))
        ug = _listing(db, country="UG", due=MONDAY - timedelta(hours=1), price=900_000, name="Nakato Auma")
        out = digest.run_weekly_digest(db, now=MONDAY)
        assert out["markets"] == {"KE": "sent", "UG": "sent", "NG": "nothing_due"}
        mails = {m["to"][0]: m for m in _emails(outbox)}
        assert set(mails) == {"vm-ke@example.test", "vm-ug@example.test"}
        kenya, uganda = mails["vm-ke@example.test"], mails["vm-ug@example.test"]
        assert kenya["subject"] == "[GreenBay Kenya] Weekly listing check-ins: 1 to call this week, 1 due now"
        assert ke.reference in kenya["text"] and ug.reference not in kenya["text"]
        assert "KES 14,000" in kenya["text"] and "overdue by 3 days" in kenya["text"]
        assert "[GreenBay Uganda]" in uganda["subject"]
        assert ug.reference in uganda["text"] and ke.reference not in uganda["text"]
        assert "UGX 900,000" in uganda["text"] and "KES " not in uganda["text"]
        assert "Nakato Auma" in uganda["text"] and PHONES["UG"] in uganda["text"]

    def test_a_blank_vendor_list_falls_back_to_the_markets_lead_list(self, db, outbox, settings):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=1))
        digest.run_weekly_digest(db, now=MONDAY)
        assert [m["to"] for m in _emails(outbox)] == [["leads-ke@example.test"]]

    def test_it_lists_what_is_due_this_week_the_most_overdue_first(self, db, outbox, vm_lists):  # noqa: F811
        late = _listing(db, due=MONDAY - timedelta(days=9), name="Late Customer")
        today = _listing(db, due=MONDAY + timedelta(hours=3), name="Today Customer")
        thursday = _listing(db, due=MONDAY + timedelta(days=3), name="Thursday Customer")
        sunday = _listing(db, due=MONDAY + timedelta(days=6, hours=14), name="Sunday Customer")
        next_week = _listing(db, due=MONDAY + timedelta(days=7, hours=1), name="Next Week Customer")
        digest.run_weekly_digest(db, now=MONDAY)
        mail = _emails(outbox)[0]
        text = mail["text"]
        order = [text.index(r.reference) for r in (late, today, thursday, sunday)]
        assert order == sorted(order)
        assert next_week.reference not in text
        assert "4 to call this week, 2 due now" in mail["subject"]
        assert "overdue by 9 days" in text and "due today" in text and "due Thu 10 Dec" in text
        assert "4 listed items are due a check-in this week, and 2 are due now or overdue." in text

    def test_closed_and_set_aside_listings_are_not_in_it(self, db, outbox, vm_lists):  # noqa: F811
        keep = _listing(db, due=MONDAY - timedelta(days=1))
        for status in (listings.SOLD, listings.SOLD_ELSEWHERE, listings.WITHDRAWN, listings.STALE):
            _listing(db, due=MONDAY - timedelta(days=1), status=status, name=f"{status} customer")
        digest.run_weekly_digest(db, now=MONDAY)
        text = _emails(outbox)[0]["text"]
        assert keep.reference in text and "1 listed item is due a check-in this week" in text
        assert "customer" not in text.replace("Customer", "").replace("each customer", "")

    def test_the_last_check_in_is_shown(self, db, outbox, vm_lists):  # noqa: F811
        row = _listing(db, due=MONDAY + timedelta(days=30))
        listings.record_checkin(db, row, outcome="no_answer", staff_name="achieng@greenbay.market",
                                now=_utc(MONDAY - timedelta(days=7, hours=2)))
        db.commit()
        digest.run_weekly_digest(db, now=MONDAY)
        text = _emails(outbox)[0]["text"]
        assert "Last check-in: 30 Nov, no answer, by achieng@greenbay.market (1 so far)" in text
        assert "due today" in text   # 7 days after that check-in

    def test_customer_text_cannot_inject_markup(self, db, outbox, vm_lists):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=1), name="<script>alert(1)</script>")
        digest.run_weekly_digest(db, now=MONDAY)
        html = _emails(outbox)[0]["html"]
        assert "<script>" not in html and "&lt;script&gt;" in html

    def test_copy_rules(self, db, outbox, vm_lists):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=1))
        _listing(db, country="NG", due=MONDAY - timedelta(days=1), price=400_000)
        digest.run_weekly_digest(db, now=MONDAY)
        for mail in _emails(outbox):
            for part in (mail["subject"], mail["text"], mail["html"]):
                assert EM_DASH not in part
                for promise in ("instant", "within 24", "immediately", "guarantee"):
                    assert promise not in part.lower()
            assert "evaluations-ops.html" in mail["text"] and "Listings tab" in mail["text"]
            assert "wa.me/" in mail["html"] and "tel:" in mail["html"]   # one tap to reach the customer
        assert "NGN 400,000" in _emails(outbox)[1]["text"]
        assert "KES " not in inspect.getsource(digest.build_digest_email)   # currency from the listing


# ---------------------------------------------------------------------------
# once a week, whatever restarts
# ---------------------------------------------------------------------------
class TestOncePerWeek:
    def test_a_second_tick_the_same_monday_sends_nothing(self, db, outbox, vm_lists):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=1))
        assert digest.run_weekly_digest(db, now=MONDAY)["markets"]["KE"] == "sent"
        for later in (MONDAY + timedelta(minutes=10), MONDAY + timedelta(hours=6)):
            assert digest.run_weekly_digest(db, now=later)["markets"] == {
                "KE": "already_done", "UG": "already_done", "NG": "already_done"}
        assert len(_emails(outbox)) == 1

    def test_a_restart_the_same_monday_sends_nothing(self, db, outbox, vm_lists):  # noqa: F811
        from sqlalchemy.orm import sessionmaker

        _listing(db, due=MONDAY - timedelta(days=1))
        digest.run_weekly_digest(db, now=MONDAY)
        # A new process has no memory: only the database knows. A fresh session
        # on the same database stands in for it.
        fresh = sessionmaker(bind=db.get_bind())()
        try:
            out = digest.run_weekly_digest(fresh, now=MONDAY + timedelta(hours=2))
        finally:
            fresh.close()
        assert set(out["markets"].values()) == {"already_done"} and len(_emails(outbox)) == 1
        assert "_sent_this_week" not in inspect.getsource(digest)   # no in-memory guard to lose

    def test_the_next_monday_sends_again(self, db, outbox, vm_lists):  # noqa: F811
        row = _listing(db, due=MONDAY - timedelta(days=1))
        digest.run_weekly_digest(db, now=MONDAY)
        out = digest.run_weekly_digest(db, now=MONDAY + timedelta(days=7))
        assert out["week"] == "2026-W51" and out["markets"]["KE"] == "sent"
        assert len(_emails(outbox)) == 2 and row.reference in _emails(outbox)[1]["text"]
        assert "overdue by 8 days" in _emails(outbox)[1]["text"]

    def test_the_week_is_claimed_before_the_email_goes(self, db, vm_lists, monkeypatch):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=1))
        seen = []

        def send(subject, text, html, recipients=None):
            seen.append(db.query(ListingDigestRun).filter_by(week="2026-W50", country="KE").count())
            return True

        monkeypatch.setattr(email_service, "_send_ses", send)
        digest.run_weekly_digest(db, now=MONDAY)
        assert seen == [1]
        run = db.query(ListingDigestRun).filter_by(country="KE").one()
        assert (run.week, run.listings, run.recipients, run.sent) == ("2026-W50", 1, 1, True)

    def test_one_row_per_week_and_market_is_enforced_by_the_database(self, db):  # noqa: F811
        db.add(ListingDigestRun(week="2026-W50", country="KE"))
        db.commit()
        db.add(ListingDigestRun(week="2026-W50", country="KE"))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        assert digest._claim(db, "2026-W50", "KE", 1, 1) is None      # another worker got there first
        assert digest._claim(db, "2026-W50", "UG", 1, 1) is not None

    def test_a_failed_send_is_tried_again_and_then_sent_once(self, db, outbox, vm_lists, monkeypatch):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=1))
        real = email_service._send_ses
        monkeypatch.setattr(email_service, "_send_ses", lambda *a, **k: False)   # the mail server is down
        assert digest.run_weekly_digest(db, now=MONDAY)["markets"]["KE"] == "send_failed"
        assert db.query(ListingDigestRun).filter_by(country="KE").count() == 0    # the week is free again
        monkeypatch.setattr(email_service, "_send_ses", real)
        assert digest.run_weekly_digest(db, now=MONDAY + timedelta(minutes=10))["markets"]["KE"] == "sent"
        assert digest.run_weekly_digest(db, now=MONDAY + timedelta(minutes=20))["markets"]["KE"] == "already_done"
        assert len(_emails(outbox)) == 1

    def test_nothing_due_sends_nothing_and_is_not_looked_at_again(self, db, outbox, vm_lists):  # noqa: F811
        _listing(db, due=MONDAY + timedelta(days=8))    # not this week
        assert digest.run_weekly_digest(db, now=MONDAY)["markets"] == {
            "KE": "nothing_due", "UG": "nothing_due", "NG": "nothing_due"}
        assert _emails(outbox) == []
        assert {(r.country, r.listings, r.sent) for r in db.query(ListingDigestRun).all()} == {
            ("KE", 0, False), ("UG", 0, False), ("NG", 0, False)}

    def test_no_recipients_is_logged_not_sent(self, db, outbox, settings, monkeypatch):  # noqa: F811
        monkeypatch.setattr(settings, "team_notification_emails", "")
        _listing(db, due=MONDAY - timedelta(days=1))
        assert digest.run_weekly_digest(db, now=MONDAY)["markets"]["KE"] == "no_recipients"
        assert _emails(outbox) == []

    def test_it_can_be_turned_off(self, db, outbox, vm_lists, monkeypatch):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=1))
        monkeypatch.setenv("LISTING_DIGEST_ENABLED", "false")
        assert digest.run_weekly_digest(db, now=MONDAY)["skipped"] == "disabled"
        assert _emails(outbox) == [] and db.query(ListingDigestRun).count() == 0


# ---------------------------------------------------------------------------
# never a test record
# ---------------------------------------------------------------------------
class TestTestRecordsStayOut:
    def test_a_test_listing_is_never_in_the_email(self, db, outbox, vm_lists):  # noqa: F811
        real = _listing(db, due=MONDAY - timedelta(days=1))
        probe = _listing(db, due=MONDAY - timedelta(days=1), name="ZZTEST Customer")
        smoke = _listing(db, due=MONDAY - timedelta(days=1), model="ZZSMOKE-E2E-KE")
        assert (real.is_test, probe.is_test, smoke.is_test) == (False, True, True)
        digest.run_weekly_digest(db, now=MONDAY)
        (mail,) = _emails(outbox)
        assert real.reference in mail["text"]
        assert probe.reference not in mail["text"] and smoke.reference not in mail["text"]
        assert "1 to call this week" in mail["subject"] and "[TEST]" not in mail["subject"]

    def test_only_test_listings_means_no_email_at_all(self, db, outbox, vm_lists):  # noqa: F811
        _listing(db, due=MONDAY - timedelta(days=1), name="ZZTEST Customer")
        _listing(db, country="UG", due=MONDAY - timedelta(days=1), model="ZZSMOKE-E2E-UG")
        out = digest.run_weekly_digest(db, now=MONDAY)
        assert out["markets"] == {"KE": "nothing_due", "UG": "nothing_due", "NG": "nothing_due"}
        assert _emails(outbox) == []


# ---------------------------------------------------------------------------
# the monitor loop carries it
# ---------------------------------------------------------------------------
class TestMonitorLoop:
    def test_the_loop_runs_the_weekly_job_after_the_health_check_and_apart_from_it(self):
        src = inspect.getsource(monitor_service._loop)
        assert src.index("_check_once()") < src.index("_weekly_jobs()")
        # each in its own try: a failing probe must not cost the Monday email
        assert src.count("try:") == 2 and src.count("except Exception") == 2
        assert "run_from_monitor" in inspect.getsource(monitor_service._weekly_jobs)

    def test_a_tick_outside_monday_morning_never_opens_the_database(self, monkeypatch):
        import app.database.db as dbmod

        monkeypatch.setattr(dbmod, "SessionLocal", lambda: (_ for _ in ()).throw(AssertionError("opened")))
        monkeypatch.setattr(digest, "in_send_window", lambda now=None: False)
        assert digest.run_from_monitor() is None
        monitor_service._weekly_jobs()   # and the monitor's wrapper is as quiet

    def test_a_monday_tick_uses_its_own_session_and_closes_it(self, db, outbox, vm_lists, monkeypatch):  # noqa: F811
        import app.database.db as dbmod
        from sqlalchemy.orm import sessionmaker

        _listing(db, due=datetime.now(timezone.utc) - timedelta(days=1))
        made = []

        def factory():
            s = sessionmaker(bind=db.get_bind())()
            made.append(s)
            return s

        monkeypatch.setattr(dbmod, "SessionLocal", factory)
        monkeypatch.setattr(digest, "in_send_window", lambda now=None: True)
        out = digest.run_from_monitor()
        assert out["markets"]["KE"] == "sent" and len(made) == 1 and len(_emails(outbox)) == 1
        assert digest.run_from_monitor()["markets"]["KE"] == "already_done"   # the next tick
        assert len(_emails(outbox)) == 1

    def test_a_fault_never_reaches_the_monitor(self, monkeypatch):
        import app.database.db as dbmod

        monkeypatch.setattr(digest, "in_send_window", lambda now=None: True)
        monkeypatch.setattr(dbmod, "SessionLocal", lambda: (_ for _ in ()).throw(RuntimeError("database down")))
        assert digest.run_from_monitor() is None

    def test_env_example_documents_the_switch(self):
        text = (BACKEND / "env.example").read_text(encoding="utf-8")
        assert "\nLISTING_DIGEST_ENABLED=true\n" in text and "Monday from 08:00 Nairobi time" in text


# ---------------------------------------------------------------------------
# table and migration
# ---------------------------------------------------------------------------
class TestMigration:
    def _load(self):
        path = BACKEND / "alembic" / "versions" / "v6_6_0_add_listing_digest_runs.py"
        spec = importlib.util.spec_from_file_location("v660", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _run(self, engine, fn="upgrade"):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        mod = self._load()
        with engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                getattr(mod, fn)()

    def test_it_follows_the_outcome_ledger_and_is_the_only_head(self):
        pytest.importorskip("alembic")
        mod = self._load()
        assert (mod.revision, mod.down_revision) == ("v660_listing_digest", "v650_outcomes")
        revs, downs = set(), set()
        for path in (BACKEND / "alembic" / "versions").glob("*.py"):
            src = path.read_text(encoding="utf-8")
            revs.update(re.findall(r"^revision(?:: str)? = ['\"]([^'\"]+)['\"]", src, re.M))
            for line in re.findall(r"^down_revision[^=]*= (.+)$", src, re.M):
                downs.update(re.findall(r"['\"]([^'\"]+)['\"]", line))
        assert revs - downs == {"v670_partner_swap"}  # chains from v660 (10 Dec 2026)

    def test_it_creates_the_table_matching_the_model_and_is_idempotent(self):
        pytest.importorskip("alembic")
        from sqlalchemy import inspect as sa_inspect

        from app.database.db import Base

        engine = create_engine("sqlite://")
        self._run(engine)
        self._run(engine)      # a second run is a no-op, not an error
        insp = sa_inspect(engine)
        assert "listing_digest_runs" in insp.get_table_names()
        model = Base.metadata.tables["listing_digest_runs"]
        assert {c["name"] for c in insp.get_columns("listing_digest_runs")} == set(model.columns.keys())
        unique = insp.get_unique_constraints("listing_digest_runs")
        assert [sorted(u["column_names"]) for u in unique] == [["country", "week"]]
        self._run(engine, "downgrade")
        assert "listing_digest_runs" not in sa_inspect(engine).get_table_names()

    def test_the_model_is_registered_with_the_evaluator_models(self):
        import greenbay_ai_evaluator.models.evaluator_models  # noqa: F401
        from app.database.db import Base

        assert "listing_digest_runs" in Base.metadata.tables


# ---------------------------------------------------------------------------
# the Listings tab
# ---------------------------------------------------------------------------
class TestListingsTab:
    html = (FRONTEND / "evaluations-ops.html").read_text(encoding="utf-8")
    js = (FRONTEND / "evaluations-ops.js").read_text(encoding="utf-8")
    css = (FRONTEND / "evaluations-ops.css").read_text(encoding="utf-8")

    def test_the_tab_and_its_panel_exist(self):
        assert 'data-tab="listings"' in self.html and 'data-panel="listings"' in self.html
        assert 'id="cListings"' in self.html                      # how many are due, on the tab
        for view in ('value="due"', 'value="open"', 'value="stale"', 'value="closed"'):
            assert view in self.html, view
        assert self.html.index('value="due"') < self.html.index('value="open"')   # due first
        assert "listings: loadListings" in self.js

    def test_there_is_a_button_for_every_outcome_the_route_accepts(self):
        block = self.js[self.js.index("const CHECKIN = ["):self.js.index("];", self.js.index("const CHECKIN = ["))]
        on_page = set(re.findall(r"outcome: '([a-z_]+)'", block))
        assert on_page == set(listings.CHECKIN_OUTCOMES)
        closing = set(re.findall(r"outcome: '([a-z_]+)', label: '[^']+', closes: true", block))
        assert closing == {o for o, status in listings.CHECKIN_OUTCOMES.items() if status in listings.CLOSED_STATUSES}
        assert "outcome: 'price_changed', label: 'Price changed', price: true" in block
        assert "Tap again to close" in self.js      # ending a listing takes a second tap

    def test_it_uses_the_staff_routes_and_sends_who_did_it(self):
        assert "/admin/listing-requests/due" in self.js and "/admin/listing-requests?status=open" in self.js
        assert "/check-in`, { json }" in self.js
        assert "const json = Object.assign({ outcome, staff_name: who }, extra || {});" in self.js
        assert "new_price: price" in self.js

    def test_money_and_dates_come_from_the_row(self):
        card = self.js[self.js.index("function listingCard"):self.js.index("async function checkIn")]
        assert "const cur = l.currency_code;" in card and "money(l.customer_price, cur)" in card
        for text in (self.js, self.html):
            assert "KES" not in text and "UGX" not in text and "NGN" not in text
        assert EM_DASH not in self.js and EM_DASH not in self.html

    def test_customer_text_is_escaped(self):
        card = self.js[self.js.index("function listingCard"):self.js.index("async function checkIn")]
        for field in ("l.item_summary", "l.contact_name", "l.contact_area", "c.note"):
            assert f"esc({field})" in card, field

    def test_the_buttons_are_big_enough_to_tap(self):
        assert ".l-act-row .o-btn { flex: 1 1 150px; min-height: 44px; }" in self.css

    def test_the_rows_say_whether_a_check_in_is_due(self, client, db):  # noqa: F811
        vs = _session(db)
        ref = client.post(f"/tradein/{vs.id}/listing-request", json=_listing_body()).json()["reference"]
        row = client.get("/tradein/admin/listing-requests", headers=_admin()).json()["listing_requests"][0]
        assert row["due"] is False and row["days_overdue"] == 0
        listing = db.query(ListingRequest).filter_by(reference=ref).one()
        listing.next_checkin_due = datetime.now(timezone.utc) - timedelta(days=2)
        db.commit()
        row = client.get("/tradein/admin/listing-requests/due", headers=_admin()).json()["listing_requests"][0]
        assert row["due"] is True and row["days_overdue"] == 2
        done = client.post(f"/tradein/admin/listing-requests/{ref}/check-in",
                           json={"outcome": "sold_elsewhere", "staff_name": "VM Njeri"}, headers=_admin()).json()
        assert done["due"] is False and done["status"] == "sold_elsewhere"
