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

# slug -> the module that reads that partner's site.
SCRAPERS = {
    "vision-plus": "greenbay_ai_evaluator.partners.shop.scrape_visionplus",
    "mika": "greenbay_ai_evaluator.partners.shop.scrape_mika",
}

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
    # Mika files products by type (scrape_mika); these are its groups.
    "mika": [
        ("Fridges & Freezers", "fridges-freezers",
         ["fridges", "freezers", "showcase-chillers", "back-bar-chillers", "wine-chillers", "ice-makers"]),
        ("Cooking", "cooking",
         ["standing-cookers", "built-in-ovens", "built-in-hobs", "hoods", "built-in-microwaves", "dishwarmers",
          "microwave-ovens", "gas-stoves", "commercial-microwaves", "portable-cookers", "smart-pressure-cookers",
          "lpg-gas-pipes"]),
        ("Laundry & Dishwashers", "laundry",
         ["washing-machines", "dryers", "dishwashers", "built-in-dishwasher", "irons", "garment-steamers",
          "nano-ionic-steamers", "nano-ionic-steamer-accessories"]),
        ("Water Dispensers", "water-dispensers", ["water-dispensers"]),
        ("Small Kitchen", "small-kitchen",
         ["kettles", "blenders", "air-fryers", "toasters", "juicers", "mixers", "sandwich-makers", "coffee-makers",
          "food-processors", "milk-frothers", "salad-makers", "cup-holders"]),
        ("Fans, Heaters & AC", "seasonal", ["fans", "heaters", "air-conditioners", "air-conditioners-accessories"]),
        ("Power Protection", "power-protection", ["power-protection-devices"]),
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
        "stock_checked_at": data.get("stock_checked_at") or data.get("scraped_at"),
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


def refresh_stock(slug: str) -> bool | None:
    """Blocking: prices and stock only (a few requests). Returns None when the
    product set changed and a full scrape is needed. Never raises."""
    import importlib

    mod_name = SCRAPERS.get(slug)
    data = load(slug)
    if not mod_name or data is None:
        return False
    try:
        mod = importlib.import_module(mod_name)
        fresh = mod.quick_update(data)
        if fresh is None:
            return None
        return bool(mod.write_if_good(fresh, runtime_dir() / f"{slug}.json"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Shop stock refresh failed for {slug}: {e}")
        return False


def in_stock_now(slug: str, product_id) -> bool:
    """Checked live with the partner's site at the moment of a pick; falls
    back to the catalogue's last known stock when the site does not answer."""
    import importlib

    p = get_product(slug, product_id)
    mod_name = SCRAPERS.get(slug)
    live = None
    if mod_name:
        try:
            live = importlib.import_module(mod_name).live_stock(int(product_id))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Live stock check unavailable for {slug} {product_id}: {e}")
    if live is not None:
        return live
    return bool(p and p.get("in_stock"))


async def refresh_loop() -> None:
    """Hourly: prices and stock from one listing request; the full scrape
    (product pages, specs) once a day or when products were added or removed.
    Started from app.main's lifespan. Work runs in a worker thread so the
    event loop never waits on it; failures keep the old file."""
    await asyncio.sleep(60)  # let the app finish starting
    while True:
        for slug in SCRAPERS:
            try:
                if _age_seconds(slug) >= REFRESH_SECONDS - 600 or load(slug) is None:
                    ok = await asyncio.to_thread(refresh_now, slug)
                    logger.info(f"Shop catalogue refresh {slug}: {'ok' if ok else 'kept previous'}")
                else:
                    ok = await asyncio.to_thread(refresh_stock, slug)
                    if ok is None:
                        ok = await asyncio.to_thread(refresh_now, slug)
                        logger.info(f"Shop catalogue changed, full refresh {slug}: {'ok' if ok else 'kept previous'}")
                    else:
                        logger.info(f"Shop stock refresh {slug}: {'ok' if ok else 'kept previous'}")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Shop catalogue loop error {slug}: {e}")
        await asyncio.sleep(3600)
