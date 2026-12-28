"""Round trip for server input and the run-scoped channel plan."""
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from catalog_pipeline.artifact_crypto import transform
from socials.sync_plan import inventory_rows, prepare, read_plan


class SyncPlanTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            {"schema": "socials-inventory-v1"}, {"id": 432, "name": "Game"},
            {"handle": "@Example", "video_urls": ["https://youtu.be/abcdefghijk"]},
            {"handle": "@example", "video_urls": ["https://www.youtube.com/watch?v=abcdefghijk"]},
            {"handle": "@new", "video_urls": []},
            {"steam": 1, "channels": 3, "video_urls": 2},
        ]

    def test_roundtrip(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        tag = "social-input-cycle-123"
        key = "x" * 64
        with gzip.open(root / "data.gz", "wt") as file:
            for row in self.rows:
                print(json.dumps(row), file=file)
        transform(root / "data.gz", root / "data.enc", key, "socials/input/" + tag)
        totals = prepare(root / "data.enc", tag, key, "99", root / "channels.enc")
        self.assertEqual(totals, dict(steam=1, channels=2, video_urls=1, duplicate_channels=1, duplicate_urls=1))
        self.assertEqual(read_plan(root / "channels.enc", key, "99"), {"/@Example": ["abcdefghijk"], "/@new": []})

    def test_rejects_partial_or_leaky_snapshot(self):
        for rows in (self.rows[:-1], self.rows[:2] + self.rows[1:],
                     [*self.rows[:2], dict(self.rows[2], account_id=1), *self.rows[3:]],
                     [*self.rows[:3], dict(self.rows[3], handle="@other"), *self.rows[4:]]):
            with self.assertRaises(ValueError):
                inventory_rows(iter(map(json.dumps, rows)))
