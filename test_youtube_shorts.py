"""Tests for youtube_shorts.py. No network: every socket connect is blocked and the
YouTube client / upload are mocks."""
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "toolbox-picks-bot"))

os.environ["AMAZON_PARTNER_TAG"] = "midnight-garage-20"
import bot  # noqa: E402
bot.PARTNER_TAG = "midnight-garage-20"
import youtube_shorts as ys  # noqa: E402

POST_ASIN = """---
title: "Why I Keep a Digital Tire Pressure Gauge"
date: 2026-12-10
---

# Why I Keep a Digital Tire Pressure Gauge

Tire pressure is one of those things most of us ignore until a dashboard light yells at us. Your tires lose about 1 PSI for every 10°F drop in temperature, so a cold morning can leave you running low.

Underinflated tires wear unevenly, hurt your gas mileage, and make braking less predictable. This one costs $19.99 at the moment, which is a deal.

A readable screen beats squinting at a pencil gauge in the dark, and checking all four tires takes under two minutes. Check once a month and before any long drive, always when the tires are cold.

If you don't own one yet, this is the kind I'd look at:

[Heavy-Duty Digital Tire Pressure Gauge on Amazon](https://www.amazon.com/dp/B09V3KXJPB?tag=[YOUR_TAG])

---

As an Amazon Associate I earn from qualifying purchases.

#ad
"""


def no_network(*a, **k):
    raise AssertionError("Network access attempted during tests!")


class Base(unittest.TestCase):
    def setUp(self):
        self._p = mock.patch.object(socket.socket, "connect", no_network)
        self._p.start()
        self.addCleanup(self._p.stop)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = os.path.join(self.tmp, "q.db")
        conn = sqlite3.connect(self.db)
        conn.execute("""CREATE TABLE product_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, asin TEXT UNIQUE,
            search_query TEXT, product_name TEXT NOT NULL, commentary TEXT NOT NULL,
            status TEXT DEFAULT 'pending', last_posted_at DATETIME)""")
        conn.execute("INSERT INTO product_queue (asin,search_query,product_name,commentary) VALUES (?,?,?,?)",
                     ("B09V3KXJPB", None, "Heavy-Duty Digital Tire Pressure Gauge",
                      "Keeping tire PSI dialed in saves tread life and fuel economy—this backlit gauge reads clearly at night."))
        conn.execute("INSERT INTO product_queue (asin,search_query,product_name,commentary) VALUES (?,?,?,?)",
                     (None, "car phone mount", "[EXAMPLE] Car Phone Mount",
                      "Keeps your phone in view for navigation without holding it, which is safer and often required by hands-free laws."))
        conn.commit()
        conn.close()
        with open(os.path.join(self.tmp, "2026-12-10-gauge.md"), "w", encoding="utf-8") as fh:
            fh.write(POST_ASIN)
        self.env = mock.patch.dict(os.environ, {"DB_PATH": self.db, "AMAZON_PARTNER_TAG": "midnight-garage-20"})
        self.env.start()
        self.addCleanup(self.env.stop)
        for n in ("YOUTUBE_CLIENT_ID", "YOUTUBE_CLIENT_SECRET", "YOUTUBE_REFRESH_TOKEN", "YOUTUBE_API_KEY",
                  "YOUTUBE_CHANNEL_ID", "YOUTUBE_PRIVACY_STATUS", "SHORTS_TTS_COMMAND"):
            os.environ.pop(n, None)
        self.dbp = mock.patch.object(bot, "DB_PATH", self.db)
        self.dbp.start()
        self.addCleanup(self.dbp.stop)

    def rows(self, sql):
        c = sqlite3.connect(self.db)
        try:
            return c.execute(sql).fetchall()
        finally:
            c.close()


