#!/usr/bin/env python3
"""Offline tests for refill_queue.py. No network."""
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import refill_queue

HERE = os.path.dirname(os.path.abspath(__file__))

SCHEMA = """
CREATE TABLE product_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asin TEXT UNIQUE,
    search_query TEXT,
    product_name TEXT NOT NULL,
    commentary TEXT NOT NULL,
    status TEXT DEFAULT 'pending',
    last_posted_at DATETIME
)
"""

LONG = ("This is original commentary about the product that explains what it does, "
        "who it suits, and one honest note, well over one hundred characters long.")


def item(asin, name, category="tools", commentary=LONG):
    return {"asin": asin, "product_name": name, "category": category, "commentary": commentary}


class RefillTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "q.db")
        self.pool = os.path.join(self.tmp, "pool.json")
        conn = sqlite3.connect(self.db)
        conn.execute(SCHEMA)
        conn.commit()
        conn.close()
        self.quiet = lambda *a, **k: None

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_pool(self, products):
        with open(self.pool, "w", encoding="utf-8") as fh:
            json.dump({"products": products}, fh)

    def add_row(self, asin, name, status="pending"):
        conn = sqlite3.connect(self.db)
        conn.execute("INSERT INTO product_queue (asin, product_name, commentary, status) VALUES (?, ?, ?, ?)",
                     (asin, name, LONG, status))
        conn.commit()
        conn.close()

    def rows(self, where="1=1"):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute(f"SELECT asin, product_name, status, commentary FROM product_queue WHERE {where}").fetchall()
        finally:
            conn.close()

    def run_refill(self, **kw):
        return refill_queue.refill(self.db, self.pool, log=self.quiet, **kw)

    def test_refills_when_pending_below_threshold(self):
        self.write_pool([item(f"B00000000{i}", f"Product {i}") for i in range(8)])
        res = self.run_refill()
        self.assertEqual(res["reason"], "refilled")
        self.assertEqual(len(res["added"]), refill_queue.DEFAULT_BATCH)
        pending = self.rows("status = 'pending'")
        self.assertEqual(len(pending), refill_queue.DEFAULT_BATCH)
        for _, _, status, _ in pending:
            self.assertEqual(status, "pending")

    def test_no_refill_at_or_above_threshold(self):
        for i in range(3):
            self.add_row(f"B00000010{i}", f"Existing {i}")
        self.write_pool([item("B000000099", "New Product")])
        res = self.run_refill()
        self.assertEqual(res["reason"], "above threshold")
        self.assertEqual(res["added"], [])
        self.assertEqual(len(self.rows()), 3)

    def test_refills_with_two_pending(self):
        self.add_row("B000000101", "Existing 1")
        self.add_row("B000000102", "Existing 2")
        self.write_pool([item("B000000099", "New Product")])
        res = self.run_refill()
        self.assertEqual(res["added"], ["B000000099"])

    def test_skips_duplicate_asins_including_posted(self):
        self.add_row("B000000001", "Old Name", status="posted")
        self.write_pool([item("B000000001", "Different Name"), item("b000000002", "Fresh")])
        res = self.run_refill()
        self.assertEqual(res["added"], ["B000000002"])
        self.assertEqual(len(self.rows("asin = 'B000000001'")), 1)

    def test_skips_duplicate_product_names(self):
        self.add_row(None, "Same Name", status="posted")
        self.write_pool([item("B000000003", "same name"), item("B000000004", "Other")])
        res = self.run_refill()
        self.assertEqual(res["added"], ["B000000004"])

    def test_skips_duplicates_within_pool(self):
        self.write_pool([item("B000000005", "Twin"), item("B000000005", "Twin again"),
                         item("B000000006", "Twin")])
        res = self.run_refill()
        self.assertEqual(res["added"], ["B000000005"])

    def test_rejects_noncompliant_candidates(self):
        self.write_pool([
            item("BAD", "Bad ASIN"),
            item("B000000007", "Short", commentary="Too short."),
            item("B000000008", "Priced", commentary=LONG + " Only $19 today."),
            item("B000000009", "Rated", commentary=LONG + " It has 4.7 out of 5 stars."),
            item("B000000010", "Reviewed", commentary=LONG + " Based on 12,345 reviews."),
            item("B000000011", "Linked", commentary=LONG + " See https://example.com"),
            item("B000000012", "Good One"),
        ])
        res = self.run_refill()
        self.assertEqual(res["added"], ["B000000012"])

    def test_rotates_categories(self):
        self.write_pool([
            item("B000000020", "Tool A", "tools"), item("B000000021", "Tool B", "tools"),
            item("B000000022", "Kitchen A", "kitchen"), item("B000000023", "Tech A", "tech"),
        ])
        res = self.run_refill(batch=3)
        self.assertEqual(res["added"], ["B000000020", "B000000022", "B000000023"])

    def test_dry_run_writes_nothing(self):
        self.write_pool([item("B000000030", "Dry")])
        res = self.run_refill(dry_run=True)
        self.assertEqual(res["added"], ["B000000030"])
        self.assertEqual(self.rows(), [])

    def test_missing_pool_does_not_crash(self):
        res = self.run_refill()
        self.assertEqual(res["reason"], "pool exhausted")
        self.assertEqual(self.rows(), [])

    def test_corrupt_pool_does_not_crash(self):
        with open(self.pool, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        res = self.run_refill()
        self.assertEqual(res["added"], [])

    def test_missing_database_does_not_crash(self):
        self.write_pool([item("B000000031", "X")])
        res = refill_queue.refill(os.path.join(self.tmp, "nope.db"), self.pool, log=self.quiet)
        self.assertEqual(res["reason"], "no database")

    def test_main_returns_zero_on_unexpected_error(self):
        with mock.patch.object(refill_queue, "refill", side_effect=RuntimeError("boom")):
            self.assertEqual(refill_queue.main([]), 0)

    def test_force_refills_above_threshold(self):
        for i in range(5):
            self.add_row(f"B00000010{i}", f"Existing {i}")
        self.write_pool([item("B000000040", "Forced")])
        res = self.run_refill(force=True, batch=1)
        self.assertEqual(res["added"], ["B000000040"])

    def test_real_pool_is_compliant_and_unique(self):
        pool = refill_queue.load_pool(os.path.join(HERE, "bestseller_pool.json"))
        self.assertGreaterEqual(len(pool), 20)
        asins = [p["asin"] for p in pool]
        self.assertEqual(len(asins), len(set(asins)))
        for p in pool:
            self.assertEqual(refill_queue.check_candidate(p), [], p["asin"])
            self.assertGreaterEqual(len(p["commentary"].strip()), 100, p["asin"])
        cats = {p.get("category") for p in pool}
        self.assertTrue({"tools", "kitchen", "cleaning", "tech", "auto"} <= cats, cats)

    def test_real_queue_has_no_duplicate_asins(self):
        db = os.path.join(HERE, "amazon_bot.db")
        if not os.path.isfile(db):
            self.skipTest("no repo db")
        conn = sqlite3.connect(db)
        try:
            dups = conn.execute("SELECT asin FROM product_queue WHERE asin IS NOT NULL "
                                "GROUP BY asin HAVING COUNT(*) > 1").fetchall()
        finally:
            conn.close()
        self.assertEqual(dups, [])

    def test_export_csv(self):
        out = os.path.join(self.tmp, "c", "candidates.csv")
        n = refill_queue.export_csv(os.path.join(HERE, "bestseller_pool.json"), out)
        with open(out, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0], "asin,title,commentary,category,bsr")
        self.assertEqual(len(lines) - 1, n)


if __name__ == "__main__":
    unittest.main()
