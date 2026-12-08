from __future__ import annotations

from pathlib import Path
from fastapi.testclient import TestClient

from app.cnc73_sync import (
    ensure_db_hydrated,
    export_snapshot,
    find_best_cnc73_tool,
    list_categories,
    match_hardtool_stock,
    parse_categories_html,
    parse_listing_page_html,
    parse_pagination_info,
    parse_product_detail_html,
    parse_sitemap_leaf_sections,
    search_products,
    upsert_categories,
    upsert_products,
    refresh_category_counts_and_meta,
)
from app.main import app
from app.repository import ToolingRepository


SAMPLE_CATALOG_HTML = """
<div class="section_item item bordered box-shadow">
  <table class="section_item_inner"><tr>
    <td class="image"><a href="/catalog/stanki-5197/"><img data-src="/upload/resize_cache/iblock/9e9/150_150_1/stanki.png" src="/bitrix/templates/aspro_max/images/loaders/double_ring.svg" /></a></td>
    <td class="section_info"><ul><li class="name text-center"><a href="/catalog/stanki-5197/" class="dark_link"><span class="font_md">Станки</span></a><span class="element-count2 muted font_xs">390 товаров</span></li></ul></td>
  </tr></table>
</div>
<div class="section_item item bordered box-shadow">
  <table class="section_item_inner"><tr>
    <td class="image"><a href="/catalog/plastiny-tverdosplavnye-4708/"><img data-src="/upload/resize_cache/iblock/29a/150_150_1/plastiny.png" /></a></td>
    <td class="section_info"><ul><li class="name text-center"><a href="/catalog/plastiny-tverdosplavnye-4708/" class="dark_link"><span class="font_md">Пластины твердосплавные</span></a><span class="element-count2 muted font_xs">4 332 товара</span></li></ul></td>
  </tr></table>
</div>
"""

SAMPLE_LISTING_HTML = """
<h1>Пластины CCGT</h1>
<div class="catalog-block-view__item js-notice-block item_block" data-id="135210">
  <div class="catalog_item_wrapp">
    <a href="/catalog/plastiny-tverdosplavnye-4708/plastiny-tokarnye-4731/ccgt-4733/135210/" class="thumb">
      <img class="lazy" data-src="/upload/resize_cache/iblock/c92/600_600/ccgt.jpeg" src="/bitrix/templates/aspro_max/images/loaders/double_ring.svg" />
    </a>
    <div class="item-title">
      <a href="/catalog/plastiny-tverdosplavnye-4708/plastiny-tokarnye-4731/ccgt-4733/135210/"><span>CCGT0301005L-XF-HR1135 Пластина токарная</span></a>
    </div>
    <div class="item-stock"><span class="icon stock"></span><span class="value font_sxs">В наличии: 70</span></div>
    <div class="article_block" data-name="Арт." data-value="CCGT0301005L-XF-HR1135"><div class="muted">Арт.: CCGT0301005L-XF-HR1135</div></div>
    <div class="price font-bold font_mxs" data-currency="RUB" data-value="716"><span class="price_value">716</span></div>
  </div>
</div>
<div class="catalog-block-view__item js-notice-block item_block" data-id="150784">
  <div class="catalog_item_wrapp">
    <div class="item-title">
      <a href="/catalog/stanki-5197/valtsy/150784/"><span>Станок вальцовочный ручной Stalex W01-2х1250</span></a>
    </div>
    <div class="item-stock"><span class="icon order"></span><span class="value font_sxs">Под заказ</span></div>
    <div class="article_block" data-name="Арт." data-value="374104"></div>
    <div class="price font-bold font_mxs" data-currency="RUB" data-value="127458"><span class="price_value">127&nbsp;458</span></div>
  </div>
</div>
<div class="module-pagination">
  <div class="nums">
    <span class="cur">1</span>
    <a href="/catalog/plastiny-tverdosplavnye-4708/plastiny-tokarnye-4731/ccgt-4733/?PAGEN_1=2">2</a>
    <a href="/catalog/plastiny-tverdosplavnye-4708/plastiny-tokarnye-4731/ccgt-4733/?PAGEN_1=5">5</a>
  </div>
</div>
"""

