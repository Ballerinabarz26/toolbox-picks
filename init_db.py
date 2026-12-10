#!/usr/bin/env python3
"""Create amazon_bot.db and seed Santina's sample rows.

Based on Santina's own init_db.py (structure, DB_PATH, and her two seed rows
kept as she wrote them). Changes are marked with "FIX".
Standard library only. Safe to run again: reruns don't duplicate rows.
"""
import sqlite3
import os

HERE = os.path.dirname(os.path.abspath(__file__))


# FIX (1): make python-dotenv optional. If it isn't installed (Termux, a fresh
# GitHub Actions runner), fall back to reading .env by hand, so no pip install
# is needed. Existing environment variables are never overwritten.
def _load_env_fallback(path=os.path.join(HERE, ".env")):
    if not os.path.isfile(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            if key.startswith("export "):
                key = key[len("export "):].strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            os.environ.setdefault(key, value)


try:
    from dotenv import load_dotenv
    # FIX: load the .env next to the scripts, same file the fallback reads.
    load_dotenv(os.path.join(HERE, ".env"))
except ImportError:
    _load_env_fallback()


def resolve_db_path():
    """DB_PATH env var, default amazon_bot.db (Santina's default).
    FIX: a relative DB_PATH is resolved next to this script, not the current
    folder, so cron/Actions running from elsewhere still find the same file."""
    path = os.getenv("DB_PATH", "amazon_bot.db")
    return path if os.path.isabs(path) else os.path.join(HERE, path)


DB_PATH = resolve_db_path()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
    CREATE TABLE IF NOT EXISTS product_queue (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        asin TEXT UNIQUE,
        search_query TEXT,
        product_name TEXT NOT NULL,
        commentary TEXT NOT NULL,
        status TEXT DEFAULT 'pending',
        last_posted_at DATETIME
    )
    """)

    # Seed sample compliant entries (original commentary required per April 2026 rules)
    sample_items = [
        # Santina's two seed rows, unchanged:
        (
            "B09V3KXJPB",
            None,
            "Heavy-Duty Digital Tire Pressure Gauge",
            "Keeping tire PSI dialed in saves tread life and fuel economy—this backlit gauge reads clearly at night and fits easily in a glovebox.",
        ),
        (
            None,
            "cordless+impact+wrench+1%2F2+inch",
            "1/2-Inch Cordless Impact Wrench Picks",
            "Breaking loose rusted lug nuts or suspension bolts by hand wastes time. Compare high-torque cordless options that hold charge in cold weather.",
        ),
        # FIX (3): a few extra EXAMPLE keyword rows. asin left NULL on purpose
        # (no invented ASINs). search_query stored as plain text; bot.py
        # encodes plain and already-encoded queries the same way.
        (
            None,
            "rechargeable led headlamp",
            "[EXAMPLE] Rechargeable LED Headlamp",
            "Hands-free light helps with late-night car fixes, camping, or checking a breaker box, and rechargeable models skip the constant battery swaps.",
        ),
        (
            None,
            "insulated stainless steel water bottle",
            "[EXAMPLE] Insulated Stainless Steel Water Bottle",
            "Keeps water cold through a long workday or a summer drive, and it won't hold onto flavors the way plastic can.",
        ),
        (
            None,
            "car phone mount",
            "[EXAMPLE] Car Phone Mount",
            "Keeps your phone in view for navigation without holding it, which is safer and often required by hands-free laws.",
        ),
        (
            None,
            "resistance bands set",
            "[EXAMPLE] Resistance Bands Set",
            "An easy, low-cost way to add strength work at home or while traveling, and a set with several levels lets you move up over time.",
        ),
    ]

    inserted = 0
    for asin, query, name, commentary in sample_items:
        # FIX: INSERT OR IGNORE alone doesn't stop duplicates when asin is
        # NULL, because SQLite treats NULLs as distinct in a UNIQUE column.
        # So check for an existing row with the same product_name first.
        exists = cur.execute(
            "SELECT 1 FROM product_queue WHERE product_name = ?", (name,)
        ).fetchone()
        if exists:
            continue
        cur.execute("""
        INSERT OR IGNORE INTO product_queue (asin, search_query, product_name, commentary)
        VALUES (?, ?, ?, ?)
        """, (asin, query, name, commentary))
        inserted += 1

    conn.commit()
    total = cur.execute("SELECT COUNT(*) FROM product_queue").fetchone()[0]
    conn.close()
    print(f"Database initialized at {DB_PATH}")
    print(f"Seed rows inserted this run: {inserted}; total rows: {total}")


if __name__ == "__main__":
    init_db()
