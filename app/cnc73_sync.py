"""
cnc73.ru Catalog Sync, SQLite Storage (with FTS5), and HARDTOOL Matching Engine.

Fetches top-level categories, leaf section product listings, and on-demand
product technical specifications from https://cnc73.ru (ООО «ТехноИнструмент»)
using only Python standard library modules.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import gzip
import html as html_lib
import json
import logging
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

BASE_URL = "https://cnc73.ru"
DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "cnc73_catalog.sqlite"
DEFAULT_SNAPSHOT_PATH = Path(__file__).resolve().parent.parent / "data" / "cnc73_snapshot.json.gz"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
_HYDRATE_LOCK = threading.Lock()


def normalize_code(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "", (value or "")).upper()


def _abs_url(path_or_url: str) -> str:
    val = (path_or_url or "").strip()
    if not val:
        return ""
    if val.startswith("http://") or val.startswith("https://"):
        return val
    if not val.startswith("/"):
        val = "/" + val
    return BASE_URL + val


def _strip_tags(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw or "")
    txt = html_lib.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def fetch_url(url: str, timeout: int = 25, retries: int = 2) -> str:
    """Fetches URL with gzip support and retries on transient network errors."""
    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.5",
                "Accept-Encoding": "gzip, deflate",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                enc = (resp.headers.get("Content-Encoding") or "").lower()
                if "gzip" in enc:
                    raw = gzip.decompress(raw)
                return raw.decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 429) and "captcha" in (exc.reason or "").lower():
                raise
            if exc.code in (403, 404):
                raise
            last_exc = exc
        except Exception as exc:
            last_exc = exc
        if attempt < retries:
            time.sleep(0.6 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: {last_exc}")


# -----------------------------------------------------------------------------
# HTML Parsers
# -----------------------------------------------------------------------------

def parse_categories_html(html: str) -> List[Dict[str, Any]]:
    """Extracts top-level catalog categories from https://cnc73.ru/catalog/."""
    categories: List[Dict[str, Any]] = []
    seen_slugs = set()

    # Match each section_item block
    starts = [m.start() for m in re.finditer(r'<div[^>]+class="[^"]*\bsection_item\b[^"]*"', html)]
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else min(len(html), start + 3000)
        blk = html[start:end]

        href_m = re.search(r'<a[^>]+href="(/catalog/([^/"?]+)/)"', blk)
        if not href_m:
            continue
        rel_url, slug = href_m.group(1), href_m.group(2)
        if slug in seen_slugs:
            continue

        name_m = re.search(
            r'<li[^>]+class="[^"]*\bname\b[^"]*"[^>]*>.*?<a[^>]+href="' + re.escape(rel_url) + r'"[^>]*>(.*?)</a>',
            blk,
            re.S,
        )
        name = _strip_tags(name_m.group(1)) if name_m else slug
        if not name:
            continue

        cnt_m = re.search(r'class="[^"]*element-count2[^"]*"[^>]*>([^<]+)<', blk)
        expected_count = 0
        if cnt_m:
            digits = re.sub(r"[^\d]", "", cnt_m.group(1))
            if digits:
                expected_count = int(digits)

        img_m = re.search(r'<img[^>]+data-src="([^"]+)"', blk) or re.search(r'<img[^>]+src="(/upload/[^"]+)"', blk)
        image_url = _abs_url(img_m.group(1)) if img_m else ""
        if "noimage" in image_url or "double_ring" in image_url:
            image_url = ""

        seen_slugs.add(slug)
        categories.append(
            {
                "slug": slug,
                "name": name,
                "url": _abs_url(rel_url),
                "image_url": image_url,
                "expected_count": expected_count,
            }
        )

    return categories


def parse_subcategory_links_html(html: str, parent_url: str) -> List[str]:
    """Fallback parser extracting child section URLs from a non-leaf category page."""
    parent_path = "/" + parent_url.split("://", 1)[-1].split("/", 1)[-1].strip("/") + "/"
    links: List[str] = []
    seen = set()
    for m in re.finditer(r'<div[^>]+class="[^"]*\bsection_item\b[^"]*"', html):
        blk = html[m.start():m.start() + 2000]
        href_m = re.search(r'<a[^>]+href="(/catalog/[^"?]+/)"', blk)
        if not href_m:
            continue
        href = href_m.group(1)
        if href != parent_path and href.startswith(parent_path) and href not in seen:
            seen.add(href)
            links.append(_abs_url(href))
    return links


def parse_pagination_info(html: str) -> Tuple[int, str]:
    """Returns (max_page, pagen_param) from .module-pagination block."""
    pag_m = re.search(r'<div[^>]+class="[^"]*module-pagination[^"]*"[^>]*>(.*?)</div>\s*</div>', html, re.S)
    if not pag_m:
        return 1, "PAGEN_1"
    pag_html = pag_m.group(1)
    matches = re.findall(r'(PAGEN_\d+)=(\d+)', pag_html)
    if not matches:
        return 1, "PAGEN_1"
    param = matches[0][0]
    max_page = max(int(num) for _, num in matches)
    return max(1, max_page), param


