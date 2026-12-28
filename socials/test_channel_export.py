import json
from datetime import date
from socials.activity import classify, cutoff
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from socials.channel_export import channel_rows, final_records


def sample(handle, observed, identity="source"):
    return {"path": "/@" + handle, "collected_at": observed,
            "channel": {"channel_id": identity, "url": "https://example.com",
                        "name": " Example ", "subscriber_count": None, "total_videos": 0,
                        "icon_url": "https://example.com/icon"},
            "videos": [{"title": "private to collector"}], "games": [123]}


class ChannelExportTest(unittest.TestCase):
    def test_calendar_months_and_latest_published_video(self):
        today = date(2026, 12, 28)
        self.assertEqual(cutoff(date(2024, 5, 31)), date(2024, 2, 29))
        self.assertEqual(classify(["2026-09-28"], today)[0], "inactive")
        self.assertEqual(classify(["2025-01-01","2026-09-29","2027-01-01"], today),
                         ("active","2026-09-29"))
        for dates in ([], [None, "2026-01-01"], ["2027-01-01"]):
            self.assertEqual(classify(dates, today)[0], "unknown")

    def test_inactive_channels_cannot_reenter_through_a_later_export(self):
        old = sample("old", "2026-12-28", "old")
        old["videos"] = [{"release_date":"2026-09-28"}]
        uncertain = sample("uncertain", "2026-12-28", "uncertain")
        uncertain["videos"] = [{"release_date":"2026-01-01","release_date_estimated":True}]
        rows = channel_rows([old, uncertain], as_of=date(2026,12,28))
        self.assertEqual([r["id"] for r in rows], ["uncertain"])

    def test_only_catalog_fields_and_latest_alias(self):
        rows = channel_rows([sample("current", "2026-12-28"), sample("old", "2026-12-27"),
                             {"path": "/@bad", "error": "http_404"},
                             {"path": "/@none", "skipped": "no_regular_videos"}])
        self.assertEqual(rows, [{"id": "current", "name": "Example", "subscriber_count": None,
                                 "total_videos": 0, "icon_url": "https://example.com/icon"}])

    def test_missing_name_falls_back_to_handle(self):
        item = sample("player", "2026-12-28")
        item["channel"]["name"] = " "
        self.assertEqual(channel_rows([item])[0]["name"], "player")

    def test_distinct_channels_with_same_name(self):
        self.assertEqual(len(channel_rows([sample("one", "2026-12-28"),
                                           sample("two", "2026-12-28", "other")])), 2)

    def test_reject_ambiguous_or_empty_result(self):
        with self.assertRaises(ValueError):
            channel_rows([sample("player", "2026-12-28"), sample("Player", "2026-12-28", "other")])
        with self.assertRaises(ValueError):
            channel_rows([])

    def test_missing_follow_up_job_blocks_export(self):
        with TemporaryDirectory() as name:
            root = Path(name)
            folder = root / "socials-pass-0-slot-0"
            folder.mkdir()
            (folder / "summary-0.json").write_text(json.dumps(dict(slot=0, round=0, retry=True)))
            with self.assertRaises(FileNotFoundError) as result:
                list(final_records(root, root / "tmp", "100", "unused"))
            self.assertIn("socials-pass-1-slot-0", str(result.exception))