class TextTests(Base):
    def test_title_has_shorts_no_price_and_fits(self):
        t = ys.build_title("Heavy-Duty Digital Tire Pressure Gauge Only $19.99 Today")
        self.assertIn("#Shorts", t)
        self.assertNotRegex(t, r"\$\s?\d")
        self.assertLessEqual(len(t), 100)
        self.assertLessEqual(len(ys.build_title("x " * 200)), 100)

    def test_example_tag_removed(self):
        self.assertEqual(ys.clean_text("[EXAMPLE] Car Phone Mount"), "Car Phone Mount")

    def test_key_points_from_post_no_prices_3_to_5(self):
        md = ys.find_post_markdown("B09V3KXJPB", None, self.tmp)
        self.assertIsNotNone(md)
        pts = ys.extract_key_points(md, "x")
        self.assertTrue(3 <= len(pts) <= 5, pts)
        for p in pts:
            self.assertNotRegex(p, r"\$\s?\d")
            self.assertNotIn("[see link]", p)
            self.assertNotIn("amazon.com", p)
            self.assertNotIn("Amazon Associate", p)

    def test_key_points_fall_back_to_commentary(self):
        pts = ys.extract_key_points(None, "Keeps your phone in view for navigation without holding it, which is safer. "
                                          "Most models mount quickly in most cars without any tools needed. "
                                          "Pick one that grips firmly on rough roads and holds large phones.")
        self.assertEqual(len(pts), 3)

    def test_find_post_by_search_query_and_no_match(self):
        with open(os.path.join(self.tmp, "p2.md"), "w") as fh:
            fh.write("Body\n\n[x](https://www.amazon.com/s?k=cordless+impact+wrench+1%2F2+inch&tag=[YOUR_TAG])")
        self.assertIsNotNone(ys.find_post_markdown(None, "cordless+impact+wrench+1%2F2+inch", self.tmp))
        self.assertIsNone(ys.find_post_markdown(None, "car phone mount", self.tmp))

    def test_description_and_compliance_pass(self):
        url = bot.build_affiliate_url("B09V3KXJPB", None)
        pts = ["One point that is long enough to use.", "Two point that is long enough to use.", "Three point is fine as well."]
        desc = ys.build_description("Gauge", pts, url)
        self.assertTrue(desc.startswith("#ad As an Amazon Associate I earn from qualifying purchases."))
        self.assertIn(url, desc)
        self.assertNotRegex(desc, r"\$\s?\d")
        slides = ys.plan_slides("Gauge", pts, ys.readable_link(url))
        texts = [s[1] for s in slides] + [s[3].get("link", "") for s in slides]
        self.assertEqual(ys.compliance_problems(ys.build_title("Gauge"), desc, [t for t in texts if t], url, "c" * 40), [])

    def test_compliance_catches_price_shortener_and_missing_disclosure(self):
        url = bot.build_affiliate_url("B09V3KXJPB", None)
        desc = ys.build_description("Gauge", ["a" * 30] * 3, url) + "\nhttps://bit.ly/x only $5"
        probs = ys.compliance_problems("Gauge $5 #Shorts", desc, ["no disclosure here"], url, "c" * 40)
        joined = " ".join(probs)
        for needle in ("dollar", "shortener", "final slide"):
            self.assertIn(needle, joined)

    def test_readable_link_keeps_full_amazon_url(self):
        self.assertEqual(ys.readable_link("https://www.amazon.com/dp/B0?tag=t-20"), "amazon.com/dp/B0?tag=t-20")

    def test_plan_fits_under_60s(self):
        s = ys.plan_slides("n", ["p"] * 5, "l")
        self.assertLess(sum(x[2] for x in s), 60)

    def test_body_flags(self):
        b = ys.build_video_body("T #Shorts", "d", "private")
        self.assertIs(b["status"]["selfDeclaredMadeForKids"], False)
        self.assertEqual(b["status"]["privacyStatus"], "private")
        self.assertIs(b["paidProductPlacementDetails"]["hasPaidProductPlacement"], True)

    def test_mask_secrets(self):
        with mock.patch.dict(os.environ, {"YOUTUBE_CLIENT_SECRET": "supersecretvalue", "YOUTUBE_REFRESH_TOKEN": "1//0gabcdefghijklmnopqrstuvwxyz"}):
            out = ys.mask_secrets("x supersecretvalue y 1//0gabcdefghijklmnopqrstuvwxyz z ya29.a0AbCdEf-gh")
        self.assertNotIn("supersecretvalue", out)
        self.assertNotIn("1//0g", out)
        self.assertNotIn("ya29", out)
        self.assertEqual(out.count("***MASKED***"), 3)


