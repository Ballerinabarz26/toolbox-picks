#!/usr/bin/env python3
"""YouTube Shorts add-on for the Amazon Associates compliance bot.

Takes one product from the bot's SQLite queue (product_queue), builds a
vertical 1080x1920 Short (title card, 3-5 key-point slides, final slide with
the affiliate link + #ad + Amazon Associate disclosure), and uploads it to
YouTube with the Data API v3 (videos.insert, resumable upload).

SAFE BY DEFAULT
  python3 youtube_shorts.py                 dry run: render a local MP4, print metadata, upload nothing
  python3 youtube_shorts.py --no-render     dry run, metadata only (no ffmpeg needed)
  python3 youtube_shorts.py --live          really upload (needs OAuth credentials, see SHORTS_SETUP.md)

Reuses bot.py helpers (sanitize_no_price_text, build_affiliate_url, validate)
so the Shorts follow exactly the same no-price / disclosure / full-Amazon-URL
rules as the Telegram posts. Tracks its own uploads in the table
youtube_shorts_log, so it never touches Telegram's status / last_posted_at.
"""
from __future__ import annotations

import argparse
import glob
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import random
import urllib.parse
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))

# bot.py lives next to this file in the repo. In the staging folder it sits in
# ../toolbox-picks-bot, so fall back to that (never needed in the real repo).
try:
    import bot  # noqa: E402
except ImportError:  # pragma: no cover - staging convenience only
    sys.path.insert(0, os.path.join(os.path.dirname(HERE), "toolbox-picks-bot"))
    import bot  # noqa: E402

# ---------------------------------------------------------------- constants
WIDTH, HEIGHT, FPS = 1080, 1920, 30
MAX_SECONDS = 59.0                 # we aim well under 60 s (YouTube allows up to 3 min)
TITLE_SECONDS = 3.5
POINT_SECONDS = 6.0
FINAL_SECONDS = 8.0
MIN_POINTS, MAX_POINTS = 3, 5
MAX_POINT_CHARS = 150
MAX_TITLE_CHARS = 100              # YouTube title limit

DISCLOSURE_LINE = "As an Amazon Associate I earn from qualifying purchases."
AD_TAG = "#ad"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",    # videos.insert
    "https://www.googleapis.com/auth/youtube.readonly",  # channels.list(mine=true) channel check
]
TOKEN_URI = "https://oauth2.googleapis.com/token"

_ENV_SECRET_NAMES = ("YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN", "YOUTUBE_API_KEY",
                     "YOUTUBE_CLIENT_ID", "TELEGRAM_BOT_TOKEN")
_extra_secrets: list[str] = []     # access tokens etc. registered at runtime


