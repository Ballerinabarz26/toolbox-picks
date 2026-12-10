#!/usr/bin/env python3
"""Amazon Associates compliance posting bot (publishes to the GitHub Pages site), dry run by default.

v2: Telegram was removed as the publishing destination. The bot now writes the
formatted post as a new Markdown file (YYYY-MM-DD-slug.md) in the repo root,
next to the manual posts, and adds it to the README.md post list. The GitHub
Actions workflow (.github/workflows/run-bot.yml) commits and pushes those files
to main (with the optional BOT_COMMIT_TOKEN if set, otherwise the built-in
GITHUB_TOKEN). bot.py itself never runs git and never
uses the network.

Based on Santina's own bot.py. Her function names, structure, price handling,
queue ordering, COOLDOWN_DAYS/DB_PATH and footer are kept as she wrote them.
Changes are marked "FIX" in comments. Standard library only.

  python3 bot.py                 dry run: print the post + README line it would write; writes nothing
  python3 bot.py --mark          dry run, but mark the item posted (cooldown test)
  python3 bot.py --live          write the new post file and update README.md (needs AMAZON_PARTNER_TAG)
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

# The only required setting for --live is AMAZON_PARTNER_TAG (her tag: ballerinabarz-20).
# AMAZON_PARTNER_TAG is checked first; TELEGRAM_PARTNER_TAG is kept only as an
# older fallback name (youtube_shorts.py checks the same two names).
PARTNER_TAG = os.getenv("AMAZON_PARTNER_TAG") or os.getenv("TELEGRAM_PARTNER_TAG")
# v2: folder that holds the site's Markdown posts and README.md (default: repo root,
# next to this script). Override with SITE_DIR for tests.
SITE_DIR = os.getenv("SITE_DIR", HERE)
DB_PATH = os.getenv("DB_PATH", "amazon_bot.db")
COOLDOWN_DAYS = int(os.getenv("COOLDOWN_DAYS", "14"))
USE_CREATORS_API = os.getenv("USE_CREATORS_API", "false").lower() == "true"

PLACEHOLDER_TAG = "yourtag-20"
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
    """Kept for compatibility. v2 removed the Telegram token, so nothing to mask here."""
    return str(text)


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


# ------------------------------------------------------------------ site posts
# v2: the publishing destination is the GitHub Pages site
# (https://ballerinabarz26.github.io/toolbox-picks/). Manual posts live in the
# repo root as YYYY-MM-DD-slug.md with this layout:
#
#   ---
#   title: "Post Title"
#   date: YYYY-MM-DD
#   ---
#
#   # Post Title
#
#   <commentary paragraphs>
#
#   [Link text on Amazon](https://www.amazon.com/dp/ASIN?tag=...)
#
#   ---
#
#   As an Amazon Associate I earn from qualifying purchases.
#
#   #ad
#
# and README.md lists them under "## Posts" as
#   - [Post Title](./YYYY-MM-DD-slug.html) (Month D, YYYY)

DISCLOSURE_SENTENCE = "As an Amazon Associate I earn from qualifying purchases."
README_ENTRY_RE = re.compile(r"^- \[.*\]\(\./(\d{4}-\d{2}-\d{2})-[^)]*\.html\) \(.*\)\s*$")


def resolve_site_dir() -> str:
    return SITE_DIR if os.path.isabs(SITE_DIR) else os.path.join(HERE, SITE_DIR)


def slugify(text: str) -> str:
    """Lowercase ASCII slug: letters/digits separated by single hyphens."""
    import unicodedata
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = text.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return text[:80].strip("-") or "post"


def local_today():
    """Today's date in Santina's time zone (America/New_York). Actions runners use
    UTC, so using the runner's clock would date late-evening posts to tomorrow."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York")).date()
    except Exception:  # pragma: no cover - no tz database available
        return datetime.now().date()


