#!/usr/bin/env python3
"""Amazon Associates compliance posting bot (Telegram), dry run by default.

Based on Santina's own bot.py. Her function names, structure, price handling,
queue ordering, COOLDOWN_DAYS/DB_PATH and footer are kept as she wrote them.
Changes are marked "FIX" in comments. Standard library only.

  python3 bot.py                 dry run: print + log the post, send nothing
  python3 bot.py --mark          dry run, but mark the item posted (cooldown test)
  python3 bot.py --live          really post to Telegram (needs the 3 env vars)
  python3 bot.py --jitter        wait a random 5-15 minutes first
"""
from __future__ import annotations  # FIX (8): lets "str | None" run on Python 3.7-3.9 too

import os
import re
import sys
import time
import random
import sqlite3
import argparse
import urllib.parse
import urllib.request
import urllib.error
import json
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))


# FIX (2): make python-dotenv optional, same as init_db.py. Falls back to
# reading .env by hand so the bot runs with no pip installs.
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

# FIX (4): AMAZON_PARTNER_TAG is checked first; TELEGRAM_PARTNER_TAG still works
# as a fallback if that's the name she already uses.
PARTNER_TAG = os.getenv("AMAZON_PARTNER_TAG") or os.getenv("TELEGRAM_PARTNER_TAG")
BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHANNEL_ID = os.getenv("TELEGRAM_PUBLIC_CHANNEL_ID")
DB_PATH = os.getenv("DB_PATH", "amazon_bot.db")
COOLDOWN_DAYS = int(os.getenv("COOLDOWN_DAYS", "14"))
USE_CREATORS_API = os.getenv("USE_CREATORS_API", "false").lower() == "true"

PLACEHOLDER_TAG = "yourtag-20"
DRY_RUN_LOG = os.path.join(HERE, "dry_run_posts.log")
MIN_COMMENTARY_CHARS = 20

# Link shorteners are banned by Amazon's Associates terms.
SHORTENER_DOMAINS = (
    "bit.ly", "tinyurl.com", "amzn.to", "t.co", "goo.gl", "ow.ly", "is.gd",
    "buff.ly", "cutt.ly", "rebrand.ly", "shorturl.at", "tiny.cc", "rb.gy",
    "lnkd.in", "s.id", "v.gd", "bl.ink",
)
DOLLAR_RE = re.compile(r"\$\s?\d")
DISCLOSURE_RE = re.compile(r"#(ad|CommissionsEarned)\b", re.IGNORECASE)
URL_RE = re.compile(r"https?://\S+")


def resolve_db_path():
    # FIX: relative DB_PATH is resolved next to this script so cron/Actions
    # running from another folder use the same amazon_bot.db as init_db.py.
    return DB_PATH if os.path.isabs(DB_PATH) else os.path.join(HERE, DB_PATH)


def mask_secrets(text) -> str:
    """FIX (7): strip the Telegram bot token from anything we print or log."""
    text = str(text)
    if BOT_TOKEN:
        text = text.replace(BOT_TOKEN, "***MASKED***")
    return text


def sanitize_no_price_text(text: str) -> str:
    """
    Enforces Amazon Associates price policy when Creators API is inactive:
    removes accidental dollar figures or prohibited price-drop claims.
    """
    cleaned = re.sub(r"\$\s?\d+(?:,\d{3})*(?:\.\d{2})?", "[see link]", text)
    cleaned = re.sub(r"(?i)\b(price drop|lowest price|on sale for)\b", "featured pick", cleaned)
    return cleaned.strip()


def build_price_block(live_api_price: str | None = None) -> str:
    """
    Handles compliant price formatting:
    - Without Creators API: never displays a dollar amount.
    - With Creators API: displays live price + mandatory UTC timestamp disclaimer.
    """
    if USE_CREATORS_API and live_api_price:
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        return (
            f"Current Price: {live_api_price}\n"
            f"(Product price and availability are accurate as of {ts} and are subject to change.)"
        )
    return "Check current price and availability on Amazon:"


def encode_search_query(search_query: str) -> str:
    # FIX (3): decode first, then encode, so a query that is already
    # URL-encoded (her seed "cordless+impact+wrench+1%2F2+inch") isn't encoded
    # a second time into "%2B" / "%252F". Plain text encodes the same way.
    return urllib.parse.quote_plus(urllib.parse.unquote_plus(search_query.strip()))


