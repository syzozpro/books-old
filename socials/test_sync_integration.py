"""Exercise the server workflow offline, replacing only the HTTP transport and retry sleep."""
from contextlib import chdir, redirect_stdout
import gzip
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import requests

from catalog_pipeline.artifact_crypto import transform
from socials import collect_channel as yt, full_test, sync_plan, verify_sync
from socials.test_incremental import NEW, KNOWN, OLDER
from socials.test_steam_collection import player


class SyncIntegrationTest(unittest.TestCase):
    def test_snapshot_to_host_with_date_and_count_retries(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.object(full_test, "sleep"))
        logs = self.enterContext(redirect_stdout(StringIO()))
        key, run, tag = "offline-test" * 4, "981", "social-input-cycle-1234"
        self.enterContext(patch.dict(os.environ, INPUT_TAG=tag, GITHUB_RUN_ID=run, GITHUB_RUN_ATTEMPT="2",
                                     SOCIALS_SYNC="true", GITHUB_STEP_SUMMARY="step.md", GITHUB_OUTPUT="output"))
        Path("input").mkdir()
        Path("previous").mkdir()
        with gzip.open("snapshot.gz", "wt") as stream:
            for row in (dict(schema="socials-inventory-v1"), dict(id=41111, name="Marble Forest"),
                        dict(handle="@private", video_urls=["https://youtu.be/" + KNOWN], expired_video_ids=[OLDER]),
                        dict(steam=1, channels=1, video_urls=1, expired_video_ids=1)):
                print(json.dumps(row), file=stream)
        transform("snapshot.gz", "social.enc", key, "socials/input/" + tag)
        sync_plan.prepare("social.enc", tag, key, run, "input/channels.enc")

        calls = []

        def request(session, method, url, **kwargs):
            path = url.removeprefix(yt.SITE)
            payload = kwargs["json"] or {}
            calls.append((path, payload.get("videoId")))
            response = requests.Response()
            response.status_code = 200
            if path.startswith("/@private/videos?"):
                items = [dict(richItemRenderer=dict(content=dict(videoRenderer=dict(videoId=vid))))
                         for vid in (NEW, KNOWN, OLDER)]
                tab = dict(title="Videos", selected=True, content=dict(richGridRenderer=dict(contents=items)))
                data = dict(metadata=dict(channelMetadataRenderer=dict(externalId="UC" + "X" * 22)),
                            header=dict(continuationCommand=dict(token="about")),
                            contents=dict(twoColumnBrowseResultsRenderer=dict(tabs=[dict(tabRenderer=tab)])))
                body = 'ytInitialData = ' + json.dumps(data) + '; "INNERTUBE_CONTEXT":{}'
            elif path.startswith("/youtubei/v1/browse?"):
                body = json.dumps(dict(aboutChannelViewModel=dict(videoCountText="3 videos")))
            elif path.startswith("/playlist?"):
                response.status_code, body = 404, ""
            elif path == yt.VIDEO_WITH_DESCRIPTION:
                data = player(NEW, "Original title", "https://store.steampowered.com/app/41111/")
                del data["microformat"]
                body = json.dumps(data)
            elif path.startswith("/watch?v=" + NEW):
                data = player(NEW, "Unrelated updated title", "")
                data["videoDetails"]["viewCount"] = "222"
                body = "ytInitialPlayerResponse = " + json.dumps(data)
            elif path == yt.VIDEO_VIEWS:
                if os.environ["ROUND"] == "0":
                    response.status_code, body = 429, ""
                else:
                    body = json.dumps(dict(viewCountEntity=dict(viewCountNumber="0")))
            else:
                raise AssertionError("Unexpected URL")
            response._content = body.encode()
            return response

        self.enterContext(patch.object(requests.Session, "request", request))
        for slot in range(full_test.JOB_COUNT):
            for number in range(full_test.RETRY_PASSES + 1):
                os.environ.update(SLOT=str(slot), ROUND=str(number), BENCH_KEY=key)
                full_test.main()
                folder = Path(f"passes/socials-pass-{number}-slot-{slot}")
                folder.mkdir(parents=True)
                summary, data = Path(f"summary-{slot}.json"), Path(f"results-{slot}.enc")
                report = json.loads(summary.read_bytes())
                self.assertEqual(report["run_attempt"], 2)
                summary.replace(folder / summary)
                (Path("previous") / data).write_bytes(data.read_bytes())
                data.replace(folder / data)
                if not report["retry"]:
                    break
        self.assertEqual([vid for _, vid in calls if vid], [NEW, KNOWN, KNOWN])
        self.assertEqual(sum(path.startswith("/watch?v=" + NEW) for path, _ in calls), 1)
        self.assertNotIn(OLDER, str(calls))

        # Only an earlier attempt's unused trailing retry may be ignored.
        stale = Path("passes/socials-pass-2-slot-0")
        stale.mkdir()
        summary = stale / "summary-0.json"
        os.environ["BENCH_KEY"] = key
        for attempt in (2, 3, None, True):
            summary.write_text(json.dumps(dict(slot=0, round=2, run_attempt=attempt)))
            with self.assertRaises(SystemExit):
                verify_sync.main()
            self.assertFalse(Path("sync.enc").exists())
        summary.write_text(json.dumps(dict(slot=0, round=2, run_attempt=1)))
        verify_sync.main()
        report = json.loads(Path("summary.json").read_bytes())
        self.assertEqual(report["retry_jobs"], 1)
        self.assertEqual(report["primary"]["missing_dates"], 1)
        self.assertEqual(report["totals"]["missing_dates"], 0)
        self.assertEqual(report["totals"]["complete"], 1)
        transform("sync.enc", "sync.gz", key, "socials/output/" + run, decrypt=True)
        with gzip.open("sync.gz") as stream:
            header, record, footer = map(json.loads, stream)
        self.assertEqual(header, dict(schema="socials-output-v1", run_id=run, run_attempt=2, input_tag=tag))
        self.assertEqual(footer, dict(channels=1, new=1, refreshed=1))
        new, refresh = record["videos"]
        self.assertEqual((new["title"], new["views"], new["release_date"], new["steam_appids"]),
                         ("Original title", 17, "2026-12-24", [41111]))
        self.assertEqual(refresh, dict(video_id=KNOWN, views=0))
        self.assertNotIn("@private", logs.getvalue() + Path("step.md").read_text())
