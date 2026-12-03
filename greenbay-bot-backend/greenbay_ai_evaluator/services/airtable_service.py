"""
Airtable integration service — backup data repository for evaluated products.

This module provides a write-only persistence path to an Airtable base.
Every completed evaluation fires a (non-blocking) POST here so the team
has a second source of truth in addition to the Postgres database and
Google Sheet.

IMPORTANT: Airtable is a backup data repository only. Read helpers
(`read_comparables`, `get_historical_accuracy_ratio`) are exposed for
future use but MUST NOT be wired into the live pricing path until
explicitly approved.

Fallback behavior: if Airtable is unreachable, the payload is written
as JSON to `/app/airtable_fallback/` and replayed by
`retry_failed_writes()` at next startup.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from loguru import logger


# ---------------------------------------------------------------------------
# Module state (thread-safe counters for dashboard)
# ---------------------------------------------------------------------------
_state_lock = threading.Lock()
_state: dict[str, Any] = {
    "last_successful_write": None,  # ISO timestamp
    "last_error": None,              # str
    "writes_today": 0,
    "writes_today_date": None,       # YYYY-MM-DD string
    "total_writes": 0,
    "total_failures": 0,
}


FALLBACK_DIR = Path("/app/airtable_fallback")
RETRY_BACKOFFS = (1, 3, 9)           # seconds between retries
REQUEST_TIMEOUT = 15                 # per-request timeout
RATE_LIMIT_DELAY = 0.25              # 5 req/sec max → 250ms spacing

# Cache of the table's known column names (from the Airtable Meta API).
# Prevents 422 UNKNOWN_FIELD_NAME from silently killing every write when a
# column we send doesn't exist on the base (root cause of the May-22 stop).
_schema_lock = threading.Lock()
_known_fields_cache: dict[str, Any] = {"fields": None, "types": None, "fetched_at": 0.0}
_SCHEMA_TTL = 600  # seconds

import re as _re

# Matched against the raw response text, where the JSON body escapes the
# quotes round the column name (Unknown field name: \"X\"), so a backslash
# before the quote is allowed.
_UNKNOWN_FIELD_RE = _re.compile(r'[Uu]nknown field name[:\s]+\\?["\']([^"\'\\]+)')


def _get_known_fields(cfg: dict[str, str], force: bool = False) -> Optional[set[str]]:
    """Return the set of existing column names on the table, or None if unknown.

    Uses the Airtable Meta API (requires the token to have schema.bases:read).
    If the meta call is not permitted/available we return None, and the writer
    falls back to its self-healing 422 retry instead of pre-filtering.
    """
    now = time.time()
    with _schema_lock:
        if (
            not force
            and _known_fields_cache["fields"] is not None
            and (now - _known_fields_cache["fetched_at"]) < _SCHEMA_TTL
        ):
            return _known_fields_cache["fields"]

    import requests
    url = f"https://api.airtable.com/v0/meta/bases/{cfg['base_id']}/tables"
    try:
        resp = requests.get(url, headers=_auth_headers(cfg), timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            logger.debug(f"Airtable meta schema unavailable: HTTP {resp.status_code}")
            return None
        tables = resp.json().get("tables", [])
    except Exception as e:
        logger.debug(f"Airtable meta schema fetch failed: {e}")
        return None

    target = next((t for t in tables if t.get("name") == cfg["table"]), None)
    if not target:
        return None
    names = {f.get("name") for f in target.get("fields", []) if f.get("name")}
    types = {f.get("name"): f.get("type") for f in target.get("fields", []) if f.get("name")}
    with _schema_lock:
        _known_fields_cache["fields"] = names
        _known_fields_cache["types"] = types
        _known_fields_cache["fetched_at"] = now
    return names


# Airtable field types that can store free text. Writing text to any other type
# (e.g. currency/number) is silently coerced to null by typecast=True.
_TEXT_FIELD_TYPES = {"singleLineText", "multilineText", "richText"}


def _field_type(name: str) -> Optional[str]:
    """Return the cached Airtable field type for *name*, or None if unknown."""
    with _schema_lock:
        types = _known_fields_cache.get("types") or {}
    return types.get(name)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _get_config() -> Optional[dict[str, str]]:
    """Return Airtable config dict or None if not configured."""
    try:
        from app.config import get_settings
        settings = get_settings()
    except Exception as e:
        logger.warning(f"Airtable: settings unavailable ({e})")
        return None

    token = settings.airtable_api_token
    base = settings.airtable_base_id
    table = settings.airtable_table_name

    if not token or not base:
        return None

    return {
        "token": token,
        "base_id": base,
        "table": table,
    }


def _base_url(cfg: dict[str, str]) -> str:
    """Build the Airtable REST endpoint URL (URL-encoded table name)."""
    from urllib.parse import quote
    return f"https://api.airtable.com/v0/{cfg['base_id']}/{quote(cfg['table'])}"


def _auth_headers(cfg: dict[str, str]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {cfg['token']}",
        "Content-Type": "application/json",
    }


def _bump_today_counter(success: bool) -> None:
    """Increment daily write counter, resetting at UTC midnight."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _state_lock:
        if _state["writes_today_date"] != today:
            _state["writes_today_date"] = today
            _state["writes_today"] = 0
        if success:
            _state["writes_today"] += 1
            _state["total_writes"] += 1
            _state["last_successful_write"] = datetime.now(timezone.utc).isoformat()
        else:
            _state["total_failures"] += 1


