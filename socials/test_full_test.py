"""Offline checks for the Socials full-list workflow."""
from collections import Counter
from contextlib import chdir
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import requests

from socials import full_test as batch
from socials.collect_channel import (
    NoRegularVideos, channel_icon, discover, enrich, local, relative_release_date, release_fields,
)


def error(status, headers=None):
    response = requests.Response()
    response.status_code = status
    response.headers.update(headers or {})
    return requests.HTTPError(response=response)


def playlist(*ids):
    return ({"icon_url": "https://example.org/avatar"}, {},
            [{"video_id": vid, "title": vid} for vid in ids], "playlist")


def reading(vid, date="2026-12-22"):
    return {"video_id": vid, "release_date": date, "views": 123}


def simulate_jobs(samples):
    passes = []
    for number in range(4):
        if number:
            samples[:] = [batch.Sample.restore(json.loads(json.dumps(s.record()))) for s in samples]
        progress = batch.collect_pass(samples, number)
        passes.append(progress)
        if not progress["outstanding"]:
            break
    return passes


class TestBatch(unittest.TestCase):
    def setUp(self):
        pause = patch.object(batch, "sleep")
        self.pause = pause.start()
        self.addCleanup(pause.stop)

    def test_retry_only_missing_after_pass(self):
        calls = Counter()

        def fetch(row, *args, **kwargs):
            vid = row["video_id"]
            calls[vid] += 1
            if vid == "b" and calls[vid] < 4:
                raise requests.Timeout()
            return reading(vid, None) if vid == "a" else reading(vid)

        samples = [batch.Sample("one"), batch.Sample("two")]
        with patch.object(batch, "discover", side_effect=lambda p, n: playlist(*("abc" if p == "one" else "d"))) as discover, \
             patch.object(batch, "enrich", side_effect=fetch), \
             patch.object(batch, "video_info", return_value=dict(reading("a"), views=999)) as date:
            passes = simulate_jobs(samples)
        self.assertEqual([p["attempted"] for p in passes], [2, 1, 1, 1])
        self.assertEqual([c.args[0] for c in self.pause.call_args_list], [5, 5, 5])
        self.assertEqual(passes[-1]["outstanding"], 0)
        self.assertEqual(discover.call_count, 2)
        self.assertEqual(date.call_count, 1)
        self.assertEqual(calls, {"a": 1, "b": 4, "c": 1, "d": 1})
        self.assertEqual(samples[0].record()["videos"], [reading(k) for k in "abc"])
        self.assertFalse(samples[0].errors)

    def test_channel_recovers_and_permanent_error_is_reported(self):
        samples = [batch.Sample("one"), batch.Sample("two")]
        calls = Counter()

        def discover(path, limit):
            calls[path] += 1
            if path == "two":
                raise error(404)
            if calls[path] == 1:
                raise error(429, {"Retry-After": "120"})
            return playlist("a")

        with patch.object(batch, "discover", side_effect=discover), \
             patch.object(batch, "enrich", return_value=reading("a")):
            passes = simulate_jobs(samples)
        self.assertEqual(calls, {"one": 2, "two": 1})
        self.assertEqual(len(passes), 2)
        self.assertGreater(self.pause.call_args.args[0], 118)
        self.assertEqual(samples[1].record()["error"], "http_404")

    def test_failure_does_not_skip_other_channels(self):
        samples = [batch.Sample(str(i)) for i in range(10)]
        with patch.object(batch, "discover", side_effect=error(403)):
            passes = simulate_jobs(samples)
        self.assertEqual([p["attempted"] for p in passes], [10, 10, 10, 10])
        self.assertEqual(passes[-1]["outstanding"], 10)
        self.assertTrue(all(s.record()["error"] == "http_403" for s in samples))

    def test_401_stops_without_a_follow_up_job(self):
        samples = [batch.Sample("one")]
        with patch.object(batch, "discover", side_effect=error(401)) as discover:
            passes = simulate_jobs(samples)
        self.assertEqual(passes, [{"attempted": 1, "outstanding": 0}])
        discover.assert_called_once()
        self.pause.assert_not_called()

    def test_public_403_beyond_job_budget_is_deferred(self):
        sample = batch.Sample("one", known=[])
        with patch.object(batch, "discover", side_effect=error(403, {"Retry-After": "7200"})) as discover:
            self.assertEqual(batch.collect_pass([sample], 0), {"attempted": 1, "outstanding": 1})
            restored = batch.Sample.restore(sample.record(), known=[])
            self.assertEqual(batch.collect_pass([restored], 1),
                             {"attempted": 0, "outstanding": 1, "deferred": True})
        discover.assert_called_once()
        self.pause.assert_not_called()

    def test_long_wait_does_not_block_other_channels(self):
        a, b = batch.Sample("one"), batch.Sample("two")
        a.error = b.error = "transport"
        a.retry_after = batch.time() + 7100
        with patch.object(batch, "discover", side_effect=error(404)) as get:
            self.assertEqual(batch.collect_pass([a, b], 1), dict(attempted=1, outstanding=1, held=1))
        get.assert_called_once_with("two", 100)
        self.pause.assert_called_once_with(5)

    def test_retry_deferred_videos(self):
        sample = batch.Sample("one")
        with patch.object(batch, "discover", return_value=playlist("a", "b", "c")), \
             patch.object(batch, "enrich", side_effect=[reading("a"), error(429), reading("b"), reading("c")]):
            items = [sample]
            simulate_jobs(items)
            sample = items[0]
        self.assertEqual(sample.record()["videos"], [reading(k) for k in "abc"])
        self.assertFalse(sample.errors)

    def test_no_videos_tab(self):
        tabs = [{"tabRenderer": {"title": name, "selected": name == "Home"}}
                for name in ["Home", "Shorts", "Live"]]
        data = {"contents": {"twoColumnBrowseResultsRenderer": {"tabs": tabs}}}
        with patch("socials.collect_channel.fetch"), \
             patch("socials.collect_channel.channel_header", return_value=(data, {}, {}, "token")):
            with self.assertRaises(NoRegularVideos):
                discover("/@test", 100)

    def test_empty_job_saves_and_exits_normally(self):
        key = "test" * 10
        with TemporaryDirectory() as temp, chdir(temp), patch.object(batch, "discover", side_effect=error(500)):
            Path("previous").mkdir()
            for n in range(4):
                batch.run(0, ["/@test"], Path("data.gz"), key, "run", n)
                summary = json.loads(Path("summary-0.json").read_text())
                self.assertTrue(summary["zero_readings"])
                self.assertEqual(summary["retry"], n < 3)
                Path("results-0.enc").replace("previous/results-0.enc")
            with self.assertRaises(ValueError):
                batch.run(0, ["/@test"], Path("data.gz"), key, "run", 4)

    def test_skipped_channels_and_zero_views(self):
        samples = [batch.Sample("shorts"), batch.Sample("video")]
        def get(path, limit):
            if path == "shorts":
                raise NoRegularVideos()
            return playlist("a")
        with patch.object(batch, "discover", side_effect=get), \
             patch.object(batch, "enrich", return_value=dict(reading("a"), views=0)):
            self.assertEqual(len(simulate_jobs(samples)), 1)
        self.assertEqual(samples[0].record()["skipped"], "no_regular_videos")
        self.assertEqual(samples[1].record()["videos"][0]["views"], 0)

    def test_icon_from_channel_or_header(self):
        meta = {"avatar": {"thumbnails": [{"url": "//example.org/icon", "width": 128}]}}
        header = {"avatarViewModel": {"image": {"sources": [{"url": "https://example.org/big", "width": 512}]}}}
        self.assertEqual(channel_icon(meta, {}), "https://example.org/icon")
        self.assertEqual(channel_icon(meta, header), "https://example.org/big")
        self.assertIsNone(channel_icon({}, {}))

    def test_premiere_dates(self):
        # 01:15 Pacific. A premiere four hours ago was on the previous day.
        now = datetime(2026, 12, 28, 9, 15, tzinfo=timezone.utc)
        for label in ("Premiered 4 hours ago", "4h ago", "Premiered yesterday", "1 day ago"):
            self.assertEqual(relative_release_date(label, now), "2026-12-27")
        for label in ("Premiered today", "Premiered 15 minutes ago", "1h ago", "just now"):
            self.assertEqual(relative_release_date(label, now), "2026-12-28")
        self.assertEqual(release_fields("Premiered Dec 27, 2026"), {"release_date": "2026-12-27"})
        for label in ("Premieres in 2 hours", "3 months ago", "", None):
            self.assertEqual(release_fields(label), {"release_date": None})

    def test_compact_date_survives_watch_error(self):
        data = {"viewCountEntity": {"viewCountNumber": "0"},
                "updateDateTextAction": {"dateText": {"simpleText": "5h ago"}}}
        row = {"video_id": "x", "title": "A"}
        with patch("socials.collect_channel.fetch", return_value=data), \
             patch("socials.collect_channel.video_info", side_effect=[reading("x"), error(429)]) as watch, \
             patch.object(local, "date_lookup_unavailable", False, create=True):
            exact = enrich(row, {})
            self.assertEqual(exact["release_date"], "2026-12-22")
            self.assertNotIn("release_date_estimated", exact)
            for _ in range(2):
                fallback = enrich(row, {})
                self.assertTrue(fallback["release_date_estimated"])
                self.assertTrue(fallback["release_date"])
                self.assertEqual(fallback["views"], 0)
            self.assertEqual(watch.call_count, 2)
