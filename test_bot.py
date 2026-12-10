#!/usr/bin/env python3
"""Offline tests for bot.py (v2: publishes Markdown posts to the GitHub Pages site).
No network: urlopen and socket connects are patched to fail if called."""
import datetime
import io
import os
import sqlite3
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stdout
from unittest import mock

import bot
import init_db

GOOD_URL = "https://www.amazon.com/s?k=cordless+impact+wrench&tag=yourtag-20"
COMMENTARY = "Breaking loose rusted lug nuts by hand wastes time, so compare cordless options."


def post(url=GOOD_URL, commentary=COMMENTARY, footer="#ad #CommissionsEarned", extra=""):
    return f"Title\n\n{commentary}\n\nCheck current price and availability on Amazon:\n{url}{extra}\n\n{footer}"


def no_network(*a, **k):
    raise AssertionError("Network call attempted during tests!")


class ValidateTests(unittest.TestCase):
    def test_good_post_passes(self):
        self.assertEqual(bot.validate(post(), GOOD_URL, COMMENTARY), [])

    def test_rejects_dollar_price(self):
        msg = post(commentary=COMMENTARY + " Only $29 today.")
        probs = bot.validate(msg, GOOD_URL, COMMENTARY)
        self.assertTrue(any("dollar" in p for p in probs), probs)

    def test_rejects_dollar_with_space(self):
        probs = bot.validate(post(extra="\n$ 15"), GOOD_URL, COMMENTARY)
        self.assertTrue(any("dollar" in p for p in probs), probs)

    def test_rejects_bitly(self):
        probs = bot.validate(post(extra="\nhttps://bit.ly/abc"), GOOD_URL, COMMENTARY)
        self.assertTrue(any("shortener" in p for p in probs), probs)

    def test_rejects_other_shorteners(self):
        for d in ("amzn.to", "tinyurl.com", "t.co", "goo.gl", "ow.ly"):
            probs = bot.validate(post(extra=f"\nhttps://{d}/x"), GOOD_URL, COMMENTARY)
            self.assertTrue(any("shortener" in p for p in probs), (d, probs))

    def test_rejects_missing_disclosure(self):
        probs = bot.validate(post(footer=""), GOOD_URL, COMMENTARY)
        self.assertTrue(any("disclosure" in p for p in probs), probs)

    def test_rejects_url_without_tag(self):
        url = "https://www.amazon.com/s?k=cordless+impact+wrench"
        probs = bot.validate(post(url=url), url, COMMENTARY)
        self.assertTrue(any("tag=" in p for p in probs), probs)

    def test_rejects_non_amazon_url(self):
        url = "https://example.com/dp/B000?tag=yourtag-20"
        probs = bot.validate(post(url=url), url, COMMENTARY)
        self.assertTrue(any("https://www.amazon.com/" in p for p in probs), probs)

    def test_rejects_short_commentary(self):
        probs = bot.validate(post(commentary="Nice."), GOOD_URL, "Nice.")
        self.assertTrue(any("Commentary" in p for p in probs), probs)
        probs = bot.validate(post(commentary=""), GOOD_URL, "")
        self.assertTrue(any("Commentary" in p for p in probs), probs)