# --------------------------------------------------------------- env / logs
def env(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def mask_secrets(text) -> str:
    """Replace any secret value (env or registered at runtime) with ***MASKED***."""
    text = str(text)
    for value in [env(n) for n in _ENV_SECRET_NAMES] + _extra_secrets:
        if value and len(value) >= 6:
            text = text.replace(value, "***MASKED***")
    # Generic token shapes, in case something slips through.
    text = re.sub(r"ya29\.[\w\-.]+", "***MASKED***", text)
    text = re.sub(r"1//[\w\-.]{20,}", "***MASKED***", text)
    text = re.sub(r"AIza[\w\-]{20,}", "***MASKED***", text)
    return text


def log(msg) -> None:
    print(mask_secrets(msg))


# ----------------------------------------------------------------- database
def ensure_log_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS youtube_shorts_log (
            queue_id INTEGER PRIMARY KEY,
            video_id TEXT NOT NULL,
            privacy_status TEXT,
            uploaded_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def _log_table_exists(conn) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='youtube_shorts_log'"
    ).fetchone() is not None


def fetch_next_short_item(conn: sqlite3.Connection):
    """Pick the product to turn into a Short.

    Preference: the item the Telegram bot posted most recently that has no Short yet
    (this workflow runs right after the main bot). Otherwise the next pending item by
    id. Items already in youtube_shorts_log are never picked again. Read-only.
    """
    done_filter = ""
    if _log_table_exists(conn):
        done_filter = "AND id NOT IN (SELECT queue_id FROM youtube_shorts_log)"
    cols = "id, asin, search_query, product_name, commentary"
    row = conn.execute(
        f"SELECT {cols} FROM product_queue WHERE status = 'posted' {done_filter} "
        "ORDER BY last_posted_at DESC, id DESC LIMIT 1"
    ).fetchone()
    if row:
        return row
    return conn.execute(
        f"SELECT {cols} FROM product_queue WHERE 1=1 {done_filter} ORDER BY id ASC LIMIT 1"
    ).fetchone()


def mark_uploaded(conn: sqlite3.Connection, queue_id: int, video_id: str, privacy: str) -> None:
    ensure_log_table(conn)
    conn.execute(
        "INSERT OR REPLACE INTO youtube_shorts_log (queue_id, video_id, privacy_status) VALUES (?, ?, ?)",
        (queue_id, video_id, privacy),
    )
    conn.commit()


# --------------------------------------------------------------------- text
def clean_text(text: str) -> str:
    """No prices, no [EXAMPLE] seed tags, no leftover markdown, single spaces."""
    text = bot.sanitize_no_price_text(text or "")
    text = re.sub(r"\[EXAMPLE\]\s*", "", text, flags=re.I)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)      # [label](url) -> label
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_`#>]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


def _split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\"'“])", text)
    return [p.strip() for p in parts if p.strip()]


def _usable_point(s: str) -> bool:
    low = s.lower()
    if "[see link]" in low or bot.DOLLAR_RE.search(s):
        return False
    if "check current price" in low or "amazon associate" in low or low.startswith("#ad"):
        return False
    if re.match(r"(?i)(neither|both|this|these|those|it|it's|they|here|another|also|but|and|so)\b", s):
        return False                      # needs the previous sentence to make sense
    if s.rstrip().endswith(":"):          # lead-in to a link, not a key point
        return False
    return len(s) >= 25


def _shorten(s: str, limit: int = MAX_POINT_CHARS) -> str:
    if len(s) <= limit:
        return s
    cut = s[:limit].rsplit(" ", 1)[0].rstrip(",;:- ")
    return cut + "…"


def find_post_markdown(asin, search_query, posts_dir: str):
    """Return the text of the blog post that links to this product, or None.
    Match: the post contains amazon.com/dp/<ASIN>, or the same ?k= search query."""
    needle_q = None
    if search_query:
        needle_q = bot.encode_search_query(search_query)
    for path in sorted(glob.glob(os.path.join(posts_dir, "*.md"))):
        if os.path.basename(path).lower() == "readme.md":
            continue
        try:
            with open(path, encoding="utf-8") as fh:
                body = fh.read()
        except OSError:
            continue
        if asin and re.search(r"amazon\.com/dp/" + re.escape(asin.strip()) + r"\b", body):
            return body
        if needle_q and ("k=" + needle_q) in body:
            return body
    return None


def markdown_body_paragraphs(md: str) -> list[str]:
    md = re.sub(r"\A---.*?---\s*", "", md, flags=re.S)          # front matter
    paras = []
    for block in re.split(r"\n\s*\n", md):
        block = block.strip()
        if not block or block.startswith("#") or block.startswith("---"):
            continue
        if block.startswith("[") and "](" in block and len(block) < 200:   # the CTA link line
            continue
        paras.append(block)
    return paras


def extract_key_points(post_md, commentary: str) -> list[str]:
    """3-5 short, price-free key points: from the matching blog post if any,
    else from the queue row's commentary."""
    candidates: list[str] = []
    if post_md:
        for para in markdown_body_paragraphs(post_md):
            candidates += _split_sentences(clean_text(para))
    points = [s for s in candidates if _usable_point(s)]
    if len(points) < MIN_POINTS:                      # fall back to / top up with commentary
        for s in _split_sentences(clean_text(commentary)):
            if _usable_point(s) and s not in points:
                points.append(s)
    if len(points) < MIN_POINTS:                      # short commentary: split only at clean breaks (; : —), never mid-clause
        clauses = []
        for s in points:
            frags = [f.strip(" ,;:-—–") for f in re.split(r";\s+|:\s+|\s*[—–]\s*", s)]
            merged = []
            for f in frags:
                if not f:
                    continue
                if merged and len(f) < 25:
                    merged[-1] += ", " + f
                else:
                    merged.append(f)
            clauses += [m[0].upper() + m[1:] for m in merged]
        if len(clauses) > len(points):
            points = clauses
    if len(points) > MAX_POINTS:
        # keep the first sentence, then spread the rest evenly through the post
        step = (len(points) - 1) / (MAX_POINTS - 1)
        points = [points[round(i * step)] for i in range(MAX_POINTS)]
    return [_shorten(p) for p in points]


def build_title(product_name: str) -> str:
    name = clean_text(product_name)
    suffix = " #Shorts"
    room = MAX_TITLE_CHARS - len(suffix)
    if len(name) > room:
        name = name[: room - 1].rsplit(" ", 1)[0] + "…"
    return name + suffix


def readable_link(url: str) -> str:
    """Full, un-shortened Amazon URL minus the scheme/www, for the on-screen final slide
    (viewers can't tap video text; the clickable link is in the description)."""
    return re.sub(r"^https?://(www\.)?", "", url)


def build_description(display_name: str, points: list[str], url: str) -> str:
    # FTC / Amazon: disclosure goes first so it shows before "...more".
    lines = [
        f"{AD_TAG} {DISCLOSURE_LINE}",
        "",
        display_name,
        "",
    ]
    lines += [f"• {p}" for p in points]
    lines += [
        "",
        bot.build_price_block(live_api_price=None),   # "Check current price and availability on Amazon:"
        url,
        "",
        f"{AD_TAG} #CommissionsEarned #Shorts",
    ]
    return "\n".join(lines)


def compliance_problems(title: str, description: str, slide_texts: list[str], url: str,
                        commentary: str) -> list[str]:
    """bot.validate() on the description + extra checks on title and on-screen text."""
    problems = bot.validate(description, url, clean_text(commentary))
    for label, text in [("title", title)] + [(f"slide {i + 1}", t) for i, t in enumerate(slide_texts)]:
        if bot.DOLLAR_RE.search(text):
            problems.append(f"{label} contains a dollar amount.")
        for domain in bot.SHORTENER_DOMAINS:
            if re.search(r"(?<![\w.-])" + re.escape(domain) + r"(?![\w-])", text.lower()):
                problems.append(f"{label} contains a link shortener ({domain}).")
    if len(title) > MAX_TITLE_CHARS:
        problems.append("Title is longer than 100 characters.")
    if "#shorts" not in title.lower():
        problems.append("Title is missing #Shorts.")
    if DISCLOSURE_LINE not in description:
        problems.append("Description is missing the Amazon Associate disclosure line.")
    if not any(DISCLOSURE_LINE in t for t in slide_texts) or not any(AD_TAG in t for t in slide_texts):
        problems.append("On-screen final slide is missing #ad or the Associate disclosure (FTC wants it in the video).")
    return problems


# ------------------------------------------------------------------- slides
def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    names = (["DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "Arial Bold.ttf"] if bold
             else ["DejaVuSans.ttf", "LiberationSans-Regular.ttf", "Arial.ttf"])
    dirs = ["", "/usr/share/fonts/truetype/dejavu/", "/usr/share/fonts/dejavu/",
            "/usr/share/fonts/truetype/liberation/", "/Library/Fonts/", "C:/Windows/Fonts/"]
    for d in dirs:
        for n in names:
            try:
                return ImageFont.truetype(d + n, size)
            except OSError:
                continue
    return ImageFont.load_default(size)   # Pillow >= 10.1


def _wrap(draw, text: str, font, max_width: int) -> list[str]:
    lines, cur = [], ""
    for word in text.split():
        trial = (cur + " " + word).strip()
        if draw.textlength(trial, font=font) <= max_width or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = word
        # break very long unspaced tokens (URLs)
        while draw.textlength(cur, font=font) > max_width and len(cur) > 1:
            k = len(cur)
            while k > 1 and draw.textlength(cur[:k], font=font) > max_width:
                k -= 1
            lines.append(cur[:k])
            cur = cur[k:]
    if cur:
        lines.append(cur)
    return lines


PALETTES = [((18, 32, 64), (46, 92, 160)), ((20, 54, 50), (36, 120, 108)),
            ((52, 28, 64), (116, 62, 140)), ((60, 36, 20), (150, 84, 40)),
            ((22, 22, 30), (70, 70, 96))]


def _gradient(idx: int):
    from PIL import Image, ImageDraw
    top, bot_c = PALETTES[idx % len(PALETTES)]
    img = Image.new("RGB", (WIDTH, HEIGHT), top)
    d = ImageDraw.Draw(img)
    for y in range(HEIGHT):
        t = y / (HEIGHT - 1)
        d.line([(0, y), (WIDTH, y)], fill=tuple(int(top[i] + (bot_c[i] - top[i]) * t) for i in range(3)))
    return img


def _ad_badge(draw):
    """Persistent '#ad' badge in the upper-left safe area of EVERY slide."""
    f = _font(46, bold=True)
    draw.rounded_rectangle([60, 120, 60 + 150, 120 + 80], radius=18, fill=(255, 214, 10))
    draw.text((60 + 75, 120 + 40), AD_TAG, font=f, fill=(20, 20, 20), anchor="mm")


def _centered_block(draw, lines, font, y, fill=(255, 255, 255), gap=18):
    for line in lines:
        draw.text((WIDTH // 2, y), line, font=font, fill=fill, anchor="mt")
        y += font.size + gap
    return y


def render_slide(kind: str, idx: int, text: str, out_path: str, *, subtitle: str = "",
                 link: str = "", step: str = "") -> str:
    from PIL import ImageDraw
    img = _gradient(idx)
    d = ImageDraw.Draw(img)
    _ad_badge(d)
    margin = 90
    maxw = WIDTH - 2 * margin
    if kind == "title":
        fnt = _font(96, bold=True)
        lines = _wrap(d, text, fnt, maxw)
        h = len(lines) * (fnt.size + 18)
        y = (HEIGHT - h) // 2 - 80
        _centered_block(d, lines, fnt, y)
        sub = _font(46)
        _centered_block(d, _wrap(d, subtitle, sub, maxw), sub, y + h + 40, fill=(215, 225, 245))
    elif kind == "point":
        if step:
            d.text((WIDTH // 2, 330), step, font=_font(44, bold=True), fill=(255, 214, 10), anchor="mt")
        size = 74 if len(text) < 90 else 62
        fnt = _font(size, bold=True)
        lines = _wrap(d, text, fnt, maxw)
        h = len(lines) * (size + 18)
        _centered_block(d, lines, fnt, (HEIGHT - h) // 2)
    else:  # final
        fh = _font(64, bold=True)
        y = _centered_block(d, _wrap(d, "Want to see it? Link in the description", fh, maxw), fh, 520)
        fl = _font(44, bold=True)
        y += 40
        box_lines = []
        for part in re.sub(r"([?&])(tag=)", r"\n\1\2", link).split("\n"):   # break before ?tag= / &tag=
            box_lines += _wrap(d, part, fl, maxw - 80)
        box_h = len(box_lines) * (fl.size + 14) + 60
        d.rounded_rectangle([margin, y, WIDTH - margin, y + box_h], radius=28, fill=(255, 255, 255))
        yy = y + 30
        for line in box_lines:
            d.text((WIDTH // 2, yy), line, font=fl, fill=(20, 40, 90), anchor="mt")
            yy += fl.size + 14
        y = y + box_h + 60
        fa = _font(110, bold=True)
        d.text((WIDTH // 2, y), AD_TAG, font=fa, fill=(255, 214, 10), anchor="mt")
        y += 160
        fd = _font(48)
        _centered_block(d, _wrap(d, DISCLOSURE_LINE, fd, maxw), fd, y, fill=(255, 255, 255))
    img.save(out_path, "PNG")
    return out_path


def plan_slides(display_name: str, points: list[str], link: str):
    """Returns [(kind, text, seconds, kwargs)] for the whole Short."""
    slides = [("title", display_name, TITLE_SECONDS, {"subtitle": "Quick take  •  #ad"})]
    for i, p in enumerate(points, 1):
        slides.append(("point", p, POINT_SECONDS, {"step": f"{i} of {len(points)}"}))
    slides.append(("final", f"{AD_TAG} {DISCLOSURE_LINE}", FINAL_SECONDS, {"link": link}))
    total = sum(s[2] for s in slides)
    if total > MAX_SECONDS:                       # shrink point slides to fit
        extra = total - MAX_SECONDS
        per = extra / max(1, len(points))
        slides = [(k, t, (s - per if k == "point" else s), kw) for k, t, s, kw in slides]
    return slides


# --------------------------------------------------------------- ffmpeg/TTS
def have_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def probe_duration(path: str) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, check=True).stdout.strip()
    return float(out)


def optional_tts(narration: str, workdir: str):
    """OPTIONAL voice-over hook. Off unless SHORTS_TTS_COMMAND is set. The command is a
    template run WITHOUT a shell, with {text_file} and {out_wav} replaced, e.g.:
        SHORTS_TTS_COMMAND='espeak-ng -f {text_file} -w {out_wav}'
    Returns the audio path or None. If the voice is synthetic, consider YouTube's altered/
    synthetic content setting (see SHORTS_SETUP.md)."""
    template = env("SHORTS_TTS_COMMAND")
    if not template:
        return None
    text_file = os.path.join(workdir, "narration.txt")
    out_wav = os.path.join(workdir, "narration.wav")
    with open(text_file, "w", encoding="utf-8") as fh:
        fh.write(narration)
    cmd = [a.replace("{text_file}", text_file).replace("{out_wav}", out_wav) for a in shlex.split(template)]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as e:
        log(f"TTS command failed ({e}); continuing silent.")
        return None
    return out_wav if os.path.isfile(out_wav) else None


def render_video(slides, out_mp4: str, audio_path=None) -> float:
    """slides: [(kind, text, seconds, kwargs)] -> 1080x1920 H.264 MP4. Returns duration."""
    if not have_ffmpeg():
        raise RuntimeError("ffmpeg/ffprobe not found on PATH.")
    with tempfile.TemporaryDirectory() as tmp:
        cmd = ["ffmpeg", "-y", "-loglevel", "error"]
        filters = []
        for i, (kind, text, secs, kw) in enumerate(slides):
            png = render_slide(kind, i, text, os.path.join(tmp, f"s{i}.png"), **kw)
            cmd += ["-loop", "1", "-framerate", str(FPS), "-t", f"{secs:.3f}", "-i", png]
            filters.append(f"[{i}:v]scale={WIDTH}:{HEIGHT},setsar=1,fps={FPS},format=yuv420p,"
                           f"fade=t=in:st=0:d=0.25[v{i}]")
        n = len(slides)
        concat_in = "".join(f"[v{i}]" for i in range(n))
        fc = ";".join(filters) + f";{concat_in}concat=n={n}:v=1:a=0[outv]"
        cmd += ["-filter_complex", fc, "-map", "[outv]"]
        if audio_path:
            cmd += ["-i", audio_path, "-map", f"{n}:a", "-c:a", "aac", "-b:a", "128k", "-shortest"]
        else:
            cmd += ["-an"]
        cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", out_mp4]
        subprocess.run(cmd, check=True, capture_output=True)
    dur = probe_duration(out_mp4)
    if dur >= 60:
        raise RuntimeError(f"Rendered video is {dur:.1f}s; must stay under 60s.")
    return dur


# ------------------------------------------------------------------ YouTube
def build_video_body(title: str, description: str, privacy: str, tags=None, category: str = "22") -> dict:
    """videos.insert request body. selfDeclaredMadeForKids=false (not child-directed);
    hasPaidProductPlacement=true turns on YouTube's 'paid promotion' label (affiliate links)."""
    return {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags or ["Shorts", "ad", "Amazon"],
            "categoryId": category,
        },
        "status": {
            "privacyStatus": privacy,
            "selfDeclaredMadeForKids": False,
        },
        "paidProductPlacementDetails": {"hasPaidProductPlacement": True},
    }


def missing_live_credentials() -> list[str]:
    need = ["YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN", "AMAZON_PARTNER_TAG"]
    return [n for n in need if not (env(n) or (n == "AMAZON_PARTNER_TAG" and env("TELEGRAM_PARTNER_TAG")))]


def build_youtube_client():
    """OAuth 2.0 user credentials from a refresh token. API keys and service accounts
    cannot upload to a YouTube channel."""
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    creds = Credentials(
        token=None, refresh_token=env("YOUTUBE_REFRESH_TOKEN"), token_uri=TOKEN_URI,
        client_id=env("YOUTUBE_CLIENT_ID"), client_secret=env("YOUTUBE_CLIENT_SECRET"), scopes=SCOPES)
    creds.refresh(Request())
    if creds.token:
        _extra_secrets.append(creds.token)
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def api_key_channel_check():
    """Optional read-only sanity check with YOUTUBE_API_KEY (public data only)."""
    key, cid = env("YOUTUBE_API_KEY"), env("YOUTUBE_CHANNEL_ID")
    if not key or not cid:
        return None
    from googleapiclient.discovery import build
    yt = build("youtube", "v3", developerKey=key, cache_discovery=False)
    resp = yt.channels().list(part="id", id=cid).execute()
    return bool(resp.get("items"))


def verify_channel(youtube) -> None:
    """Refuse to upload if the authorized account's channel is not YOUTUBE_CHANNEL_ID."""
    expected = env("YOUTUBE_CHANNEL_ID")
    if not expected:
        log("YOUTUBE_CHANNEL_ID not set: skipping channel match check.")
        return
    resp = youtube.channels().list(part="id", mine=True).execute()
    ids = [i.get("id") for i in resp.get("items", [])]
    if expected not in ids:
        raise PermissionError(
            f"Authorized YouTube channel {ids or '(none)'} does not match YOUTUBE_CHANNEL_ID. Nothing uploaded.")


RETRIABLE_STATUS = (500, 502, 503, 504)


def resumable_upload(request, max_retries: int = 8, sleep=time.sleep) -> dict:
    """Run a resumable videos.insert request with exponential backoff (Google's sample pattern)."""
    from googleapiclient.errors import HttpError
    response, retry = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log(f"Uploaded {int(status.progress() * 100)}%")
        except HttpError as e:
            if getattr(e.resp, "status", None) in RETRIABLE_STATUS and retry < max_retries:
                retry += 1
                sleep(random.random() * (2 ** retry))
                continue
            raise
        except (OSError, ConnectionError) as e:
            if retry >= max_retries:
                raise
            retry += 1
            log(f"Retriable network error: {e}")
            sleep(random.random() * (2 ** retry))
    if "id" not in response:
        raise RuntimeError(f"Upload finished without a video id: {response}")
    return response


def upload_video(youtube, video_path: str, body: dict) -> str:
    from googleapiclient.http import MediaFileUpload
    media = MediaFileUpload(video_path, mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(
        part="snippet,status,paidProductPlacementDetails", body=body, media_body=media,
        notifySubscribers=False)
    return resumable_upload(request)["id"]


# --------------------------------------------------------------------- main
def run_once(live: bool = False, privacy: str = None, posts_dir: str = None,
             out_dir: str = None, render: bool = True) -> int:
    privacy = (privacy or env("YOUTUBE_PRIVACY_STATUS", "private")).lower()
    if privacy not in ("private", "unlisted", "public"):
        log(f"Invalid privacy status '{privacy}' (use private, unlisted or public).")
        return 2
    posts_dir = posts_dir or HERE
    out_dir = out_dir or os.path.join(HERE, "shorts_out")

    if live:
        missing = missing_live_credentials()
        if missing:
            log("LIVE mode refused: missing " + ", ".join(missing) + ". Nothing was uploaded. "
                "(An API key alone cannot upload; see SHORTS_SETUP.md.)")
            return 2
        if not have_ffmpeg():
            log("LIVE mode refused: ffmpeg/ffprobe not found.")
            return 2
        log(f"MODE: LIVE (will upload to YouTube as '{privacy}')")
    else:
        log("MODE: DRY RUN (nothing is uploaded to YouTube; database is not changed)")
        if not bot.PARTNER_TAG:
            bot.PARTNER_TAG = bot.PLACEHOLDER_TAG
            log(f"AMAZON_PARTNER_TAG is not set; using placeholder '{bot.PLACEHOLDER_TAG}' for this dry run.")
    if live and not bot.PARTNER_TAG:
        bot.PARTNER_TAG = env("AMAZON_PARTNER_TAG") or env("TELEGRAM_PARTNER_TAG")

    db = bot.resolve_db_path()
    if not os.path.isfile(db):
        log(f"Database not found at {db}. Run: python3 init_db.py")
        return 1
    conn = sqlite3.connect(db)
    try:
        row = fetch_next_short_item(conn)
        if not row:
            log("No product left without a YouTube Short.")
            return 0
        row_id, asin, search_query, product_name, commentary = row

        url = bot.build_affiliate_url(asin, search_query)
        display_name = clean_text(product_name)
        post_md = find_post_markdown(asin, search_query, posts_dir)
        points = extract_key_points(post_md, commentary)
        log(f"Item {row_id}: {display_name} | blog post match: {'yes' if post_md else 'no (using queue commentary)'}")
        if len(points) < MIN_POINTS:
            log(f"Warning: only {len(points)} usable key point(s) (target {MIN_POINTS}-{MAX_POINTS}).")
        if not points:
            log("No usable key points; not building a Short.")
            return 3

        title = build_title(product_name)
        description = build_description(display_name, points, url)
        slides = plan_slides(display_name, points, readable_link(url))
        slide_texts = [s[1] for s in slides] + [s[3].get("link", "") for s in slides] + [s[3].get("subtitle", "") for s in slides]
        slide_texts = [t for t in slide_texts if t]
        problems = compliance_problems(title, description, slide_texts, url, commentary)
        if problems:
            log(f"Compliance check FAILED for item {row_id}. Nothing rendered or uploaded.")
            for p in problems:
                log("  - " + p)
            return 3

        log("----- YOUTUBE METADATA -----")
        log(f"Title: {title}\nPrivacy: {privacy}\nMade for kids: False | Paid promotion: True\n\n{description}")
        log("----------------------------")

        video_path = None
        if render or live:
            os.makedirs(out_dir, exist_ok=True)
            video_path = os.path.join(out_dir, f"short_{row_id}.mp4")
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    audio = optional_tts(" ".join([display_name] + points), tmp)
                    dur = render_video(slides, video_path, audio)
            except (RuntimeError, subprocess.CalledProcessError, OSError) as e:
                log(f"Render failed: {e}")
                return 5
            log(f"Rendered {video_path} ({dur:.1f}s, {WIDTH}x{HEIGHT})")

        if not live:
            log("Dry run complete. Nothing uploaded; database unchanged.")
            return 0

        try:
            check = api_key_channel_check()
            if check is False:
                log("Warning: YOUTUBE_API_KEY read check could not find YOUTUBE_CHANNEL_ID (non-fatal).")
            youtube = build_youtube_client()
            verify_channel(youtube)
            body = build_video_body(title, description, privacy)
            video_id = upload_video(youtube, video_path, body)
        except Exception as e:  # noqa: BLE001 - report masked, leave DB unchanged
            log(f"Upload failed: {type(e).__name__}: {e}. Item {row_id} left unmarked.")
            return 4
        mark_uploaded(conn, row_id, video_id, privacy)
        log(f"Uploaded item {row_id} as video {video_id} ({privacy}). https://youtube.com/shorts/{video_id}")
        return 0
    finally:
        conn.close()


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Build and upload a YouTube Short for the next queued product (dry run by default).")
    p.add_argument("--live", action="store_true", help="Actually upload to YouTube (needs OAuth credentials).")
    p.add_argument("--privacy", choices=["private", "unlisted", "public"], help="Overrides YOUTUBE_PRIVACY_STATUS (default private).")
    p.add_argument("--posts-dir", help="Folder with the blog post .md files (default: next to this script).")
    p.add_argument("--out-dir", help="Where to write the rendered MP4 (default ./shorts_out).")
    p.add_argument("--no-render", action="store_true", help="Dry run only: skip rendering (metadata check only).")
    return p.parse_args(argv)


if __name__ == "__main__":
    a = parse_args()
    sys.exit(run_once(live=a.live, privacy=a.privacy, posts_dir=a.posts_dir, out_dir=a.out_dir,
                      render=not a.no_render))