class QueueTests(Base):
    def test_selection_prefers_recently_posted_then_pending_and_skips_logged(self):
        conn = sqlite3.connect(self.db)
        self.assertEqual(ys.fetch_next_short_item(conn)[0], 1)          # no log table yet: pending by id
        conn.execute("UPDATE product_queue SET status='posted', last_posted_at=CURRENT_TIMESTAMP WHERE id=2")
        self.assertEqual(ys.fetch_next_short_item(conn)[0], 2)          # Telegram just posted #2
        ys.mark_uploaded(conn, 2, "vid", "private")
        self.assertEqual(ys.fetch_next_short_item(conn)[0], 1)
        ys.mark_uploaded(conn, 1, "vid2", "private")
        self.assertIsNone(ys.fetch_next_short_item(conn))
        # Telegram columns untouched by Shorts tracking
        self.assertEqual(conn.execute("SELECT status FROM product_queue WHERE id=1").fetchone()[0], "pending")
        conn.close()


class DryRunTests(Base):
    def test_dry_run_no_render_changes_nothing_and_never_uploads(self):
        with mock.patch.object(ys, "build_youtube_client") as bc, mock.patch.object(ys, "upload_video") as up:
            rc = ys.run_once(live=False, posts_dir=self.tmp, render=False)
        self.assertEqual(rc, 0)
        bc.assert_not_called()
        up.assert_not_called()
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name='youtube_shorts_log'"), [])
        self.assertEqual(self.rows("SELECT status FROM product_queue WHERE id=1"), [("pending",)])

    @unittest.skipUnless(ys.have_ffmpeg(), "ffmpeg not installed")
    def test_dry_run_renders_vertical_short_under_60s(self):
        out = os.path.join(self.tmp, "out")
        self.assertEqual(ys.run_once(live=False, posts_dir=self.tmp, out_dir=out), 0)
        mp4 = os.path.join(out, "short_1.mp4")
        self.assertTrue(os.path.isfile(mp4))
        info = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                               "stream=width,height", "-of", "csv=p=0", mp4], capture_output=True, text=True).stdout.strip()
        self.assertEqual(info, "1080,1920")
        self.assertLess(ys.probe_duration(mp4), 60)