def parse_listing_page_html(
    html: str,
    category_slug: str,
    category_name: str,
    subcategory_name: Optional[str] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    """Extracts products and max_page from a Bitrix category listing HTML page."""
    if subcategory_name is None:
        h1_m = re.search(r'<h1[^>]*>(.*?)</h1>', html, re.S)
        subcategory_name = _strip_tags(h1_m.group(1)) if h1_m else ""

    item_starts = [
        (m.start(), m.group(1))
        for m in re.finditer(r'<div[^>]+class="[^"]*catalog-block-view__item[^"]*"[^>]*data-id="(\d+)"', html)
    ]

    items: List[Dict[str, Any]] = []
    seen_ids = set()
    now_iso = datetime.now(timezone.utc).isoformat()

    for idx, (start, ext_id) in enumerate(item_starts):
        if ext_id in seen_ids:
            continue
        seen_ids.add(ext_id)
        end = item_starts[idx + 1][0] if idx + 1 < len(item_starts) else min(len(html), start + 25000)
        blk = html[start:end]

        title_m = re.search(r'<div[^>]+class="[^"]*\bitem-title\b[^"]*"[^>]*>.*?<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', blk, re.S)
        if not title_m:
            continue
        url = _abs_url(title_m.group(1))
        name = _strip_tags(title_m.group(2))
        if not name:
            continue

        # Image URL
        img_url = ""
        img_m = re.search(r'<img[^>]+data-src="([^"]+)"', blk)
        if not img_m:
            img_m = re.search(r'<img[^>]+src="(/upload/[^"]+)"', blk)
        if img_m:
            cand = _abs_url(img_m.group(1))
            if "noimage" not in cand and "double_ring" not in cand:
                img_url = cand

        # SKU / Article
        sku = ""
        art_m = re.search(r'class="[^"]*article_block[^"]*"[^>]*data-value="([^"]*)"', blk)
        if art_m:
            sku = html_lib.unescape(art_m.group(1)).strip()
        if not sku:
            art_txt_m = re.search(r'Арт\.\s*:\s*([^<]+)<', blk)
            if art_txt_m:
                sku = html_lib.unescape(art_txt_m.group(1)).strip()

        # Stock status & qty
        avail_text = ""
        stock_qty = 0
        in_stock = 0
        stock_m = re.search(r'<div[^>]+class="[^"]*item-stock[^"]*"[^>]*>(.*?)</div>', blk, re.S)
        if stock_m:
            avail_text = _strip_tags(stock_m.group(1))
            qty_m = re.search(r'(\d+)', avail_text)
            if "в наличии" in avail_text.lower() or 'class="icon stock"' in stock_m.group(1):
                in_stock = 1
                stock_qty = int(qty_m.group(1)) if qty_m else 1
            elif "под заказ" in avail_text.lower():
                in_stock = 0
                stock_qty = 0

        # Price (first data-value in price block)
        price_rub: Optional[float] = None
        price_m = re.search(r'<div[^>]+class="[^"]*\bprice\b[^"]*"[^>]*data-value="([^"]*)"', blk)
        if price_m:
            raw_p = re.sub(r"[^\d.,]", "", price_m.group(1)).replace(",", ".")
            if raw_p:
                try:
                    val = float(raw_p)
                    if val > 0:
                        price_rub = round(val, 2)
                except ValueError:
                    pass
        if price_rub is None:
            pv_m = re.search(r'<span[^>]+class="price_value"[^>]*>([^<]+)</span>', blk)
            if pv_m:
                raw_p = re.sub(r"[^\d.,]", "", html_lib.unescape(pv_m.group(1))).replace(",", ".")
                if raw_p:
                    try:
                        val = float(raw_p)
                        if val > 0:
                            price_rub = round(val, 2)
                    except ValueError:
                        pass

        items.append(
            {
                "external_id": ext_id,
                "sku": sku,
                "normalized_sku": normalize_code(sku),
                "name": name,
                "category_slug": category_slug,
                "category_name": category_name,
                "subcategory_name": subcategory_name or category_name,
                "price_rub": price_rub,
                "stock_qty": stock_qty,
                "in_stock": in_stock,
                "availability_text": avail_text or ("В наличии" if in_stock else "Под заказ"),
                "url": url,
                "image_url": img_url,
                "updated_at": now_iso,
            }
        )

    max_page, _ = parse_pagination_info(html)
    return items, max_page


def parse_product_detail_html(html: str) -> Dict[str, Any]:
    """Extracts technical properties, description, and gallery images from a product detail page."""
    specs: Dict[str, str] = {}
    # Works for both <tr class="js-prop-replace"> and <div class="properties__item js-prop-replace">
    for m in re.finditer(
        r'class="[^"]*js-prop-title[^"]*"[^>]*>(.*?)</(?:span|div)>.*?class="[^"]*js-prop-value[^"]*"[^>]*>(.*?)</(?:span|div)>',
        html,
        re.S,
    ):
        k = _strip_tags(m.group(1))
        v = _strip_tags(m.group(2))
        if k and v and k not in specs:
            specs[k] = v

    # Fallback: table rows inside props_list if js-prop-title wasn't matched
    if not specs:
        for m in re.finditer(
            r'<td[^>]+class="[^"]*char_name[^"]*"[^>]*>(.*?)</td>\s*<td[^>]+class="[^"]*char_value[^"]*"[^>]*>(.*?)</td>',
            html,
            re.S,
        ):
            k = _strip_tags(m.group(1))
            v = _strip_tags(m.group(2))
            if k and v and k not in specs:
                specs[k] = v

    description = ""
    desc_m = re.search(r'<meta[^>]+itemprop="description"[^>]+content="([^"]*)"', html)
    if desc_m:
        description = html_lib.unescape(desc_m.group(1)).strip()

    images: List[str] = []
    for m in re.finditer(r'href="(/upload/iblock/[^"]+\.(?:jpg|jpeg|png|webp))"', html, re.I):
        u = _abs_url(m.group(1))
        if u not in images:
            images.append(u)
    if not images:
        for m in re.finditer(r'data-src="(/upload/resize_cache/iblock/[^"]+)"', html):
            u = _abs_url(m.group(1))
            if u not in images:
                images.append(u)
            if len(images) >= 5:
                break

    return {
        "specs": specs,
        "description": description,
        "images": images[:8],
    }


def parse_sitemap_leaf_sections(sitemap_xml: str) -> Dict[str, List[str]]:
    """Groups unique leaf section URLs by top-level category slug from sitemap-iblock-26.xml."""
    grouped: Dict[str, List[str]] = {}
    seen_leaves = set()
    for loc in re.findall(r"<loc>(https://cnc73\.ru/catalog/[^<]+/\d+/)</loc>", sitemap_xml):
        leaf = loc.rsplit("/", 2)[0] + "/"
        if leaf in seen_leaves:
            continue
        seen_leaves.add(leaf)
        rel = leaf.split("/catalog/", 1)[1]
        top_slug = rel.split("/", 1)[0]
        grouped.setdefault(top_slug, []).append(leaf)
    return grouped


# -----------------------------------------------------------------------------
# SQLite Storage Layer
# -----------------------------------------------------------------------------

def _connect(db_path: Optional[Path] = None) -> sqlite3.Connection:
    path = Path(db_path or DEFAULT_DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(db_path: Optional[Path] = None) -> bool:
    """Creates tables and FTS5 index (if supported). Returns True if FTS5 is enabled."""
    fts_ok = False
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS categories (
                slug TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                url TEXT NOT NULL,
                image_url TEXT DEFAULT '',
                expected_count INTEGER DEFAULT 0,
                synced_count INTEGER DEFAULT 0,
                updated_at TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS products (
                external_id TEXT PRIMARY KEY,
                sku TEXT DEFAULT '',
                normalized_sku TEXT DEFAULT '',
                name TEXT NOT NULL,
                category_slug TEXT NOT NULL,
                category_name TEXT NOT NULL,
                subcategory_name TEXT DEFAULT '',
                price_rub REAL,
                stock_qty INTEGER DEFAULT 0,
                in_stock INTEGER DEFAULT 0,
                availability_text TEXT DEFAULT '',
                url TEXT NOT NULL,
                image_url TEXT DEFAULT '',
                specs_json TEXT DEFAULT '{}',
                description TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_products_cat ON products(category_slug);
            CREATE INDEX IF NOT EXISTS idx_products_stock ON products(in_stock);
            CREATE INDEX IF NOT EXISTS idx_products_price ON products(price_rub);
            CREATE INDEX IF NOT EXISTS idx_products_sku ON products(normalized_sku);

            CREATE TABLE IF NOT EXISTS sync_meta (
                key TEXT PRIMARY KEY,
                value TEXT DEFAULT ''
            );
            """
        )
        try:
            conn.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS products_fts USING fts5(
                    external_id UNINDEXED,
                    name,
                    sku,
                    category_name,
                    subcategory_name
                )
                """
            )
            fts_ok = True
        except sqlite3.OperationalError:
            fts_ok = False
        conn.commit()
    return fts_ok


def _has_fts(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='products_fts'"
    ).fetchone()
    return row is not None


def upsert_categories(categories: List[Dict[str, Any]], db_path: Optional[Path] = None) -> None:
    init_db(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        for cat in categories:
            conn.execute(
                """
                INSERT INTO categories (slug, name, url, image_url, expected_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    name = excluded.name,
                    url = excluded.url,
                    image_url = CASE WHEN excluded.image_url <> '' THEN excluded.image_url ELSE categories.image_url END,
                    expected_count = excluded.expected_count,
                    updated_at = excluded.updated_at
                """,
                (
                    cat["slug"],
                    cat["name"],
                    cat["url"],
                    cat.get("image_url", ""),
                    int(cat.get("expected_count", 0)),
                    now_iso,
                ),
            )
        conn.commit()


def upsert_products(products: List[Dict[str, Any]], db_path: Optional[Path] = None) -> int:
    if not products:
        return 0
    fts_ok = init_db(db_path)
    with _connect(db_path) as conn:
        use_fts = fts_ok and _has_fts(conn)
        for p in products:
            conn.execute(
                """
                INSERT INTO products (
                    external_id, sku, normalized_sku, name, category_slug, category_name,
                    subcategory_name, price_rub, stock_qty, in_stock, availability_text,
                    url, image_url, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(external_id) DO UPDATE SET
                    sku = excluded.sku,
                    normalized_sku = excluded.normalized_sku,
                    name = excluded.name,
                    category_slug = excluded.category_slug,
                    category_name = excluded.category_name,
                    subcategory_name = CASE WHEN excluded.subcategory_name <> '' THEN excluded.subcategory_name ELSE products.subcategory_name END,
                    price_rub = excluded.price_rub,
                    stock_qty = excluded.stock_qty,
                    in_stock = excluded.in_stock,
                    availability_text = excluded.availability_text,
                    url = excluded.url,
                    image_url = CASE WHEN excluded.image_url <> '' THEN excluded.image_url ELSE products.image_url END,
                    updated_at = excluded.updated_at
                """,
                (
                    str(p["external_id"]),
                    p.get("sku", ""),
                    p.get("normalized_sku") or normalize_code(p.get("sku", "")),
                    p["name"],
                    p["category_slug"],
                    p["category_name"],
                    p.get("subcategory_name", ""),
                    p.get("price_rub"),
                    int(p.get("stock_qty", 0)),
                    int(p.get("in_stock", 0)),
                    p.get("availability_text", ""),
                    p["url"],
                    p.get("image_url", ""),
                    p.get("updated_at", datetime.now(timezone.utc).isoformat()),
                ),
            )
            if use_fts:
                conn.execute("DELETE FROM products_fts WHERE external_id = ?", (str(p["external_id"]),))
                conn.execute(
                    "INSERT INTO products_fts (external_id, name, sku, category_name, subcategory_name) VALUES (?, ?, ?, ?, ?)",
                    (
                        str(p["external_id"]),
                        p["name"],
                        p.get("sku", ""),
                        p["category_name"],
                        p.get("subcategory_name", ""),
                    ),
                )
        conn.commit()
    return len(products)


def refresh_category_counts_and_meta(
    matched_hardtool: int = 0,
    last_sync_at: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> int:
    init_db(db_path)
    ts = last_sync_at or datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        conn.execute(
            """
            UPDATE categories
            SET synced_count = (
                SELECT COUNT(*) FROM products p WHERE p.category_slug = categories.slug
            )
            """
        )
        total_row = conn.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()
        total = int(total_row["cnt"]) if total_row else 0
        for k, v in [
            ("last_sync_at", ts),
            ("total_products", str(total)),
            ("matched_hardtool", str(matched_hardtool)),
        ]:
            conn.execute(
                "INSERT INTO sync_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (k, v),
            )
        conn.commit()
    return total


def export_snapshot(
    db_path: Optional[Path] = None,
    snapshot_path: Optional[Path] = None,
) -> Path:
    """Exports categories, products and sync_meta from SQLite into a compact .json.gz snapshot."""
    src = Path(db_path or DEFAULT_DB_PATH)
    dst = Path(snapshot_path or DEFAULT_SNAPSHOT_PATH)
    if not src.exists():
        raise FileNotFoundError(f"SQLite DB not found: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(_connect(src)) as conn:
        cats = [
            dict(r)
            for r in conn.execute(
                "SELECT slug, name, url, image_url, expected_count, synced_count, updated_at FROM categories"
            ).fetchall()
        ]
        prods = [
            dict(r)
            for r in conn.execute(
                """
                SELECT external_id, sku, normalized_sku, name, category_slug, category_name,
                       subcategory_name, price_rub, stock_qty, in_stock, availability_text,
                       url, image_url, updated_at
                FROM products
                """
            ).fetchall()
        ]
        meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM sync_meta").fetchall()}

    payload = json.dumps(
        {"categories": cats, "products": prods, "meta": meta},
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    with gzip.open(dst, "wb", compresslevel=9) as gz:
        gz.write(payload)
    return dst


def ensure_db_hydrated(
    db_path: Optional[Path] = None,
    snapshot_path: Optional[Path] = None,
) -> int:
    """
    Ensures SQLite catalog is populated. On fresh deployments (e.g. Render ephemeral disk),
    hydrates data/cnc73_catalog.sqlite from data/cnc73_snapshot.json.gz in <2 seconds.
    """
    target = Path(db_path or DEFAULT_DB_PATH)
    snap = Path(snapshot_path or DEFAULT_SNAPSHOT_PATH)

    with _HYDRATE_LOCK:
        if target.exists():
            try:
                init_db(target)
                with contextlib.closing(_connect(target)) as conn:
                    row = conn.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()
                    cnt = int(row["cnt"]) if row else 0
                    if cnt > 0:
                        return cnt
            except sqlite3.Error:
                pass

        if not snap.exists():
            return 0

        t0 = time.time()
        with gzip.open(snap, "rb") as gz:
            data = json.loads(gz.read().decode("utf-8"))

        cats = data.get("categories") or []
        prods = data.get("products") or []
        meta = data.get("meta") or {}

        fts_ok = init_db(target)
        with contextlib.closing(_connect(target)) as conn:
            use_fts = fts_ok and _has_fts(conn)
            conn.executemany(
                """
                INSERT INTO categories (slug, name, url, image_url, expected_count, synced_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    name = excluded.name,
                    url = excluded.url,
                    image_url = excluded.image_url,
                    expected_count = excluded.expected_count,
                    synced_count = excluded.synced_count,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        c["slug"],
                        c["name"],
                        c["url"],
                        c.get("image_url", ""),
                        int(c.get("expected_count", 0)),
                        int(c.get("synced_count", 0)),
                        c.get("updated_at", ""),
                    )
                    for c in cats
                ],
            )
            conn.executemany(
                """
                INSERT INTO products (
                    external_id, sku, normalized_sku, name, category_slug, category_name,
                    subcategory_name, price_rub, stock_qty, in_stock, availability_text,
                    url, image_url, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(external_id) DO NOTHING
                """,
                [
                    (
                        str(p["external_id"]),
                        p.get("sku", ""),
                        p.get("normalized_sku") or normalize_code(p.get("sku", "")),
                        p["name"],
                        p["category_slug"],
                        p["category_name"],
                        p.get("subcategory_name", ""),
                        p.get("price_rub"),
                        int(p.get("stock_qty", 0)),
                        int(p.get("in_stock", 0)),
                        p.get("availability_text", ""),
                        p["url"],
                        p.get("image_url", ""),
                        p.get("updated_at", ""),
                    )
                    for p in prods
                ],
            )
            if use_fts and prods:
                conn.execute("DELETE FROM products_fts")
                conn.executemany(
                    "INSERT INTO products_fts (external_id, name, sku, category_name, subcategory_name) VALUES (?, ?, ?, ?, ?)",
                    [
                        (
                            str(p["external_id"]),
                            p["name"],
                            p.get("sku", ""),
                            p["category_name"],
                            p.get("subcategory_name", ""),
                        )
                        for p in prods
                    ],
                )
            for k, v in meta.items():
                conn.execute(
                    "INSERT INTO sync_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(k), str(v)),
                )
            conn.commit()
            row = conn.execute("SELECT COUNT(*) AS cnt FROM products").fetchone()
            cnt = int(row["cnt"]) if row else 0
        logger.info("Hydrated %s cnc73.ru products from %s in %.2fs", cnt, snap.name, time.time() - t0)
        return cnt


# -----------------------------------------------------------------------------
# Query & Search Functions
# -----------------------------------------------------------------------------

def list_categories(db_path: Optional[Path] = None) -> Dict[str, Any]:
    path = Path(db_path or DEFAULT_DB_PATH)
    if not path.exists():
        return {
            "categories": [],
            "total_products": 0,
            "in_stock_products": 0,
            "last_sync_at": None,
            "matched_hardtool": 0,
        }
    init_db(path)
    with _connect(path) as conn:
        cats = [
            dict(r)
            for r in conn.execute(
                "SELECT slug, name, url, image_url, expected_count, synced_count, updated_at FROM categories ORDER BY expected_count DESC, name ASC"
            ).fetchall()
        ]
        meta = {
            r["key"]: r["value"]
            for r in conn.execute("SELECT key, value FROM sync_meta").fetchall()
        }
        tot = conn.execute("SELECT COUNT(*) AS c, COALESCE(SUM(in_stock), 0) AS s FROM products").fetchone()
        return {
            "categories": cats,
            "total_products": int(tot["c"]) if tot else 0,
            "in_stock_products": int(tot["s"]) if tot else 0,
            "last_sync_at": meta.get("last_sync_at"),
            "matched_hardtool": int(meta.get("matched_hardtool") or 0),
        }


def search_products(
    q: str = "",
    category: Optional[str] = None,
    in_stock: bool = False,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    sort: str = "relevance",
    page: int = 1,
    page_size: int = 24,
    db_path: Optional[Path] = None,
) -> Dict[str, Any]:
    path = Path(db_path or DEFAULT_DB_PATH)
    page = max(1, int(page))
    page_size = max(1, min(100, int(page_size)))
    if not path.exists():
        return {"items": [], "total": 0, "page": page, "page_size": page_size, "pages": 0}

    init_db(path)
    with _connect(path) as conn:
        where: List[str] = []
        params: List[Any] = []
        q_clean = (q or "").strip()

        if category and category != "ALL":
            where.append("p.category_slug = ?")
            params.append(category)
        if in_stock:
            where.append("p.in_stock = 1")
        if min_price is not None:
            where.append("p.price_rub IS NOT NULL AND p.price_rub >= ?")
            params.append(float(min_price))
        if max_price is not None:
            where.append("p.price_rub IS NOT NULL AND p.price_rub <= ?")
            params.append(float(max_price))

        used_fts = False
        if q_clean:
            tokens = [re.sub(r'["\'\*\(\)]', "", t) for t in q_clean.split() if t.strip()]
            q_norm = normalize_code(q_clean)
            if _has_fts(conn) and tokens:
                fts_expr = " AND ".join(f'"{t}"*' for t in tokens if t)
                if fts_expr:
                    try:
                        # Check if FTS query is valid; combine with normalized_sku prefix match
                        conn.execute("SELECT external_id FROM products_fts WHERE products_fts MATCH ? LIMIT 1", (fts_expr,)).fetchall()
                        if q_norm:
                            where.append("(p.external_id IN (SELECT external_id FROM products_fts WHERE products_fts MATCH ?) OR p.normalized_sku LIKE ?)")
                            params.extend([fts_expr, f"%{q_norm}%"])
                        else:
                            where.append("p.external_id IN (SELECT external_id FROM products_fts WHERE products_fts MATCH ?)")
                            params.append(fts_expr)
                        used_fts = True
                    except sqlite3.OperationalError:
                        used_fts = False
            if not used_fts:
                like = f"%{q_clean}%"
                if q_norm:
                    where.append("(p.name LIKE ? OR p.sku LIKE ? OR p.normalized_sku LIKE ? OR p.subcategory_name LIKE ?)")
                    params.extend([like, like, f"%{q_norm}%", like])
                else:
                    where.append("(p.name LIKE ? OR p.sku LIKE ? OR p.subcategory_name LIKE ?)")
                    params.extend([like, like, like])

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""

        count_row = conn.execute(f"SELECT COUNT(*) AS cnt FROM products p {where_sql}", params).fetchone()
        total = int(count_row["cnt"]) if count_row else 0
        pages = (total + page_size - 1) // page_size if total > 0 else 0

        if sort == "price_asc":
            order_sql = "ORDER BY (p.price_rub IS NULL) ASC, p.price_rub ASC, p.in_stock DESC"
        elif sort == "price_desc":
            order_sql = "ORDER BY (p.price_rub IS NULL) ASC, p.price_rub DESC, p.in_stock DESC"
        elif sort == "stock_desc":
            order_sql = "ORDER BY p.in_stock DESC, p.stock_qty DESC, (p.price_rub IS NULL) ASC, p.price_rub ASC"
        elif sort == "name_asc":
            order_sql = "ORDER BY p.name ASC"
        else:
            if q_clean:
                q_norm = normalize_code(q_clean)
                order_sql = (
                    "ORDER BY "
                    "(CASE WHEN p.normalized_sku = ? THEN 0 WHEN p.normalized_sku LIKE ? THEN 1 ELSE 2 END) ASC, "
                    "p.in_stock DESC, p.stock_qty DESC, (p.price_rub IS NULL) ASC, p.price_rub ASC"
                )
                params_order = [q_norm, f"{q_norm}%"]
            else:
                order_sql = "ORDER BY p.in_stock DESC, p.stock_qty DESC, (p.price_rub IS NULL) ASC, p.price_rub ASC"
                params_order = []

        if sort != "relevance" or not q_clean:
            params_order = []

        offset = (page - 1) * page_size
        rows = conn.execute(
            f"""
            SELECT p.external_id, p.sku, p.normalized_sku, p.name, p.category_slug,
                   p.category_name, p.subcategory_name, p.price_rub, p.stock_qty,
                   p.in_stock, p.availability_text, p.url, p.image_url, p.updated_at
            FROM products p
            {where_sql}
            {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, *params_order, page_size, offset],
        ).fetchall()

        items = [
            {
                **dict(r),
                "in_stock": bool(r["in_stock"]),
            }
            for r in rows
        ]
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": pages,
        }


def get_product_detail(
    external_id: str,
    fetch_specs_if_missing: bool = True,
    db_path: Optional[Path] = None,
) -> Optional[Dict[str, Any]]:
    path = Path(db_path or DEFAULT_DB_PATH)
    if not path.exists():
        return None
    init_db(path)
    with _connect(path) as conn:
        row = conn.execute(
            "SELECT * FROM products WHERE external_id = ?",
            (str(external_id),),
        ).fetchone()
        if not row:
            return None
        item = dict(row)
        item["in_stock"] = bool(item["in_stock"])
        try:
            specs = json.loads(item.get("specs_json") or "{}")
        except json.JSONDecodeError:
            specs = {}
        description = item.get("description") or ""
        images = [item["image_url"]] if item.get("image_url") else []

        if fetch_specs_if_missing and not specs and item.get("url"):
            try:
                detail_html = fetch_url(item["url"], timeout=15, retries=1)
                parsed = parse_product_detail_html(detail_html)
                specs = parsed.get("specs", {})
                description = parsed.get("description") or description
                if parsed.get("images"):
                    images = parsed["images"]
                conn.execute(
                    "UPDATE products SET specs_json = ?, description = ? WHERE external_id = ?",
                    (json.dumps(specs, ensure_ascii=False), description, str(external_id)),
                )
                conn.commit()
            except Exception as exc:
                logger.warning("Could not fetch detail specs for %s: %s", external_id, exc)

        item["specs"] = specs
        item["description"] = description
        item["images"] = images
        item.pop("specs_json", None)
        return item


# -----------------------------------------------------------------------------
# HARDTOOL Matching Engine
# -----------------------------------------------------------------------------

def match_hardtool_stock(
    repo_stock_items: List[Dict[str, Any]],
    db_path: Optional[Path] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Matches SKM's HARDTOOL stock items against synced cnc73.ru products.
    Returns mapping keyed by normalized ISO code: {price_rub, stock_qty, url, image_url, availability_text, sku}.
    """
    path = Path(db_path or DEFAULT_DB_PATH)
    if not path.exists():
        return {}
    init_db(path)

    with _connect(path) as conn:
        rows = conn.execute(
            """
            SELECT external_id, sku, normalized_sku, name, price_rub, stock_qty, in_stock, availability_text, url, image_url
            FROM products
            WHERE normalized_sku <> ''
            """
        ).fetchall()

    by_norm: Dict[str, List[Dict[str, Any]]] = {}
    all_rows: List[Dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        all_rows.append(d)
        by_norm.setdefault(d["normalized_sku"], []).append(d)

    def _pick_best(
        cands: List[Dict[str, Any]],
        grade_norm: str,
        is_analog: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not cands:
            return None

        def _rank(c: Dict[str, Any]) -> Tuple[int, int, int, int, float, float]:
            sku_n = c["normalized_sku"]
            name_n = normalize_code(c["name"])
            g_hit = 0 if (grade_norm and (grade_norm in sku_n or grade_norm in name_n)) else 1
            # For aluminum grades (H040N), prefer AL/K10/алюм analogs if exact grade missing
            al_hit = 0
            if is_analog and grade_norm == "H040N":
                is_al = ("AL" in sku_n or "K10" in sku_n or "алюм" in c["name"].lower())
                al_hit = 0 if is_al else 1
            st_hit = 0 if c["in_stock"] else 1
            p_hit = 0 if (c["price_rub"] is not None and c["price_rub"] > 0) else 1
            price_val = float(c["price_rub"]) if (c["price_rub"] is not None and c["price_rub"] > 0) else 1e12
            return (g_hit, al_hit, st_hit, p_hit, -(c["stock_qty"] or 0), price_val)

        return sorted(cands, key=_rank)[0]

    def _extract_iso_base(iso_raw: str) -> str:
        norm = normalize_code(iso_raw)
        if not norm:
            return ""
        # Threading inserts like 16ER AG60-HT -> 16ERAG60
        m_thr = re.match(r"^(\d{2}[EI][RL](?:AG\d{2}|G\d{2}))", norm)
        if m_thr:
            return m_thr.group(1)
        # Grooving inserts like MGMN 300-M -> MGMN300, MGGN 200 -> MGGN200
        m_grv = re.match(r"^((?:MGMN|MGGN)\d{3})", norm)
        if m_grv:
            return m_grv.group(1)
        # 8-char milling base geometries (4-letter ISO + 4-char size/thickness)
        m_mill8 = re.match(
            r"^((?:APMT|APKT|SEKT|SEHT|RDMT|LNMU|LNHX|ONMU|WNMU|SDKT|SDHT|SNMJ|SNHT|PNHU|HNGX|XNMU|EDHT|LOHT|XNMX)\d{2}[T\d]\d)",
            norm,
        )
        if m_mill8:
            return m_mill8.group(1)
        # 10-char turning / drilling / high-feed ISO base geometries (e.g. CNMG120408, CCMT09T304, SPMT07T308, WCMX050308)
        m_iso10 = re.match(r"^([A-Z]{4}\d{2}[T\d]\d{3})", norm)
        if m_iso10:
            return m_iso10.group(1)
        # Fallback 8-char when letters follow 4-digit size
        m_iso8 = re.match(r"^([A-Z]{4}\d{2}[T\d]\d)", norm)
        if m_iso8:
            return m_iso8.group(1)
        return ""

    matched: Dict[str, Dict[str, Any]] = {}
    for item in repo_stock_items:
        iso_raw = str(item.get("iso_code", ""))
        norm_iso = normalize_code(iso_raw)
        if not norm_iso:
            continue
        grade_norm = normalize_code(str(item.get("grade_code") or ""))

        cands: List[Dict[str, Any]] = []
        match_kind = "exact"

        # Tier 1: Exact normalized SKU or SKU+grade
        if norm_iso in by_norm:
            cands.extend(by_norm[norm_iso])
        if grade_norm and (norm_iso + grade_norm) in by_norm:
            cands.extend(by_norm[norm_iso + grade_norm])

        # Tier 2: Prefix match (e.g. CNMG120408CM-H9760PMS or CNMG120408CMHR1135)
        if not cands and len(norm_iso) >= 6:
            for r in all_rows:
                sku_n = r["normalized_sku"]
                if sku_n.startswith(norm_iso) or (grade_norm and norm_iso in sku_n and grade_norm in sku_n):
                    cands.append(r)

        # Tier 3: ISO base geometry prefix match (analog from another brand/chipbreaker)
        if not cands:
            base_iso = _extract_iso_base(iso_raw)
            if base_iso and len(base_iso) >= 7:
                for r in all_rows:
                    if r["normalized_sku"].startswith(base_iso):
                        cands.append(r)
                if cands:
                    match_kind = "iso_analog"

        best = _pick_best(cands, grade_norm, is_analog=(match_kind == "iso_analog"))
        if best:
            matched[norm_iso] = {
                "external_id": best["external_id"],
                "sku": best["sku"],
                "price_rub": best["price_rub"],
                "stock_qty": int(best["stock_qty"] or 0),
                "in_stock": bool(best["in_stock"]),
                "availability_text": best["availability_text"],
                "url": best["url"],
                "image_url": best["image_url"],
                "match_kind": match_kind,
            }
    return matched


def _diameter_num_pattern(d: float) -> str:
    if abs(d - round(d)) < 1e-6:
        return rf"{int(round(d))}(?:[.,]0+)?"
    s = f"{d:.4f}".rstrip("0").rstrip(".")
    return re.escape(s).replace(r"\.", "[.,]") + "0*"


def _matches_name_diameter(name: str, diameter_mm: float) -> bool:
    npat = _diameter_num_pattern(diameter_mm)
    rx = re.compile(
        rf"(?:(?<![\d.,xхXХ*])(?:Ø\s*)?{npat}\s*мм(?![\w.])|(?<![\d.,])Ø\s*{npat}(?![\d.,]))",
        re.I,
    )
    return bool(rx.search(name or ""))


def _name_has_different_mm(name: str, diameter_mm: float) -> bool:
    for m in re.finditer(r"(?<![\d.,xхXХ*])(\d+(?:[.,]\d+)?)\s*мм(?![\w.])", name or "", re.I):
        try:
            val = float(m.group(1).replace(",", "."))
        except ValueError:
            continue
        if abs(val - diameter_mm) > 1e-4:
            return True
    return False


def _matches_drill_row(row: Dict[str, Any], diameter_mm: float) -> bool:
    name = row["name"] or ""
    if _matches_name_diameter(name, diameter_mm):
        return True
    if _name_has_different_mm(name, diameter_mm):
        return False
    sku = row["sku"] or ""
    d10 = int(round(diameter_mm * 10))
    d100 = int(round(diameter_mm * 100))
    if abs(d10 / 10.0 - diameter_mm) < 1e-4 and re.search(
        rf"(?:^(?:DN1|DPMK1|ED3|ED5|ED5[CС]|ED8[CС]|MDPMK)\.{d10:03d}\.|^HCD{d10:03d}-)",
        sku,
        re.I,
    ):
        return True
    if abs(d100 / 100.0 - diameter_mm) < 1e-4 and re.search(
        rf"^(?:SD03|SD05|BD03A|BD03CA|BD05A|BD05CA|BD08CA)\.?{d100:04d}(?![0-9])",
        sku,
        re.I,
    ):
        return True
    return False


def _matches_reamer_row(row: Dict[str, Any], diameter_mm: float) -> bool:
    name = row["name"] or ""
    if _matches_name_diameter(name, diameter_mm):
        return True
    if _name_has_different_mm(name, diameter_mm):
        return False
    sku = row["sku"] or ""
    d10 = int(round(diameter_mm * 10))
    d100 = int(round(diameter_mm * 100))
    if abs(d10 / 10.0 - diameter_mm) < 1e-4 and re.search(rf"^T3[34]\.Z\d+\.{d10:03d}\.", sku, re.I):
        return True
    if abs(d100 / 100.0 - diameter_mm) < 1e-4 and re.search(rf"H7-{d100:04d}-", sku, re.I):
        return True
    return False


def _parse_thread_query(thread_code: str) -> Dict[str, Any]:
    raw = (thread_code or "").strip().upper()
    norm = raw.replace("М", "M").replace("Х", "X").replace("×", "X").replace(",", ".")
    m_met = re.match(r"^M(\d+(?:\.\d+)?)(?:[X*]\s*(\d+(?:\.\d+)?))?$", norm)
    if m_met:
        return {
            "family": "M",
            "nom": m_met.group(1),
            "nom_val": float(m_met.group(1)),
            "pitch": m_met.group(2),
        }
    m_g = re.match(r"^G\s*(\d+(?:/\d+)?)$", norm)
    if m_g:
        return {"family": "G", "frac": m_g.group(1)}
    m_npt = re.match(r"^NPT\s*(\d+(?:/\d+)?)$", norm)
    if m_npt:
        return {"family": "NPT", "frac": m_npt.group(1)}
    return {"family": "OTHER", "raw": norm}


def _matches_thread_text(parsed: Dict[str, Any], text: str) -> bool:
    t = (
        (text or "")
        .replace("М", "M")
        .replace("м", "m")
        .replace("х", "x")
        .replace("Х", "x")
        .replace("×", "x")
    )
    fam = parsed["family"]
    if fam == "M":
        nom_pat = parsed["nom"].replace(".", "[.,]")
        pitch = parsed.get("pitch")
        if pitch:
            p_pat = pitch.replace(".", "[.,]")
            if "." in pitch:
                rx = re.compile(rf"(?<![A-Z0-9])M{nom_pat}[x*.]{p_pat}(?![0-9])", re.I)
            else:
                rx = re.compile(
                    rf"(?<![A-Z0-9])M{nom_pat}[x*.]{p_pat}(?:$|[^0-9.,]|(?=\.\d+(?:[.,]\d+)?\.))",
                    re.I,
                )
        else:
            rx = re.compile(
                rf"(?<![A-Z0-9])M{nom_pat}(?:$|[\s\-x*×/]|(?=\.\d+(?:[.,]\d+)?\.))",
                re.I,
            )
        return bool(rx.search(t))
    if fam == "G":
        frac = re.escape(parsed["frac"])
        return bool(re.search(rf"(?<![A-Z0-9])G\s*{frac}(?![0-9/])", t, re.I))
    if fam == "NPT":
        frac = re.escape(parsed["frac"])
        return bool(re.search(r"\bNPT\b", t, re.I) and re.search(rf"(?<![0-9/]){frac}(?![0-9/])", t))
    raw = parsed.get("raw") or ""
    if not raw:
        return False
    return bool(re.search(rf"(?<![A-Z0-9]){re.escape(raw)}(?![A-Z0-9])", t, re.I))


def _matches_mill_diameter(row: Dict[str, Any], diameter_mm: float) -> bool:
    name = row["name"] or ""
    sku = row["sku"] or ""
    if _matches_name_diameter(name, diameter_mm):
        return True
    if _name_has_different_mm(name, diameter_mm):
        return False
    d_int = int(round(diameter_mm))
    is_int = abs(diameter_mm - d_int) < 1e-4
    npat = _diameter_num_pattern(diameter_mm)
    # Check common cnc73 milling body and solid end mill SKU formats
    if is_int:
        # e.g. BAP300R-16-130-C16-2T, KM12-80-27-6T, 4F-10x10x30x75, E7.Z4.10.22.72, AF01.12A22.050.04, AL-3EL-D10.0
        if re.search(
            rf"(?:^BAP\d+R-{d_int}-|^KM\d+-{d_int}-|^R390-\d+-{d_int}-|^EX[HN]\d+-C{d_int}-|-{d_int}x|\.{d_int:02d}\.\d|\.{d_int:03d}\.\d|(?<![A-Z0-9])D{d_int}(?:[.,]0+)?(?![0-9.]))",
            sku,
            re.I,
        ):
            return True
    else:
        if re.search(rf"(?:-{npat}x|(?<![A-Z0-9])D{npat}(?![0-9.]))", sku, re.I):
            return True
    return False


def _row_to_tool_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "external_id": str(row["external_id"]),
        "sku": row["sku"] or "",
        "name": row["name"] or "",
        "category_slug": row["category_slug"] or "",
        "category_name": row["category_name"] or "",
        "price_rub": float(row["price_rub"]) if row["price_rub"] is not None else None,
        "stock_qty": int(row["stock_qty"] or 0),
        "in_stock": bool(row["in_stock"]),
        "availability_text": row["availability_text"] or "",
        "url": row["url"] or "",
        "image_url": row["image_url"] or "",
    }


def find_best_cnc73_tool(
    kind: str,
    diameter_mm: float | None = None,
    width_mm: float | None = None,
    thread_code: str | None = None,
    iso_group: str = "P",
    hole_type: str = "BLIND",
    db_path: Path | None = None,
) -> dict | None:
    """
    Finds the best matching real product in data/cnc73_catalog.sqlite for a machining feature.
    Supports: HOLE_DRILL, THREAD_INTERNAL, THREAD_EXTERNAL, HOLE_PRECISION,
    GROOVE_PARTING, SHOULDER_POCKET, FACE_MILL.
    """
    path = Path(db_path or DEFAULT_DB_PATH)
    if not path.exists():
        return None

    kind_u = (kind or "").strip().upper()
    iso_u = (iso_group or "P").strip().upper()
    hole_u = (hole_type or "BLIND").strip().upper()

    cat_map = {
        "HOLE_DRILL": ("sverla-tverdosplavnye-5047", "sverla-hss-korpusnye-ruzheynye-5020"),
        "THREAD_INTERNAL": ("metchiki-plashki-zenkovki-5291", "frezy-monolitnye-5129", "plastiny-tverdosplavnye-4708"),
        "THREAD_EXTERNAL": ("plastiny-tverdosplavnye-4708",),
        "HOLE_PRECISION": ("metchiki-plashki-zenkovki-5291",),
        "GROOVE_PARTING": ("plastiny-tverdosplavnye-4708",),
        "SHOULDER_POCKET": (
            "frezy-so-smennymi-plastinami-5077",
            "plastiny-tverdosplavnye-4708",
            "frezy-monolitnye-5129",
        ),
        "FACE_MILL": (
            "frezy-so-smennymi-plastinami-5077",
            "plastiny-tverdosplavnye-4708",
            "frezy-monolitnye-5129",
        ),
    }
    cats = cat_map.get(kind_u)
    if not cats:
        return None

    try:
        with _connect(path) as conn:
            placeholders = ",".join("?" for _ in cats)
            rows = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT external_id, sku, normalized_sku, name, category_slug, category_name,
                           subcategory_name, price_rub, stock_qty, in_stock, availability_text, url, image_url
                    FROM products
                    WHERE category_slug IN ({placeholders})
                    """,
                    cats,
                ).fetchall()
            ]
    except sqlite3.Error:
        return None

    if not rows:
        return None

    def _base_rank(r: Dict[str, Any]) -> Tuple[int, int, float]:
        st = 0 if r["in_stock"] else 1
        pr = float(r["price_rub"]) if (r["price_rub"] is not None and r["price_rub"] > 0) else 1e12
        pr_hit = 0 if pr < 1e12 else 1
        return (st, pr_hit, pr)

    if kind_u == "HOLE_DRILL":
        if diameter_mm is None or diameter_mm <= 0:
            return None
        cands = [r for r in rows if _matches_drill_row(r, float(diameter_mm))]
        if not cands:
            return None

        def _drill_key(r: Dict[str, Any]) -> Tuple[int, int, int, int, int, float]:
            st, pr_hit, pr = _base_rank(r)
            nl = (r["name"] or "").lower()
            sl = (r["subcategory_name"] or "").lower()
            is_bad = 1 if any(w in nl or w in sl for w in ("ступенчат", "головк", "ружейн", "хвостовик")) else 0
            is_carbide = 0 if r["category_slug"] == "sverla-tverdosplavnye-5047" else 1
            is_al_tool = ("алюмин" in nl or "цветн" in nl or "пластик" in nl)
            if iso_u == "N":
                mat_pen = 0 if is_al_tool else 1
            else:
                mat_pen = 1 if is_al_tool else 0
            return (st, pr_hit, is_bad, is_carbide, mat_pen, pr)

        return _row_to_tool_dict(sorted(cands, key=_drill_key)[0])

    if kind_u == "HOLE_PRECISION":
        if diameter_mm is None or diameter_mm <= 0:
            return None
        cands = [
            r for r in rows
            if "разверт" in f"{r['name']} {r['subcategory_name']}".lower().replace("ё", "е")
            and _matches_reamer_row(r, float(diameter_mm))
        ]
        if not cands:
            return None

        def _ream_key(r: Dict[str, Any]) -> Tuple[int, int, int, float]:
            st, pr_hit, pr = _base_rank(r)
            sub_l = (r["subcategory_name"] or "").lower()
            if hole_u == "THROUGH":
                flute_pen = 0 if "прям" in sub_l else 1
            else:
                flute_pen = 0 if "спирал" in sub_l else 1
            return (st, pr_hit, flute_pen, pr)

        return _row_to_tool_dict(sorted(cands, key=_ream_key)[0])

    if kind_u == "THREAD_INTERNAL":
        if not thread_code or not thread_code.strip():
            return None
        parsed = _parse_thread_query(thread_code)
        pipe_tpi_map = {
            ("NPT", "1/8"): ("27",),
            ("NPT", "1/4"): ("18",),
            ("NPT", "3/8"): ("18",),
            ("NPT", "1/2"): ("14",),
            ("NPT", "3/4"): ("14",),
            ("NPT", "1"): ("11.5", "115", "11,5"),
            ("G", "1/8"): ("28",),
            ("G", "1/4"): ("19",),
            ("G", "3/8"): ("19",),
            ("G", "1/2"): ("14",),
            ("G", "3/4"): ("14",),
            ("G", "1"): ("11",),
        }
        fam = parsed.get("family")
        pipe_tpis = pipe_tpi_map.get((fam, parsed.get("frac", "")), ())
        cands = []
        for r in rows:
            nl = (r["name"] or "").lower()
            sl = (r["subcategory_name"] or "").lower()
            sku_u = (r["sku"] or "").upper()
            cat_slug = r["category_slug"]
            if cat_slug == "frezy-monolitnye-5129":
                if "резьб" not in nl and "резьб" not in sl:
                    continue
            elif cat_slug == "plastiny-tverdosplavnye-4708":
                if "резьб" not in nl and "резьб" not in sl:
                    continue
                if not ("IR" in sku_u[:8] or "16IR" in sku_u or "11IR" in sku_u or "внутрен" in nl):
                    continue
                if fam == "NPT":
                    if "NPT" not in sku_u and "NPT" not in nl.upper():
                        continue
                    if pipe_tpis and any(re.search(rf"(?<![0-9.]){re.escape(t)}NPT", sku_u) for t in pipe_tpis):
                        cands.append(r)
                        continue
                elif fam == "G":
                    is_55 = any(tok in f"{sku_u} {nl.upper()}" for tok in ("55", "W55", "G55", "BSPT", "AG55"))
                    if is_55 and pipe_tpis and any(re.search(rf"(?<![0-9]){re.escape(t)}(?:W|BSPT|G)", sku_u) for t in pipe_tpis):
                        cands.append(r)
                        continue
            else:
                if "плашк" in nl or "плашк" in sl:
                    continue
            if _matches_thread_text(parsed, r["sku"] or "") or _matches_thread_text(parsed, r["name"] or ""):
                cands.append(r)
        if not cands:
            return None

        coarse_pitches = {
            3.0: "0.5", 4.0: "0.7", 5.0: "0.8", 6.0: "1", 8.0: "1.25",
            10.0: "1.5", 12.0: "1.75", 14.0: "2", 16.0: "2", 18.0: "2.5",
            20.0: "2.5", 24.0: "3",
        }
        nom_val = parsed.get("nom_val")
        prefer_mill = (iso_u in ("S", "H")) or (nom_val is not None and nom_val >= 16.0)
        std_pitch = coarse_pitches.get(nom_val) if (nom_val is not None and not parsed.get("pitch")) else None

        def _tap_key(r: Dict[str, Any]) -> Tuple[int, int, int, int, int, int, int, float]:
            st, pr_hit, pr = _base_rank(r)
            nl = (r["name"] or "").lower()
            sl = (r["subcategory_name"] or "").lower()
            sku_u = (r["sku"] or "").upper()
            cat_slug = r["category_slug"]
            if cat_slug == "plastiny-tverdosplavnye-4708":
                mill_pen = 2  # prefer axial taps/thread mills over indexable IR inserts when both exist
            elif cat_slug == "frezy-monolitnye-5129":
                mill_pen = 0 if prefer_mill else 1
            else:
                mill_pen = 1 if prefer_mill else 0
            nut_pen = 1 if ("гаечн" in nl or "гаечн" in sl or sku_u.startswith("SNT-")) else 0

            # Hole type preference for taps
            if hole_u == "THROUGH":
                hole_pen = 0 if "сквозн" in nl or "сквозн" in sl else 1
            else:
                hole_pen = 0 if "глух" in nl or "глух" in sl else 1

            # Material preference
            if iso_u == "M":
                mat_pen = 0 if ("нержав" in nl or "-M-" in sku_u or "TI" in sku_u) else 1
            elif iso_u == "N":
                mat_pen = 0 if ("алюмин" in nl or "раскатник" in nl or "раскатник" in sl or "-AL-" in sku_u) else 1
            else:
                mat_pen = 0 if ("по стали" in nl or "-P-" in sku_u or "PMK" in sku_u) else 1

            # Prefer standard coarse pitch when user specified only M6 / M12 without pitch
            pitch_pen = 0
            if std_pitch:
                std_pat = std_pitch.replace(".", "[.,]")
                nom_pat = parsed["nom"].replace(".", "[.,]")
                txt = (r["sku"] or "") + " " + (r["name"] or "")
                txt = txt.replace("М", "M").replace("х", "x").replace("×", "x")
                has_std = bool(re.search(rf"M{nom_pat}[x*.]{std_pat}(?:[^0-9.,]|$)", txt, re.I))
                pitch_pen = 0 if has_std else 1

            return (st, pr_hit, mill_pen, nut_pen, hole_pen, mat_pen, pitch_pen, pr)

        return _row_to_tool_dict(sorted(cands, key=_tap_key)[0])

    if kind_u == "THREAD_EXTERNAL":
        is_whitworth = bool(thread_code and thread_code.strip().upper().startswith("G"))
        thr_rows = [
            r for r in rows
            if "резьб" in f"{r['name']} {r['subcategory_name']}".lower()
        ]
        if not thr_rows:
            return None

        if is_whitworth:
            cands = [
                r for r in thr_rows
                if any(tok in f"{r['sku']} {r['name']} {r['subcategory_name']}".upper() for tok in ("55°", "55 ГРАД", "G55", "W55", "AG55", "WHITWORTH", "BSPT"))
            ]
        else:
            cands = [
                r for r in thr_rows
                if not any(tok in f"{r['sku']} {r['name']} {r['subcategory_name']}".upper() for tok in ("55°", "55 ГРАД", "G55", "W55", "AG55", "WHITWORTH", "BSPT"))
                and any(tok in f"{r['sku']} {r['name']} {r['subcategory_name']}".upper() for tok in ("16ER", "AG60", "G60", "60°", "60 ГРАД"))
            ]
        if not cands:
            return None

        parsed_thr = _parse_thread_query(thread_code) if thread_code else {}
        pitch_str = parsed_thr.get("pitch")

        def _ext_thr_key(r: Dict[str, Any]) -> Tuple[int, int, int, int, int, float]:
            st, pr_hit, pr = _base_rank(r)
            sku_u = (r["sku"] or "").upper()
            name_u = (r["name"] or "").upper()
            is_er = 0 if ("ER" in sku_u[:8] or "16ER" in sku_u or "AG60" in sku_u or "AG55" in sku_u or "G55" in sku_u or "G60" in sku_u) else 1
            is_16 = 0 if sku_u.startswith("16") else 1
            pitch_pen = 0
            if pitch_str:
                p_iso = f"{int(round(float(pitch_str) * 100)):03d}"
                has_p = (pitch_str in sku_u or pitch_str.replace(".", ",") in name_u or p_iso in sku_u)
                pitch_pen = 0 if has_p else 1
            return (st, pr_hit, is_er, is_16, pitch_pen, pr)

        return _row_to_tool_dict(sorted(cands, key=_ext_thr_key)[0])

    if kind_u == "GROOVE_PARTING":
        if width_mm is None or width_mm <= 0:
            return None
        w_val = float(width_mm)
        w100 = int(round(w_val * 100))
        grv_subs = {"MGMN", "MGGN", "TGF32", "TKF", "GER/GEL-C/D/E", "GER/GEL-A/B", "QCMB", "GK-R"}
        cands = []
        for r in rows:
            nl = (r["name"] or "").lower()
            sub = r["subcategory_name"] or ""
            if "фрезер" in nl:
                continue
            if not ("отрез" in nl or "канавоч" in nl or sub in grv_subs):
                continue
            sku_u = (r["sku"] or "").upper()
            if (
                re.search(rf"(?:MGMN|MGGN|GER|GEL)[-\s]*{w100}(?![0-9])", sku_u)
                or _matches_name_diameter(r["name"] or "", w_val)
            ):
                cands.append(r)
        if not cands:
            return None

        def _grv_key(r: Dict[str, Any]) -> Tuple[int, int, int, float]:
            st, pr_hit, pr = _base_rank(r)
            sku_u = (r["sku"] or "").upper()
            is_mgmn = 0 if sku_u.startswith("MGMN") else (1 if sku_u.startswith("MGGN") else 2)
            return (st, pr_hit, is_mgmn, pr)

        return _row_to_tool_dict(sorted(cands, key=_grv_key)[0])

    if kind_u in ("SHOULDER_POCKET", "FACE_MILL"):
        filtered = []
        for r in rows:
            nl = (r["name"] or "").lower()
            sl = (r["subcategory_name"] or "").lower()
            url_l = (r.get("url") or "").lower()
            if any(bad in nl or bad in sl for bad in ("резьб", "фасоч", "дисков", "токарн", "отрез", "канавоч", "сверл")):
                continue
            if r["category_slug"] == "plastiny-tverdosplavnye-4708":
                if "фрез" not in nl and "plastiny-frezernye" not in url_l:
                    continue
            filtered.append(r)
        if not filtered:
            return None

        shoulder_tokens = ("APMT", "APKT", "APGT", "LNHX", "WNMU", "BAP", "EMP", "R390", "PE01", "PE09")
        face_tokens = ("KM12", "PF0", "RF0", "AF0", "MFH", "PE11", "PE13", "EXN", "SEKT", "SEHT", "ONMU", "RPMT", "SNHT", "XNMX", "HNGX")

        def _mill_key(r: Dict[str, Any]) -> Tuple[int, int, int, int, int, float]:
            st, pr_hit, pr = _base_rank(r)
            sku_u = (r["sku"] or "").upper()
            nl = (r["name"] or "").lower()
            sub_u = (r["subcategory_name"] or "").upper()
            cat = r["category_slug"]

            d_pen = 0
            if diameter_mm is not None and diameter_mm > 0:
                if cat in ("frezy-so-smennymi-plastinami-5077", "frezy-monolitnye-5129"):
                    d_pen = 0 if _matches_mill_diameter(r, float(diameter_mm)) else 2
                else:
                    d_pen = 1  # inserts don't carry body diameter

            if kind_u == "SHOULDER_POCKET":
                pref_hit = 0 if any(tok in sku_u or tok in sub_u for tok in shoulder_tokens) or "уступ" in nl or "90" in nl else 1
                cat_pen = 0 if cat == "frezy-so-smennymi-plastinami-5077" else (1 if cat == "plastiny-tverdosplavnye-4708" else 2)
            else:
                pref_hit = 0 if any(tok in sku_u or tok in sub_u for tok in face_tokens) or "торцев" in nl else 1
                cat_pen = 0 if cat == "frezy-so-smennymi-plastinami-5077" else (1 if cat == "plastiny-tverdosplavnye-4708" else 2)

            if iso_u == "N":
                is_al = any(t in sku_u for t in ("AL", "K10", "HRK10", "DLC")) or "алюм" in nl
                mat_pen = 0 if is_al else 1
            else:
                mat_pen = 1 if ("-AL-" in sku_u or "по алюминию" in nl) else 0

            return (st, pr_hit, d_pen, pref_hit, cat_pen + mat_pen, pr)

        return _row_to_tool_dict(sorted(filtered, key=_mill_key)[0])

    return None


# -----------------------------------------------------------------------------
# Sync Orchestrator & Background Manager
# -----------------------------------------------------------------------------

def _discover_leaf_sections(
    categories: List[Dict[str, Any]],
    selected_slugs: Optional[List[str]],
) -> Dict[str, List[str]]:
    """Discovers leaf section URLs per category using sitemap-iblock-26.xml with HTML fallback."""
    target_cats = [
        c for c in categories
        if not selected_slugs or c["slug"] in selected_slugs
    ]
    grouped: Dict[str, List[str]] = {}
    try:
        sm_xml = fetch_url(f"{BASE_URL}/sitemap-iblock-26.xml", timeout=30, retries=2)
        all_grouped = parse_sitemap_leaf_sections(sm_xml)
        for cat in target_cats:
            if all_grouped.get(cat["slug"]):
                grouped[cat["slug"]] = all_grouped[cat["slug"]]
    except Exception as exc:
        logger.warning("Sitemap discovery failed, falling back to category HTML crawl: %s", exc)

    # Fallback for any target category missing from sitemap
    for cat in target_cats:
        if grouped.get(cat["slug"]):
            continue
        leaves: List[str] = []
        queue = [cat["url"]]
        visited = set()
        while queue:
            u = queue.pop(0)
            if u in visited:
                continue
            visited.add(u)
            try:
                page_html = fetch_url(u, timeout=20, retries=1)
            except Exception:
                continue
            items, _ = parse_listing_page_html(page_html, cat["slug"], cat["name"])
            if items:
                leaves.append(u)
            else:
                children = parse_subcategory_links_html(page_html, u)
                queue.extend(children)
        grouped[cat["slug"]] = leaves
    return grouped


def run_sync(
    categories: Optional[List[str]] = None,
    max_pages_per_category: Optional[int] = None,
    workers: int = 6,
    db_path: Optional[Path] = None,
    repo_stock_items: Optional[List[Dict[str, Any]]] = None,
    progress_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Synchronizes cnc73.ru categories and products into SQLite synchronously."""
    t0 = time.time()
    init_db(db_path)

    def _emit(patch: Dict[str, Any]) -> None:
        if progress_cb:
            progress_cb(patch)

    _emit({"phase": "discovering", "current_category": "Загрузка списка категорий..."})
    catalog_html = fetch_url(f"{BASE_URL}/catalog/", timeout=25, retries=2)
    all_cats = parse_categories_html(catalog_html)
    if not all_cats:
        raise RuntimeError("Не удалось распознать категории на cnc73.ru/catalog/")

    upsert_categories(all_cats, db_path=db_path)
    cat_by_slug = {c["slug"]: c for c in all_cats}

    selected_slugs = [s for s in (categories or []) if s and s != "ALL"] or None
    target_cats = [c for c in all_cats if not selected_slugs or c["slug"] in selected_slugs]

    _emit({
        "phase": "discovering",
        "current_category": "Анализ структуры разделов (sitemap)...",
        "categories_total": len(target_cats),
        "categories_done": 0,
    })
    leaf_map = _discover_leaf_sections(all_cats, selected_slugs)

    total_items_synced = 0
    total_pages_done = 0

    for cat_idx, cat in enumerate(target_cats, 1):
        slug = cat["slug"]
        cname = cat["name"]
        leaves = leaf_map.get(slug, [])
        _emit({
            "phase": "syncing",
            "current_category": cname,
            "categories_done": cat_idx - 1,
            "categories_total": len(target_cats),
        })

        pages_budget = max_pages_per_category
        cat_products: List[Dict[str, Any]] = []

        # Fetch page 1 of each leaf section in parallel, then fetch any pagination pages
        def _fetch_leaf_first(leaf_url: str) -> Tuple[str, List[Dict[str, Any]], int, str, str]:
            h = fetch_url(leaf_url, timeout=20, retries=2)
            h1_m = re.search(r'<h1[^>]*>(.*?)</h1>', h, re.S)
            sub_name = _strip_tags(h1_m.group(1)) if h1_m else cname
            items, max_pg = parse_listing_page_html(h, slug, cname, sub_name)
            _, p_param = parse_pagination_info(h)
            return leaf_url, items, max_pg, p_param, sub_name

        extra_pages: List[Tuple[str, str]] = []
        leaves_to_fetch = leaves[:pages_budget] if pages_budget else leaves

        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futs = [pool.submit(_fetch_leaf_first, lu) for lu in leaves_to_fetch]
            for fut in concurrent.futures.as_completed(futs):
                try:
                    lu, items, max_pg, p_param, sub_name = fut.result()
                except Exception as exc:
                    logger.warning("Leaf fetch error in %s: %s", slug, exc)
                    continue
                total_pages_done += 1
                cat_products.extend(items)
                if max_pg > 1:
                    for pg in range(2, max_pg + 1):
                        if pages_budget and (len(leaves_to_fetch) + len(extra_pages)) >= pages_budget:
                            break
                        sep = "&" if "?" in lu else "?"
                        extra_pages.append((f"{lu}{sep}{p_param}={pg}", sub_name))

                if len(cat_products) >= 200:
                    total_items_synced += upsert_products(cat_products, db_path=db_path)
                    cat_products.clear()
                    _emit({"pages_done": total_pages_done, "items_synced": total_items_synced})

        if extra_pages:
            def _fetch_extra(args: Tuple[str, str]) -> List[Dict[str, Any]]:
                pg_url, sub_name = args
                h = fetch_url(pg_url, timeout=20, retries=2)
                items, _ = parse_listing_page_html(h, slug, cname, sub_name)
                return items

            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futs = [pool.submit(_fetch_extra, ep) for ep in extra_pages]
                for fut in concurrent.futures.as_completed(futs):
                    try:
                        items = fut.result()
                    except Exception as exc:
                        logger.warning("Extra page fetch error in %s: %s", slug, exc)
                        continue
                    total_pages_done += 1
                    cat_products.extend(items)
                    if len(cat_products) >= 200:
                        total_items_synced += upsert_products(cat_products, db_path=db_path)
                        cat_products.clear()
                        _emit({"pages_done": total_pages_done, "items_synced": total_items_synced})

        if cat_products:
            total_items_synced += upsert_products(cat_products, db_path=db_path)
            cat_products.clear()

        _emit({
            "categories_done": cat_idx,
            "pages_done": total_pages_done,
            "items_synced": total_items_synced,
        })

    matched_cnt = 0
    if repo_stock_items:
        matched_map = match_hardtool_stock(repo_stock_items, db_path=db_path)
        matched_cnt = len(matched_map)

    now_iso = datetime.now(timezone.utc).isoformat()
    total_db = refresh_category_counts_and_meta(
        matched_hardtool=matched_cnt,
        last_sync_at=now_iso,
        db_path=db_path,
    )
    elapsed = round(time.time() - t0, 2)
    summary = {
        "categories_synced": len(target_cats),
        "pages_done": total_pages_done,
        "items_synced": total_items_synced,
        "total_products_in_db": total_db,
        "matched_hardtool": matched_cnt,
        "last_sync_at": now_iso,
        "duration_sec": elapsed,
    }
    _emit({
        "phase": "done",
        "current_category": "Готово",
        "matched_hardtool": matched_cnt,
        "last_sync_at": now_iso,
    })
    return summary


class CNC73SyncManager:
    """Thread-safe background sync manager exposed to FastAPI endpoints."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self.db_path = Path(db_path or DEFAULT_DB_PATH)
        self._lock = threading.Lock()
        self._status: Dict[str, Any] = {
            "running": False,
            "phase": "idle",
            "current_category": "",
            "categories_done": 0,
            "categories_total": 0,
            "pages_done": 0,
            "items_synced": 0,
            "matched_hardtool": 0,
            "last_sync_at": None,
            "error": None,
        }
        # Hydrate last_sync_at / matched_hardtool from existing DB if present
        if self.db_path.exists():
            meta = list_categories(self.db_path)
            self._status["last_sync_at"] = meta.get("last_sync_at")
            self._status["matched_hardtool"] = meta.get("matched_hardtool", 0)

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._status)

    def _update(self, patch: Dict[str, Any]) -> None:
        with self._lock:
            self._status.update(patch)

    def start_sync(
        self,
        categories: Optional[List[str]] = None,
        max_pages_per_category: Optional[int] = None,
        workers: int = 6,
        repo_stock_items: Optional[List[Dict[str, Any]]] = None,
        on_complete: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if self._status["running"]:
                return dict(self._status)
            self._status.update(
                {
                    "running": True,
                    "phase": "starting",
                    "current_category": "Запуск синхронизации...",
                    "categories_done": 0,
                    "categories_total": 0,
                    "pages_done": 0,
                    "items_synced": 0,
                    "error": None,
                }
            )

        def _worker() -> None:
            try:
                run_sync(
                    categories=categories,
                    max_pages_per_category=max_pages_per_category,
                    workers=workers,
                    db_path=self.db_path,
                    repo_stock_items=repo_stock_items,
                    progress_cb=self._update,
                )
                if on_complete:
                    on_complete()
            except Exception as exc:
                logger.exception("cnc73.ru background sync failed")
                self._update({"phase": "error", "error": str(exc)})
            finally:
                self._update({"running": False})

        threading.Thread(target=_worker, daemon=True, name="cnc73-sync").start()
        return self.get_status()
