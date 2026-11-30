"""The weekly listing check-in email (30 Nov 2026).

A listing ("list my item on GreenBay at my price") is due a check-in 7 days
after it is created and 7 days after each check-in
(services/listing_request_service.py). The staff page shows what is due at
any time; this is the reminder that goes out by itself.

    When    Monday, from 08:00 Nairobi time. The background monitor
            (services/monitor_service.py) ticks every few minutes and calls
            ``run_weekly_digest``; outside Monday it does nothing.
    Who     that market's vendor managers (VENDOR_MANAGER_EMAILS_KE / _UG /
            _NG, falling back to the market's lead list), one email per
            market, never one market's listings to another.
    What    every open listing whose check-in is due by the end of that week
            (Sunday night, Nairobi), the overdue ones first. A listing is due
            every 7 days, so this is the week's call list.
    Once    one row per ISO week and market in ``listing_digest_runs`` (a
            unique pair). The row is written BEFORE the email is sent, so a
            restart, a second worker or the next tick cannot send it twice.
            If the email transport then fails, the row is removed and the next
            tick tries again.
    Never   a test record (ZZTEST, ZZSMOKE): they are left out of the list.
            A market with nothing due gets no email (its week is still
            marked, so it is not looked at again that week).

LISTING_DIGEST_ENABLED=false in the environment turns it off.

Emails follow the style of services/rejection_email_service.py: the same
transport (SMTP when SMTP_HOST is set, else SES), plain text and HTML, the
market in the subject, money always with the listing's own currency.
"""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from typing import Any

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from greenbay_ai_evaluator.config import CURRENCY_CONFIG
from greenbay_ai_evaluator.models.listing_models import ListingDigestRun, ListingRequest
from greenbay_ai_evaluator.services import email_service
from greenbay_ai_evaluator.services import listing_request_service as listings
from greenbay_ai_evaluator.services import rejection_email_service as team_emails

# Nairobi is UTC+3 all year (no daylight saving), so a fixed offset is exact
# and does not depend on the server having a time-zone database.
NAIROBI = timezone(timedelta(hours=3), "EAT")
SEND_WEEKDAY = 0          # Monday
SEND_FROM_HOUR = 8        # 08:00 Nairobi time
STAFF_PAGE = "https://evaluate.greenbay.market/app/evaluations-ops.html"

_OUTCOME_WORDS = {
    "still_available": "still available",
    "price_changed": "price changed",
    "no_answer": "no answer",
    "sold_on_greenbay": "sold on GreenBay",
    "sold_elsewhere": "sold elsewhere",
    "withdrawn": "withdrawn",
}


def enabled() -> bool:
    return (os.environ.get("LISTING_DIGEST_ENABLED", "true").strip().lower()
            not in ("0", "false", "no", "off"))


def _local(now: datetime | None) -> datetime:
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(NAIROBI)


def week_key(now: datetime | None = None) -> str:
    """The ISO week of *now* in Nairobi, e.g. "2026-W49"."""
    year, week, _ = _local(now).isocalendar()
    return f"{year}-W{week:02d}"


def in_send_window(now: datetime | None = None) -> bool:
    """Monday, 08:00 or later, Nairobi time."""
    local = _local(now)
    return local.weekday() == SEND_WEEKDAY and local.hour >= SEND_FROM_HOUR


