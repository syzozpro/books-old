"""Round trip for encrypted server input and the run-scoped worker plan."""
import gzip
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from cryptography.exceptions import InvalidTag
from catalog_pipeline.artifact_crypto import transform
from socials.description_match import DescriptionMatcher
from socials.sync_plan import SteamGames, inventory_rows, prepare, read_plan, read_worker_plan, snapshot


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

    def test_card_years_only_sent_to_workers_for_duplicate_names(self):
        self.rows[1]["year"] = 2024
        self.rows.insert(2, {"id": 433, "name": "GAME", "year": 2027})
        self.rows.insert(3, {"id": 434, "name": "Different", "year": 2019})
        self.rows[-1]["steam"] = 3
        _, path, key = self.create_plan()
        _, games, _ = read_worker_plan(path, key, "99")
        self.assertEqual(games.years, {432: 2024, 433: 2027})

    def test_roundtrip(self):
        totals, path, key = self.create_plan()
        self.assertEqual(totals, dict(steam=1, channels=2, video_urls=1, duplicate_channels=1, duplicate_urls=1))
        inventory = {"/@Example": ["abcdefghijk"], "/@new": []}
        self.assertEqual(read_plan(path, key, "99"), inventory)
        self.assertEqual(read_worker_plan(path, key, "99"),
                         (inventory, {432: "Game"}, {"/@Example": [], "/@new": []}))
        self.assertEqual(read_worker_plan(path, key, "99")[1].profiles, {})
        self.assertEqual(read_worker_plan(path, key, "99")[1].common_terms, frozenset())
        with self.assertRaises(InvalidTag):
            read_worker_plan(path, key, "100")

    def test_common_terms_only_in_encrypted_worker_catalog(self):
        terms = ["0", "1440p", "co-op", "café", "全員", "x" * 64]
        self.rows.insert(1, {"common_terms": terms})
        _, source, _, _ = snapshot(iter(map(json.dumps, self.rows)))
        totals, path, key = self.create_plan()
        _, loaded, _ = read_worker_plan(path, key, "99")
        for games in (source, loaded):
            self.assertIsInstance(games, SteamGames)
            self.assertEqual(dict(games.items()), {432: "Game"})
            self.assertIsInstance(games.common_terms, frozenset)
            self.assertEqual(games.common_terms, frozenset(terms))
        self.assertEqual(totals, dict(steam=1, channels=2, video_urls=1, duplicate_channels=1, duplicate_urls=1))

    def test_common_terms_must_be_unique_lowercase_and_immediately_after_schema(self):
        common = {"common_terms": []}
        for rows in ([self.rows[0], common, common, *self.rows[1:]],
                     [*self.rows[:2], common, *self.rows[2:]],
                     [self.rows[0], dict(common, extra=1), *self.rows[1:]]):
            with self.assertRaises(ValueError):
                snapshot(iter(map(json.dumps, rows)))
        terms = list(map(str, range(100_000)))
        def read(values):
            rows = [self.rows[0], {"common_terms": values}, *self.rows[1:]]
            return snapshot(iter(map(json.dumps, rows)))[1].common_terms
        self.assertEqual(read([]), frozenset())
        self.assertEqual(len(read(terms)), 100_000)
        for bad in (None, {}, "word", [""], [True], ["A"], ["x" * 65], ["same", "same"], terms + ["extra"]):
            with self.assertRaises(ValueError):
                read(bad)

    def test_descriptions_compacted_once_and_never_delivered_to_workers(self):
        descriptions = {432: "Private factory simulation with magnetic rails.",
                        439: "Explore an archipelago on a submarine."}
        self.rows[1]["description"] = descriptions[432]
        self.rows[2:2] = [{"id": 439, "name": "Game", "description": descriptions[439]},
                          {"id": 440, "name": "No description"},
                          {"id": 441, "name": "Blank", "description": " "}]
        self.rows[-1]["steam"] = 4
        profiles = {432: ["magnetic", "rails", "usine"], 439: ["archipelago", "海底探検"]}
        compact = Mock(return_value=profiles)
        with patch.dict(sys.modules, {"socials.description_match": SimpleNamespace(compact_profiles=compact)}):
            totals, path, key = self.create_plan()
        inventory, games, expired = read_worker_plan(path, key, "99")
        self.assertEqual(read_plan(path, key, "99"), inventory)
        compact.assert_called_once_with(descriptions)
        self.assertEqual(dict(games.items()), {432: "Game", 439: "Game", 440: "No description", 441: "Blank"})
        self.assertEqual(games.profiles, profiles)
        self.assertEqual(expired, {"/@Example": [], "/@new": []})
        decoded = path.with_name("decoded.gz")
        transform(path, decoded, key, "socials/plan/99", decrypt=True)
        with gzip.open(decoded, "rt", encoding="utf8") as stream:
            plan = json.load(stream)
        self.assertEqual(set(plan), {"schema", "inventory", "expired", "games", "profiles"})
        self.assertEqual(dict(plan["profiles"]), profiles)
        self.assertEqual(totals, dict(steam=4, channels=2, video_urls=1, duplicate_channels=1, duplicate_urls=1))
        for text in descriptions.values():
            self.assertNotIn(text, json.dumps(plan))

    def test_invalid_profile_output_not_written(self):
        self.rows[1]["description"] = "A private raw description"
        for bad in (None, {433: ["random"]}, {432: ["A private raw description"]},
                    {432: ["duplicate", "duplicate"]}):
            module = SimpleNamespace(compact_profiles=Mock(return_value=bad))
            with self.subTest(bad=bad), patch.dict(sys.modules, {"socials.description_match": module}):
                with self.assertRaises(ValueError):
                    self.create_plan()

    def test_encrypted_plan_preserves_source_rarity(self):
        shared = "apples branches forests vines"
        unique = "orchard harvest vineyard strawberries pumpkins beehives windmill cornfield " \
                 "cattle sunrise dusk plough crops livestock pasture stable"
        self.rows[1]["description"] = shared
        self.rows.insert(2, {"id": 201, "name": "Orchard", "description": unique + " " + shared})
        self.rows[-1]["steam"] = 2
        _, path, key = self.create_plan()
        _, games, _ = read_worker_plan(path, key, "99")
        self.assertEqual(games.profiles.anchor_counts, {432: 0, 201: 16})
        matcher = DescriptionMatcher(games.profiles)
        self.assertEqual(matcher.match("", shared), [])
        self.assertEqual(matcher.match("", unique), [201])

    def test_invalid_anchor_counts_rejected(self):
        plan = dict(schema="socials-plan-v2", games=[[432, "Game"]], inventory={"/@example": []},
                    expired={"/@example": []}, profiles=[[432, ["orchard"]]])
        for bad in (None, {}, [], [1, 1], [True], ["1"], [-1], [2]):
            with self.subTest(bad=bad), patch("socials.sync_plan._load", return_value=dict(plan, profile_anchors=bad)):
                with self.assertRaises(ValueError):
                    read_worker_plan(None, None, None)
        del plan["profiles"]
        with patch("socials.sync_plan._load", return_value=dict(plan, profile_anchors=[])):
            with self.assertRaises(ValueError):
                read_worker_plan(None, None, None)

    def test_worker_rejects_invalid_profile_shapes_and_foreign_ids(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        key = "x" * 64
        source, target = folder / "data.gz", folder / "channels.enc"
        inventory = {"/@example": []}
        plan = dict(schema="socials-plan-v2", games=[[432, "Game"]], inventory=inventory, expired=inventory)
        terms = ["term" + chr(97 + i) for i in range(17)]
        for profiles in (None, {}, [None], [[432]], [[432, "raw"]], [[432, [True]]],
                         [[432, ["z" * 41]]], [[432, ["two words"]]], [[432, terms]],
                         [[432, ["same", "same"]]], [[432, []], [432, []]], [[433, []]],
                         [["432", []]], [[True, []]]):
            with self.subTest(profiles=profiles):
                with gzip.open(source, "wt") as out:
                    json.dump(dict(plan, profiles=profiles), out)
                transform(source, target, key, "socials/plan/99")
                with self.assertRaises(ValueError):
                    read_worker_plan(target, key, "99")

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
                    {"name": " "}, {"account_id": 12}, {"description": None},
                    {"description": []}, {"description": "test", "extra": 1}):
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
                        dict(plan, common_terms=["same", "same"]), dict(plan, common_terms=["Upper"]),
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