def _count_fallback_records() -> int:
    try:
        if not FALLBACK_DIR.exists():
            return 0
        return sum(1 for p in FALLBACK_DIR.iterdir() if p.is_file() and p.suffix == ".json")
    except Exception:
        return 0


def _prune_fallback(max_age_days: int = 30, max_files: int = 5000) -> int:
    """Drop fallback entries that will never be replayed usefully.

    Nothing else deletes from this directory, so a long Airtable outage or a
    permanently-rejected payload grows it without limit until the disk fills
    and the app itself stops. Oldest first, since those are the least likely
    to still matter.
    """
    removed = 0
    try:
        if not FALLBACK_DIR.exists():
            return 0
        files = sorted(
            (p for p in FALLBACK_DIR.iterdir() if p.is_file() and p.suffix == ".json"),
            key=lambda p: p.stat().st_mtime,
        )
        cutoff = time.time() - max_age_days * 86400
        for p in files:
            if p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        surplus = len(files) - removed - max_files
        for p in files[removed:]:
            if surplus <= 0:
                break
            p.unlink()
            removed += 1
            surplus -= 1
        if removed:
            logger.warning(
                f"Airtable: pruned {removed} fallback payloads "
                f"(older than {max_age_days}d or over the {max_files}-file cap)"
            )
    except Exception as e:  # noqa: BLE001 — pruning must never break a write
        logger.warning(f"Airtable: fallback prune failed: {e}")
    return removed


def _dump_fallback(payload: dict) -> Optional[Path]:
    """Persist a failed Airtable write to disk for later retry."""
    try:
        FALLBACK_DIR.mkdir(parents=True, exist_ok=True)
        if _count_fallback_records() >= 5000:
            _prune_fallback()
        fp = FALLBACK_DIR / f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}_{uuid.uuid4().hex[:8]}.json"
        fp.write_text(json.dumps(payload, default=str), encoding="utf-8")
        logger.warning(f"Airtable: payload queued to fallback at {fp.name}")
        return fp
    except Exception as e:
        logger.error(f"Airtable: could not write fallback file: {e}")
        return None


