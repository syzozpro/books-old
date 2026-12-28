"""Exercise the matcher's collector boundary, including encrypted retries."""
from contextlib import chdir, redirect_stdout
from datetime import datetime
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
from socials import collect_channel as yt, full_test as batch
from socials.steam_match import SteamMatcher
from socials.test_incremental import KNOWN, NEW, OLDER, PATH, playlist


GAMES = {41111: "Marble Forest", 52222: "Clockwork Garden"}
SECOND, THIRD = "new00000002", "new00000003"
SECRET_TEXT = "description must never leave the parser"


def player(vid, title, description):
    return {"videoDetails": {
                "videoId": vid, "title": title, "viewCount": "17",
                "thumbnail": {"thumbnails": [{"url": "https://i.ytimg.com/thumbnail.jpg"}]},
                "shortDescription": description,
            }, "microformat": {"playerMicroformatRenderer": {"publishDate": "2026-12-24"}}}


def metadata(vid, title, description):
    return {"currentVideoEndpoint": {"watchEndpoint": {"videoId": vid}}, "contents": {
        "videoPrimaryInfoRenderer": {"title": {"runs": [{"text": title}]},
                                     "dateText": {"simpleText": "Dec 24, 2026"},
                                     "viewCount": {"videoViewCountRenderer": {"originalViewCount": "17"}}},
        "videoSecondaryInfoRenderer": {"attributedDescription": {"content": description}}}}


def panels(*pairs):
    rows = [{"listItemViewModel": {"title": {"content": label}, "trailingLabel": {"content": value}}}
            for label, value in pairs]
    layout = {"linearLayoutViewModel": {"items": [{}, {"listViewModel": {"listItems": rows}}]}}
    details = {"items": [{}, {"itemSectionRenderer": {"contents": [layout]}}]}
    return [{}, {"engagementPanelSectionListRenderer": {
        "content": {"structuredDescriptionContentRenderer": details}}}]


