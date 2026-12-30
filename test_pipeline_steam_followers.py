import json
import threading
import time
import unittest
from email.utils import formatdate
from http.client import IncompleteRead
from unittest.mock import Mock, patch

from catalog_pipeline import jobs
from catalog_pipeline.steam_discovery import SteamDiscovery
from catalog_pipeline.steam_followers import GameFollowers, game_count, observe_followers
from catalog_pipeline.steam_worker import SteamWorker
from test_pipeline_steam import fixture


GROUP = {'success':1, 'appid':10, 'is_ogg':True, 'member_count':0, 'group_name':'ignored'}


class SteamFollowersTests(unittest.TestCase):
    def setUp(self):
        self.source = GameFollowers()
        self.addCleanup(self.source.close)
        self.http = self.enterContext(patch('catalog_pipeline.steam_followers.HTTPSConnection'))
        self.response = self.http.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.length = 0
        self.response.read.return_value = json.dumps(GROUP).encode()

    def test_only_confirmed_game_group_counts_including_zero(self):
        self.assertEqual(game_count(10, GROUP), 0)
        self.assertEqual(game_count(10, dict(GROUP, member_count=12345)), 12345)
        for bad in (None, [], {}, dict(GROUP, success=0), dict(GROUP, appid=11),
                    dict(GROUP, appid=10.0), dict(GROUP, is_ogg=False), dict(GROUP, is_ogg=1)):
            self.assertIsNone(game_count(10, bad))
        for bad in (True, False, -1, 2**32, 3.5, '34', None):
            self.assertIsNone(game_count(10, dict(GROUP, member_count=bad)))

    def test_refresh_stamps_verified_response_only_on_game_row(self):
        worker = SteamWorker(1, None, followers=self.source, clock=lambda:0)
        worker.observed_at = 1800000000
        records = {'steam:10':{'row':{'appid':10, 'rating_count':17}, 'detail':{'appid':10}}}
        with patch('time.time', return_value=1800000012.5):
            worker.enrich_records(records, 100)
        fields = worker.submission_fields(records)
        self.assertEqual(fields, {'checked_at':1800000000, 'details':[{'appid':10}],
                                  'records':[{'appid':10, 'rating_count':17, 'followers':0,
                                              'followers_checked_at':1800000012}]})
        self.assertEqual(self.http.call_args.args, ('steamcommunity.com',))
        self.assertEqual(self.http.return_value.request.call_args.args,
                         ('GET', '/ogg/10/ajaxgetvanityandclanid/'))
        self.http.return_value.close.assert_called_once()

    def test_discovery_only_requests_new_verified_games(self):
        resolver = SteamDiscovery(1, None, followers=self.source)
        items = {10:fixture(), 11:dict(fixture(), appid=11, id=11, type=1)}
        with patch('catalog_pipeline.steam_discovery.fetch_items', return_value=items):
            rows, details, excluded, _ = resolver.resolve(
                ['steam:10','steam:11','steam:12'], ['steam:12'], time.monotonic()+100)
        self.assertEqual(rows['steam:10']['followers'], 0)
        self.assertIn('steam:11', excluded)
        self.assertNotIn('followers', details['steam:10'])
        self.assertEqual(self.http.call_count, 1)

    def test_bad_or_missing_responses_do_not_drop_listings_or_supply_zero(self):
        worker = SteamWorker(1, None, followers=self.source, clock=lambda:0)
        records = {'steam:10':{'row':{'appid':10}, 'detail':{'appid':10}}}
        for body in (TimeoutError(), IncompleteRead(b'{'), b'<html>', b' '*100_001, b'{}'):
            self.response.read.side_effect = [body]
            worker.enrich_records(records, 100)
            self.assertEqual(records['steam:10']['row'], {'appid':10})
        self.response.status = 302
        worker.enrich_records(records, 100)
        self.assertEqual(records['steam:10']['row'], {'appid':10})
        self.response.status = 200
        self.response.length = 12
        self.response.read.side_effect = None
        worker.enrich_records(records, 100)
        self.assertEqual(records['steam:10']['row'], {'appid':10})

    def test_partial_batch_keeps_verified_count_on_correct_game(self):
        # Both requests return the same official group. Only app 10 can use it.
        rows = [{'appid':20}, {'appid':10}]
        with observe_followers(self.source, rows, 2):
            pass
        self.assertEqual(rows[0], {'appid':20})
        self.assertEqual(rows[1]['followers'], 0)
        self.assertIn('followers_checked_at', rows[1])

    def test_rate_limit_stops_batch_and_carries_into_next_batch(self):
        self.response.status = 429
        self.response.getheader.return_value = '600'
        start = time.monotonic()
        rows = [{'appid':i} for i in range(1, 51)]
        with observe_followers(self.source, rows, 3):
            pass
        self.assertGreaterEqual(self.source.retry_at, start+600)
        self.assertLessEqual(self.http.call_count, 4)
        self.http.reset_mock()
        with observe_followers(self.source, rows, 3):
            pass
        self.http.assert_not_called()
        self.assertTrue(all(len(row)==1 for row in rows))

    def test_http_date_and_bad_retry_after_preserve_longest_pause(self):
        with patch('time.time', return_value=1800000000), patch('time.monotonic', return_value=10):
            self.source.pause(429, 'invalid')
            self.assertEqual(self.source.retry_at, 70)
            self.source.pause(429, formatdate(1800000300, usegmt=True))
            self.source.pause(403, None)
            self.assertEqual(self.source.retry_at, 310)

    def test_deadline_and_pool_bound_survive_stalled_responses(self):
        gate = threading.Event()
        active = threading.Barrier(5, timeout=2)
        def stalled(appid, deadline):
            active.wait()
            gate.wait(2)
            return 100, 1800000000
        self.source.read = Mock(side_effect=stalled)
        rows = [{'appid':i} for i in range(1, 51)]
        try:
            with observe_followers(self.source, rows, .1):
                active.wait()  # Four Community requests overlap regular listing work.
            with observe_followers(self.source, rows, .02):
                pass
            self.assertEqual(self.source.read.call_count, 4)
        finally:
            gate.set()
            self.source.pool.shutdown()
        self.assertTrue(all(len(row)==1 for row in rows))

    def test_jobs_share_one_follower_source_only_on_steam(self):
        with jobs.steam_sources('google_play') as sources:
            self.assertEqual(sources, {})
        with jobs.steam_sources('steam') as sources:
            refresh = SteamWorker(1, None, **sources)
            discovery = SteamDiscovery(1, None, **sources)
            self.assertIsInstance(refresh.followers, GameFollowers)
            self.assertIs(refresh.followers, discovery.followers)
