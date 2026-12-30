import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from catalog_pipeline import jobs
from catalog_pipeline.steam import listing_record
from catalog_pipeline.steam_developers import GameDevelopers, creator_count, developer_rows
from catalog_pipeline.steam_discovery import SteamDiscovery
from catalog_pipeline.steam_worker import SteamWorker
from test_pipeline_steam import fixture


PROFILE = {'success':1, 'creator_clan_id':4, 'name':'Company profile', 'followers':0}


def credit(name, clan):
    return {'name':name, 'creator_clan_account_id':clan}


def game(appid, *developers):
    return dict(fixture(), id=appid, appid=appid, screenshots={},
                basic_info={'developers':list(developers), 'publishers':[credit('Publisher', 5)]})


class DeveloperTests(unittest.TestCase):
    def setUp(self):
        self.source = self.enterContext(GameDevelopers())
        self.http = self.enterContext(patch('catalog_pipeline.steam_followers.HTTPSConnection'))
        self.response = self.http.return_value.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.length = 0
        self.response.read.return_value = json.dumps(PROFILE).encode()

    def test_only_explicit_developers_preserve_credit_order_and_standard_metadata(self):
        item = game(10, credit(' Dev A ', 4), credit('Unlinked', 0),
                    credit('Dev B', 7), credit('Another credit', 4))
        row, detail = listing_record(10, item, 1800000000, {})
        self.assertEqual(row['steam_developers'], [{'name':'Dev A', 'clan_id':4},
                                                  {'name':'Dev B', 'clan_id':7}])
        self.assertEqual(row['developer'], 'Dev A, Unlinked, Dev B, Another credit')
        self.assertNotIn('steam_developers', detail)
        self.assertNotIn('steam_developers', listing_record(10, game(10, {'name':'Unlinked'}),
                                                            1800000000, {})[0])
        self.http.assert_not_called()

    def test_invalid_clan_ids_and_names_are_never_looked_up(self):
        invalid = [credit('Studio', value) for value in (None, 0, -1, True, '4', 4.0, 2**32)]
        invalid += [credit(value, 4) for value in (' ', 'A\0B', 'é'*128, '\ud800', None)]
        self.assertEqual(developer_rows(game(10, *invalid)), [])
        self.assertEqual(developer_rows(game(10, *([credit('A', 4)]*101))), [])
        self.assertEqual(self.source.fetch([True, 0, '4', -1, 2**32]), {})
        self.http.assert_not_called()

    def test_exact_creator_identity_and_complete_profile_required(self):
        self.assertEqual(creator_count(4, PROFILE), 0)
        for field, values in [('creator_clan_id', [5, '4', 4.0, True]),
                              ('name', [None, '', ' ']), ('success', [True, 0, 1.0]),
                              ('followers', [None, '0', False, -1, 1.5, 2**32])]:
            for value in values:
                self.assertIsNone(creator_count(4, {**PROFILE, field:value}))
        self.assertIsNone(creator_count(4, {'success':1,'appid':4,'is_ogg':True,'member_count':50}))

    def test_batch_and_cross_batch_dedup_retain_zero_and_first_observation_time(self):
        with patch('time.time', return_value=1800000000.2):
            first = self.source.fetch([4, 4, 4])
        self.assertEqual(first, {4:{'followers':0, 'checked_at':1800000000}})
        first[4]['followers'] = 99
        self.assertEqual(self.source.fetch([4]), {4:{'followers':0, 'checked_at':1800000000}})
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.http.call_args.args, ('store.steampowered.com',))
        self.assertEqual(self.http.return_value.request.call_args.args,
                         ('GET', '/curator/4/ajaxgetcreatorhomeinfo/'))

    def test_refresh_and_discovery_reuse_count_but_keep_each_developer_credit(self):
        with jobs.steam_sources('steam') as sources:
            worker = SteamWorker(1, None, developers=sources['developers'],
                                 fetch_items_fn=lambda *a, **kw:{10:game(10, credit('Studio', 4))})
            worker.begin_batch()
            records, errors = worker.fetch_steam(['steam:10'], timeout=10)
            self.assertEqual(errors, {})
            worker.enrich_records(records, time.monotonic()+100)
            row = worker.submission_fields(records)['records'][0]
            self.assertNotIn('followers', row)
            self.assertEqual(row['steam_developers'][0]['followers'], 0)
            resolver = SteamDiscovery(1, None, developers=sources['developers'])
            with patch('catalog_pipeline.steam_discovery.fetch_items',
                       return_value={11:game(11, credit('Other label', 4))}):
                rows, _, _, _ = resolver.resolve(['steam:11'], [], time.monotonic()+100)
            self.assertEqual(rows['steam:11']['steam_developers'],
                             [dict(row['steam_developers'][0], name='Other label')])
            self.assertEqual(self.http.call_count, 1)

    def test_missing_profiles_keep_only_linked_credit_and_game_count(self):
        self.response.read.side_effect = TimeoutError()
        worker = SteamWorker(1, None, developers=self.source)
        row = {'appid':10, 'followers':200, 'followers_checked_at':1800000000,
               'steam_developers':[{'clan_id':4, 'name':'Dev'}]}
        worker.enrich_records({'steam:10':{'row':row, 'detail':{}}}, time.monotonic()+100)
        self.assertEqual(row['steam_developers'], [{'clan_id':4, 'name':'Dev'}])
        self.assertEqual(row['followers'], 200)
        self.assertEqual(self.source.cache, {})

    def test_rate_limit_pauses_new_creator_reads_without_discarding_cached_observations(self):
        cached = self.source.fetch([4])
        self.response.status = 429
        self.response.getheader.return_value = '300'
        start = time.monotonic()
        self.assertEqual(self.source.fetch([4, 9]), cached)
        self.assertGreaterEqual(self.source.retry_at, start+300)
        self.assertEqual(self.source.fetch([4, 10]), cached)
        self.assertEqual(self.http.call_count, 2)

    def test_deadline_and_concurrency_bound(self):
        started = threading.Barrier(3, timeout=2)
        gate = threading.Event()
        def stalled(clan_id, deadline):
            started.wait()
            gate.wait(2)
            return 100, 1800000000
        self.source.read = Mock(side_effect=stalled)
        try:
            with self.source.observations(range(1,101), .1) as results:
                started.wait()
            self.assertEqual(results, {})
            self.assertEqual(self.source.read.call_count, 2)
        finally:
            gate.set()
            self.source.pool.shutdown()
        self.assertEqual(self.source.cache, {})