def long_date(d) -> str:
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def yaml_quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def build_site_post(title: str, commentary: str, affiliate_url: str, post_date) -> str:
    """Markdown post in the same format as the manual posts."""
    link_text = f"{title} on Amazon" if "/dp/" in affiliate_url else f"Browse {title} on Amazon"
    return (
        "---\n"
        f"title: {yaml_quote(title)}\n"
        f"date: {post_date.isoformat()}\n"
        "---\n"
        "\n"
        f"# {title}\n"
        "\n"
        f"{commentary.strip()}\n"
        "\n"
        f"[{link_text}]({affiliate_url})\n"
        "\n"
        "---\n"
        "\n"
        f"{DISCLOSURE_SENTENCE}\n"
        "\n"
        "#ad\n"
    )


def build_readme_entry(title: str, filename: str, post_date) -> str:
    html_name = filename[:-3] + ".html" if filename.endswith(".md") else filename
    safe_title = title.replace("[", "\\[").replace("]", "\\]")
    return f"- [{safe_title}](./{html_name}) ({long_date(post_date)})"


def readme_with_entry(readme_text: str, entry: str, post_date) -> str:
    """Return README text with `entry` added to the '## Posts' list, kept in date
    order (after existing entries with the same or an earlier date)."""
    lines = readme_text.split("\n")
    try:
        head = next(i for i, l in enumerate(lines) if l.strip() == "## Posts")
    except StopIteration:
        raise ValueError("README.md has no '## Posts' heading; not changing it.")
    last_list = None
    insert_at = None
    i = head + 1
    while i < len(lines):
        line = lines[i]
        m = README_ENTRY_RE.match(line)
        if m:
            last_list = i
            if m.group(1) <= post_date.isoformat():
                insert_at = i + 1
            elif insert_at is None:
                insert_at = i
        elif line.startswith("## ") or line.strip() == "---":
            break
        i += 1
    if insert_at is None:
        insert_at = (last_list + 1) if last_list is not None else head + 1
        # No list items yet: put it after the blank line under the heading if present.
        if last_list is None and insert_at < len(lines) and lines[insert_at].strip() == "":
            insert_at += 1
    lines.insert(insert_at, entry)
    return "\n".join(lines)


def plan_site_post(title: str, commentary: str, affiliate_url: str, post_date=None, site_dir=None):
    """Work out the file name, post text, README line and new README text.
    Returns (plan_dict, problems). Nothing is written."""
    site_dir = site_dir or resolve_site_dir()
    post_date = post_date or local_today()
    filename = f"{post_date.isoformat()}-{slugify(title)}.md"
    path = os.path.join(site_dir, filename)
    readme_path = os.path.join(site_dir, "README.md")
    problems = []
    if os.path.exists(path):
        problems.append(f"{filename} already exists; skipping to avoid overwriting it.")
    post_text = build_site_post(title, commentary, affiliate_url, post_date)
    entry = build_readme_entry(title, filename, post_date)
    new_readme = None
    if not os.path.isfile(readme_path):
        problems.append("README.md not found in the site folder.")
    else:
        with open(readme_path, encoding="utf-8") as fh:
            readme_text = fh.read()
        if f"](./{filename[:-3]}.html)" in readme_text:
            problems.append(f"README.md already lists {filename[:-3]}.html; skipping.")
        try:
            new_readme = readme_with_entry(readme_text, entry, post_date)
        except ValueError as e:
            problems.append(str(e))
    plan = {"filename": filename, "path": path, "readme_path": readme_path,
            "post_text": post_text, "entry": entry, "new_readme": new_readme,
            "site_dir": site_dir}
    return plan, problems


def _atomic_write(path: str, text: str) -> None:
    tmp = path + ".tmp-bot"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def write_site_post(plan: dict) -> None:
    """Live only: create the new post file (never overwrites) and update README.md."""
    if os.path.exists(plan["path"]):
        raise FileExistsError(plan["path"])
    with open(plan["path"], "x", encoding="utf-8", newline="\n") as fh:
        fh.write(plan["post_text"])
    _atomic_write(plan["readme_path"], plan["new_readme"])


