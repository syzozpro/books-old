"""Offline checks for the manual Steam developer workflow and its encrypted files."""
from contextlib import chdir
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from catalog_pipeline import steam_developer_backfill as job
from catalog_pipeline.artifact_jobs import unpack


def assignment():
    return dict(cycle=199, provider='steam', slot=1, claims=[
        dict(cycle=199, provider='steam', batch=1, state='claimed',
             games=[{'package': f'steam:{i}'} for i in range(1, 6)])])


def item(appid, clan):
    return dict(id=appid, appid=appid, success=1, type=0, item_type=0,
                name='Game', platforms={'windows': True},
                basic_info={'developers': [{'name': 'Dev', 'creator_clan_account_id': clan}],
                            'publishers': [{'name': 'Publisher', 'creator_clan_account_id': 77}]})


class DeveloperBackfillTests(unittest.TestCase):
    def test_workflow_targets(self):
        for target in ('developers', 'games'):
            with patch.object(job, 'run') as run:
                job.main(['--cycle','199','--slot','0','--target',target])
                run.assert_called_once_with(199, 0, target)

    def test_gap_fill_skips_new_batches_on_pause_and_keeps_zero(self):
        source = Mock()
        source.paused.side_effect = [False, True]
        def observe(client, rows, timeout):
            rows[0].update(followers=0, followers_checked_at=123)
            from contextlib import nullcontext
            return nullcontext()
        with patch.object(job, 'observe_followers', side_effect=observe) as fetch:
            rows, stats = job.collect_missing(list(range(1, 40)), source)
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(stats, dict(assigned=39, observed=1))
        self.assertEqual(rows[0]['followers'], 0)
        self.assertEqual(rows[-1], dict(appid=39))

    def test_listing_credit_normalization(self):
        listing = item(1, 9)
        listing['basic_info']['developers'].extend([{'name':' Vivid '},{'name':''}])
        with patch.object(job, 'fetch_items', return_value={1:listing}):
            self.assertEqual(next(job.read_credits([1],dict(listed=0,missing_listings=0,linked_games=0)))['developer'], 'Dev, Vivid')

    def test_foreign_batch_and_duplicate_app_rejected(self):
        bad = assignment()
        bad['claims'][0]['batch'] = 2
        with self.assertRaises(ValueError):
            job.assigned_ids(bad, 199, 1)
        bad = assignment()
        bad['claims'][0]['games'].append({'package': 'steam:1'})
        with self.assertRaises(ValueError):
            job.assigned_ids(bad, 199, 1)
        with self.assertRaises(ValueError):
            job.assigned_ids(assignment(), 200, 1)

    def test_encrypted_round_trip(self):
        env = dict(STEAM_SYNC_TOKEN='x' * 32, GITHUB_SHA='a' * 40, GITHUB_RUN_ID='12345',
                   GITHUB_RUN_ATTEMPT='2')
        data = json.dumps(assignment()).encode()
        items = {1:item(1, 7), 2:item(2, 7), 3:item(3, 8), 4:item(40, 11), 5:item(5, None)}
        with tempfile.TemporaryDirectory() as folder, chdir(folder), patch.dict(os.environ, env):
            Path('input.gz').write_bytes(gzip.compress(data))
            job.transform('input.gz', 'slot-1.enc', env['STEAM_SYNC_TOKEN'], 'input/199/steam/slot-1')
            with patch.object(job, 'fetch_items', return_value=items) as browse, \
                 patch.object(job.GameDevelopers, 'read', side_effect=lambda i, d: (0, 1700000000) if i == 7 else None) as read, \
                 patch('catalog_pipeline.steam_followers.GameFollowers.read', side_effect=AssertionError) as game:
                job.run(199, 1)
            game.assert_not_called()
            self.assertCountEqual([call.args[0] for call in read.call_args_list], [7, 8])
            self.assertEqual(browse.call_args.kwargs['data_request'],
                             {'include_basic_info': True, 'include_platforms': True})
            unpack('result.enc', 'output', 'developers/199/steam/1', {'manifest.json','developers.jsonl'})
            meta = json.loads(Path('output/manifest.json').read_text())
            output = Path('output/developers.jsonl')
            self.assertEqual(meta['github'], dict(sha='a' * 40, run_id='12345', attempt=2))
            self.assertEqual(meta['input_sha256'], hashlib.sha256(data).hexdigest())
            self.assertEqual(meta['sha256'], job.digest(output))
            self.assertEqual([meta[k] for k in ('assigned','listed','linked_games','developers','observed')],
                             [5, 4, 3, 2, 1])
            rows = [json.loads(line) for line in output.read_text().splitlines()]
            self.assertEqual([r['appid'] for r in rows], [1, 2, 3, 4, 5])
            for row in rows[:2]:
                self.assertEqual(row['developers'],
                                 [dict(name='Dev', clan_id=7, followers=0, checked_at=1700000000)])
            self.assertEqual(rows[2]['developers'], [dict(name='Dev', clan_id=8)])
            self.assertEqual(rows[2]['developer'], 'Dev')
            self.assertEqual(rows[3]['developers'], [])
            self.assertEqual(rows[4]['developers'], [])

    def test_retry_only_missing_then_preserve_credits_on_cooldown(self):
        source = Mock()
        source.paused.return_value = True
        with patch.object(job, 'fetch_items', side_effect=[{1:item(1, 9)}, OSError(), {}]) as fetch, \
             patch.object(job.time, 'sleep'):
            rows, stats = job.collect([1, 2], source)
        self.assertEqual([c.args[0] for c in fetch.call_args_list], [[1, 2], [2], [2]])
        self.assertEqual(rows[0]['developers'], [dict(name='Dev', clan_id=9)])
        self.assertEqual(rows[1]['developers'], [])
        self.assertEqual([stats[k] for k in ('request_errors','missing_listings','skipped_cooldown')], [1,1,1])
        source.fetch.assert_not_called()

    def test_dedup_across_batches(self):
        source = Mock()
        source.paused.return_value = False
        source.fetch.return_value = {}
        with patch.object(job, 'fetch_items', side_effect=lambda ids, **kw: {i:item(i, i % 31 + 1) for i in ids}) as fetch:
            rows, stats = job.collect(list(range(1, 102)), source)
        self.assertEqual(len(rows), 101)
        self.assertEqual([len(c.args[0]) for c in fetch.call_args_list], [50, 50, 1])
        self.assertEqual(stats['developers'], 31)
        self.assertEqual([i for c in source.fetch.call_args_list for i in c.args[0]], list(range(1, 32)))


if __name__ == '__main__':
    unittest.main()
