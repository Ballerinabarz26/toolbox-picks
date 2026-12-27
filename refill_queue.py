#!/usr/bin/env python3
"""Auto-refill the Toolbox Picks product queue from a curated, verified bestseller pool.

When the number of pending rows in product_queue drops below a threshold
(default 3), this adds fresh products from bestseller_pool.json as new
'pending' rows, so the scheduled bot run and the YouTube Shorts pipeline keep
having new products to post.

Compliance (see GOALS.md):
- Only real, verified ASINs from the curated pool file. Nothing is scraped:
  no Amazon pages, prices, star ratings, or review counts are fetched.
- Every candidate is checked before it is queued: 10-character ASIN, original
  commentary of at least 100 characters, no dollar amounts, no ratings or
  review counts, no link shorteners.
- Duplicates are skipped by ASIN and by product name (case-insensitive), so a
  product already in the queue, posted or not, is never added again.
- Categories are rotated so refills mix tools/DIY with everyday categories.

Safe by design: if the pool is missing, unreadable, or used up, it logs a
message and exits 0, so the scheduled bot run still goes ahead.

Standard library only. Never runs git and never uses the network.

  python3 refill_queue.py              refill if pending < threshold
  python3 refill_queue.py --dry-run    show what would be added; write nothing
  python3 refill_queue.py --force      refill even if pending >= threshold
  python3 refill_queue.py --export-csv candidates.csv   also write the pool as a candidates CSV
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

DEFAULT_THRESHOLD = 3
DEFAULT_BATCH = 6
MIN_COMMENTARY_CHARS = 100

ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
DOLLAR_RE = re.compile(r"\$\s?\d")
RATING_RE = re.compile(
    r"(?i)(\b\d(?:\.\d)?\s*(?:/|out of)\s*5\b|\b\d(?:\.\d)?[- ]stars?\b|\bstar rating|\b\d[\d,]*\+?\s+(?:customer\s+)?(?:reviews|ratings)\b)"
)
SHORTENER_RE = re.compile(r"(?i)\b(bit\.ly|tinyurl\.com|amzn\.to|t\.co|goo\.gl)\b")
URL_RE = re.compile(r"https?://")


def resolve(path: str) -> str:
    return path if os.path.isabs(path) else os.path.join(HERE, path)


def db_path() -> str:
    return resolve(os.getenv("DB_PATH", "amazon_bot.db"))


def pool_path() -> str:
    return resolve(os.getenv("REFILL_POOL", "bestseller_pool.json"))


def load_pool(path: str) -> list[dict]:
    """Return the pool's product list, or [] if the file is missing or invalid."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        print(f"refill_queue: pool file not found at {path}; nothing to add.")
        return []
    except (OSError, ValueError) as e:
        print(f"refill_queue: could not read pool file ({e.__class__.__name__}: {e}); nothing to add.")
        return []
    items = data.get("products", []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        print("refill_queue: pool file has no product list; nothing to add.")
        return []
    return [i for i in items if isinstance(i, dict)]


def check_candidate(item: dict) -> list[str]:
    """Compliance problems with one pool item; empty list means OK to queue."""
    problems = []
    asin = str(item.get("asin") or "").strip().upper()
    name = str(item.get("product_name") or "").strip()
    text = str(item.get("commentary") or "").strip()
    if not ASIN_RE.match(asin):
        problems.append("ASIN missing or not 10 letters/digits")
    if not name:
        problems.append("product_name missing")
    if len(text) < MIN_COMMENTARY_CHARS:
        problems.append(f"commentary shorter than {MIN_COMMENTARY_CHARS} characters")
    both = name + " " + text
    if DOLLAR_RE.search(both):
        problems.append("contains a dollar amount")
    if RATING_RE.search(both):
        problems.append("contains a star rating or review count")
    if SHORTENER_RE.search(both) or URL_RE.search(text):
        problems.append("contains a link")
    return problems


def pending_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM product_queue WHERE status = 'pending'").fetchone()[0]


def existing_keys(conn: sqlite3.Connection) -> tuple[set, set]:
    asins, names = set(), set()
    for asin, name in conn.execute("SELECT asin, product_name FROM product_queue"):
        if asin:
            asins.add(asin.strip().upper())
        if name:
            names.add(name.strip().lower())
    return asins, names


def rotate_categories(items: list[dict]) -> list[dict]:
    """Round-robin across categories, keeping pool order within each category."""
    groups: dict[str, list[dict]] = {}
    for it in items:
        groups.setdefault(str(it.get("category") or "other").strip().lower(), []).append(it)
    out = []
    while any(groups.values()):
        for cat in list(groups):
            if groups[cat]:
                out.append(groups[cat].pop(0))
    return out


def pick_candidates(pool: list[dict], known_asins: set, known_names: set, limit: int,
                    log=print) -> list[dict]:
    fresh = []
    seen_asins, seen_names = set(known_asins), set(known_names)
    for item in pool:
        asin = str(item.get("asin") or "").strip().upper()
        name = str(item.get("product_name") or "").strip()
        problems = check_candidate(item)
        if problems:
            log(f"refill_queue: skipping {asin or name or '?'}: " + "; ".join(problems))
            continue
        if asin in seen_asins or name.lower() in seen_names:
            continue
        seen_asins.add(asin)
        seen_names.add(name.lower())
        fresh.append({**item, "asin": asin, "product_name": name,
                      "commentary": str(item["commentary"]).strip()})
    return rotate_categories(fresh)[:max(0, limit)]


def refill(db: str, pool_file: str, threshold: int = DEFAULT_THRESHOLD, batch: int = DEFAULT_BATCH,
           dry_run: bool = False, force: bool = False, log=print) -> dict:
    result = {"pending_before": None, "added": [], "reason": ""}
    if not os.path.isfile(db):
        log(f"refill_queue: database not found at {db}; nothing to do.")
        result["reason"] = "no database"
        return result
    conn = sqlite3.connect(db)
    try:
        has_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='product_queue'"
        ).fetchone()
        if not has_table:
            log("refill_queue: product_queue table missing; nothing to do.")
            result["reason"] = "no table"
            return result
        pending = pending_count(conn)
        result["pending_before"] = pending
        if pending >= threshold and not force:
            log(f"refill_queue: {pending} pending item(s), threshold {threshold}; no refill needed.")
            result["reason"] = "above threshold"
            return result
        pool = load_pool(pool_file)
        known_asins, known_names = existing_keys(conn)
        picks = pick_candidates(pool, known_asins, known_names, batch, log=log)
        if not picks:
            log("refill_queue: no unused verified products left in the pool; add more to "
                f"{os.path.basename(pool_file)}.")
            result["reason"] = "pool exhausted"
            return result
        for p in picks:
            if dry_run:
                log(f"refill_queue: would add {p['asin']} [{p.get('category', '')}] {p['product_name']}")
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO product_queue (asin, search_query, product_name, commentary, status) "
                "VALUES (?, NULL, ?, ?, 'pending')",
                (p["asin"], p["product_name"], p["commentary"]),
            )
            if cur.rowcount:
                log(f"refill_queue: added {p['asin']} [{p.get('category', '')}] {p['product_name']}")
        if dry_run:
            conn.rollback()
            result["added"] = [p["asin"] for p in picks]
            result["reason"] = "dry run"
        else:
            conn.commit()
            result["added"] = [p["asin"] for p in picks]
            result["reason"] = "refilled"
            log(f"refill_queue: added {len(picks)} product(s); pending now {pending_count(conn)}.")
        return result
    finally:
        conn.close()


