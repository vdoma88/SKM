"""
CLI utility to synchronize product catalog, prices, and stock from https://cnc73.ru
into the local SKM SQLite catalog (data/cnc73_catalog.sqlite).

Usage:
    python scripts/sync_cnc73.py --categories all --workers 6
    python scripts/sync_cnc73.py --quick --workers 8
    python scripts/sync_cnc73.py --categories plastiny-tverdosplavnye-4708,frezy-monolitnye-5129
    python scripts/sync_cnc73.py --categories sozh-i-tekhnologicheskie-zhidkosti-7313 --max-pages 5
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.cnc73_sync import DEFAULT_DB_PATH, export_snapshot, run_sync
from app.inventory import DEFAULT_STOCK_ITEMS

QUICK_CATEGORIES = [
    "plastiny-tverdosplavnye-4708",
    "frezy-monolitnye-5129",
    "sverla-tverdosplavnye-5047",
    "frezy-so-smennymi-plastinami-5077",
    "reztsy-tokarnye-4864",
    "metchiki-plashki-zenkovki-5291",
]


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync product catalog from cnc73.ru into SKM SQLite DB")
    parser.add_argument(
        "--categories",
        default="all",
        help="Comma-separated category slugs or 'all' (default: all)",
    )
    parser.add_argument(
        "--quick",
        action="store_true",
        help="Sync only the 6 core metalworking categories (inserts, end mills, drills, indexable mills, turning holders, taps/reamers)",
    )
    parser.add_argument(
        "--max-pages",
        type=int,
        default=None,
        help="Optional max listing pages per category (default: unlimited)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=6,
        help="Concurrent HTTP worker threads (default: 6)",
    )
    parser.add_argument(
        "--db",
        default=str(DEFAULT_DB_PATH),
        help=f"Output SQLite file path (default: {DEFAULT_DB_PATH})",
    )
    parser.add_argument(
        "--export-snapshot",
        action="store_true",
        help="Also export a compact data/cnc73_snapshot.json.gz for git/Render deployment",
    )
    args = parser.parse_args()

    cats = None
    if args.quick:
        cats = list(QUICK_CATEGORIES)
    elif args.categories and args.categories.strip().lower() != "all":
        cats = [c.strip() for c in args.categories.split(",") if c.strip()]

    last_cat = {"name": ""}

    def _progress(patch: dict) -> None:
        cat_name = patch.get("current_category")
        if cat_name and cat_name != last_cat["name"]:
            last_cat["name"] = cat_name
            done = patch.get("categories_done", 0)
            tot = patch.get("categories_total", 0)
            items = patch.get("items_synced", 0)
            print(f"[{done}/{tot}] {cat_name} (synced so far: {items})", flush=True)

    summary = run_sync(
        categories=cats,
        max_pages_per_category=args.max_pages,
        workers=args.workers,
        db_path=Path(args.db),
        repo_stock_items=DEFAULT_STOCK_ITEMS,
        progress_cb=_progress,
    )
    print("\n=== Sync Completed ===")
    print(f"Categories synced   : {summary['categories_synced']}")
    print(f"Listing pages parsed: {summary['pages_done']}")
    print(f"Items upserted      : {summary['items_synced']}")
    print(f"Total items in DB   : {summary['total_products_in_db']}")
    print(f"HARDTOOL matched    : {summary['matched_hardtool']} / {len(DEFAULT_STOCK_ITEMS)}")
    print(f"Duration            : {summary['duration_sec']}s")
    print(f"Database path       : {args.db}")
    if args.export_snapshot:
        snap_path = export_snapshot(db_path=Path(args.db))
        print(f"Snapshot exported   : {snap_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
