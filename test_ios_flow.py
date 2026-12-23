"""Offline workflow tests using real encrypted files, never Apple's network."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cryptography.exceptions import InvalidTag

from catalog_pipeline import ios_discovery, ios_flow as flow, ios_metadata


def game(app, country='us'):
    return dict(state='game', record=dict(id=app, country=country, platform='ios'))


class Flow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        env = patch.dict(os.environ, dict(STEAM_SYNC_TOKEN='s' * 40, PIPELINE_CYCLE='42',
                                         GITHUB_OUTPUT='outputs', DISPATCH_KEY='testkey',
                                         IOS_MODE='full', IOS_COUNTRY='US', IOS_LIMIT='0',
                                         IOS_ENRICH='auto', WORKER_SLOT='0', IOS_STOPPED='false'))
        env.start()
        self.addCleanup(env.stop)

    def outputs(self):
        return {k: json.loads(v) for k, v in
                (line.split('=', 1) for line in Path('outputs').read_text().splitlines())}

    def read(self, name, kind=None):
        with flow.envelope(name + '.enc', kind or name, read=True) as src:
            return [json.loads(line) for line in src]

    def assignment(self, rows):
        with flow.envelope('assignment.enc', 'assignment') as dest:
            for app, country in rows:
                flow.emit(dest, dict(id=str(app), country=country))
        flow.prepare()
        os.environ['IOS_SLOTS'] = json.dumps(self.outputs()['slots'])
        os.environ['IOS_BATCHES'] = str(self.outputs()['batches'])
        flow.schedule()
        os.environ['IOS_SCHEDULE'] = json.dumps(self.outputs()['schedule'])

    def worker(self, slot=0):
        os.environ['WORKER_SLOT'] = str(slot)
        Path(f'partitions/{slot}.enc').replace(f'{slot}.enc')
        flow.work()
        return self.read('result', f'result:{slot}')

    @patch.object(ios_metadata, 'enrich', create=True)
    @patch.object(ios_metadata, 'lookup')
    @patch.object(ios_discovery, 'collect_charts')
    def test_smoke(self, charts, lookup, enrich):
        os.environ.update(IOS_MODE='smoke', IOS_LIMIT='2')
        chart = dict(at=1000, positions={'123': 1})
        charts.return_value = dict(market='US', charts={'topfree': chart},
                                   failures={}, stopped=False, seeds=dict.fromkeys(['123','124','125'], 'US'))
        lookup.return_value = {'123': game('123')}
        enrich.side_effect = lambda record: dict(record, title='Example')
        flow.prepare()
        self.assertEqual([0], self.outputs()['slots'])
        self.assertEqual(chart, self.read('charts')[0]['charts']['topfree'])
        os.environ['IOS_SLOTS'] = '[0]'
        flow.collect()
        lookup.assert_called_once_with(['123', '124'], 'us')
        rows = self.worker()
        self.assertEqual('Example', rows[0]['record']['title'])
        self.assertEqual('unknown', rows[1]['state'])
        with self.assertRaises(InvalidTag):
            self.read('result', 'result:1')
        os.environ['DISPATCH_KEY'] = 'other'
        with self.assertRaises(InvalidTag):
            self.read('plan')

    def test_sixty_slots(self):
        self.assignment((n, 'us') for n in range(1, 12001))
        self.assertEqual(list(range(60)), self.outputs()['slots'])
        self.assertEqual(60, self.outputs()['batches'])
        rows = self.read('plan')
        self.assertEqual(12000, len(set(row['id'] for row in rows)))
        for slot in range(60):
            self.assertEqual(200, sum(row['slot'] == slot for row in rows))

    def test_uneven_seed_sized_batch(self):
        self.assignment((n, 'us') for n in range(1, 2922))
        self.assertEqual(list(range(15)), self.outputs()['slots'])
        rows=self.read('plan')
        self.assertEqual(2921, len({r['id'] for r in rows}))
        self.assertEqual({121,200},{sum(r['slot']==s for r in rows) for s in range(15)})

    def test_duplicates_rejected(self):
        with self.assertRaises(ValueError):
            self.assignment([(123, 'us'), (123, 'cn')])
        self.assertFalse(Path('plan.enc').exists())

    def test_shared_lookup_schedule(self):
        for batches in [1, 20, 51, 60, 287, 305, 480]:
            slots = min(60,batches)
            calls=[]
            for slot in range(slots):
                count=len(range(slot,batches,slots))
                t=flow.lookup_window(1000,batches,slot,count,999)
                calls.extend([t]*count)
                self.assertGreater(flow.lookup_window(1000,batches,slot,count,t+10),t+10)
            self.assertEqual(len(calls),batches)
            self.assertTrue(all(b-a-6>=60 for a,b in zip(calls,calls[20:])))

    @patch.object(ios_discovery, 'collect_sitemaps')
    def test_discovery(self, discover):
        os.environ.update(IOS_MODE='discovery', IOS_LIMIT='2')
        discover.return_value = dict(seeds={'999': 'GB'}, failures={'shard': 500}, complete=False)
        flow.prepare()
        discover.assert_called_once_with('ios-sitemaps', limit=2)
        self.assertFalse(self.outputs()['collect'])
        self.assertFalse(self.read('status')[0]['complete'])
        self.assertEqual([dict(id='999', country='GB', slot=-1)], self.read('plan'))

    @patch.object(flow.time, 'sleep')
    @patch.object(ios_metadata, 'lookup')
    def test_partial_lookups(self, lookup, sleep):
        os.environ['IOS_MODE'] = 'seed'
        with patch.object(ios_discovery, 'collect_charts', return_value=dict(
                market='GB', charts={}, failures={}, stopped=False,
                seeds={**{str(n):'GB' for n in range(1,102)},'102':'US','103':'ZA'})):
            flow.prepare()
        os.environ['IOS_SLOTS'] = json.dumps(self.outputs()['slots'])
        lookup.side_effect = [{'1': game('1', 'gb'), '2': dict(state='non_game')},
                              TimeoutError(), ios_metadata.Throttled(429, 900)]
        flow.collect()
        self.assertTrue(self.outputs()['stopped'])
        self.assertEqual([100, 1, 1], [len(c.args[0]) for c in lookup.call_args_list])
        self.assertEqual(['gb', 'gb', 'us'], [c.args[1] for c in lookup.call_args_list])
        self.assertGreater(sleep.call_args_list[1].args[0], 3)
        rows = {r['id']: r for slot in self.outputs()['slots'] for r in self.worker(slot)}
        self.assertEqual(103, len(rows))
        self.assertEqual('game', rows['1']['state'])
        self.assertEqual('non_game', rows['2']['state'])
        self.assertEqual('TimeoutError', rows['101']['error'])
        for app in ('102', '103'):
            self.assertEqual(('unknown', 900), (rows[app]['state'], rows[app]['retry_after']))

    @patch.object(flow, 'peer_stopped', return_value=False)
    @patch.object(flow.time, 'sleep')
    @patch.object(ios_metadata, 'lookup')
    def test_distributed_stop(self, lookup, sleep, stopped):
        os.environ['IOS_MODE'] = 'incremental'
        self.assignment([(n, 'GB') for n in range(1, 12002)] + [(12002, 'US')])
        flow.collect()
        lookup.assert_not_called()
        from threading import Barrier
        barrier=Barrier(2)
        def reply(ids, country):
            barrier.wait(timeout=3)
            if len(ids)==200:
                raise TimeoutError()
            raise ios_metadata.Throttled(429, 900)
        lookup.side_effect = reply
        rows = self.worker(0)
        self.assertEqual([1,200], sorted(len(c.args[0]) for c in lookup.call_args_list))
        sleep.assert_called_once()
        self.assertEqual('TimeoutError',rows[0]['error'])
        self.assertEqual(900,rows[-1]['retry_after'])
        self.assertTrue(Path('lookup-stop.txt').exists())
        stopped.return_value=True
        self.assertTrue(all(row['throttled'] for row in self.worker(1)))
        self.assertEqual(lookup.call_count,2)

    @patch.object(flow, 'peer_stopped', return_value=False)
    @patch.object(flow.time, 'sleep')
    @patch.object(ios_metadata, 'enrich', create=True)
    @patch.object(ios_metadata, 'lookup')
    def test_enrichment_stop_keeps_games(self, lookup, enrich, sleep, stopped):
        os.environ['IOS_ENRICH'] = 'yes'
        self.assignment([(1, 'US'), (2, 'US')])
        lookup.return_value = {i: game(i) for i in ('1', '2')}
        enrich.side_effect = ios_metadata.Throttled(503, 60)
        flow.collect()
        rows = self.worker()
        enrich.assert_called_once()
        self.assertEqual(['deferred'] * 2, [r['enrichment'] for r in rows])
        self.assertEqual(['1', '2'], [r['record']['id'] for r in rows])