class LiveTests(Base):
    def full_env(self):
        return mock.patch.dict(os.environ, {
            "YOUTUBE_CLIENT_ID": "cid-123456", "YOUTUBE_CLIENT_SECRET": "csecret-123456",
            "YOUTUBE_REFRESH_TOKEN": "1//0grefresh-token-123456789012", "YOUTUBE_CHANNEL_ID": "UCabc"})

    def test_live_refused_without_credentials(self):
        with mock.patch.object(ys, "upload_video") as up:
            self.assertEqual(ys.run_once(live=True, posts_dir=self.tmp), 2)
        up.assert_not_called()

    def test_live_refused_with_api_key_only(self):
        with mock.patch.dict(os.environ, {"YOUTUBE_API_KEY": "AIza" + "x" * 35, "YOUTUBE_CHANNEL_ID": "UCabc"}):
            self.assertEqual(ys.run_once(live=True, posts_dir=self.tmp), 2)

    def test_invalid_privacy(self):
        self.assertEqual(ys.run_once(privacy="everyone", render=False), 2)

    @unittest.skipUnless(ys.have_ffmpeg(), "ffmpeg not installed")
    def test_live_with_mocks_uploads_private_and_marks_only_after_success(self):
        out = os.path.join(self.tmp, "out")
        with self.full_env(), mock.patch.object(ys, "build_youtube_client") as bc, \
                mock.patch.object(ys, "upload_video", return_value="VID123") as up:
            yt = bc.return_value
            yt.channels.return_value.list.return_value.execute.return_value = {"items": [{"id": "UCabc"}]}
            rc = ys.run_once(live=True, posts_dir=self.tmp, out_dir=out)
        self.assertEqual(rc, 0)
        body = up.call_args[0][2]
        self.assertEqual(body["status"]["privacyStatus"], "private")
        self.assertIs(body["status"]["selfDeclaredMadeForKids"], False)
        self.assertIn("#Shorts", body["snippet"]["title"])
        self.assertIn("https://www.amazon.com/dp/B09V3KXJPB?tag=midnight-garage-20", body["snippet"]["description"])
        self.assertIn("As an Amazon Associate I earn from qualifying purchases.", body["snippet"]["description"])
        self.assertEqual(self.rows("SELECT queue_id, video_id, privacy_status FROM youtube_shorts_log"), [(1, "VID123", "private")])
        self.assertEqual(self.rows("SELECT status FROM product_queue WHERE id=1"), [("pending",)])

    @unittest.skipUnless(ys.have_ffmpeg(), "ffmpeg not installed")
    def test_channel_mismatch_refuses_and_failure_leaves_db_unmarked(self):
        out = os.path.join(self.tmp, "out")
        with self.full_env(), mock.patch.object(ys, "build_youtube_client") as bc, \
                mock.patch.object(ys, "upload_video") as up:
            bc.return_value.channels.return_value.list.return_value.execute.return_value = {"items": [{"id": "UCother"}]}
            rc = ys.run_once(live=True, posts_dir=self.tmp, out_dir=out)
        self.assertEqual(rc, 4)
        up.assert_not_called()
        self.assertEqual(self.rows("SELECT name FROM sqlite_master WHERE name='youtube_shorts_log'"), [])  # nothing logged

    def test_upload_video_uses_resumable_insert_with_paid_promotion_part(self):
        yt = mock.MagicMock()
        req = yt.videos.return_value.insert.return_value
        req.next_chunk.return_value = (None, {"id": "ABC"})
        path = os.path.join(self.tmp, "v.mp4")
        with open(path, "wb") as fh:
            fh.write(b"\0" * 1024)
        vid = ys.upload_video(yt, path, ys.build_video_body("T #Shorts", "d", "private"))
        self.assertEqual(vid, "ABC")
        kw = yt.videos.return_value.insert.call_args.kwargs
        self.assertEqual(kw["part"], "snippet,status,paidProductPlacementDetails")
        self.assertTrue(kw["media_body"].resumable())

    def test_resumable_retries_5xx_then_succeeds(self):
        from googleapiclient.errors import HttpError
        resp = mock.Mock(status=503)
        req = mock.Mock()
        req.next_chunk.side_effect = [HttpError(resp, b"x"), (None, {"id": "OK"})]
        self.assertEqual(ys.resumable_upload(req, sleep=lambda s: None)["id"], "OK")

    def test_tts_hook_off_by_default(self):
        self.assertIsNone(ys.optional_tts("hello", self.tmp))


class TokenHelperTests(unittest.TestCase):
    def test_client_config_shape(self):
        import get_youtube_token as g
        cfg = g.build_client_config("id", "sec")
        self.assertEqual(cfg["installed"]["token_uri"], "https://oauth2.googleapis.com/token")
        self.assertIn("https://www.googleapis.com/auth/youtube.upload", g.SCOPES)


if __name__ == "__main__":
    unittest.main()
