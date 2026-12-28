"""Offline tests for full records on discovery and count-only refreshes."""
from contextlib import chdir, redirect_stdout
import gzip
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import call, patch

import requests

from socials import full_test as batch


PATH = "/@example"
NEW = "new00000001"
KNOWN = "old00000001"
OLDER = "old00000002"
COUNTS = {"subscriber_count": 50, "total_videos": 300}


def card(vid):
    return {"video_id": vid, "title": f"Title {vid}",
            "thumbnail_url": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "video_url": f"https://www.youtube.com/watch?v={vid}"}


def playlist(*ids, token="first"):
    return ({"channel_id": "UC" + "A" * 22, **COUNTS}, {"token": token},
            [card(vid) for vid in ids], "playlist")


class IncrementalTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("offline")))
        self.enterContext(patch.object(batch, "sleep"))
        self.discover = self.enterContext(patch.object(batch, "discover"))
        self.context = self.enterContext(patch.object(batch, "retry_context", return_value={"token": "next"}))
        self.views = self.enterContext(patch.object(batch, "video_views"))
        self.enrich = self.enterContext(patch.object(batch, "enrich"))
        self.info = self.enterContext(patch.object(batch, "video_info"))

    def test_mixed_deduplicates_and_keeps_older_videos(self):
        self.discover.return_value = playlist(KNOWN, NEW, NEW, KNOWN)
        full = dict(card(NEW), views=13, release_date="2026-12-01")
        self.enrich.return_value = full
        self.views.side_effect = [0, 123]
        sample = batch.Sample(PATH, known=[KNOWN, OLDER, KNOWN])
        sample.collect()
        self.discover.assert_called_once_with(PATH, 100, counts_only=True)
        self.assertEqual(self.enrich.call_count, 1)
        self.assertEqual(self.enrich.call_args.args[0], card(NEW))
        self.assertEqual(self.views.call_args_list, [
            call(KNOWN, {"token": "first"}), call(OLDER, {"token": "first"})])
        self.info.assert_not_called()
        self.assertFalse(sample.needs_retry())
        record = sample.record()
        self.assertEqual(record["channel"], COUNTS)
        self.assertEqual(record["videos"], [
            full, {"video_id": KNOWN, "views": 0}, {"video_id": OLDER, "views": 123}])

    def test_all_known_inventory_can_exceed_discovery_limit(self):
        known = [f"old{i:08}" for i in range(150)]
        self.discover.return_value = playlist(*known[:100])
        self.views.return_value = 0
        sample = batch.Sample(PATH, known=known)
        sample.collect()
        restored = batch.Sample.restore(json.loads(json.dumps(sample.record())), known=known)
        self.assertFalse(restored.needs_retry())
        self.assertEqual(restored.record()["videos"], [{"video_id": vid, "views": 0} for vid in known])
        self.assertEqual(self.views.call_count, len(known))
        self.enrich.assert_not_called()
        self.info.assert_not_called()

    def test_empty_inventory_still_uses_incremental_channel_fields(self):
        self.discover.return_value = playlist(NEW)
        full = dict(card(NEW), views=0, release_date="2026-12-01")
        self.enrich.return_value = full
        sample = batch.Sample(PATH, known=[])
        sample.collect()
        self.discover.assert_called_once_with(PATH, 100, counts_only=True)
        self.assertEqual(sample.record()["channel"], COUNTS)
        self.assertEqual(sample.record()["videos"], [full])
        self.views.assert_not_called()

    def test_blocked_refresh_defers_remaining_ids_and_preserves_permanent_error(self):
        known = [KNOWN, OLDER, "old00000003"]
        self.discover.return_value = playlist(KNOWN)
        gone, blocked = requests.Response(), requests.Response()
        gone.status_code, blocked.status_code = 410, 429
        self.views.side_effect = [requests.HTTPError(response=gone),
                                  requests.HTTPError(response=blocked), 8, 9]
        sample = batch.Sample(PATH, known=known)
        sample.collect()
        self.assertEqual(self.views.call_count, 2)
        self.assertTrue(sample.needs_retry())
        restored = batch.Sample.restore(json.loads(json.dumps(sample.record())), known=known)
        restored.collect()
        self.assertFalse(restored.needs_retry())
        self.assertEqual(restored.errors, {KNOWN: "http_410"})
        self.assertEqual(restored.record()["videos"], [
            {"video_id": OLDER, "views": 8}, {"video_id": known[2], "views": 9}])
        self.assertEqual([c.args[0] for c in self.views.call_args_list], [KNOWN, OLDER, OLDER, known[2]])
        self.enrich.assert_not_called()
        self.info.assert_not_called()

    def test_bad_context_does_not_retire_videos(self):
        self.discover.return_value = playlist(KNOWN)
        self.views.side_effect = [requests.Timeout(), 0]
        sample = batch.Sample(PATH, known=[KNOWN])
        sample.collect()
        gone = requests.Response()
        gone.status_code = 404
        self.context.side_effect = [requests.HTTPError(response=gone), {}]
        for _ in range(2):
            sample = batch.Sample.restore(sample.record(), known=[KNOWN])
            self.assertTrue(sample.needs_retry())
            sample.collect()
        self.assertFalse(sample.needs_retry())
        self.discover.assert_called_once()
        self.assertEqual(sample.videos[KNOWN]["views"], 0)

    def test_duplicate_checkpoint_reading_is_rejected(self):
        self.discover.return_value = playlist(KNOWN)
        self.views.return_value = 1
        sample = batch.Sample(PATH, known=[KNOWN])
        sample.collect()
        record = sample.record()
        record["videos"].append(dict(record["videos"][0], views=99))
        with self.assertRaises(ValueError):
            batch.Sample.restore(record, known=[KNOWN])

    def test_public_403_stops_each_pass_and_preserves_verified_readings(self):
        self.discover.return_value = playlist(NEW, KNOWN)
        full = dict(card(NEW), views=13, release_date="2026-12-01")
        self.enrich.return_value = full
        denied = requests.Response()
        denied.status_code = 403
        denied.headers["Retry-After"] = "45"
        self.views.side_effect = [0] + [requests.HTTPError(response=denied) for _ in range(4)]
        self.enterContext(patch.dict(os.environ, GITHUB_OUTPUT="", GITHUB_STEP_SUMMARY=""))
        self.enterContext(patch.object(batch, "time", return_value=1000))
        inventory = {PATH: [KNOWN, OLDER, "old00000003"]}
        with TemporaryDirectory() as tmp, chdir(tmp), redirect_stdout(StringIO()):
            Path("previous").mkdir()
            for number in range(4):
                batch.run(0, [PATH], Path("data.gz"), "test" * 10, "run", number, inventory=inventory)
                report = json.loads(Path("summary-0.json").read_text())
                self.assertEqual(report["retry"], number < 3)
                self.assertEqual(report["responses"], {"http_403": 1, "http_429": 0})
                self.assertEqual(report["progress"], {"attempted": 1, "outstanding": 1})
                with gzip.open("data.gz") as data:
                    record = json.load(data)
                self.assertEqual(record["videos"], [full, {"video_id": KNOWN, "views": 0}])
                self.assertEqual(record["errors"], {OLDER: "http_403", "old00000003": "deferred_http_403"})
                self.assertEqual(self.views.call_count, number + 2)
                Path("results-0.enc").replace("previous/results-0.enc")
            with self.assertRaises(ValueError):
                batch.run(0, [PATH], Path("data.gz"), "test" * 10, "run", 4, inventory=inventory)
        self.assertEqual(batch.sleep.call_args_list, [call(45)] * 3)
        self.assertEqual([c.args[0] for c in self.views.call_args_list], [KNOWN] + [OLDER] * 4)
        self.enrich.assert_called_once()
        self.info.assert_not_called()

    def test_bad_counts_are_never_saved_as_zero(self):
        self.discover.return_value = playlist(KNOWN)
        for value in (None, -1, False, "1.2K"):
            with self.subTest(value=value):
                self.views.return_value = value
                sample = batch.Sample(PATH, known=[KNOWN])
                sample.collect()
                self.assertEqual(sample.record()["videos"], [])
                self.assertIn(KNOWN, sample.errors)
                self.assertTrue(sample.needs_retry())
        self.enrich.assert_not_called()
        self.info.assert_not_called()

    def test_retry_only_missing_date_and_failed_count(self):
        self.discover.side_effect = [playlist(NEW, KNOWN), playlist(KNOWN, token="next")]
        self.views.side_effect = [0, requests.Timeout(), 123]
        self.enrich.return_value = dict(card(NEW), views=13, release_date=None)
        self.info.return_value = dict(card(NEW), views=999, release_date="2026-12-01")
        self.enterContext(patch.dict(os.environ, GITHUB_OUTPUT="", GITHUB_STEP_SUMMARY=""))
        with TemporaryDirectory() as tmp, chdir(tmp), redirect_stdout(StringIO()) as logs:
            Path("previous").mkdir()
            for number in (0, 1):
                batch.run(0, [PATH], Path("data.gz"), "test" * 10, "run", number,
                          inventory={PATH: [KNOWN, OLDER]})
                report = json.loads(Path("summary-0.json").read_text())
                self.assertEqual(report["retry"], number == 0)
                totals = report["totals"]
                self.assertEqual(totals["exact"], 2 + number)
                self.assertEqual(totals["missing"], 1 - number)
                self.assertEqual(totals["dated"], number)
                self.assertEqual(totals["missing_dates"], 1 - number)
                Path("results-0.enc").replace("previous/results-0.enc")
            with gzip.open("data.gz") as saved:
                record = json.load(saved)
        for identifier in (PATH, NEW, KNOWN, OLDER):
            self.assertNotIn(identifier, logs.getvalue())
        self.assertEqual(totals["complete"], 1)
        self.assertEqual(totals["new"], 1)
        self.assertEqual(totals["refreshed"], 2)
        self.assertEqual(record["videos"], [
            dict(card(NEW), views=13, release_date="2026-12-01"),
            {"video_id": KNOWN, "views": 0}, {"video_id": OLDER, "views": 123}])
        self.enrich.assert_called_once()
        self.info.assert_called_once()
        self.assertEqual(self.info.call_args.args[0], NEW)
        self.assertEqual(self.views.call_args_list, [
            call(KNOWN, {"token": "first"}), call(OLDER, {"token": "first"}),
            call(OLDER, {"token": "next"})])