class UrlTests(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(bot, "PARTNER_TAG", "yourtag-20")
        self.p.start()

    def tearDown(self):
        self.p.stop()

    def test_already_encoded_query_not_double_encoded(self):
        url = bot.build_affiliate_url(None, "cordless+impact+wrench+1%2F2+inch")
        self.assertEqual(url, "https://www.amazon.com/s?k=cordless+impact+wrench+1%2F2+inch&tag=yourtag-20")

    def test_plain_query_encodes_same(self):
        url = bot.build_affiliate_url(None, "cordless impact wrench 1/2 inch")
        self.assertEqual(url, "https://www.amazon.com/s?k=cordless+impact+wrench+1%2F2+inch&tag=yourtag-20")

    def test_asin_url(self):
        self.assertEqual(bot.build_affiliate_url("B09V3KXJPB", None),
                         "https://www.amazon.com/dp/B09V3KXJPB?tag=yourtag-20")

    def test_neither_raises(self):
        with self.assertRaises(ValueError):
            bot.build_affiliate_url(None, None)


class SanitizeTests(unittest.TestCase):
    def test_price_removed(self):
        self.assertNotRegex(bot.sanitize_no_price_text("Only $29.99 today"), bot.DOLLAR_RE)

    def test_price_block_no_api(self):
        self.assertEqual(bot.build_price_block(None), "Check current price and availability on Amazon:")


README_SAMPLE = """# Amazon Bot Posts

Public site for Amazon Associates compliance bot posts.

## Posts

- [Why I Keep a Digital Tire Pressure Gauge in My Glovebox](./2026-12-10-tire-pressure-gauge.html) (December 10, 2026)
- [Is the iPad Air M4 Worth It for Everyday Use?](./2026-12-10-ipad-air-m4.html) (December 10, 2026)
- [What a 1/2-Inch Cordless Impact Wrench Is Actually Good For](./2026-12-11-cordless-impact-wrench-half-inch.html) (December 11, 2026)
- [The Short List of Tools Every New Driver Should Own](./2026-12-19-tools-every-new-driver-should-own.html) (December 19, 2026)

---

As an Amazon Associate I earn from qualifying purchases.
"""
D = datetime.date
TAG = "ballerinabarz-20"


class SiteFormatTests(unittest.TestCase):
    def test_slugify(self):
        self.assertEqual(bot.slugify("Heavy-Duty Digital Tire Pressure Gauge"),
                         "heavy-duty-digital-tire-pressure-gauge")
        self.assertEqual(bot.slugify("1/2-Inch Cordless Impact Wrench Picks"),
                         "1-2-inch-cordless-impact-wrench-picks")
        self.assertEqual(bot.slugify("Mechanic's Tool Set: Budget & Quality!"),
                         "mechanic-s-tool-set-budget-and-quality")
        self.assertEqual(bot.slugify("???"), "post")

    def test_post_file_matches_manual_format(self):
        url = f"https://www.amazon.com/dp/B09V3KXJPB?tag={TAG}"
        text = bot.build_site_post("Heavy-Duty Digital Tire Pressure Gauge", COMMENTARY, url, D(2026, 12, 10))
        expected = (
            "---\n"
            'title: "Heavy-Duty Digital Tire Pressure Gauge"\n'
            "date: 2026-12-10\n"
            "---\n"
            "\n"
            "# Heavy-Duty Digital Tire Pressure Gauge\n"
            "\n"
            f"{COMMENTARY}\n"
            "\n"
            f"[Heavy-Duty Digital Tire Pressure Gauge on Amazon]({url})\n"
            "\n"
            "---\n"
            "\n"
            "As an Amazon Associate I earn from qualifying purchases.\n"
            "\n"
            "#ad\n"
        )
        self.assertEqual(text, expected)

    def test_search_link_text_and_title_quoting(self):
        url = f"https://www.amazon.com/s?k=impact&tag={TAG}"
        text = bot.build_site_post('The 1/2" Wrench', COMMENTARY, url, D(2026, 12, 11))
        self.assertIn('title: "The 1/2\\" Wrench"', text)
        self.assertIn(f'[Browse The 1/2" Wrench on Amazon]({url})', text)

    def test_site_post_passes_compliance(self):
        url = f"https://www.amazon.com/dp/B09V3KXJPB?tag={TAG}"
        text = bot.build_site_post("Gauge", COMMENTARY, url, D(2026, 12, 10))
        with mock.patch.object(bot, "PARTNER_TAG", TAG):
            self.assertEqual(bot.validate(text, url, COMMENTARY), [])
        self.assertNotRegex(text, bot.DOLLAR_RE)

    def test_readme_entry_style_and_date_order(self):
        entry = bot.build_readme_entry("Gauge Post", "2026-12-10-gauge-post.md", D(2026, 12, 10))
        self.assertEqual(entry, "- [Gauge Post](./2026-12-10-gauge-post.html) (December 10, 2026)")
        out = bot.readme_with_entry(README_SAMPLE, entry, D(2026, 12, 10)).split("\n")
        i = out.index(entry)
        self.assertIn("ipad-air-m4", out[i - 1])          # after the other Dec 10 posts
        self.assertIn("2026-12-11", out[i + 1])            # before Dec 11
        later = bot.build_readme_entry("Later", "2026-12-25-later.md", D(2026, 12, 25))
        out2 = bot.readme_with_entry(README_SAMPLE, later, D(2026, 12, 25)).split("\n")
        j = out2.index(later)
        self.assertIn("2026-12-19", out2[j - 1])
        self.assertEqual(out2[j + 1], "")

    def test_readme_without_posts_heading_raises(self):
        with self.assertRaises(ValueError):
            bot.readme_with_entry("# Nothing here\n", "- x", D(2026, 12, 10))


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.site = os.path.join(self.tmp.name, "site")
        os.makedirs(self.site)
        self.readme = os.path.join(self.site, "README.md")
        with open(self.readme, "w", encoding="utf-8") as fh:
            fh.write(README_SAMPLE)
        self.db = os.path.join(self.tmp.name, "amazon_bot.db")
        self.patches = [
            mock.patch.object(init_db, "DB_PATH", self.db),
            mock.patch.object(bot, "DB_PATH", self.db),
            mock.patch.object(bot, "SITE_DIR", self.site),
            mock.patch.object(bot, "local_today", return_value=D(2026, 12, 10)),
            mock.patch.object(urllib.request, "urlopen", side_effect=no_network),
            mock.patch("socket.socket.connect", side_effect=no_network),
            mock.patch.object(bot, "PARTNER_TAG", None),
        ]
        for p in self.patches:
            p.start()
        init_db.init_db()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def rows(self):
        c = sqlite3.connect(self.db)
        r = c.execute("select id,status,last_posted_at from product_queue order by id").fetchall()
        c.close()
        return r

    def site_files(self):
        snap = {}
        for name in sorted(os.listdir(self.site)):
            with open(os.path.join(self.site, name), "rb") as fh:
                snap[name] = fh.read()
        return snap

    def run_bot(self, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = bot.run_once(**kw)
        return code, buf.getvalue()

    def test_dry_run_writes_nothing(self):
        before = self.site_files()
        code, out = self.run_bot()
        self.assertEqual(code, 0)
        self.assertIn("MODE: DRY RUN", out)
        self.assertIn("placeholder tag 'yourtag-20'", out)
        self.assertIn("----- NEW POST FILE: 2026-12-10-heavy-duty-digital-tire-pressure-gauge.md -----", out)
        self.assertIn("- [Heavy-Duty Digital Tire Pressure Gauge](./2026-12-10-heavy-duty-digital-tire-pressure-gauge.html)", out)
        self.assertEqual(self.site_files(), before)
        self.assertTrue(all(s == "pending" for _, s, _ in self.rows()))

    def test_dry_run_mark(self):
        before = self.site_files()
        self.run_bot(mark=True)
        self.assertEqual(self.rows()[0][1], "posted")
        self.assertEqual(self.site_files(), before)   # --mark never writes site files

    def test_live_refused_without_partner_tag(self):
        before = self.site_files()
        code, out = self.run_bot(live=True)
        self.assertEqual(code, 2)
        self.assertIn("LIVE mode refused: missing AMAZON_PARTNER_TAG", out)
        self.assertEqual(self.site_files(), before)
        self.assertTrue(all(s == "pending" for _, s, _ in self.rows()))

    def test_live_writes_post_updates_readme_and_marks_db(self):
        with mock.patch.object(bot, "PARTNER_TAG", TAG):
            code, out = self.run_bot(live=True)
        self.assertEqual(code, 0, out)
        post = os.path.join(self.site, "2026-12-10-heavy-duty-digital-tire-pressure-gauge.md")
        self.assertTrue(os.path.isfile(post))
        with open(post, encoding="utf-8") as fh:
            text = fh.read()
        self.assertTrue(text.startswith('---\ntitle: "Heavy-Duty Digital Tire Pressure Gauge"\ndate: 2026-12-10\n---\n'))
        self.assertIn(f"https://www.amazon.com/dp/B09V3KXJPB?tag={TAG}", text)
        self.assertIn("As an Amazon Associate I earn from qualifying purchases.", text)
        self.assertTrue(text.rstrip().endswith("#ad"))
        with open(self.readme, encoding="utf-8") as fh:
            readme = fh.read()
        self.assertIn("- [Heavy-Duty Digital Tire Pressure Gauge]"
                      "(./2026-12-10-heavy-duty-digital-tire-pressure-gauge.html) (December 10, 2026)", readme)
        self.assertEqual(readme.count("(./"), 5)
        row = self.rows()[0]
        self.assertEqual(row[1], "posted")
        self.assertIsNotNone(row[2])
        self.assertFalse(any(n.endswith(".tmp-bot") for n in os.listdir(self.site)))

    def test_live_skips_when_post_file_exists(self):
        existing = os.path.join(self.site, "2026-12-10-heavy-duty-digital-tire-pressure-gauge.md")
        with open(existing, "w", encoding="utf-8") as fh:
            fh.write("existing manual post\n")
        before = self.site_files()
        with mock.patch.object(bot, "PARTNER_TAG", TAG):
            code, out = self.run_bot(live=True)
        self.assertEqual(code, 0)
        self.assertIn("already exists", out)
        self.assertEqual(self.site_files(), before)
        self.assertEqual(self.rows()[0][1], "pending")

    def test_live_skips_when_readme_already_lists_post(self):
        with open(self.readme, "a", encoding="utf-8") as fh:
            fh.write("- [Dup](./2026-12-10-heavy-duty-digital-tire-pressure-gauge.html) (December 10, 2026)\n")
        before = self.site_files()
        with mock.patch.object(bot, "PARTNER_TAG", TAG):
            code, out = self.run_bot(live=True)
        self.assertEqual(code, 0)
        self.assertIn("already lists", out)
        self.assertEqual(self.site_files(), before)

    def test_missing_readme_skips(self):
        os.remove(self.readme)
        with mock.patch.object(bot, "PARTNER_TAG", TAG):
            code, out = self.run_bot(live=True)
        self.assertEqual(code, 0)
        self.assertIn("README.md not found", out)
        self.assertEqual(os.listdir(self.site), [])

    def test_cooldown_skips_recent_and_allows_old(self):
        c = sqlite3.connect(self.db)
        c.execute("UPDATE product_queue SET status='posted', last_posted_at=datetime('now','-2 days')")
        c.commit()
        row = bot.fetch_next_item(c)
        self.assertIsNone(row)
        c.execute("UPDATE product_queue SET last_posted_at=datetime('now','-20 days') WHERE id=4")
        c.commit()
        row = bot.fetch_next_item(c)
        c.close()
        self.assertEqual(row[0], 4)

    def test_cooldown_live_run_with_nothing_eligible_writes_nothing(self):
        c = sqlite3.connect(self.db)
        c.execute("UPDATE product_queue SET status='posted', last_posted_at=datetime('now','-1 days')")
        c.commit()
        c.close()
        before = self.site_files()
        with mock.patch.object(bot, "PARTNER_TAG", TAG):
            code, out = self.run_bot(live=True)
        self.assertEqual(code, 0)
        self.assertIn("No eligible items", out)
        self.assertEqual(self.site_files(), before)

    def test_next_live_run_moves_to_next_item(self):
        with mock.patch.object(bot, "PARTNER_TAG", TAG):
            self.run_bot(live=True)
            code, out = self.run_bot(live=True)
        self.assertEqual(code, 0)
        self.assertIn("2026-12-10-1-2-inch-cordless-impact-wrench-picks.md", out)
        self.assertEqual([s for _, s, _ in self.rows()][:2], ["posted", "posted"])

    def test_no_telegram_left(self):
        for name in ("BOT_TOKEN", "CHANNEL_ID", "post_to_telegram", "DRY_RUN_LOG"):
            self.assertFalse(hasattr(bot, name), name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