def build_affiliate_url(asin: str | None, search_query: str | None) -> str:
    """Builds full, unshortened Amazon Associates URL with Partner Tag."""
    if not PARTNER_TAG:
        raise ValueError("Missing AMAZON_PARTNER_TAG in environment.")

    if asin and asin.strip():
        clean_asin = asin.strip()
        return f"https://www.amazon.com/dp/{clean_asin}?tag={urllib.parse.quote(PARTNER_TAG)}"

    if search_query and search_query.strip():
        encoded_q = encode_search_query(search_query)
        # FIX: her pasted text had "&amp;" here (an HTML-escaped "&"); restored to "&".
        return f"https://www.amazon.com/s?k={encoded_q}&tag={urllib.parse.quote(PARTNER_TAG)}"

    raise ValueError("Row must contain either an ASIN or a search_query.")


def fetch_next_item(conn: sqlite3.Connection):
    cur = conn.cursor()
    cur.execute(
        """
        SELECT id, asin, search_query, product_name, commentary
        FROM product_queue
        WHERE status = 'pending'
           OR last_posted_at <= datetime('now', ?)
        ORDER BY
            CASE WHEN status = 'pending' THEN 0 ELSE 1 END,
            last_posted_at ASC,
            id ASC
        LIMIT 1
        """,
        (f"-{COOLDOWN_DAYS} days",),
    )
    return cur.fetchone()


def validate(message_text: str, affiliate_url: str, commentary: str,
             live_api_price: str | None = None) -> list[str]:
    """FIX (6): compliance gate. Returns a list of problems; empty list = OK.
    Called before any post, in dry run and live alike."""
    problems = []

    # No hardcoded dollar amounts, unless the Creators API path supplied a live price.
    if DOLLAR_RE.search(message_text):
        if not (USE_CREATORS_API and live_api_price):
            problems.append("Message contains a dollar amount (not allowed without the Creators API).")

    if not DISCLOSURE_RE.search(message_text):
        problems.append("Missing disclosure: add #ad or #CommissionsEarned.")

    if not affiliate_url.startswith("https://www.amazon.com/"):
        problems.append("Affiliate URL must start with https://www.amazon.com/.")
    else:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(affiliate_url).query)
        if not qs.get("tag") or not qs["tag"][0].strip():
            problems.append("Affiliate URL is missing the tag= partner parameter.")
    if affiliate_url not in message_text:
        problems.append("The tagged Amazon URL is not in the message.")

    haystack = (message_text + " " + affiliate_url).lower()
    for domain in SHORTENER_DOMAINS:
        if re.search(r"(?<![\w.-])" + re.escape(domain) + r"(?![\w-])", haystack):
            problems.append(f"Link shortener found ({domain}); use full amazon.com URLs only.")

    for url in URL_RE.findall(message_text):
        if not url.startswith("https://www.amazon.com/"):
            problems.append(f"Non-Amazon link in message: {url}")

    if not commentary or len(commentary.strip()) < MIN_COMMENTARY_CHARS:
        problems.append(f"Commentary is empty or shorter than {MIN_COMMENTARY_CHARS} characters (original commentary required).")

    return problems


def post_to_telegram(message_text: str) -> bool:
    if not BOT_TOKEN or not CHANNEL_ID:
        raise ValueError("Missing TELEGRAM_BOT_TOKEN or TELEGRAM_PUBLIC_CHANNEL_ID.")

    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHANNEL_ID,
        "text": message_text,
        "disable_web_page_preview": False,
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    # FIX (7): catch HTTP/network errors and mask the token (the URL holds it).
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            status = resp.getcode()
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        print(mask_secrets(f"Telegram HTTP error {e.code}: {detail}"))
        return False
    except urllib.error.URLError as e:
        print(mask_secrets(f"Telegram connection error: {e.reason}"))
        return False
    except (ValueError, OSError) as e:
        print(mask_secrets(f"Telegram response error: {e}"))
        return False
    # Only HTTP 200 with ok:true counts as posted.
    return status == 200 and bool(body.get("ok"))


def append_dry_run_log(post_text: str, row_id: int) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    with open(DRY_RUN_LOG, "a", encoding="utf-8") as fh:
        fh.write(f"===== DRY RUN {stamp} | item ID {row_id} =====\n{post_text}\n\n")