def keepa_status() -> None:
    # Optional Keepa hook: NOT implemented. The bot never calls Keepa; it only
    # works from the local SQLite queue. Kept here as a placeholder.
    if os.getenv("KEEPA_API_KEY"):
        print("Note: KEEPA_API_KEY is set, but Keepa deal discovery is not implemented; using the local queue.")


MARK_POSTED_SQL = """
                UPDATE product_queue
                SET status = 'posted',
                    last_posted_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """


def run_once(use_jitter: bool = False, live: bool = False, mark: bool = False):
    global PARTNER_TAG

    if use_jitter:
        # FIX (5): spec says random 5-15 minute delay (her code used 1-10).
        delay = random.randint(5 * 60, 15 * 60)
        print(f"Jitter: waiting {delay // 60} min {delay % 60} s before running.")
        time.sleep(delay)

    keepa_status()

    if live:
        # v2: live only needs AMAZON_PARTNER_TAG. Committing/pushing is done by the
        # GitHub Actions workflow (BOT_COMMIT_TOKEN if set, else the built-in GITHUB_TOKEN).
        if not PARTNER_TAG:
            print("LIVE mode refused: missing AMAZON_PARTNER_TAG. Nothing was written.")
            return 2
        print("MODE: LIVE (will write a new post file for the site and update README.md)")
    else:
        print("MODE: DRY RUN (nothing is written, committed, or pushed)")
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

        plan, plan_problems = plan_site_post(safe_title, safe_commentary, affiliate_url)
        site_post = plan["post_text"]

        # Compliance gate on the exact Markdown that would go on the site.
        problems = validate(site_post, affiliate_url, safe_commentary)
        if problems:
            print(f"Compliance check FAILED for item ID {row_id}. Not posted, not marked.")
            for p in problems:
                print("  - " + mask_secrets(p))
            return 3

        print(f"----- NEW POST FILE: {plan['filename']} -----")
        print(site_post, end="")
        print("----- README.md LINE TO ADD -----")
        print(plan["entry"])
        print("---------------------------------")

        if plan_problems:
            # Exit 0 on purpose: a skipped duplicate is not an error, and a failed
            # workflow run would also stop the YouTube Shorts workflow that runs after it.
            print(f"Skipped item ID {row_id}: nothing written, not marked, README unchanged.")
            for p in plan_problems:
                print("  - " + p)
            return 0

        if not live:
            print(f"Dry run: would create {plan['filename']} and add the line above to README.md. "
                  "Nothing was written.")
            if mark:
                conn.execute(MARK_POSTED_SQL, (row_id,))
                conn.commit()
                print(f"--mark: item ID {row_id} marked posted (dry run test of cooldown only).")
            else:
                print(f"Item ID {row_id} left unchanged (dry runs don't mark items posted).")
            return 0

        try:
            write_site_post(plan)
        except (OSError, FileExistsError) as e:
            print(f"Could not write the site post ({e.__class__.__name__}: {e}); item ID {row_id} left unchanged.")
            return 4

        conn.execute(MARK_POSTED_SQL, (row_id,))
        conn.commit()
        print(f"Wrote {plan['filename']} and updated README.md for item ID {row_id}: {safe_title}")
        print("The GitHub Actions workflow commits and pushes these files to main.")
        return 0
    finally:
        conn.close()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Amazon Associates compliance bot (dry run by default).")
    parser.add_argument("--live", action="store_true",
                        help="Write the new post Markdown file and update README.md. Requires AMAZON_PARTNER_TAG.")
    parser.add_argument("--jitter", action="store_true",
                        help="Sleep a random 5-15 minutes before running.")
    parser.add_argument("--mark", action="store_true",
                        help="Dry run only: mark the chosen item posted, to test the cooldown.")
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = parse_args()
    # FIX (1): dry run is the default; her version posted live on every run.
    sys.exit(run_once(use_jitter=args.jitter, live=args.live, mark=args.mark and not args.live))
