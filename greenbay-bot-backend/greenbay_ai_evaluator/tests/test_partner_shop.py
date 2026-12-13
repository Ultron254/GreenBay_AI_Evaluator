"""Vision Plus swap-credit shop: bundled catalogue, products API, page."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from greenbay_ai_evaluator.partners.shop import catalogue
from greenbay_ai_evaluator.partners.shop.router import SHOP_PAGE, shop_api_router, shop_page_router


@pytest.fixture(autouse=True)
def _bundled_only(tmp_path, monkeypatch):
    # An empty runtime dir: tests read the committed file only.
    monkeypatch.setenv("GB_SHOP_DATA_DIR", str(tmp_path / "runtime"))
    catalogue._cache.clear()


@pytest.fixture()
def client():
    app = FastAPI()
    app.include_router(shop_api_router, prefix="/tradein")
    app.include_router(shop_page_router)
    return TestClient(app)


def test_shop_catalogue_loads_bundled_file():
    products = catalogue.list_products("vision-plus")
    assert len(products) >= 10
    p = products[0]
    for key in ("id", "name", "model", "price", "currency", "url", "image", "specs", "dimensions"):
        assert key in p
    assert all(isinstance(x["id"], int) for x in products)
    assert catalogue.list_products("no-such-partner") == []


def test_shop_get_product():
    first = catalogue.list_products("vision-plus")[0]
    assert catalogue.get_product("vision-plus", first["id"])["name"] == first["name"]
    assert catalogue.get_product("vision-plus", str(first["id"]))["id"] == first["id"]
    assert catalogue.get_product("vision-plus", 0) is None
    assert catalogue.get_product("vision-plus", "abc") is None


def test_shop_products_api(client):
    r = client.get("/tradein/partners/vision-plus/shop/products")
    assert r.status_code == 200
    body = r.json()
    assert body["products"] and body["categories"]
    assert body["scraped_at"]
    top = {c["name"] for c in body["categories"]}
    assert "Televisions" in top
    assert client.get("/tradein/partners/nobody/shop/products").status_code == 404
    pid = body["products"][0]["id"]
    assert client.get(f"/tradein/partners/vision-plus/shop/products/{pid}").json()["id"] == pid


def test_shop_runtime_file_wins_when_newer(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    bundled = json.loads((catalogue.BUNDLED_DIR / "vision-plus.json").read_text())
    bundled["scraped_at"] = "2999-01-01T00:00:00+00:00"
    bundled["products"] = bundled["products"][:3]
    (runtime / "vision-plus.json").write_text(json.dumps(bundled))
    catalogue._cache.clear()
    assert len(catalogue.list_products("vision-plus")) == 3


def test_shop_never_writes_a_failed_scrape(tmp_path):
    from greenbay_ai_evaluator.partners.shop.scrape_visionplus import write_if_good

    out = tmp_path / "vp.json"
    out.write_text('{"products": [1]}')
    assert write_if_good({"products": []}, out) is False
    assert out.read_text() == '{"products": [1]}'


def test_shop_page_is_noindex_and_has_no_em_dash(client):
    r = client.get("/vision-plus/shop")
    assert r.status_code == 200
    assert 'name="robots" content="noindex' in r.text
    assert "Shopping with your GreenBay swap credit" in r.text
    for f in (SHOP_PAGE, SHOP_PAGE.with_suffix(".js"), SHOP_PAGE.with_suffix(".css")):
        assert "—" not in f.read_text()


def test_quick_update_moves_only_price_and_stock(monkeypatch):
    """The hourly check changes price and stock, keeps the specs from the
    daily scrape, and asks for a full scrape when products come or go."""
    from greenbay_ai_evaluator.partners.shop import scrape_visionplus as sv

    data = catalogue.load("vision-plus")
    first = data["products"][0]

    def raw(p, stock):
        return {"id": p["id"], "name": p["name"], "is_in_stock": stock, "on_sale": False, "permalink": p["url"],
                "prices": {"price": "1234500", "regular_price": "1234500", "sale_price": "1234500",
                           "currency_minor_unit": 2, "currency_code": "KES", "currency_prefix": "KSh "},
                "images": [], "categories": [], "attributes": [], "tags": [], "short_description": "",
                "description": "", "sku": p.get("model") or ""}

    monkeypatch.setattr(sv, "_list_products", lambda session: [raw(p, False) for p in data["products"]])
    fresh = sv.quick_update(data)
    got = fresh["products"][0]
    assert got["in_stock"] is False and got["price"] == 12345.0
    assert got["specs"] == first["specs"] and got["name"] == first["name"]
    assert fresh["scraped_at"] == data["scraped_at"] and fresh["stock_checked_at"]
    monkeypatch.setattr(sv, "_list_products", lambda session: [raw(p, True) for p in data["products"][1:]])
    assert sv.quick_update(data) is None
