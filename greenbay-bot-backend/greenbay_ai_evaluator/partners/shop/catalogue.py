"""Partner shop catalogues: the scraped product list a swap customer picks from.

The bundled file (``data/<slug>.json``) ships with the code so the page works
on a fresh deploy. The daily refresh writes to a writable directory
(``GB_SHOP_DATA_DIR``, default ``/tmp/greenbay-shop``); the newest good file
wins. Reads are cached by file modification time, so a refresh is picked up
without a restart.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

BUNDLED_DIR = Path(__file__).resolve().parent / "data"
REFRESH_SECONDS = 24 * 3600

# slug -> scraper module function; only Vision Plus for now.
SCRAPERS = {"vision-plus": "greenbay_ai_evaluator.partners.shop.scrape_visionplus"}

_cache: dict[str, tuple[float, str, dict]] = {}


def runtime_dir() -> Path:
    return Path(os.environ.get("GB_SHOP_DATA_DIR") or "/tmp/greenbay-shop")


def _candidates(slug: str) -> list[Path]:
    name = f"{slug}.json"
    return [p for p in (runtime_dir() / name, BUNDLED_DIR / name) if p.is_file()]


def _load_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("products"):
            return data
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Shop catalogue unreadable {path}: {e}")
    return None


def load(slug: str) -> dict | None:
    """The freshest readable catalogue for a partner, or None."""
    best: tuple[str, Path, float] | None = None
    for path in _candidates(slug):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        cached = _cache.get(str(path))
        data = cached[2] if cached and cached[0] == mtime else _load_file(path)
        if data is None:
            continue
        _cache[str(path)] = (mtime, str(path), data)
        stamp = str(data.get("scraped_at") or "")
        if best is None or stamp > best[0]:
            best = (stamp, path, mtime)
    if best is None:
        return None
    return _cache[str(best[1])][2]


def list_products(slug: str) -> list[dict]:
    data = load(slug)
    return list(data["products"]) if data else []


def get_product(slug: str, product_id) -> dict | None:
    try:
        pid = int(product_id)
    except (TypeError, ValueError):
        return None
    for p in list_products(slug):
        if p.get("id") == pid:
            return p
    return None


def categories(slug: str) -> list[dict]:
    """Top-level categories that have products, in the order Vision Plus uses."""
    data = load(slug) or {}
    products = data.get("products") or []
    counts: dict[int, int] = {}
    for p in products:
        for c in p.get("categories") or []:
            counts[c["id"]] = counts.get(c["id"], 0) + 1
    cats = data.get("categories") or []
    out = []
    for c in cats:
        if c.get("parent", 0) == 0 and counts.get(c["id"]):
            subs = [
                {"id": s["id"], "name": s["name"], "slug": s["slug"], "count": counts.get(s["id"], 0)}
                for s in cats if s.get("parent") == c["id"] and counts.get(s["id"])
            ]
            out.append({"id": c["id"], "name": c["name"], "slug": c["slug"],
                        "count": counts[c["id"]], "children": subs})
    return out


# The menu visionplus.co.ke shows in its header, mapped onto its WooCommerce
# category slugs. A slug missing from the live data is simply skipped.
MENUS = {
    "vision-plus": [
        ("TVs", "tvs", ["televisions", "qled"]),
        ("Home Audio", "home-audio", ["audio", "sound-bar", "tower-speakers"]),
        ("Home Appliances", "home-appliances", ["home-appliances"]),
        ("Portable Audio", "portable-audio", ["wearables", "portable-audio", "vp-zen"]),
        ("Digital IT", "digital-it", ["digital-it"]),
        ("Accessories", "accessories", ["accessories", "bb2bbm"]),
    ],
}


def menu(slug: str) -> list[dict]:
    """Header menu groups: each lists the category ids it covers and its
    sub-categories, with product counts. Falls back to the top categories."""
    data = load(slug) or {}
    products = data.get("products") or []
    cats = data.get("categories") or []
    by_slug = {c["slug"]: c for c in cats}
    groups = MENUS.get(slug)
    if not groups:
        return [{"name": c["name"], "slug": c["slug"], "ids": [c["id"]], "children": c["children"],
                 "count": c["count"]} for c in categories(slug)]
    out = []
    for name, gslug, cat_slugs in groups:
        ids = [by_slug[s]["id"] for s in cat_slugs if s in by_slug]
        if not ids:
            continue
        idset = set(ids)
        count = sum(1 for p in products if idset & {c["id"] for c in p.get("categories") or []})
        if not count:
            continue
        children = []
        for c in cats:
            if c.get("parent") in idset or (c["id"] in idset and len(ids) > 1):
                n = sum(1 for p in products if c["id"] in {x["id"] for x in p.get("categories") or []})
                if n and n < count:  # a sub-group that covers everything adds nothing
                    children.append({"id": c["id"], "name": c["name"], "slug": c["slug"], "count": n})
        out.append({"name": name, "slug": gslug, "ids": ids, "children": children, "count": count})
    return out


def payload(slug: str) -> dict | None:
    data = load(slug)
    if not data:
        return None
    return {
        "partner": slug,
        "scraped_at": data.get("scraped_at"),
        "source": data.get("source"),
        "categories": categories(slug),
        "menu": menu(slug),
        "products": data.get("products") or [],
    }


# ---------------------------------------------------------------- refresh

def _age_seconds(slug: str) -> float:
    """Age of the freshest catalogue by its own scraped_at stamp (a deploy
    resets file times, so mtime would hide a stale bundled file)."""
    data = load(slug)
    try:
        stamp = datetime.fromisoformat(str((data or {}).get("scraped_at")))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return time.time() - stamp.timestamp()
    except (TypeError, ValueError):
        return float("inf")


def refresh_now(slug: str) -> bool:
    """Blocking: scrape and write to the runtime dir. Never raises."""
    import importlib

    mod_name = SCRAPERS.get(slug)
    if not mod_name:
        return False
    try:
        mod = importlib.import_module(mod_name)
        data = mod.scrape()
        return bool(mod.write_if_good(data, runtime_dir() / f"{slug}.json"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Shop catalogue refresh failed for {slug}: {e}")
        return False


async def refresh_loop() -> None:
    """Once a day per partner (and soon after startup when the catalogue is
    a day old). Started from app.main's lifespan. The scrape runs in a worker
    thread so the event loop never waits on it; failures keep the old file."""
    await asyncio.sleep(60)  # let the app finish starting
    while True:
        for slug in SCRAPERS:
            try:
                if _age_seconds(slug) >= REFRESH_SECONDS - 600:
                    ok = await asyncio.to_thread(refresh_now, slug)
                    logger.info(f"Shop catalogue refresh {slug}: {'ok' if ok else 'kept previous'}")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Shop catalogue loop error {slug}: {e}")
        await asyncio.sleep(3600)  # checks hourly; scrapes only when a day old


