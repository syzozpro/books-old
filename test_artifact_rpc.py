import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from catalog_pipeline.artifact_rpc import ArtifactRPC


class ArtifactJournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)/'journal.sqlite'
        self.assignment = {'cycle': 56, 'provider': 'google_play', 'slot': 0,
                           'claims': [{'cycle':56, 'provider':'google_play', 'state':'claimed',
                                       'batch':42, 'lease_token':'a'*64, 'games':[{'package':'com.example.game'}]}],
                           'retries': []}
        self.rpc = ArtifactRPC(self.path, self.assignment, ['com.example.game'])

    def tearDown(self):
        self.rpc.close()
        self.temp.cleanup()

    def call(self, action, **fields):
        return self.rpc({'schema':2, 'cycle':56, 'provider':'google_play', 'action':action, **fields})

    def submit(self, **fields):
        return self.call('submit', batch=42, lease_token='a'*64, records={}, **fields)

    def test_play_description_survives_journal_export(self):
        from catalog_pipeline.play import parse_response
        from test_play_database_contract import fixture, response, PACKAGE, NOW
        data = fixture()
        data[1][2][72] = [[None, '🎮 Play<br>Match &amp; win']]
        records, errors = parse_response(response(data), [PACKAGE], NOW)
        self.assertFalse(errors)
        self.call('claim')
        self.call('submit', batch=42, lease_token='a'*64, records=records)
        path = self.path.with_name('commands.jsonl')
        self.rpc.export(path, 0)
        payload = json.loads(path.read_text())['request']
        self.assertEqual(payload['records'][PACKAGE]['play']['description'], '🎮 Play\nMatch & win')

    def test_interruption_reclaims_fetch_but_not_staged_result(self):
        self.assertEqual(self.call('claim')['batch'],42)
        self.rpc.close()
        self.rpc = ArtifactRPC(self.path,self.assignment)
        self.assertEqual(self.call('claim')['batch'],42)
        self.assertEqual(self.submit()['state'],'staged')
        self.rpc.close()
        self.rpc = ArtifactRPC(self.path,self.assignment)
        self.assertEqual(self.call('claim')['state'],'drained')
        self.assertFalse(self.call('status')['ready'])
        self.assertEqual(self.submit()['state'],'staged')
        self.assertEqual(self.rpc.db.execute('SELECT COUNT(*) FROM journal').fetchone()[0],1)

    def test_conflicting_batch_replay_rejected(self):
        self.call('claim')
        self.submit()
        with self.assertRaisesRegex(ValueError,'Conflicting'):
            self.submit(deferred={'com.example.game':{'code':'provider_read_failed'}})

    def test_export_refuses_unfinished_work(self):
        with self.assertRaisesRegex(ValueError,'unfinished'):
            self.rpc.export(Path(self.temp.name)/'out.jsonl',0)
        self.call('claim'); self.submit()
        with self.assertRaisesRegex(ValueError,'unfinished'):
            self.rpc.export(Path(self.temp.name)/'out.jsonl',1)

    def test_discovery_atomic_sequence_and_export(self):
        self.call('claim'); self.submit()
        self.call('discovery-page',page=0,content_hash='b'*64,total=1,packages=['com.example.game'])
        with self.assertRaisesRegex(ValueError,'Noncontiguous'):
            self.call('discovery-submit',page=0,offset=1,packages=['com.example.game'],records={})
        reply=self.call('discovery-submit',page=0,offset=0,packages=['com.example.game'],records={})
        self.assertEqual(reply['processed'],1)
        self.assertEqual(self.call('discovery-submit',page=0,offset=0,packages=['com.example.game'],records={}),reply)
        output=Path(self.temp.name)/'out.jsonl'
        manifest=self.rpc.export(output,1)
        self.assertEqual(manifest['state'],'collected')
        self.assertEqual(manifest['commands'],3)
        events=[json.loads(line) for line in output.read_text().splitlines()]
        self.assertEqual([e['seq'] for e in events],[1,2,3])

    def test_partial_page_retry_resumes_current_cursor_without_refetching_saved_chunk(self):
        from catalog_pipeline.discovery import PlayDiscovery
        from catalog_pipeline.worker import PendingWork
        packages=[f'com.example.g{i:03d}' for i in range(51)]
        discovery=PlayDiscovery(56,self.rpc,clock=lambda:0,sleep=lambda _:None)
        calls=[]
        def resolve(needed,deadline,number):
            calls.append(list(needed))
            if len(calls)==2:raise PendingWork('Provider HTTP429 on second chunk')
            return ({p:{'play':{'checked_at':len(calls)}} for p in needed},{},{})
        with patch('catalog_pipeline.discovery.sitemap',return_value=(packages,{})), patch.object(discovery,'resolve',side_effect=resolve):
            with self.assertRaises(PendingWork):
                discovery.run_page({'snapshot':'2026-12-02_123456789','pages':1},0,200)
            self.assertEqual(self.call('discovery-page-current',page=0)['page']['processed'],50)
            self.assertEqual(discovery.run_page({'snapshot':'2026-12-02_123456789','pages':1},0,200)['processed'],51)
        self.assertEqual(calls,[packages[:50],packages[50:],packages[50:]])
        events=[json.loads(r[0]) for r in self.rpc.db.execute('SELECT request FROM journal ORDER BY seq')]
        self.assertEqual([e['action'] for e in events],['discovery-page','discovery-submit','discovery-submit'])
        self.assertEqual([e['offset'] for e in events if e['action']=='discovery-submit'],[0,50])

    def test_registration_after_checkpoint_restore_returns_current_cursor(self):
        registration={'page':0,'content_hash':'b'*64,'total':2,'packages':['com.example.a','com.example.b']}
        self.call('discovery-page',**registration)
        self.call('discovery-submit',page=0,offset=0,packages=['com.example.a'],records={})
        self.rpc.close();self.rpc=ArtifactRPC(self.path,self.assignment)
        self.assertEqual(self.call('discovery-page',**registration)['processed'],1)
        self.assertEqual(self.rpc.db.execute('SELECT COUNT(*) FROM journal').fetchone()[0],2)
        with self.assertRaisesRegex(ValueError,'snapshot changed'):
            self.call('discovery-page',**{**registration,'content_hash':'c'*64})

    def test_other_worker_page_cannot_be_recorded(self):
        with self.assertRaisesRegex(ValueError,'another worker'):
            self.call('discovery-page',page=1,content_hash='b'*64,total=0)

    def test_other_cycle_cannot_reuse_journal(self):
        self.rpc.close()
        with self.assertRaisesRegex(ValueError,'another assignment'):
            ArtifactRPC(self.path,{**self.assignment,'cycle':57})
        self.rpc=ArtifactRPC(self.path,self.assignment)


if __name__=='__main__':
    unittest.main()
