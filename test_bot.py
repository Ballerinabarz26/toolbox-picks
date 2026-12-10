#!/usr/bin/env python3
"""Offline tests for bot.py. No network: urlopen is patched to fail if called."""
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


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "amazon_bot.db")
        self.patches = [
            mock.patch.object(init_db, "DB_PATH", self.db),
            mock.patch.object(bot, "DB_PATH", self.db),
            mock.patch.object(bot, "DRY_RUN_LOG", os.path.join(self.tmp.name, "dry.log")),
            mock.patch.object(urllib.request, "urlopen", side_effect=no_network),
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

    def run_bot(self, **kw):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = bot.run_once(**kw)
        return code, buf.getvalue()

    def test_dry_run_does_not_mark(self):
        code, out = self.run_bot()
        self.assertEqual(code, 0)
        self.assertIn("MODE: DRY RUN", out)
        self.assertIn("placeholder tag 'yourtag-20'", out)
        self.assertTrue(all(s == "pending" for _, s, _ in self.rows()))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, "dry.log")))

    def test_dry_run_mark(self):
        self.run_bot(mark=True)
        self.assertEqual(self.rows()[0][1], "posted")

    def test_live_refused_without_creds(self):
        with mock.patch.object(bot, "BOT_TOKEN", None), mock.patch.object(bot, "CHANNEL_ID", None):
            code, out = self.run_bot(live=True)
        self.assertEqual(code, 2)
        self.assertIn("LIVE mode refused", out)
        self.assertTrue(all(s == "pending" for _, s, _ in self.rows()))

    def test_token_masked(self):
        with mock.patch.object(bot, "BOT_TOKEN", "123:SECRETTOKEN"):
            self.assertNotIn("SECRETTOKEN", bot.mask_secrets("https://api.telegram.org/bot123:SECRETTOKEN/sendMessage"))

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


if __name__ == "__main__":
    unittest.main(verbosity=2)
