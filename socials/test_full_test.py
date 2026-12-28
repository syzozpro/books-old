"""Offline checks for the Socials full-list workflow."""
from collections import Counter
from time import perf_counter
import unittest
from unittest.mock import patch

import requests

from socials import full_test as batch
from socials.collect_channel import channel_icon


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
            passes = batch.collect_passes(samples, perf_counter())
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
            passes = batch.collect_passes(samples, perf_counter())
        self.assertEqual(calls, {"one": 2, "two": 1})
        self.assertEqual(len(passes), 2)
        self.assertGreater(self.pause.call_args.args[0], 118)
        self.assertEqual(samples[1].record()["error"], "http_404")

    def test_denied_batch_checks_one_before_resuming(self):
        samples = [batch.Sample(str(i)) for i in range(10)]
        with patch.object(batch, "discover", side_effect=error(403)):
            passes = batch.collect_passes(samples, perf_counter())
        self.assertEqual([p["attempted"] for p in passes], [10, 1, 1, 1])
        self.assertEqual(passes[-1]["outstanding"], 10)
        self.assertTrue(all(s.record()["error"] == "http_403" for s in samples))

    def test_retry_deferred_videos(self):
        sample = batch.Sample("one")
        with patch.object(batch, "discover", return_value=playlist("a", "b", "c")), \
             patch.object(batch, "enrich", side_effect=[reading("a"), error(429), reading("b"), reading("c")]):
            batch.collect_passes([sample], perf_counter())
        self.assertEqual(sample.record()["videos"], [reading(k) for k in "abc"])
        self.assertFalse(sample.errors)

    def test_icon_from_channel_or_header(self):
        meta = {"avatar": {"thumbnails": [{"url": "//example.org/icon", "width": 128}]}}
        header = {"avatarViewModel": {"image": {"sources": [{"url": "https://example.org/big", "width": 512}]}}}
        self.assertEqual(channel_icon(meta, {}), "https://example.org/icon")
        self.assertEqual(channel_icon(meta, header), "https://example.org/big")
        self.assertIsNone(channel_icon({}, {}))