def _post_record(cfg: dict[str, str], fields: dict) -> tuple[bool, Optional[str]]:
    """POST a single record to Airtable, self-healing on unknown-field errors.

    If Airtable rejects the record with a 422 "Unknown field name" error, the
    offending column is dropped and the write is retried (up to 8 times) so a
    single missing column never discards the whole record. The set of dropped
    columns is logged so the team can add them to the base later.

    Rate limits and Airtable-side errors are retried with backoff, like
    _patch_record: otherwise a burst of evaluations pushes records onto the
    disk fallback queue for what is usually a one-second problem.
    """
    import requests
    import time

    work = dict(fields)
    dropped: list[str] = []
    transient = 0
    for _ in range(8):
        body = {"fields": work, "typecast": True}
        try:
            resp = requests.post(
                _base_url(cfg),
                headers=_auth_headers(cfg),
                json=body,
                timeout=REQUEST_TIMEOUT,
            )
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"

        if resp.status_code in (200, 201):
            if dropped:
                logger.warning(
                    f"Airtable: wrote record after dropping unknown columns {dropped} "
                    f"(add these columns to the base to capture them)"
                )
            return True, None

        text = resp.text[:300]
        if resp.status_code == 422:
            m = _UNKNOWN_FIELD_RE.search(text)
            if m:
                bad = m.group(1)
                if bad in work:
                    work.pop(bad, None)
                    dropped.append(bad)
                    continue

        if (resp.status_code == 429 or resp.status_code >= 500) and transient < len(RETRY_BACKOFFS):
            retry_after = resp.headers.get("Retry-After")
            try:
                delay = float(retry_after) if retry_after else RETRY_BACKOFFS[transient]
            except (TypeError, ValueError):
                delay = RETRY_BACKOFFS[transient]
            transient += 1
            logger.warning(
                f"Airtable: HTTP {resp.status_code}, retrying in {delay:.0f}s "
                f"({transient}/{len(RETRY_BACKOFFS)})"
            )
            time.sleep(delay)
            continue

        return False, f"HTTP {resp.status_code}: {text}"

    return False, f"HTTP 422: too many unknown fields (dropped {dropped})"


