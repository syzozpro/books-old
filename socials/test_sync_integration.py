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
from socials.steam_match import SteamMatcher
from socials.test_incremental import NEW, KNOWN, OLDER, card


EXACT, ESTIMATED, INCOMPLETE = "new00000002", "new00000003", "new00000004"


def metadata(vid):
    primary = dict(title=dict(runs=[dict(text="Original title")]),
                   viewCount=dict(videoViewCountRenderer=dict(originalViewCount="17")))
    if vid == EXACT:
        primary["dateText"] = dict(simpleText="2026-12-23")
    elif vid == ESTIMATED:
        primary["dateText"] = dict(simpleText="4 hours ago")
    elif vid == INCOMPLETE:
        primary["dateText"] = dict(simpleText="3 months ago")
    private = "Description stays private"
    endpoint = dict(urlEndpoint=dict(url="https://store.steampowered.com/app/41111/"))
    description = dict(content=private + " link", commandRuns=[
        dict(startIndex=len(private) + 1, length=4, onTap=dict(innertubeCommand=endpoint))])
    items = [dict(videoPrimaryInfoRenderer=primary),
             dict(videoSecondaryInfoRenderer=dict(attributedDescription=description))]
    return dict(currentVideoEndpoint=dict(watchEndpoint=dict(videoId=vid)),
                contents=dict(twoColumnWatchNextResults=dict(results=dict(results=dict(contents=items)))))


class SyncIntegrationTest(unittest.TestCase):
    def test_verifier_requires_complete_dates_or_explicit_null(self):
        video = dict(card(NEW), views=0, steam_appids=[])
        verify_sync.check_new(dict(video, release_date=None), {})
        for fields in ({}, {"release_date": "2026-12"}, {"release_date": "2026-02-30"},
                       {"release_date": "4 hours ago"}, {"release_date": None, "release_date_estimated": True}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                verify_sync.check_new({**video, **fields}, {})

    def test_snapshot_to_host_with_date_and_count_retries(self):
        self.snapshot_to_host(429)

    def test_public_403_retries_same_endpoint_in_next_job(self):
        self.snapshot_to_host(403)

    def snapshot_to_host(self, blocked):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        pause = self.enterContext(patch.object(full_test, "sleep"))
        self.enterContext(patch.object(full_test, "time", return_value=1000))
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
                         for vid in (NEW, EXACT, ESTIMATED, INCOMPLETE, KNOWN, OLDER)]
                tab = dict(title="Videos", selected=True, content=dict(richGridRenderer=dict(contents=items)))
                data = dict(metadata=dict(channelMetadataRenderer=dict(externalId="UC" + "X" * 22)),
                            header=dict(continuationCommand=dict(token="about")),
                            contents=dict(twoColumnBrowseResultsRenderer=dict(tabs=[dict(tabRenderer=tab)])))
                body = 'ytInitialData = ' + json.dumps(data) + '; "INNERTUBE_CONTEXT":{}'
            elif path.startswith("/youtubei/v1/browse?"):
                body = json.dumps(dict(aboutChannelViewModel=dict(videoCountText="6 videos")))
            elif path.startswith("/playlist?"):
                response.status_code, body = 404, ""
            elif path == yt.VIDEO_METADATA:
                body = json.dumps(metadata(payload["videoId"]))
            elif path == yt.VIDEO_DATE:
                body = json.dumps(dict(actions=[dict(updateDateTextAction=dict(
                    dateText=dict(simpleText="Premiered Dec 24, 2026")))]))
            elif path == yt.VIDEO_VIEWS:
                if os.environ["ROUND"] == "0":
                    response.status_code, body = blocked, ""
                    response.headers["Retry-After"] = "60"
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
        self.assertTrue(yt.VIDEO_METADATA.startswith("/youtubei/v1/next?"))
        self.assertEqual([(path, vid) for path, vid in calls if vid],
                         [(yt.VIDEO_METADATA, vid) for vid in (NEW, EXACT, ESTIMATED, INCOMPLETE)]
                         + [(yt.VIDEO_VIEWS, KNOWN), (yt.VIDEO_DATE, NEW),
                            (yt.VIDEO_DATE, INCOMPLETE), (yt.VIDEO_VIEWS, KNOWN)])
        self.assertFalse(any(path.startswith("/watch") for path, _ in calls))
        self.assertNotIn(OLDER, str(calls))
        pause.assert_called_once_with(60)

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
        self.assertEqual(report["responses"], {"http_403": int(blocked == 403), "http_429": int(blocked == 429)})
        self.assertEqual(report["primary"]["missing_dates"], 2)
        self.assertEqual(report["primary"]["dated"], 2)
        self.assertEqual(report["primary"]["estimated_dates"], 1)
        self.assertEqual(report["totals"]["missing_dates"], 0)
        self.assertEqual(report["totals"]["dated"], 4)
        self.assertEqual(report["totals"]["estimated_dates"], 1)
        self.assertEqual(report["totals"]["complete"], 1)
        transform("sync.enc", "sync.gz", key, "socials/output/" + run, decrypt=True)
        with gzip.open("sync.gz") as stream:
            header, record, footer = map(json.loads, stream)
        self.assertEqual(header, dict(schema="socials-output-v1", run_id=run, run_attempt=2, input_tag=tag))
        self.assertEqual(footer, dict(channels=1, new=4, refreshed=1))
        new, exact, estimated, repaired, refresh = record["videos"]
        self.assertEqual((new["title"], new["views"], new["release_date"], new["steam_appids"]),
                         ("Original title", 17, "2026-12-24", [41111]))
        self.assertEqual(exact["release_date"], "2026-12-23")
        self.assertNotIn("release_date_estimated", exact)
        self.assertIs(estimated["release_date_estimated"], True)
        self.assertRegex(estimated["release_date"], r"^\d{4}-\d\d-\d\d$")
        self.assertEqual(repaired["release_date"], "2026-12-24")
        self.assertNotIn("release_date_estimated", repaired)
        self.assertEqual(refresh, dict(video_id=KNOWN, views=0))
        self.assertNotIn("@private", logs.getvalue() + Path("step.md").read_text())
        self.assertNotIn("Description stays private", json.dumps(record) + logs.getvalue())

    def test_metadata_stops_immediately_and_only_401_is_terminal(self):
        for status in (401, 403, 429):
            with self.subTest(status=status):
                sample = full_test.Sample("/@private", [], matcher=SteamMatcher({41111: "Marble Forest"}))
                sample.channel = dict(subscriber_count=None, total_videos=1)
                sample.rows, sample.source = [dict(video_id=NEW)], "videos"
                sample.context, sample.discovered = {}, 1
                response = requests.Response()
                response.status_code = status
                response.headers["Retry-After"] = "60"
                with patch.object(requests.Session, "request", return_value=response) as fetch, \
                     patch.object(full_test, "time", return_value=1000):
                    sample.collect()
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(fetch.call_args.args[1], yt.SITE + yt.VIDEO_METADATA)
                self.assertEqual(sample.errors, {NEW: f"http_{status}"})
                restored = full_test.Sample.restore(sample.record(), [])
                self.assertEqual(sample.needs_retry(), status in (403, 429))
                self.assertEqual(restored.needs_retry(), status in (403, 429))
                if status in (403, 429):
                    self.assertEqual(restored.retry_after, 1060)
