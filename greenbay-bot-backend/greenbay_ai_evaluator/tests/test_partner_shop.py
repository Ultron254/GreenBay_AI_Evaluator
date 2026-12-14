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


# ---------------------------------------------------------------------------
# Mika (mikaappliances.com, public GraphQL)
# ---------------------------------------------------------------------------
def _mika_raw(**kw):
    raw = {
        "id": None, "name": "MIKA Chest Freezer, 280L", "slug": "mika-chest-freezer-280l-HAFRMI038",
        "sku": "MCF280ADG(MCF300SG)", "status": "publish", "stock_quantity": 12,
        "regular_price": 74995, "sale_price": 66995, "date_on_sale_from": "2026-01-01", "date_on_sale_to": "2099-01-31",
        "warranty_period": "2 Years", "collection": "RUBY",
        "categories": [{"name": "lda"}, {"name": "freezers"}, {"name": "chest-freezers"}],
        "images": [{"src": "https://media.mikaappliances.com/x.png"}],
        "short_description": "<ul><li><strong>Turbo Freeze</strong> - rapid cooling</li>"
                             "<li>Net capacity: 280Litres</li><li>Product Dimensions (MM): 1100 x 612 x 890</li></ul>",
        "meta_data": [{"key": "item_code", "value": "HAFRMI038"}],
    }
    raw.update(kw)
    return raw


def test_mika_product_record():
    from greenbay_ai_evaluator.partners.shop import scrape_mika as m

    p = m._product(_mika_raw())
    assert p["id"] == m.product_id(_mika_raw(name="Renamed")) and p["item_code"] == "HAFRMI038"
    assert p["price"] == 66995 and p["was_price"] == 74995 and p["on_sale"] and p["in_stock"]
    assert [c["slug"] for c in p["categories"]] == ["freezers"]
    labels = {s["label"]: s["value"] for s in p["specs"]}
    assert labels["Model"] == "MCF280ADG(MCF300SG)" and labels["Net capacity"] == "280Litres"
    assert "Turbo Freeze" not in labels and p["highlights"][0]["label"] == "Turbo Freeze"
    assert p["dimensions"] == [{"label": "Product Dimensions (MM)", "value": "1100 x 612 x 890"}]
    assert p["url"] == "https://mikaappliances.com/product/mika-chest-freezer-280l-HAFRMI038"
    expired = m._product(_mika_raw(date_on_sale_to="2020-01-01", stock_quantity=0))
    assert expired["price"] == 74995 and expired["was_price"] is None and not expired["in_stock"]


def test_mika_quick_update_moves_only_price_and_stock(monkeypatch):
    from greenbay_ai_evaluator.partners.shop import scrape_mika as m

    data = {"scraped_at": "2026-12-14T00:00:00+00:00", "products": [m._product(_mika_raw())]}
    live = {"lda": [{"slug": "mika-chest-freezer-280l-HAFRMI038", "stock_quantity": 0,
                     "regular_price": 79995, "sale_price": None}]}
    monkeypatch.setattr(m, "_gql", lambda session, q, v: {"category": live.get(v["category"], [])})
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    out = m.quick_update(data)
    p = out["products"][0]
    assert p["price"] == 79995 and not p["in_stock"] and p["specs"] == data["products"][0]["specs"]
    assert out["scraped_at"] == data["scraped_at"] and out["stock_checked_at"]
    live["lda"] = []  # a product gone from the listing: a full read is needed
    assert m.quick_update(data) is None


def test_mika_old_upload_links_move_to_the_media_host():
    from greenbay_ai_evaluator.partners.shop import scrape_mika as m

    assert m._image_url("https://mikaappliances.com/wp-content/uploads/2021/10/MTS4305.jpg") == \
        "https://media.mikaappliances.com/file/linesman/product-image/MTS4305.jpg"
    keep = "https://media.mikaappliances.com/file/linesman/product-image/MCF300SG.png"
    assert m._image_url(keep) == keep
    p = m._product(_mika_raw(images=[{"src": "https://mikaappliances.com/wp-content/uploads/2021/10/X1.jpg"}]))
    assert p["image"].startswith(m.MEDIA) and p["_moved_images"] == [p["image"]]