SAMPLE_DETAIL_HTML = """
<meta itemprop="description" content="Твердосплавная токарная пластина для чистовой обработки" />
<table class="props_list nbg">
  <tbody class="js-offers-prop">
    <tr class="js-prop-replace">
      <td class="char_name"><span class="js-prop-title">Обрабатываемый материал</span></td>
      <td class="char_value"><span class="js-prop-value">P M H</span></td>
    </tr>
    <tr class="js-prop-replace">
      <td class="char_name"><span class="js-prop-title">Сплав</span></td>
      <td class="char_value"><span class="js-prop-value">HR1135</span></td>
    </tr>
  </tbody>
</table>
"""

SAMPLE_SITEMAP_XML = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://cnc73.ru/catalog/stanki-5197/</loc></url>
  <url><loc>https://cnc73.ru/catalog/stanki-5197/zatochnye-stanki-4386/147630/</loc></url>
  <url><loc>https://cnc73.ru/catalog/stanki-5197/zatochnye-stanki-4386/147631/</loc></url>
  <url><loc>https://cnc73.ru/catalog/plastiny-tverdosplavnye-4708/plastiny-tokarnye-4731/ccgt-4733/135210/</loc></url>
</urlset>
"""


def test_cnc73_html_and_sitemap_parsers():
    cats = parse_categories_html(SAMPLE_CATALOG_HTML)
    assert len(cats) == 2
    assert cats[0]["slug"] == "stanki-5197"
    assert cats[0]["expected_count"] == 390
    assert cats[1]["expected_count"] == 4332
    assert cats[0]["image_url"].startswith("https://cnc73.ru/upload/")

    items, max_pg = parse_listing_page_html(
        SAMPLE_LISTING_HTML,
        category_slug="plastiny-tverdosplavnye-4708",
        category_name="Пластины твердосплавные",
    )
    assert max_pg == 5
    max_pg2, p_param = parse_pagination_info(SAMPLE_LISTING_HTML)
    assert max_pg2 == 5 and p_param == "PAGEN_1"
    assert len(items) == 2

    p1 = items[0]
    assert p1["external_id"] == "135210"
    assert p1["sku"] == "CCGT0301005L-XF-HR1135"
    assert p1["price_rub"] == 716.0
    assert p1["in_stock"] == 1 and p1["stock_qty"] == 70
    assert p1["subcategory_name"] == "Пластины CCGT"
    assert p1["image_url"] == "https://cnc73.ru/upload/resize_cache/iblock/c92/600_600/ccgt.jpeg"

    p2 = items[1]
    assert p2["external_id"] == "150784"
    assert p2["in_stock"] == 0 and p2["stock_qty"] == 0
    assert p2["price_rub"] == 127458.0

    detail = parse_product_detail_html(SAMPLE_DETAIL_HTML)
    assert detail["specs"]["Обрабатываемый материал"] == "P M H"
    assert detail["specs"]["Сплав"] == "HR1135"
    assert "чистовой обработки" in detail["description"]

    leaves = parse_sitemap_leaf_sections(SAMPLE_SITEMAP_XML)
    assert leaves["stanki-5197"] == ["https://cnc73.ru/catalog/stanki-5197/zatochnye-stanki-4386/"]
    assert leaves["plastiny-tverdosplavnye-4708"] == [
        "https://cnc73.ru/catalog/plastiny-tverdosplavnye-4708/plastiny-tokarnye-4731/ccgt-4733/"
    ]


def test_cnc73_sqlite_search_filters_and_hardtool_match(tmp_path: Path):
    db_path = tmp_path / "test_cnc73.sqlite"
    cats = parse_categories_html(SAMPLE_CATALOG_HTML)
    upsert_categories(cats, db_path=db_path)

    items, _ = parse_listing_page_html(
        SAMPLE_LISTING_HTML,
        category_slug="plastiny-tverdosplavnye-4708",
        category_name="Пластины твердосплавные",
    )
    items.append(
        {
            "external_id": "999001",
            "sku": "CNMG120408-CM-H9760PMS",
            "normalized_sku": "CNMG120408CMH9760PMS",
            "name": "CNMG 120408-CM H9760PMS Пластина токарная HARDTOOL",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "Пластины CNMG",
            "price_rub": 695.0,
            "stock_qty": 120,
            "in_stock": 1,
            "availability_text": "В наличии: 120",
            "url": "https://cnc73.ru/catalog/plastiny/999001/",
            "image_url": "https://cnc73.ru/upload/cnmg.jpg",
        }
    )
    upsert_products(items, db_path=db_path)
    refresh_category_counts_and_meta(matched_hardtool=1, db_path=db_path)

    cat_meta = list_categories(db_path=db_path)
    assert cat_meta["total_products"] == 3
    assert cat_meta["in_stock_products"] == 2
    assert cat_meta["matched_hardtool"] == 1

    res_all = search_products(db_path=db_path)
    assert res_all["total"] == 3

    res_stock = search_products(in_stock=True, sort="price_asc", db_path=db_path)
    assert res_stock["total"] == 2
    assert res_stock["items"][0]["external_id"] == "999001"

    res_q = search_products(q="CCGT0301005L", db_path=db_path)
    assert res_q["total"] == 1
    assert res_q["items"][0]["sku"] == "CCGT0301005L-XF-HR1135"

    matched = match_hardtool_stock(
        [{"iso_code": "CNMG 120408-CM", "grade_code": "H9760PMS"}],
        db_path=db_path,
    )
    assert "CNMG120408CM" in matched
    assert matched["CNMG120408CM"]["price_rub"] == 695.0
    assert matched["CNMG120408CM"]["stock_qty"] == 120


def test_cnc73_fastapi_endpoints():
    client = TestClient(app)

    r_cats = client.get("/api/cnc73/categories")
    assert r_cats.status_code == 200
    assert "categories" in r_cats.json()

    r_prods = client.get("/api/cnc73/products?page=1&page_size=10")
    assert r_prods.status_code == 200
    data = r_prods.json()
    assert "items" in data and "total" in data

    r_status = client.get("/api/cnc73/sync/status")
    assert r_status.status_code == 200
    assert "running" in r_status.json()

    r_sales = client.get("/api/sales/catalog")
    assert r_sales.status_code == 200
    assert len(r_sales.json()) > 0


def test_find_best_cnc73_tool_all_kinds(tmp_path: Path):
    db_path = tmp_path / "tools.sqlite"
    assert find_best_cnc73_tool("HOLE_DRILL", diameter_mm=3.5, db_path=db_path) is None

    products = [
        # Drills: traps (3.55, 13.5, out-of-stock) + valid HSS + valid carbide
        {
            "external_id": "d-trap1",
            "sku": "DRL-3.55",
            "name": "Сверло твердосплавное по металлу 3,55 мм",
            "category_slug": "sverla-tverdosplavnye-5047",
            "category_name": "Сверла твердосплавные",
            "subcategory_name": "ED3",
            "price_rub": 1500.0,
            "stock_qty": 10,
            "in_stock": 1,
            "availability_text": "В наличии: 10",
            "url": "https://cnc73.ru/d-trap1/",
            "image_url": "",
        },
        {
            "external_id": "d-trap2",
            "sku": "DRL-13.5",
            "name": "Сверло твердосплавное по металлу 13,5 мм",
            "category_slug": "sverla-tverdosplavnye-5047",
            "category_name": "Сверла твердосплавные",
            "subcategory_name": "ED3",
            "price_rub": 1500.0,
            "stock_qty": 10,
            "in_stock": 1,
            "availability_text": "В наличии: 10",
            "url": "https://cnc73.ru/d-trap2/",
            "image_url": "",
        },
        {
            "external_id": "d-hss",
            "sku": "3,5-HSSE",
            "name": "Сверло спиральное 3,5 мм HSS",
            "category_slug": "sverla-hss-korpusnye-ruzheynye-5020",
            "category_name": "Сверла HSS",
            "subcategory_name": "P8T5",
            "price_rub": 250.0,
            "stock_qty": 20,
            "in_stock": 1,
            "availability_text": "В наличии: 20",
            "url": "https://cnc73.ru/d-hss/",
            "image_url": "",
        },
        {
            "external_id": "d-carb",
            "sku": "BD03A0350-HF35",
            "name": "BD03A0350-HF35 Сверло твердосплавное по металлу Ø3.5 мм (3xD)",
            "category_slug": "sverla-tverdosplavnye-5047",
            "category_name": "Сверла твердосплавные",
            "subcategory_name": "BD03A",
            "price_rub": 1732.0,
            "stock_qty": 5,
            "in_stock": 1,
            "availability_text": "В наличии: 5",
            "url": "https://cnc73.ru/d-carb/",
            "image_url": "https://cnc73.ru/img/d.jpg",
        },
        # Taps & thread mills: traps (M40, M14, M60, M16) + valid M4, M6, M10x1.25, M12, G3/4, NPT 1/2
        {
            "external_id": "t-m40",
            "sku": "M40x4-S",
            "name": "Метчик M40x4 для глухих отверстий",
            "category_slug": "metchiki-plashki-zenkovki-5291",
            "category_name": "Метчики",
            "subcategory_name": "Метчики метрические для глухих отверстий",
            "price_rub": 5000.0,
            "stock_qty": 5,
            "in_stock": 1,
            "availability_text": "В наличии: 5",
            "url": "https://cnc73.ru/t-m40/",
            "image_url": "",
        },
        {
            "external_id": "t-m14",
            "sku": "M14x2-S",
            "name": "Метчик M14x2 для глухих отверстий",
            "category_slug": "metchiki-plashki-zenkovki-5291",
            "category_name": "Метчики",
            "subcategory_name": "Метчики метрические для глухих отверстий",
            "price_rub": 1500.0,
            "stock_qty": 5,
            "in_stock": 1,
            "availability_text": "В наличии: 5",
            "url": "https://cnc73.ru/t-m14/",
            "image_url": "",
        },
        {
            "external_id": "t-m4",
            "sku": "M4x0,7-S-TiCNC",
            "name": "Метчик M4*0,7 для глухих отверстий",
            "category_slug": "metchiki-plashki-zenkovki-5291",
            "category_name": "Метчики",
            "subcategory_name": "Метчики метрические для глухих отверстий",
            "price_rub": 408.0,
            "stock_qty": 12,
            "in_stock": 1,
            "availability_text": "В наличии: 12",
            "url": "https://cnc73.ru/t-m4/",
            "image_url": "",
        },
        {
            "external_id": "t-m16",
            "sku": "M16x2-S",
            "name": "Метчик M16x2 для глухих отверстий",
            "category_slug": "metchiki-plashki-zenkovki-5291",
            "category_name": "Метчики",
            "subcategory_name": "Метчики метрические для глухих отверстий",
            "price_rub": 1800.0,
            "stock_qty": 4,
            "in_stock": 1,
            "availability_text": "В наличии: 4",
            "url": "https://cnc73.ru/t-m16/",
            "image_url": "",
        },
        {
            "external_id": "t-m6",
            "sku": "M6x1-S-PMK",
            "name": "Метчик M6x1 для глухих отверстий",
            "category_slug": "metchiki-plashki-zenkovki-5291",
            "category_name": "Метчики",
            "subcategory_name": "Метчики метрические для глухих отверстий",
            "price_rub": 568.0,
            "stock_qty": 8,
            "in_stock": 1,
            "availability_text": "В наличии: 8",
            "url": "https://cnc73.ru/t-m6/",
            "image_url": "",
        },
        {
            "external_id": "t-m10f",
            "sku": "M10x1,25-S-DIN374",
            "name": "Метчик М10х1,25 для глухих отверстий",
            "category_slug": "metchiki-plashki-zenkovki-5291",
            "category_name": "Метчики",
            "subcategory_name": "Метчики метрические для глухих отверстий",
            "price_rub": 926.0,
            "stock_qty": 6,
            "in_stock": 1,
            "availability_text": "В наличии: 6",
            "url": "https://cnc73.ru/t-m10f/",
            "image_url": "",
        },
        {
            "external_id": "t-m12-tm",
            "sku": "ETC3.Z4.M12.1,75.10.TiAlN",
            "name": "ETC3.Z4.M12.1,75.10.TiAlN Фреза трехвитковая резьбонарезная",
            "category_slug": "frezy-monolitnye-5129",
            "category_name": "Фрезы монолитные",
            "subcategory_name": "Резьбофрезы ETC3",
            "price_rub": 8936.0,
            "stock_qty": 3,
            "in_stock": 1,
            "availability_text": "В наличии: 3",
            "url": "https://cnc73.ru/t-m12-tm/",
            "image_url": "",
        },
        {
            "external_id": "t-g34",
            "sku": 'G3/4"-S-TiCNC-PMK',
            "name": "Метчик для трубной резьбы 3/4 дюйма G3/4",
            "category_slug": "metchiki-plashki-zenkovki-5291",
            "category_name": "Метчики",
            "subcategory_name": "Метчики дюймовые (трубная резьба)",
            "price_rub": 5691.0,
            "stock_qty": 2,
            "in_stock": 1,
            "availability_text": "В наличии: 2",
            "url": "https://cnc73.ru/t-g34/",
            "image_url": "",
        },
        {
            "external_id": "t-npt12",
            "sku": "16IR-14NPT-HS5125",
            "name": "16IR-14NPT-HS5125 Пластина резьбовая NPT (Дюймовая коническая трубная резьба)",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "NPT",
            "price_rub": 362.0,
            "stock_qty": 10,
            "in_stock": 1,
            "availability_text": "В наличии: 10",
            "url": "https://cnc73.ru/t-npt12/",
            "image_url": "",
        },
        # Reamers (both SKU encoded & name encoded)
        {
            "external_id": "r-14",
            "sku": "T34.Z6.140.60.100.AlCrN",
            "name": "T34.Z6.140.60.100.AlCrN Развертка машинная твердосплавная",
            "category_slug": "metchiki-plashki-zenkovki-5291",
            "category_name": "Метчики",
            "subcategory_name": "Развёртки со спиральными канавками",
            "price_rub": 13875.0,
            "stock_qty": 2,
            "in_stock": 1,
            "availability_text": "В наличии: 2",
            "url": "https://cnc73.ru/r-14/",
            "image_url": "",
        },
        # Grooving
        {
            "external_id": "g-3",
            "sku": "MGMN300-M-HS7225",
            "name": "MGMN300-M-HS7225 Пластина отрезная, канавочная",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "MGMN",
            "price_rub": 292.0,
            "stock_qty": 40,
            "in_stock": 1,
            "availability_text": "В наличии: 40",
            "url": "https://cnc73.ru/g-3/",
            "image_url": "",
        },
        {
            "external_id": "g-5",
            "sku": "GROOVE-5MM",
            "name": "Пластина отрезная 5 мм",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "TKF",
            "price_rub": 480.0,
            "stock_qty": 15,
            "in_stock": 1,
            "availability_text": "В наличии: 15",
            "url": "https://cnc73.ru/g-5/",
            "image_url": "",
        },
        # External threading 55° & 60°
        {
            "external_id": "te-55",
            "sku": "16ER-AG55-DM215",
            "name": "16ER-AG55-DM215 Пластина резьбовая Whitworth 55°",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "Пластины резьбовые Whitworth",
            "price_rub": 410.0,
            "stock_qty": 20,
            "in_stock": 1,
            "availability_text": "В наличии: 20",
            "url": "https://cnc73.ru/te-55/",
            "image_url": "",
        },
        {
            "external_id": "te-60",
            "sku": "16ER-AG60-HS5125",
            "name": "16ER-AG60-HS5125 Пластина резьбовая ISO 60°",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "Пластины резьбовые ISO",
            "price_rub": 390.0,
            "stock_qty": 25,
            "in_stock": 1,
            "availability_text": "В наличии: 25",
            "url": "https://cnc73.ru/te-60/",
            "image_url": "",
        },
        # Shoulder & face mills
        {
            "external_id": "m-sh",
            "sku": "APMT1604PDER-HS5120",
            "name": "APMT1604PDER Пластина фрезерная 90°",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "APMT",
            "price_rub": 431.0,
            "stock_qty": 30,
            "in_stock": 1,
            "availability_text": "В наличии: 30",
            "url": "https://cnc73.ru/m-sh/",
            "image_url": "",
        },
        {
            "external_id": "m-turn-al-trap",
            "sku": "TCGT090202-AL-K10",
            "name": "TCGT090202-AL-K10 Пластина токарная по алюминию",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "TCGT",
            "price_rub": 112.0,
            "stock_qty": 100,
            "in_stock": 1,
            "availability_text": "В наличии: 100",
            "url": "https://cnc73.ru/catalog/plastiny-tverdosplavnye-4708/plastiny-tokarnye-4731/tcgt/m-turn-al-trap/",
            "image_url": "",
        },
        {
            "external_id": "m-sh-al",
            "sku": "APGT1604PDFR-G2-HRK10",
            "name": "APGT1604PDFR-G2-HRK10 Пластина фрезерная (MetalCraft)",
            "category_slug": "plastiny-tverdosplavnye-4708",
            "category_name": "Пластины твердосплавные",
            "subcategory_name": "APGT",
            "price_rub": 471.0,
            "stock_qty": 20,
            "in_stock": 1,
            "availability_text": "В наличии: 20",
            "url": "https://cnc73.ru/catalog/plastiny-tverdosplavnye-4708/plastiny-frezernye-4808/apgt/m-sh-al/",
            "image_url": "",
        },
        {
            "external_id": "m-fc",
            "sku": "AF01.12A27.080.06",
            "name": "AF01.12A27.080.06 Фреза торцевая насадная со сменными пластинами",
            "category_slug": "frezy-so-smennymi-plastinami-5077",
            "category_name": "Фрезы со сменными пластинами",
            "subcategory_name": "AF01",
            "price_rub": 6683.0,
            "stock_qty": 4,
            "in_stock": 1,
            "availability_text": "В наличии: 4",
            "url": "https://cnc73.ru/m-fc/",
            "image_url": "",
        },
    ]
    upsert_products(products, db_path=db_path)

    # Drills: 3.5 picks carbide over HSS and ignores 3.55 / 13.5
    d_res = find_best_cnc73_tool("HOLE_DRILL", diameter_mm=3.5, db_path=db_path)
    assert d_res is not None and d_res["external_id"] == "d-carb"
    assert d_res["in_stock"] is True and d_res["price_rub"] == 1732.0
    assert find_best_cnc73_tool("HOLE_DRILL", diameter_mm=99.0, db_path=db_path) is None

    # Taps: strict boundaries & thread mill for iso_group="S"
    assert find_best_cnc73_tool("THREAD_INTERNAL", thread_code="M4", db_path=db_path)["external_id"] == "t-m4"
    assert find_best_cnc73_tool("THREAD_INTERNAL", thread_code="M6", db_path=db_path)["external_id"] == "t-m6"
    assert find_best_cnc73_tool("THREAD_INTERNAL", thread_code="M10x1.25", db_path=db_path)["external_id"] == "t-m10f"
    assert find_best_cnc73_tool("THREAD_INTERNAL", thread_code="M12", iso_group="S", db_path=db_path)["external_id"] == "t-m12-tm"
    assert find_best_cnc73_tool("THREAD_INTERNAL", thread_code="G3/4", db_path=db_path)["external_id"] == "t-g34"
    assert find_best_cnc73_tool("THREAD_INTERNAL", thread_code="NPT 1/2", db_path=db_path)["external_id"] == "t-npt12"

    # External threading: 55° for G*, 60° otherwise
    assert find_best_cnc73_tool("THREAD_EXTERNAL", thread_code="G3/4", db_path=db_path)["external_id"] == "te-55"
    assert find_best_cnc73_tool("THREAD_EXTERNAL", thread_code="M20x1.5", db_path=db_path)["external_id"] == "te-60"

    # Reamer
    assert find_best_cnc73_tool("HOLE_PRECISION", diameter_mm=14.0, db_path=db_path)["external_id"] == "r-14"

    # Grooving
    assert find_best_cnc73_tool("GROOVE_PARTING", width_mm=3.0, db_path=db_path)["external_id"] == "g-3"
    assert find_best_cnc73_tool("GROOVE_PARTING", width_mm=5.0, db_path=db_path)["external_id"] == "g-5"

    # Milling
    assert find_best_cnc73_tool("SHOULDER_POCKET", db_path=db_path)["external_id"] == "m-sh"
    assert find_best_cnc73_tool("SHOULDER_POCKET", iso_group="N", db_path=db_path)["external_id"] == "m-sh-al"
    assert find_best_cnc73_tool("FACE_MILL", diameter_mm=80.0, db_path=db_path)["external_id"] == "m-fc"


def test_three_tier_hardtool_match_and_overlay(tmp_path: Path):
    db_path = tmp_path / "match3.sqlite"
    upsert_products(
        [
            {
                "external_id": "p-exact",
                "sku": "CNMG120408-CM-H9760PMS",
                "name": "CNMG120408-CM-H9760PMS Пластина токарная HARDTOOL",
                "category_slug": "plastiny-tverdosplavnye-4708",
                "category_name": "Пластины твердосплавные",
                "price_rub": 695.0,
                "stock_qty": 90,
                "in_stock": 1,
                "availability_text": "В наличии: 90",
                "url": "https://cnc73.ru/p-exact/",
                "image_url": "https://cnc73.ru/exact.jpg",
            },
            {
                "external_id": "p-prefix",
                "sku": "WNMG080408-CTM-EXTRA",
                "name": "WNMG080408-CTM-EXTRA Пластина токарная",
                "category_slug": "plastiny-tverdosplavnye-4708",
                "category_name": "Пластины твердосплавные",
                "price_rub": 510.0,
                "stock_qty": 30,
                "in_stock": 1,
                "availability_text": "В наличии: 30",
                "url": "https://cnc73.ru/p-prefix/",
                "image_url": "",
            },
            {
                "external_id": "p-analog-apmt",
                "sku": "APMT160408PDER-HS5120",
                "name": "APMT160408PDER-HS5120 Пластина фрезерная",
                "category_slug": "plastiny-tverdosplavnye-4708",
                "category_name": "Пластины твердосплавные",
                "price_rub": 431.0,
                "stock_qty": 55,
                "in_stock": 1,
                "availability_text": "В наличии: 55",
                "url": "https://cnc73.ru/p-analog-apmt/",
                "image_url": "https://cnc73.ru/apmt.jpg",
            },
            {
                "external_id": "p-analog-mgmn",
                "sku": "MGMN300-G-HS6115",
                "name": "MGMN300-G-HS6115 Пластина отрезная",
                "category_slug": "plastiny-tverdosplavnye-4708",
                "category_name": "Пластины твердосплавные",
                "price_rub": 292.0,
                "stock_qty": 18,
                "in_stock": 1,
                "availability_text": "В наличии: 18",
                "url": "https://cnc73.ru/p-analog-mgmn/",
                "image_url": "",
            },
        ],
        db_path=db_path,
    )

    repo = ToolingRepository(db_url="")
    repo.replace_stock(
        [
            {"iso_code": "CNMG 120408-CM", "grade_code": "H9760PMS", "qty": 40, "unit_price_rub": 650.0},
            {"iso_code": "WNMG 080408-CTM", "grade_code": "H7270PK", "qty": 40, "unit_price_rub": 680.0},
            {"iso_code": "APMT 1604PDER-M2", "grade_code": "H9760PMS", "qty": 40, "unit_price_rub": 730.0},
            {"iso_code": "MGMN 300-M", "grade_code": "H9760PMS", "qty": 40, "unit_price_rub": 620.0},
        ]
    )
    updated = repo.apply_cnc73_stock_overlay(db_path=db_path)
    assert updated == 4

    by_code = {x["normalized_code"]: x for x in repo.list_stock()}
    # Tier 1 exact: price & qty updated
    assert by_code["CNMG120408CM"]["cnc73_match_kind"] == "exact"
    assert by_code["CNMG120408CM"]["unit_price_rub"] == 695.0
    assert by_code["CNMG120408CM"]["qty"] == 90
    # Tier 2 prefix exact: price & qty updated
    assert by_code["WNMG080408CTM"]["cnc73_match_kind"] == "exact"
    assert by_code["WNMG080408CTM"]["unit_price_rub"] == 510.0
    assert by_code["WNMG080408CTM"]["qty"] == 30
    # Tier 3 iso_analog: keeps HARDTOOL price & qty, attaches analog fields
    assert by_code["APMT1604PDERM2"]["cnc73_match_kind"] == "iso_analog"
    assert by_code["APMT1604PDERM2"]["unit_price_rub"] == 730.0
    assert by_code["APMT1604PDERM2"]["qty"] == 40
    assert by_code["APMT1604PDERM2"]["cnc73_analog_sku"] == "APMT160408PDER-HS5120"
    assert by_code["APMT1604PDERM2"]["cnc73_analog_price_rub"] == 431.0
    assert by_code["MGMN300M"]["cnc73_match_kind"] == "iso_analog"
    assert by_code["MGMN300M"]["unit_price_rub"] == 620.0
    assert by_code["MGMN300M"]["cnc73_analog_sku"] == "MGMN300-G-HS6115"


def test_repository_new_holders_present():
    repo = ToolingRepository(db_url="")
    by_id = {ins["id"]: ins for ins in repo.list_inserts("TURNING")}
    t14_codes = {h["code"] for h in by_id["ht-t14"]["holders"]}
    t15_codes = {h["code"] for h in by_id["ht-t15"]["holders"]}
    assert "SCLCR 2020K 09" in t14_codes
    assert "S40T-PCLNR 12" in t15_codes


def test_snapshot_export_and_cold_hydration(tmp_path: Path):
    src_db = tmp_path / "src.sqlite"
    snap = tmp_path / "snap.json.gz"
    cold_db = tmp_path / "cold.sqlite"

    cats = parse_categories_html(SAMPLE_CATALOG_HTML)
    upsert_categories(cats, db_path=src_db)
    items, _ = parse_listing_page_html(
        SAMPLE_LISTING_HTML,
        category_slug="plastiny-tverdosplavnye-4708",
        category_name="Пластины твердосплавные",
    )
    upsert_products(items, db_path=src_db)
    refresh_category_counts_and_meta(matched_hardtool=6, db_path=src_db)

    out_snap = export_snapshot(db_path=src_db, snapshot_path=snap)
    assert out_snap.exists() and out_snap.stat().st_size > 0

    cnt = ensure_db_hydrated(db_path=cold_db, snapshot_path=snap)
    assert cnt == 2
    meta = list_categories(db_path=cold_db)
    assert meta["total_products"] == 2
    assert meta["matched_hardtool"] == 6
    res = search_products(q="CCGT0301005L", db_path=cold_db)
    assert res["total"] == 1
    assert res["items"][0]["sku"] == "CCGT0301005L-XF-HR1135"
