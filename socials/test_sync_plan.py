"""Round trip for encrypted server input and the run-scoped worker plan."""
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from cryptography.exceptions import InvalidTag
from catalog_pipeline.artifact_crypto import transform
from socials.sync_plan import inventory_rows, prepare, read_plan, read_worker_plan


class SyncPlanTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            {"schema": "socials-inventory-v1"}, {"id": 432, "name": "Game"},
            {"handle": "@Example", "video_urls": ["https://youtu.be/abcdefghijk"]},
            {"handle": "@example", "video_urls": ["https://www.youtube.com/watch?v=abcdefghijk"]},
            {"handle": "@new", "video_urls": []},
            {"steam": 1, "channels": 3, "video_urls": 2},
        ]

    def create_plan(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        tag = "social-input-cycle-123"
        key = "x" * 64
        with gzip.open(root / "data.gz", "wt") as file:
            for row in self.rows:
                print(json.dumps(row), file=file)
        transform(root / "data.gz", root / "data.enc", key, "socials/input/" + tag)
        totals = prepare(root / "data.enc", tag, key, "99", root / "channels.enc")
        return totals, root / "channels.enc", key

    def test_roundtrip(self):
        totals, path, key = self.create_plan()
        self.assertEqual(totals, dict(steam=1, channels=2, video_urls=1, duplicate_channels=1, duplicate_urls=1))
        inventory = {"/@Example": ["abcdefghijk"], "/@new": []}
        self.assertEqual(read_plan(path, key, "99"), inventory)
        self.assertEqual(read_worker_plan(path, key, "99"),
                         (inventory, {432: "Game"}, {"/@Example": [], "/@new": []}))
        with self.assertRaises(InvalidTag):
            read_worker_plan(path, key, "100")

    def test_steam_titles_and_expired_ids_survive_only_in_encrypted_plan(self):
        title = "Le café / 星の町"
        self.rows[1]["name"] = title
        self.rows[2]["expired_video_ids"] = ["expired0001", "expired0002"]
        self.rows[3]["expired_video_ids"] = ["expired0001"]
        self.rows[-1].update(steam=2, expired_video_ids=3)
        self.rows.insert(2, {"id": 4294967295, "name": title})
        totals, path, key = self.create_plan()
        self.assertEqual(totals["expired_video_ids"], 2)
        self.assertEqual(totals["video_urls"], 1)
        inventory, games, expired = read_worker_plan(path, key, "99")
        self.assertEqual(games, {432: title, 4294967295: title})
        self.assertEqual(inventory, {"/@Example": ["abcdefghijk"], "/@new": []})
        self.assertEqual(expired, {"/@Example": ["expired0001", "expired0002"], "/@new": []})
        for value in (title, "@Example", "abcdefghijk", "expired0001"):
            self.assertNotIn(value, json.dumps(totals, ensure_ascii=False))
            self.assertNotIn(value.encode(), path.read_bytes())

    def test_reject_invalid_expiration_or_ownership(self):
        for retired, count in ((["abcdefghijk"], 1), (["invalid"], 1), (["expired0001"], 0),
                               ("expired0001", 1), ([True], 1), (["expired0001"], None)):
            rows = [*self.rows[:4], dict(self.rows[4], expired_video_ids=retired), self.rows[-1]]
            if count is not None:
                rows[-1] = dict(rows[-1], expired_video_ids=count)
            with self.subTest(retired=retired, count=count), self.assertRaises(ValueError):
                inventory_rows(iter(map(json.dumps, rows)))

    def test_reject_invalid_steam_or_extra_fields(self):
        for bad in ({"id": True}, {"id": 4294967296}, {"id": 0}, {"id": "1"},
                    {"name": " "}, {"account_id": 12}):
            rows = [self.rows[0], dict(self.rows[1], **bad), *self.rows[2:]]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                inventory_rows(iter(map(json.dumps, rows)))

    def test_historical_plan_is_inventory_only_and_incomplete_worker_plans_fail_closed(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        key = "x" * 64
        source, target = folder / "data.gz", folder / "channels.enc"
        legacy = {"/@example": []}
        plan = dict(schema="socials-plan-v2", games=[[432, "Game"]], inventory=legacy, expired=legacy)
        for payload in (legacy, dict(plan, expired={}), dict(plan, games=[]),
                        dict(plan, games=plan["games"] * 2), dict(plan, games=[1234]),
                        dict(plan, account_id=42)):
            with gzip.open(source, "wt") as out:
                json.dump(payload, out)
            transform(source, target, key, "socials/plan/99")
            if payload == legacy:
                self.assertEqual(read_plan(target, key, "99"), legacy)
            with self.assertRaises(ValueError):
                read_worker_plan(target, key, "99")

    def test_rejects_partial_or_leaky_snapshot(self):
        for rows in (self.rows[:-1], self.rows[:2] + self.rows[1:],
                     [*self.rows[:2], dict(self.rows[2], account_id=1), *self.rows[3:]],
                     [*self.rows[:3], dict(self.rows[3], handle="@other"), *self.rows[4:]]):
            with self.assertRaises(ValueError):
                inventory_rows(iter(map(json.dumps, rows)))
