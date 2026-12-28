"""Offline worker-to-finalizer tests with encrypted temporary artifacts."""
from contextlib import chdir, redirect_stdout
from io import StringIO
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import requests

from catalog_pipeline.artifact_crypto import transform
from socials import full_test as batch, verify_sync as sync
from socials.collect_channel import NoRegularVideos
from socials.test_incremental import KNOWN, NEW, OLDER, PATH, playlist


KEY, RUN = "test" * 10, "123"
PLAN = {PATH: [KNOWN, OLDER], "/@private": [], "/@empty": [], "/@gone": []}


class VerifySyncTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.dict(os.environ, GITHUB_OUTPUT="", GITHUB_STEP_SUMMARY="",
                                     BENCH_KEY=KEY, GITHUB_RUN_ID=RUN))
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("offline")))
        self.enterContext(patch.object(batch, "sleep"))
        for mod in (batch, sync):
            self.enterContext(patch.object(mod, "JOB_COUNT", 2))
        Path("input").mkdir()
        Path("previous").mkdir()
        with gzip.open("plan.gz", "wt") as out:
            json.dump(PLAN, out)
        transform("plan.gz", "input/channels.enc", KEY, "socials/plan/" + RUN)

    def collect(self):
        def discover(path, *_args, **_kwargs):
            if path == "/@empty":
                raise NoRegularVideos()
            if path == "/@gone":
                response = requests.Response()
                response.status_code = 404
                raise requests.HTTPError(response=response)
            return playlist(NEW, KNOWN) if path == PATH else playlist("new00000002")

        def enrich(row, *_args, **_kwargs):
            return dict(row, views=9, release_date="2026-12-01" if row["video_id"] == NEW else None)

        with patch.object(batch, "discover", side_effect=discover), patch.object(batch, "enrich", enrich), \
             patch.object(batch, "video_views", side_effect=[0, requests.Timeout(), 7]), \
             patch.object(batch, "video_info", side_effect=requests.Timeout()), redirect_stdout(StringIO()):
            for slot in range(2):
                for number in range(4):
                    batch.run(slot, list(PLAN), Path("scratch.gz"), KEY, RUN, number, inventory=PLAN)
                    folder = Path(f"passes/socials-pass-{number}-slot-{slot}")
                    folder.mkdir(parents=True)
                    summary = Path(f"summary-{slot}.json")
                    result = Path(f"results-{slot}.enc")
                    (Path("previous") / result).write_bytes(result.read_bytes())
                    result.replace(folder / result)
                    summary.replace(folder / summary)
                    if not json.loads((folder / summary).read_bytes())["retry"]:
                        break
        os.environ["GITHUB_STEP_SUMMARY"] = "step.md"

    def test_final_pass_once_and_aggregate_only(self):
        self.collect()
        with redirect_stdout(StringIO()) as log:
            sync.main()
        payload = Path("summary.json").read_text()
        report = json.loads(payload)
        self.assertIn("::warning::", log.getvalue())
        for private in [*PLAN, KNOWN, NEW, OLDER, KEY, "https://"]:
            self.assertNotIn(private, payload + log.getvalue() + Path("step.md").read_text())
        self.assertEqual(report["retry_jobs"], 4)
        self.assertEqual(report["outstanding"], 1)
        self.assertEqual(report["primary"]["refreshed"], 1)
        self.assertEqual(report["primary"]["missing"], 1)
        self.assertEqual(report["unrefreshed"], 0)
        totals = report["totals"]
        for key, value in dict(assigned=4, processed=4, failed=1, partial=1, complete=1, skipped=1,
                               exact=4, new=2, refreshed=2, missing=0, missing_dates=1).items():
            self.assertEqual(totals[key], value, key)

    def test_incomplete_retry_chain_and_tampered_totals(self):
        self.collect()
        folder = Path("passes/socials-pass-1-slot-0")
        summary = folder / "summary-0.json"
        report = json.loads(summary.read_bytes())
        report["totals"].update(complete=0, partial=1)
        summary.write_text(json.dumps(report))
        with self.assertRaisesRegex(ValueError, "encrypted results"):
            sync.verify(Path("passes"), PLAN, KEY, RUN)
        summary.unlink()
        with self.assertRaises(SystemExit):
            sync.main()
        self.assertFalse(Path("summary.json").exists())

    def test_empty_partition_and_successful_zero_reading(self):
        inventory = {PATH: [KNOWN]}
        with patch.object(batch, "discover", return_value=playlist(KNOWN)), \
             patch.object(batch, "video_views", return_value=0), redirect_stdout(StringIO()):
            for slot in range(2):
                folder = Path(f"passes/socials-pass-0-slot-{slot}")
                folder.mkdir(parents=True)
                with chdir(folder):
                    batch.run(slot, [PATH], Path("scratch.gz"), KEY, RUN, inventory=inventory)
        result = sync.verify(Path("passes"), inventory, KEY, RUN)
        self.assertEqual(result["slots"], 2)
        self.assertEqual(result["retry_jobs"], 0)
        self.assertEqual(result["totals"]["complete"], 1)
        self.assertEqual(result["totals"]["refreshed"], 1)
        self.assertEqual(result["totals"]["missing_dates"], 0)
        Path("passes/socials-pass-1-slot-0").mkdir()
        with self.assertRaisesRegex(ValueError, "Unexpected slot"):
            sync.verify(Path("passes"), inventory, KEY, RUN)

    def test_malformed_encrypted_records_fail_without_disclosure(self):
        self.collect()
        result = Path("passes/socials-pass-1-slot-0/results-0.enc")
        context = f"socials-{RUN}-0-1"
        transform(result, "scratch.gz", KEY, context, decrypt=True)
        with gzip.open("scratch.gz") as stream:
            rows = [json.loads(line) for line in stream]
        for case, change in {
            "extra metadata": lambda records: records[0]["channel"].update(name="private"),
            "known metadata": lambda records: records[0]["videos"][1].update(title="private"),
            "missing new metadata": lambda records: records[0]["videos"][0].pop("title"),
            "missing known": lambda records: records[0]["videos"].pop(),
            "duplicate video": lambda records: records[0]["videos"].append(records[0]["videos"][0]),
            "duplicate channel": lambda records: records.append(records[0]),
            "missing channel": lambda records: records.pop(),
            "wrong assignment": lambda records: records.reverse(),
        }.items():
            with self.subTest(case=case):
                records = json.loads(json.dumps(rows))
                change(records)
                with gzip.open("scratch.gz", "wt") as out:
                    for row in records:
                        print(json.dumps(row), file=out)
                transform("scratch.gz", result, KEY, context)
                with self.assertRaises(SystemExit) as error:
                    sync.main()
                self.assertNotIn("private", str(error.exception))
                self.assertFalse(Path("summary.json").exists())