def keepa_status() -> None:
    # Optional Keepa hook: NOT implemented. The bot never calls Keepa; it only
    # works from the local SQLite queue. Kept here as a placeholder.
    if os.getenv("KEEPA_API_KEY"):
        print("Note: KEEPA_API_KEY is set, but Keepa deal discovery is not implemented; using the local queue.")


def run_once(use_jitter: bool = False, live: bool = False, mark: bool = False):
    global PARTNER_TAG

    if use_jitter:
        # FIX (5): spec says random 5-15 minute delay (her code used 1-10).
        delay = random.randint(5 * 60, 15 * 60)
        print(f"Jitter: waiting {delay // 60} min {delay % 60} s before running.")
        time.sleep(delay)

    keepa_status()

    if live:
        # FIX (1): live posting needs the explicit --live flag AND all 3 vars.
        missing = [n for n, v in (("AMAZON_PARTNER_TAG", PARTNER_TAG),
                                  ("TELEGRAM_BOT_TOKEN", BOT_TOKEN),
                                  ("TELEGRAM_PUBLIC_CHANNEL_ID", CHANNEL_ID)) if not v]
        if missing:
            print("LIVE mode refused: missing " + ", ".join(missing) + ". Nothing was sent.")
            return 2
        print("MODE: LIVE (will post to Telegram)")
    else:
        print("MODE: DRY RUN (nothing is sent to Telegram)")
        if not PARTNER_TAG:
            # FIX (4): placeholder tag for dry runs only.
            PARTNER_TAG = PLACEHOLDER_TAG
            print(f"AMAZON_PARTNER_TAG is not set; using placeholder tag '{PLACEHOLDER_TAG}' for this dry run.")

    db = resolve_db_path()
    if not os.path.isfile(db):
        print(f"Database not found at {db}. Run: python3 init_db.py")
        return 1

    conn = sqlite3.connect(db)
    try:
        row = fetch_next_item(conn)
        if not row:
            print("No eligible items in queue (all items within cooldown window).")
            return 0

        row_id, asin, search_query, product_name, commentary = row

        safe_title = sanitize_no_price_text(product_name)
        safe_commentary = sanitize_no_price_text(commentary)
        affiliate_url = build_affiliate_url(asin, search_query)
        price_block = build_price_block(live_api_price=None)

        post_text = (
            f"{safe_title}\n\n"
            f"{safe_commentary}\n\n"
            f"{price_block}\n"
            f"{affiliate_url}\n\n"
            f"#ad #CommissionsEarned"
        )

        problems = validate(post_text, affiliate_url, safe_commentary)
        if problems:
            print(f"Compliance check FAILED for item ID {row_id}. Not posted, not marked.")
            for p in problems:
                print("  - " + mask_secrets(p))
            return 3

        print("----- POST -----")
        print(post_text)
        print("----------------")

        if not live:
            append_dry_run_log(post_text, row_id)
            print(f"Dry run: post appended to {DRY_RUN_LOG}. Telegram was not contacted.")
            if mark:
                conn.execute(
                    """
                    UPDATE product_queue
                    SET status = 'posted',
                        last_posted_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (row_id,),
                )
                conn.commit()
                print(f"--mark: item ID {row_id} marked posted (dry run test of cooldown only).")
            else:
                print(f"Item ID {row_id} left unchanged (dry runs don't mark items posted).")
            return 0

        if post_to_telegram(post_text):
            conn.execute(
                """
                UPDATE product_queue
                SET status = 'posted',
                    last_posted_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (row_id,),
            )
            conn.commit()
            print(f"Posted item ID {row_id}: {safe_title}")
            return 0
        print(f"Telegram did not confirm the post; item ID {row_id} left unchanged.")
        return 4
    finally:
        conn.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Amazon Associates compliance bot (dry run by default).")
    parser.add_argument("--live", action="store_true",
                        help="Actually post to Telegram. Requires AMAZON_PARTNER_TAG, TELEGRAM_BOT_TOKEN, TELEGRAM_PUBLIC_CHANNEL_ID.")
    parser.add_argument("--jitter", action="store_true",
                        help="Sleep a random 5-15 minutes before running.")
    parser.add_argument("--mark", action="store_true",
                        help="Dry run only: mark the chosen item posted, to test the cooldown.")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    # FIX (1): dry run is the default; her version posted live on every run.
    sys.exit(run_once(use_jitter=args.jitter, live=args.live, mark=args.mark and not args.live))