def export_csv(pool_file: str, out_path: str) -> int:
    """Write compliant pool items as a candidates CSV (asin,title,commentary,category,bsr)."""
    pool = load_pool(pool_file)
    rows = [p for p in pool if not check_candidate(p)]
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["asin", "title", "commentary", "category", "bsr"])
        for p in rows:
            w.writerow([str(p["asin"]).strip().upper(), str(p["product_name"]).strip(),
                        str(p["commentary"]).strip(), str(p.get("category") or ""), ""])
    return len(rows)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Refill product_queue from the curated bestseller pool when it runs low.")
    ap.add_argument("--threshold", type=int, default=int(os.getenv("REFILL_THRESHOLD", DEFAULT_THRESHOLD)),
                    help="Refill when pending rows are below this number (default 3).")
    ap.add_argument("--batch", type=int, default=int(os.getenv("REFILL_BATCH", DEFAULT_BATCH)),
                    help="Maximum products to add per refill (default 6).")
    ap.add_argument("--dry-run", action="store_true", help="Show what would be added; write nothing.")
    ap.add_argument("--force", action="store_true", help="Refill even if pending is at or above the threshold.")
    ap.add_argument("--export-csv", metavar="PATH", help="Also export the compliant pool as a candidates CSV.")
    args = ap.parse_args(argv)
    try:
        if args.export_csv:
            n = export_csv(pool_path(), args.export_csv)
            print(f"refill_queue: exported {n} pool product(s) to {args.export_csv}")
        refill(db_path(), pool_path(), threshold=args.threshold, batch=args.batch,
               dry_run=args.dry_run, force=args.force)
    except Exception as e:  # never break the scheduled bot run
        print(f"refill_queue: unexpected error ({e.__class__.__name__}: {e}); continuing without refill.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