class SteamCollectionTest(unittest.TestCase):
    def test_duplicate_game_names_use_year_from_matching_card_only(self):
        from socials.sync_plan import SteamGames, add_game
        games = SteamGames()
        add_game(games, 1883400, "The Exodus", 2022)
        add_game(games, 3230960, "EXODUS", 2027)
        add_game(games, 2293540, "Exodus", 2024)
        item = metadata(NEW, "I Played The EXODUS Demo", "")
        item["engagementPanels"] = panels(("Game", "Exodus"))
        contents = yt.description_nodes(item, yt.CARD_ROWS.split("/cardViewModel")[0])[0]
        def card(name, year):
            rows = [{"metadataParts": [{"text": {"content": value}}]} for value in (name, year)]
            node = {"metadataRows": rows}
            for part in reversed(yt.CARD_ROWS.split("/contents/")[1].split("/")):
                node = {part: node}
            return node
        contents.update(card("Different game", "2027"))
        self.assertNotIn("GameYear", yt.description_details(item))
        contents.update(card(" EXODUS ", " 2027 "))
        with patch.object(yt, "fetch", return_value=item) as fetch:
            result = yt.enrich({"video_id": NEW}, {}, matcher=SteamMatcher(games))
        self.assertEqual(result["steam_appids"], [3230960])
        self.assertEqual(fetch.call_count, 1)
        add_game(games, 100, "Exodus", 2027)
        self.assertEqual(SteamMatcher(games).match("The Exodus Demo", game="Exodus", game_year=2027), [])

    def test_game_and_premiere_date_in_one_request(self):
        item = metadata(NEW, "Marble Forest", "Steam App ID: 41111")
        item["contents"]["videoPrimaryInfoRenderer"]["dateText"] = {
            "simpleText": "Premiere in progress. Started 29 minutes ago"}
        item["engagementPanels"] = panels(("Date", "Dec 27, 2026"), ("Music", "Marble Forest"),
                                          ("Game", "Clockwork Garden"), ("Game", "Clockwork Garden"))
        with patch.object(yt, "fetch", return_value=item) as fetch:
            video = yt.enrich({"video_id": NEW}, {}, matcher=self.matcher)
        fetch.assert_called_once_with(yt.VIDEO_METADATA, {"context": {}, "videoId": NEW})
        self.assertIn("listItemViewModel(title/content,trailingLabel/content)", yt.VIDEO_METADATA)
        self.assertEqual(video["release_date"], "2026-12-27")
        self.assertNotIn("release_date_estimated", video)
        self.assertEqual(video["steam_appids"], [52222])
        self.assertNotIn("Clockwork Garden", json.dumps(video))

    def test_invalid_or_conflicting_game_rows_fall_back(self):
        item = metadata(NEW, "Marble Forest", "Steam App ID: 41111")
        item["recommendations"] = panels(("Game", "Clockwork Garden"))
        for panel in (None, [None], panels(("Music", "Clockwork Garden")), panels(("Game", None)),
                      panels(("Game", "Clockwork Garden"), ("Game", "Marble Forest")),
                      panels(("Game", "Clockwork Garden II"))):
            item["engagementPanels"] = panel
            with patch.object(yt, "fetch", return_value=item):
                result = yt.enrich({"video_id": NEW}, {}, matcher=self.matcher)
            self.assertEqual(result["steam_appids"], [41111])
            self.assertEqual(result["release_date"], "2026-12-24")

    def test_null_counter_labels_use_verified_fallback(self):
        for label in (None, [], {"simpleText": None}):
            data = {"viewCountEntity": {"unlabeledViewCountValue": label}}
            with patch.object(yt, "fetch", side_effect=[data, metadata(KNOWN, "", "")]):
                self.assertEqual(yt.video_views(KNOWN, {}), 17)

    def test_known_counter_only_fallback_verifies_zero_and_identity(self):
        for raw, expected in (("0", 0), (0, 0), ("1245", 1245), ("1.2K", None), (None, None)):
            second = metadata(KNOWN, "unused", "")
            second["contents"]["videoPrimaryInfoRenderer"]["viewCount"]["videoViewCountRenderer"]["originalViewCount"] = raw
            with patch.object(yt, "fetch", side_effect=[{}, second]) as fetch:
                if expected is None:
                    with self.assertRaises(ValueError):
                        yt.video_views(KNOWN, {})
                else:
                    self.assertEqual(yt.video_views(KNOWN, {}), expected)
                self.assertEqual([c.args[0] for c in fetch.call_args_list], [yt.VIDEO_VIEWS, yt.VIDEO_COUNTER])
        with patch.object(yt, "fetch", side_effect=[{}, metadata(NEW, "", "")]), self.assertRaises(ValueError):
            yt.video_views(KNOWN, {})
        with patch.object(yt, "fetch", side_effect=requests.HTTPError()) as fetch:
            with self.assertRaises(requests.HTTPError):
                yt.video_views(KNOWN, {})
            fetch.assert_called_once()

    def setUp(self):
        self.enterContext(patch("requests.Session.request", side_effect=AssertionError("offline")))
        self.matcher = SteamMatcher(GAMES)

    def test_metadata_preserves_appid_and_link_order_after_emoji(self):
        prefix = "🎮 Steam App ID: 41111\n"
        label = "https://store.steampowered.com/app/52..."
        item = metadata(NEW, "No title match", prefix + label)
        primary = item["contents"]["videoPrimaryInfoRenderer"]
        primary["viewCount"]["videoViewCountRenderer"]["originalViewCount"] = "0"
        description = item["contents"]["videoSecondaryInfoRenderer"]["attributedDescription"]
        description["commandRuns"] = [{
            "startIndex": len(prefix.encode("utf-16-le")) // 2, "length": len(label),
            "onTap": {"innertubeCommand": {"urlEndpoint": {
                "url": "/redirect?q=https%3A%2F%2Fstore.steampowered.com%2Fapp%2F52222"}}}}]
        row = {"video_id": NEW, "thumbnail_url": "https://i.ytimg.com/playlist.jpg"}
        with patch.object(yt, "fetch", return_value=item) as fetch:
            video = yt.enrich(row, {}, matcher=self.matcher)
        fetch.assert_called_once_with(yt.VIDEO_METADATA, {"context": {}, "videoId": NEW})
        self.assertEqual(video["steam_appids"], [41111, 52222])
        self.assertEqual(video["thumbnail_url"], row["thumbnail_url"])
        self.assertEqual(video["views"], 0)
        self.assertNotIn("description", json.dumps(video))

    def test_player_only_for_missing_exact_metadata(self):
        item = metadata(NEW, "Marble Forest", "Steam App ID: 52222")
        item["contents"]["videoPrimaryInfoRenderer"]["viewCount"] = {"simpleText": "1.2K"}
        with patch.object(yt, "fetch", side_effect=[item, player(NEW, "Marble Forest", "")]) as fetch:
            video = yt.enrich({"video_id": NEW}, {}, matcher=self.matcher)
        self.assertEqual([c.args[0] for c in fetch.call_args_list],
                         [yt.VIDEO_METADATA, yt.VIDEO_WITH_DESCRIPTION])
        self.assertEqual(video["views"], 17)
        self.assertEqual(video["steam_appids"], [52222])
        with patch.object(yt, "fetch", return_value=item) as fetch:
            with self.assertRaises(ValueError):
                yt.enrich({"video_id": SECOND}, {}, matcher=self.matcher)
        self.assertEqual(fetch.call_count, 1)

    def test_worker_plan_mixed_results_and_retry(self):
        self.enterContext(patch.object(batch, "retry_context", return_value={}))
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.object(batch, "sleep"))
        self.enterContext(patch.object(batch, "discover", return_value=playlist(NEW, SECOND, THIRD, KNOWN, OLDER)))
        key = "test" * 10
        self.enterContext(patch.dict(os.environ, GITHUB_OUTPUT="", GITHUB_STEP_SUMMARY="", SLOT="0",
                                     GITHUB_RUN_ID="711", GITHUB_RUN_ATTEMPT="3", SOCIALS_SYNC="true"))
        Path("input").mkdir()
        Path("previous").mkdir()
        with gzip.open("plan.gz", "wt") as out:
            json.dump(dict(schema="socials-plan-v2", games=list(GAMES.items()),
                           inventory={PATH: [KNOWN]}, expired={PATH: [OLDER]}), out)
        transform("plan.gz", "input/channels.enc", key, "socials/plan/711")
        fetch = self.enterContext(patch.object(yt, "fetch", side_effect=[
            metadata(NEW, "Marble Forest", SECRET_TEXT + "\nhttps://store.steampowered.com/app/52222/"),
            metadata(SECOND, "Marble Forest - Gameplay", "Clockwork Garden"),
            metadata(THIRD, "An unrelated upload", "Marble Forest"),
            requests.Timeout(), {"viewCountEntity": {"viewCountNumber": "0"}},
        ]))
        logs = self.enterContext(redirect_stdout(StringIO()))
        for n in (0, 1):
            os.environ.update(BENCH_KEY=key, ROUND=str(n))
            batch.main()
            summary = json.loads(Path("summary-0.json").read_text())
            self.assertEqual(summary["run_attempt"], 3)
            self.assertIs(summary["retry"], n == 0)
            self.assertEqual(summary["totals"]["matched"], 2)
            self.assertEqual(summary["totals"]["unmatched"], 1)
            self.assertEqual(summary["totals"]["refreshed"], n)
            transform("results-0.enc", "check.gz", key, f"socials-711-0-{n}", decrypt=True)
            with gzip.open("check.gz") as saved:
                record = json.load(saved)
            self.assertNotIn(SECRET_TEXT, json.dumps(record) + logs.getvalue())
            self.assertNotIn(OLDER, json.dumps(record))
            self.assertEqual([v["steam_appids"] for v in record["videos"][:3]], [[52222], [41111], []])
            Path("results-0.enc").replace("previous/results-0.enc")
        self.assertEqual(record["videos"][-1], {"video_id": KNOWN, "views": 0})
        self.assertEqual([c.args[0] for c in fetch.call_args_list],
                         [yt.VIDEO_METADATA] * 3 + [yt.VIDEO_VIEWS] * 2)
        self.assertEqual([c.args[1]["videoId"] for c in fetch.call_args_list],
                         [NEW, SECOND, THIRD, KNOWN, KNOWN])

    def test_watch_fallback_uses_real_link_instead_of_truncated_display(self):
        link = {"urlEndpoint": {"url": "/redirect?q=https%3A%2F%2Fstore.steampowered.com%2Fapp%2F52222"}}
        data = {"currentVideoEndpoint": {"watchEndpoint": {"videoId": NEW}}, "contents": {
            "videoPrimaryInfoRenderer": {"title": {"runs": [{"text": "Marble Forest"}]},
                                         "videoViewCountRenderer": {"originalViewCount": "42"}},
            "videoSecondaryInfoRenderer": {"attributedDescription": {
                "content": "store.steampowered.com/app/52...", "commandRuns": [{"onTap": link}]}}}}
        html = "ytInitialData = " + json.dumps(data)
        video = yt.watch_record(NEW, html, matcher=self.matcher)
        self.assertEqual(video["steam_appids"], [52222])
        self.assertNotIn("redirect", json.dumps(video))
        complete = player(NEW, "Marble Forest", "")
        combined = "ytInitialPlayerResponse = " + json.dumps(complete) + ";\n" + html
        video = yt.watch_record(NEW, combined, matcher=self.matcher)
        self.assertEqual(video["steam_appids"], [52222])
        self.assertEqual(video["views"], 17)

    def test_partial_player_link_survives_missing_counter_only_for_same_video(self):
        data = {"currentVideoEndpoint": {"watchEndpoint": {"videoId": NEW}}, "contents": {
            "videoPrimaryInfoRenderer": {"title": {"runs": [{"text": "Marble Forest"}]},
                                         "videoViewCountRenderer": {"originalViewCount": "42"}}}}
        html = "ytInitialData = " + json.dumps(data)
        for vid, expected in ((NEW, [52222]), (SECOND, [41111])):
            partial = player(vid, "Marble Forest", "https://store.steampowered.com/app/52222/")
            del partial["videoDetails"]["viewCount"]
            with patch.object(yt, "fetch", side_effect=[partial, html]):
                video = yt.video_info(NEW, {}, matcher=self.matcher)
            self.assertEqual(video["steam_appids"], expected)
            self.assertEqual(video["views"], 42)

    def test_all_expired_does_not_reacquire_metadata(self):
        sample = batch.Sample(PATH, [], expired=[OLDER], matcher=self.matcher)
        with patch.object(batch, "discover", return_value=playlist(OLDER)), patch.object(yt, "fetch") as fetch:
            sample.collect()
        fetch.assert_not_called()
        restored = batch.Sample.restore(sample.record(), [], expired=[OLDER], matcher=self.matcher)
        self.assertFalse(restored.needs_retry())
        self.assertEqual(restored.record()["videos"], [])

    def test_date_retries_do_not_move_observation_across_utc_midnight(self):
        self.enterContext(patch.object(batch, "retry_context", return_value={}))
        first = "2026-12-24T23:59:45+00:00"
        later = "2026-12-25T00:10:00+00:00"
        item = metadata(NEW, "Marble Forest", "")
        del item["contents"]["videoPrimaryInfoRenderer"]["dateText"]
        sample = batch.Sample(PATH, [], matcher=self.matcher)
        with patch.object(batch, "datetime") as clock, \
             patch.object(batch, "discover", return_value=playlist(NEW)), \
             patch.object(yt, "fetch", return_value=item), \
             patch.object(batch, "video_date", side_effect=[
                 requests.Timeout(), {"views": 99, "release_date": "2026-12-24"}]):
            clock.now.return_value = datetime.fromisoformat(first)
            sample.collect()
            clock.now.return_value = datetime.fromisoformat(later)
            for _ in range(2):
                self.assertTrue(sample.needs_retry())
                sample = batch.Sample.restore(sample.record(), [], matcher=self.matcher)
                sample.collect()
                self.assertEqual(sample.record()["collected_at"], first)
                self.assertEqual(sample.videos[NEW]["views"], 17)
        self.assertFalse(sample.needs_retry())
        self.assertEqual(sample.videos[NEW]["release_date"], "2026-12-24")