def end_of_week(now: datetime | None = None) -> datetime:
    """The first moment of next Monday in Nairobi: everything due before it is
    due this week."""
    local = _local(now)
    monday = (local - timedelta(days=local.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    return monday + timedelta(days=7)


def due_this_week(db: Session, country: str, now: datetime | None = None) -> list[ListingRequest]:
    """Open, real (not test) listings in *country* whose check-in is due by
    the end of this week, the most overdue first."""
    # In UTC, like every other timestamp the listing queries compare with.
    return listings.due_for_checkin(
        db, country=country, as_of=end_of_week(now).astimezone(timezone.utc),
        include_test=False, limit=500,
    )


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------
def _due_words(row: dict[str, Any], now: datetime) -> tuple[str, bool]:
    """("overdue by 3 days" | "due today" | "due Thu 03 Dec", is it due already)."""
    due = row.get("next_checkin_due")
    if not isinstance(due, datetime):
        return "", False
    if due.tzinfo is None:
        due = due.replace(tzinfo=timezone.utc)
    local_due, local_now = due.astimezone(NAIROBI), _local(now)
    days = (local_now.date() - local_due.date()).days
    if days > 0:
        return f"overdue by {days} {'day' if days == 1 else 'days'}", True
    if days == 0:
        return "due today", True
    return "due " + local_due.strftime("%a %d %b"), False


def _last_words(row: dict[str, Any]) -> str:
    last = row.get("last_checkin_at")
    if not isinstance(last, datetime):
        return "None yet"
    outcome = _OUTCOME_WORDS.get(str(row.get("last_checkin_outcome") or ""), "recorded")
    by = str(row.get("last_checkin_by") or "").strip()
    return f"{last.astimezone(NAIROBI).strftime('%d %b')}, {outcome}" + (f", by {by}" if by else "")


def build_digest_email(country: str, rows: list[dict[str, Any]], now: datetime | None = None) -> tuple[str, str, str]:
    """(subject, text, html) for one market's weekly check-in list.

    *rows* are ``listing_request_service.snapshot(listing)`` dicts, the most
    overdue first. Customer text (names, areas, items) is escaped for HTML.
    """
    current = now or datetime.now(timezone.utc)
    market = country if country in email_service._MARKET_NAMES else "KE"
    name = email_service._MARKET_NAMES[market]
    lines = [(_due_words(r, current), r) for r in rows]
    due_now = sum(1 for (_, already), _r in lines if already)
    total = len(rows)

    subject = (
        f"[GreenBay {name}] Weekly listing check-ins: {total} to call this week"
        + (f", {due_now} due now" if due_now else "")
    )
    lead = (
        f"{total} listed {'item is' if total == 1 else 'items are'} due a check-in this week"
        + (f", and {due_now} {'is' if due_now == 1 else 'are'} due now or overdue" if due_now else "")
        + ". Call or WhatsApp each customer, confirm the item is still available, unsold and "
        "in good condition, then record what you found."
    )
    footer = (
        f"Record each check-in on the Listings tab of the evaluations page: {STAFF_PAGE}. "
        "Automated weekly email from the GreenBay AI Evaluator."
    )

    text_rows = []
    html_rows = []
    for (due_text, already), r in lines:
        currency = r.get("currency_code") or str(CURRENCY_CONFIG[market]["code"])
        price = team_emails._money(currency, r.get("customer_price"))
        phone = str(r.get("contact_phone") or "").strip()
        text_rows.append(
            f"{r.get('reference')}: {due_text}\n"
            f"  Item: {r.get('item_summary')}\n"
            f"  Customer's price: {price}\n"
            f"  Customer: {r.get('contact_name')}, {phone or 'no phone'}"
            + (f", {r.get('contact_area')}" if r.get("contact_area") else "") + "\n"
            f"  Last check-in: {_last_words(r)} ({r.get('checkin_count') or 0} so far)"
        )
        due_style = "color:#b45309;font-weight:600;" if already else ""
        html_rows.append(
            "<tr>"
            f"<td style='padding:8px 10px;border-top:1px solid #e5e7eb;vertical-align:top;white-space:nowrap;'>"
            f"<strong>{html_escape(str(r.get('reference') or ''))}</strong><br>"
            f"<span style='{due_style}'>{html_escape(due_text[:1].upper() + due_text[1:])}</span></td>"
            f"<td style='padding:8px 10px;border-top:1px solid #e5e7eb;vertical-align:top;'>"
            f"{html_escape(str(r.get('item_summary') or ''))}<br>"
            f"<span style='color:#475569;'>Customer's price: {html_escape(price)}</span></td>"
            f"<td style='padding:8px 10px;border-top:1px solid #e5e7eb;vertical-align:top;'>"
            f"{html_escape(str(r.get('contact_name') or ''))}"
            + (f", {html_escape(str(r.get('contact_area')))}" if r.get("contact_area") else "")
            + f"<br>{email_service._phone_actions(phone) if phone else 'No phone'}</td>"
            f"<td style='padding:8px 10px;border-top:1px solid #e5e7eb;vertical-align:top;color:#475569;'>"
            f"{html_escape(_last_words(r))}<br>{int(r.get('checkin_count') or 0)} so far</td>"
            "</tr>"
        )

    text = lead + "\n\n" + "\n\n".join(text_rows) + f"\n\n{footer}\n"
    accent = team_emails._ACCENT
    html = (
        "<div style='font-family:Arial,sans-serif;max-width:760px;'>"
        f"<h2 style='color:{accent};'>Weekly listing check-ins: {html_escape(name)}</h2>"
        f"<p style='font-size:15px;font-weight:600;color:{accent};'>{html_escape(lead)}</p>"
        "<table style='border-collapse:collapse;width:100%;font-size:14px;'>"
        "<tr>"
        + "".join(
            f"<th style='text-align:left;padding:6px 10px;color:{accent};'>{h}</th>"
            for h in ("Listing", "Item", "Customer", "Last check-in")
        )
        + "</tr>" + "".join(html_rows) + "</table>"
        f"<p style='color:#666;font-size:12px;margin-top:16px;'>{html_escape(footer)}</p></div>"
    )
    return subject, text, html


# ---------------------------------------------------------------------------
# The once-a-week guard
# ---------------------------------------------------------------------------
def _claim(db: Session, week: str, country: str, count: int, recipients: int) -> ListingDigestRun | None:
    """Mark (week, country) as handled. None when it already was: by an
    earlier tick, before a restart, or by another worker this second."""
    if db.query(ListingDigestRun.id).filter_by(week=week, country=country).first():
        return None
    run = ListingDigestRun(id=str(uuid.uuid4()), week=week, country=country,
                           listings=count, recipients=recipients, sent=False)
    db.add(run)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return None
    return run


def _release(db: Session, run: ListingDigestRun) -> None:
    try:
        db.delete(run)
        db.commit()
    except Exception as e:  # noqa: BLE001
        db.rollback()
        logger.warning(f"Listing digest: could not release {run.week} {run.country}: {e}")


def run_weekly_digest(db: Session, now: datetime | None = None) -> dict[str, Any]:
    """Send this week's check-in email for every market that has not had it.

    Safe to call as often as the monitor ticks. Returns what it did per
    market: "sent", "nothing_due", "already_done", "no_recipients" or
    "send_failed". Never raises.
    """
    current = now or datetime.now(timezone.utc)
    out: dict[str, Any] = {"week": week_key(current), "markets": {}}
    if not enabled():
        out["skipped"] = "disabled"
        return out
    if not in_send_window(current):
        out["skipped"] = "not Monday morning in Nairobi"
        return out
    week = out["week"]
    for country in CURRENCY_CONFIG:
        try:
            if db.query(ListingDigestRun.id).filter_by(week=week, country=country).first():
                out["markets"][country] = "already_done"
                continue
            rows = [listings.snapshot(r) for r in due_this_week(db, country, current)]
            recipients = team_emails.team_recipients(team_emails.VENDOR_MANAGERS, country) if rows else []
            run = _claim(db, week, country, len(rows), len(recipients))
            if run is None:
                out["markets"][country] = "already_done"
                continue
            if not rows:
                out["markets"][country] = "nothing_due"
                continue
            if not recipients:
                logger.warning(f"Listing digest: no vendor manager recipients for {country}; not sent")
                out["markets"][country] = "no_recipients"
                continue
            subject, text, html = build_digest_email(country, rows, current)
            if email_service._send_ses(subject, text, html, recipients):
                run.sent = True
                db.commit()
                logger.info(f"Listing digest: {week} {country}, {len(rows)} listings to {len(recipients)} people")
                out["markets"][country] = "sent"
            else:
                # Not sent: free the week so the next tick tries again.
                _release(db, run)
                out["markets"][country] = "send_failed"
        except Exception as e:  # noqa: BLE001, one market's fault never stops the others
            db.rollback()
            logger.warning(f"Listing digest: {country} failed: {e}")
            out["markets"][country] = "error"
    return out


def run_from_monitor() -> dict[str, Any] | None:
    """What the background monitor calls on every tick: its own database
    session, opened only on a Monday morning, and never an exception."""
    try:
        if not enabled() or not in_send_window():
            return None
        from app.database.db import SessionLocal

        db = SessionLocal()
        try:
            return run_weekly_digest(db)
        finally:
            db.close()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Listing digest: skipped this tick: {e}")
        return None