def _patch_record(cfg: dict[str, str], record_id: str, fields: dict) -> tuple[bool, Optional[str]]:
    """PATCH fields on an existing Airtable record."""
    import requests

    from urllib.parse import quote

    table = quote(cfg["table"])
    url = f"https://api.airtable.com/v0/{cfg['base_id']}/{table}/{record_id}"
    body = {"fields": fields, "typecast": True}
    # Retry on 429 (rate limit) with backoff so bulk patch loops don't drop rows.
    last_err: Optional[str] = None
    for attempt in range(len(RETRY_BACKOFFS) + 1):
        try:
            resp = requests.patch(
                url,
                headers=_auth_headers(cfg),
                json=body,
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code == 200:
                return True, None
            if resp.status_code == 429 and attempt < len(RETRY_BACKOFFS):
                retry_after = resp.headers.get("Retry-After")
                try:
                    delay = float(retry_after) if retry_after else RETRY_BACKOFFS[attempt]
                except (TypeError, ValueError):
                    delay = RETRY_BACKOFFS[attempt]
                last_err = "HTTP 429 (rate limited)"
                time.sleep(delay)
                continue
            return False, f"HTTP {resp.status_code}: {resp.text[:240]}"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
            if attempt < len(RETRY_BACKOFFS):
                time.sleep(RETRY_BACKOFFS[attempt])
                continue
            return False, last_err
    return False, last_err or "patch failed"


def list_records_paginated(
    cfg: dict[str, str],
    *,
    fields: Optional[list[str]] = None,
    page_size: int = 100,
) -> list[dict]:
    """Fetch all records from the evaluations table (paginated GET).

    Returns raw Airtable records ``{"id", "fields", ...}``.
    """
    import requests

    out: list[dict] = []
    offset: Optional[str] = None
    params_base: dict[str, Any] = {"pageSize": max(1, min(page_size, 100))}
    if fields:
        for i, fname in enumerate(fields):
            params_base[f"fields[{i}]"] = fname

    while True:
        params = dict(params_base)
        if offset:
            params["offset"] = offset
        try:
            resp = requests.get(
                _base_url(cfg),
                headers=_auth_headers(cfg),
                params=params,
                timeout=REQUEST_TIMEOUT,
            )
            if resp.status_code != 200:
                logger.warning(
                    f"Airtable list_records_paginated: HTTP {resp.status_code} {resp.text[:200]}"
                )
                break
            payload = resp.json()
        except Exception as e:
            logger.warning(f"Airtable list_records_paginated failed: {e}")
            break

        out.extend(payload.get("records", []))
        offset = payload.get("offset")
        if not offset:
            break
        time.sleep(RATE_LIMIT_DELAY)

    return out


def patch_record_field(session_id: str, field_name: str, value) -> bool:
    """Patch a single field on the Airtable record matching a session ID."""
    return patch_record_fields(session_id, {field_name: value})


def patch_record_fields(session_id: str, fields: dict) -> bool:
    """Patch several fields on the Airtable record matching a session ID.

    Finds the record by searching for the session_id in the Notes field
    (which contains the session ID from the evaluation), then patches them in
    one request. Unknown columns are dropped rather than failing the patch, so
    a base missing a column never costs us the fields it does have.
    Best-effort -- never raises.
    """
    cfg = _get_config()
    if cfg is None or not fields:
        return False

    try:
        import requests
        from urllib.parse import quote

        known = _get_known_fields(cfg)
        if known:
            dropped = [k for k in fields if k not in known]
            if dropped:
                logger.warning(f"Airtable: dropping columns not present on base: {dropped}")
            fields = {k: v for k, v in fields.items() if k in known}
            if not fields:
                return False

        table = quote(cfg["table"])
        # Search for a record that has this session_id in Notes
        search_url = (
            f"https://api.airtable.com/v0/{cfg['base_id']}/{table}"
            f"?filterByFormula=FIND('{session_id[:8]}',{{Notes}})&maxRecords=1"
        )
        resp = requests.get(
            search_url, headers=_auth_headers(cfg), timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.debug(f"Airtable search for session {session_id[:8]} failed: {resp.status_code}")
            return False

        records = resp.json().get("records", [])
        if not records:
            logger.debug(f"Airtable: no record found for session {session_id[:8]}")
            return False

        record_id = records[0]["id"]
        ok, err = _patch_record(cfg, record_id, fields)
        # The schema could not be read (known is None), so an optional column
        # such as "Accepted Amount" may not exist: drop it and patch the rest,
        # the same self-healing the record writer has.
        dropped: list[str] = []
        while not ok and err and len(dropped) < 6:
            m = _UNKNOWN_FIELD_RE.search(err)
            if not m or m.group(1) not in fields:
                break
            fields = {k: v for k, v in fields.items() if k != m.group(1)}
            dropped.append(m.group(1))
            if not fields:
                return False
            ok, err = _patch_record(cfg, record_id, fields)
        if dropped:
            logger.warning(f"Airtable: patch dropped columns not present on base: {dropped}")
        if ok:
            logger.info(f"Airtable: patched {sorted(fields)} on {record_id}")
            return True
        logger.warning(f"Airtable PATCH {record_id}: {err}")
        return False
    except Exception as e:
        logger.warning(f"Airtable patch_record_fields failed: {e}")
        return False


def patch_in_house_evaluator_price(record_id: str, price_kes: float) -> bool:
    """Set In-House Evaluator Price (KES) on one record."""
    cfg = _get_config()
    if cfg is None:
        return False
    field = "In-House Evaluator Price (KES)"
    ok, err = _patch_record(cfg, record_id, {field: float(price_kes)})
    if ok:
        return True
    logger.warning(f"Airtable PATCH {record_id}: {err}")
    return False


def find_record_by_ref(session_ref8: str) -> dict | None:
    """Return {'id', 'fields'} for the Airtable row whose Notes contains
    'Ref: <session_ref8>', or None. Best-effort, never raises."""
    cfg = _get_config()
    if cfg is None:
        return None
    try:
        import requests
        from urllib.parse import quote
        table = quote(cfg["table"])
        url = (
            f"https://api.airtable.com/v0/{cfg['base_id']}/{table}"
            f"?filterByFormula=FIND('{session_ref8}',{{Notes}})&maxRecords=1"
        )
        resp = requests.get(url, headers=_auth_headers(cfg), timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return None
        records = resp.json().get("records", [])
        if not records:
            return None
        return {"id": records[0]["id"], "fields": records[0].get("fields", {}) or {}}
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Airtable find_record_by_ref failed: {e}")
        return None


def find_record_by_model_price(model: str, ai_price: float) -> dict | None:
    """Fallback match for historical rows without a Ref marker: match on exact
    Model Number AND AI Evaluated Price (KES). Returns {'id','fields'} or None."""
    cfg = _get_config()
    if cfg is None or not model:
        return None
    try:
        import requests
        from urllib.parse import quote
        safe_model = str(model).replace('"', '\\"')
        formula = f'AND({{Model Number}}="{safe_model}",{{AI Evaluated Price (KES)}}={float(ai_price or 0)})'
        table = quote(cfg["table"])
        url = (
            f"https://api.airtable.com/v0/{cfg['base_id']}/{table}"
            f"?filterByFormula={quote(formula)}&maxRecords=1"
        )
        resp = requests.get(url, headers=_auth_headers(cfg), timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return None
        records = resp.json().get("records", [])
        if not records:
            return None
        return {"id": records[0]["id"], "fields": records[0].get("fields", {}) or {}}
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Airtable find_record_by_model_price failed: {e}")
        return None


def list_records_by_model(model: str, max_records: int = 50) -> list[dict]:
    """Return [{'id','fields'}] for every row with an exact Model Number match.

    Used by the Gemini re-pricing pass to backfill 'New Price (Estimate)' on all
    historical rows of a model at once. Best-effort, never raises."""
    cfg = _get_config()
    if cfg is None or not model:
        return []
    try:
        import requests
        from urllib.parse import quote
        safe_model = str(model).replace('"', '\\"')
        formula = f'{{Model Number}}="{safe_model}"'
        table = quote(cfg["table"])
        url = (
            f"https://api.airtable.com/v0/{cfg['base_id']}/{table}"
            f"?filterByFormula={quote(formula)}&maxRecords={int(max(1, min(max_records, 100)))}"
        )
        resp = requests.get(url, headers=_auth_headers(cfg), timeout=REQUEST_TIMEOUT)
        if resp.status_code != 200:
            return []
        return [
            {"id": r["id"], "fields": r.get("fields", {}) or {}}
            for r in resp.json().get("records", [])
        ]
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Airtable list_records_by_model failed: {e}")
        return []


def patch_record_by_id(record_id: str, fields: dict) -> bool:
    """Patch arbitrary fields on a record by its Airtable id. Best-effort."""
    cfg = _get_config()
    if cfg is None or not fields:
        return False
    ok, err = _patch_record(cfg, record_id, fields)
    if not ok:
        logger.warning(f"Airtable PATCH {record_id}: {err}")
    return ok


def delete_record_by_id(record_id: str) -> bool:
    """Delete a record by its Airtable id. Best-effort — never raises."""
    cfg = _get_config()
    if cfg is None or not record_id:
        return False
    try:
        import requests
        url = f"{_base_url(cfg)}/{record_id}"
        resp = requests.delete(url, headers=_auth_headers(cfg), timeout=REQUEST_TIMEOUT)
        return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Airtable DELETE {record_id} failed: {e}")
        return False


# ---------------------------------------------------------------------------
# Public API — WRITE
# ---------------------------------------------------------------------------
def write_evaluation(data: dict) -> bool:
    """Write a single evaluation record to Airtable.

    Retries 3 times with 1s / 3s / 9s backoff. On total failure, payload is
    saved to `/app/airtable_fallback/` for later replay via `retry_failed_writes`.

    The caller is responsible for assembling the `data` dict. Expected keys
    (all optional — missing keys simply omit the column):

        - Date Submitted (str, ISO-8601)
        - Product Name (str)
        - Brand (str)
        - Model Number (str)
        - Category (str)
        - Age (Years) (number)
        - Condition (str — e.g. "A", "B", "Good")
        - Product Images (list[{"url": "..."}])
        - Customer Asking Price (KES) (number)
        - AI Evaluated Price (KES) (number)
        - Vertex AI Price (KES) (number)
        - In-House Evaluator Price (KES) (number — usually left blank)

    Never raises. Never blocks the caller more than ~13 seconds total.
    """
    cfg = _get_config()
    if cfg is None:
        logger.debug("Airtable: not configured, skipping write")
        return False

    # Strip any keys whose value is None / empty string / empty list so we don't
    # overwrite Airtable fields with blanks (Airtable treats "" differently from
    # missing, and rejects empty attachment arrays).
    fields = {
        k: v for k, v in data.items()
        if v is not None and v != "" and v != []
    }
    if not fields:
        return False

    # Pre-filter to columns that actually exist on the base (when the schema is
    # readable). This avoids 422s entirely; _post_record's self-healing handles
    # the case where the schema can't be read.
    known = _get_known_fields(cfg)

    # Safety net: if 'AI Pricing Justification' is mapped to a non-text Airtable
    # column (it is currently a `currency` field, which silently drops text), fold
    # a compact version into 'Notes' so the evidence is never lost — and keep the
    # dedicated column write too, so it starts working the moment the field type
    # is changed to Long text.
    just = fields.get("AI Pricing Justification")
    if just and isinstance(just, str):
        jt = _field_type("AI Pricing Justification")
        if jt is not None and jt not in _TEXT_FIELD_TYPES:
            compact = just.strip().replace("\n", " | ")[:900]
            existing_notes = str(fields.get("Notes", "") or "")
            merged = (existing_notes + " || JUSTIFICATION: " + compact).strip(" |")
            if "Notes" in (known or {"Notes"}):
                fields["Notes"] = merged[:2000]
            fields.pop("AI Pricing Justification", None)
            logger.warning(
                "Airtable: 'AI Pricing Justification' is a non-text field "
                f"({jt}); routed justification into Notes. Change the column type "
                "to 'Long text' to capture it in its own column."
            )
    if known:
        missing = [k for k in fields if k not in known]
        if missing:
            logger.warning(
                f"Airtable: dropping columns not present on base: {missing} "
                f"(add them to '{cfg['table']}' to capture these values)"
            )
        fields = {k: v for k, v in fields.items() if k in known}
        if not fields:
            return False

    last_err: Optional[str] = None
    for attempt, backoff in enumerate((0,) + RETRY_BACKOFFS, start=1):
        if backoff:
            time.sleep(backoff)
        ok, err = _post_record(cfg, fields)
        if ok:
            _bump_today_counter(success=True)
            logger.info(
                f"Airtable: wrote record (attempt {attempt}) — "
                f"{fields.get('Product Name', '?')}"
            )
            with _state_lock:
                _state["last_error"] = None
            return True
        last_err = err
        logger.warning(f"Airtable write attempt {attempt} failed: {err}")

    # All retries exhausted → persist to fallback
    _bump_today_counter(success=False)
    with _state_lock:
        _state["last_error"] = last_err
    _dump_fallback(fields)
    return False


def retry_failed_writes() -> int:
    """Replay any pending fallback JSON files into Airtable.

    Called at startup. Returns the number of records successfully recovered.
    Files that succeed are deleted; files that fail again stay on disk for
    the next boot.
    """
    cfg = _get_config()
    if cfg is None:
        return 0
    if not FALLBACK_DIR.exists():
        return 0

    recovered = 0
    pending_files = sorted(
        p for p in FALLBACK_DIR.iterdir()
        if p.is_file() and p.suffix == ".json"
    )
    if not pending_files:
        return 0

    logger.info(f"Airtable: attempting to replay {len(pending_files)} pending records")

    # Refresh schema once so replays also get pre-filtered to existing columns.
    known = _get_known_fields(cfg, force=True)
    consecutive_failures = 0
    MAX_CONSECUTIVE = 5  # circuit breaker: stop only on a sustained outage

    for fp in pending_files:
        try:
            fields = json.loads(fp.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"Airtable replay: skipping unreadable {fp.name}: {e}")
            continue

        if known:
            fields = {k: v for k, v in fields.items() if k in known}
            if not fields:
                # Nothing left to write — drop the stale file.
                try:
                    fp.unlink()
                except Exception:
                    pass
                continue

        ok, err = _post_record(cfg, fields)
        if ok:
            try:
                fp.unlink()
            except Exception:
                pass
            recovered += 1
            consecutive_failures = 0
            _bump_today_counter(success=True)
        else:
            logger.warning(f"Airtable replay: {fp.name} still failing — {err}")
            _bump_today_counter(success=False)
            consecutive_failures += 1
            # Only stop on a sustained outage, not a single bad record — a
            # single un-replayable file used to block the entire backlog.
            if consecutive_failures >= MAX_CONSECUTIVE:
                logger.warning(
                    f"Airtable replay: {consecutive_failures} consecutive failures — "
                    f"pausing replay (likely an outage). {recovered} recovered so far."
                )
                break

        time.sleep(RATE_LIMIT_DELAY)

    if recovered:
        logger.info(f"Airtable: recovered {recovered} pending records")
    return recovered


# ---------------------------------------------------------------------------
# Public API — READ (defined but NOT wired into the live pricing path)
# ---------------------------------------------------------------------------
def read_comparables(
    brand: str,
    category: str,
    limit: int = 10,
) -> list[dict]:
    """Query Airtable for past evaluations that have a human price filled in.

    Returns a list of dicts: `{ai_price, human_price, condition_grade, age_years}`.

    NOTE: This is NOT currently called from the live evaluator. It is exposed
    for future use once the learning loop is formally enabled.
    """
    cfg = _get_config()
    if cfg is None or not brand or not category:
        return []

    import requests

    safe_brand = brand.replace("'", "\\'")
    safe_cat = category.replace("'", "\\'")
    formula = (
        f"AND({{Brand}}='{safe_brand}',"
        f"{{Category}}='{safe_cat}',"
        f"{{In-House Evaluator Price (KES)}}>0)"
    )
    params = {
        "filterByFormula": formula,
        "maxRecords": max(1, min(int(limit or 10), 100)),
        "sort[0][field]": "Date Submitted",
        "sort[0][direction]": "desc",
    }

    try:
        resp = requests.get(
            _base_url(cfg),
            headers=_auth_headers(cfg),
            params=params,
            timeout=REQUEST_TIMEOUT,
        )
        if resp.status_code != 200:
            logger.warning(f"Airtable read_comparables: HTTP {resp.status_code}")
            return []
        records = resp.json().get("records", [])
    except Exception as e:
        logger.warning(f"Airtable read_comparables failed: {e}")
        return []

    out: list[dict] = []
    for r in records:
        f = r.get("fields", {})
        out.append({
            "ai_price": f.get("AI Evaluated Price (KES)") or 0,
            "human_price": f.get("In-House Evaluator Price (KES)") or 0,
            "condition_grade": f.get("Condition") or "",
            "age_years": f.get("Age (Years)") or 0,
        })
    return out


def get_historical_accuracy_ratio(brand: str, category: str) -> Optional[float]:
    """Return mean(human_price / ai_price) from recent Airtable comparables.

    Returns None if fewer than 3 valid data points are available.

    Used **after** ``reconcile_retail_price()`` in the evaluator router as a
    separate learning multiplier (Sheet/DB drive reconciliation; Airtable ratio
    corrects systematic AI-vs-human bias without double-counting Sheet rows).
    """
    comps = read_comparables(brand=brand, category=category, limit=25)
    ratios: list[float] = []
    for c in comps:
        ai = float(c.get("ai_price") or 0)
        human = float(c.get("human_price") or 0)
        if ai > 0 and human > 0:
            ratios.append(human / ai)
    if len(ratios) < 3:
        return None
    return round(sum(ratios) / len(ratios), 4)


# ---------------------------------------------------------------------------
# Public API — STATUS (for dashboard)
# ---------------------------------------------------------------------------
def get_service_status() -> dict[str, Any]:
    """Return a small status dict suitable for the ops dashboard."""
    cfg = _get_config()
    configured = cfg is not None

    pending = _count_fallback_records()
    with _state_lock:
        snap = dict(_state)

    if not configured:
        status = "disabled"
    elif snap["last_error"] or pending > 0:
        status = "degraded"
    elif snap["last_successful_write"]:
        status = "online"
    else:
        status = "idle"

    total_records: Optional[int] = None
    # Optionally query Airtable for total record count (cheap: 1 page, pageSize=1)
    if configured:
        try:
            import requests
            resp = requests.get(
                _base_url(cfg),
                headers=_auth_headers(cfg),
                params={"pageSize": 1, "fields[]": []},
                timeout=5,
            )
            if resp.status_code == 200:
                # Airtable doesn't expose a total count; approximate via offset
                # presence. For a simple "is reachable" signal we treat 200 as OK.
                total_records = None
        except Exception:
            pass

    return {
        "service": "airtable",
        "status": status,
        "configured": configured,
        "base_id": (cfg or {}).get("base_id"),
        "table": (cfg or {}).get("table"),
        "last_successful_write": snap.get("last_successful_write"),
        "last_error": snap.get("last_error"),
        "writes_today": snap.get("writes_today", 0),
        "total_writes": snap.get("total_writes", 0),
        "total_failures": snap.get("total_failures", 0),
        "pending_fallback_records": pending,
        "total_records": total_records,
    }


# ---------------------------------------------------------------------------
# Convenience: fire-and-forget from sync code
# ---------------------------------------------------------------------------
def write_evaluation_async(data: dict) -> None:
    """Spawn a daemon thread to write_evaluation. Never blocks, never raises."""
    try:
        t = threading.Thread(target=write_evaluation, args=(data,), daemon=True)
        t.start()
    except Exception as e:
        logger.warning(f"Airtable async write dispatch failed: {e}")
