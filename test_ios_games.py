"""Exercise the encrypted production path without making network requests."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from catalog_pipeline import ios_games as jobs, ios_flow as flow, ios_metadata


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.env = dict(STEAM_SYNC_TOKEN='m'*42, PIPELINE_CYCLE='162', DISPATCH_KEY='test',
                        GITHUB_RUN_ID='44', GITHUB_OUTPUT='out', PREVIOUS='43', WORKER_SLOT='0')
        env = patch.dict(os.environ,self.env)
        env.start()
        self.addCleanup(env.stop)

    def plan(self, queue, known=()):
        with patch.dict(os.environ,GITHUB_RUN_ID='43'):
            jobs.save_queue(queue,4000000000)
        with flow.envelope('assignment.enc','assignment') as f:
            flow.emit(f,dict(charts=False,count=len(known)))
            for row in known:
                flow.emit(f,row)
        jobs.prepare()

    def run_worker(self, items):
        Path('partitions/0.enc').rename('0.enc')
        with patch.object(flow,'peer_stopped',return_value=False),patch.object(ios_metadata,'_read',
             return_value=json.dumps(dict(results=items,resultCount=len(items))).encode()) as apple:
            jobs.worker()
            self.assertEqual(apple.call_count,1)
        Path('delivered-0').touch()
        jobs.finalize()
        with patch.dict(os.environ,PREVIOUS='44'):
            queue,_=jobs.restore()
        return queue

    def test_distinct_inputs(self):
        self.plan({'1':('US',0),'2':('US',0),'3':('US',0),'4':('US',0),'5':('US',0)},
                  [('1','US',0),('2','US',4000000000)])
        assignments=list(jobs.read('partitions/0.enc','input:0'))
        self.assertEqual({r['id']:r['update'] for r in assignments},{'1':True,'3':False,'4':False,'5':False})
        items=[dict(kind='software',wrapperType='software',trackId=i,trackName='test',primaryGenreId=gid)
               for i,gid in [(1,6014),(3,6014),(4,6000)]]
        queue=self.run_worker(items)
        self.assertEqual(set(queue),{'4','5'})
        self.assertGreater(queue['4'][1],queue['5'][1])
        records=list(jobs.read('result.enc','result:0'))
        self.assertEqual([r['id'] for r in records],['1','3'])
        self.assertTrue(all(r['state']=='game' and r['record']['country']=='US' for r in records))
        summary,=jobs.read('summary.enc','summary')
        self.assertEqual((summary['assigned'],summary['checked'],summary['slots'],summary['unknown']),(4,4,{'0':2},1))

    def test_all_rejected(self):
        self.plan({'9':('US',0)})
        self.run_worker([dict(kind='software',wrapperType='software',trackId=9,trackName='not a game',primaryGenreId=6001)])
        self.assertEqual(list(jobs.read('result.enc','result:0')),[])
        summary,=jobs.read('summary.enc','summary')
        self.assertEqual(summary['slots'],{'0':0})
        self.assertFalse(summary['partial'])

    def test_missing_worker_kept_for_retry(self):
        self.plan({'9':('US',0)})
        jobs.finalize()
        summary,=jobs.read('summary.enc','summary')
        self.assertEqual(summary['remaining'],1)
        with patch.dict(os.environ,PREVIOUS='44'):
            self.assertEqual(jobs.restore()[0],{'9':('US',0)})

    def test_no_per_run_cutoff(self):
        self.plan({str(n):('US',0) for n in range(1,50004)})
        inputs=list(Path('partitions').glob('*.enc'))
        self.assertEqual(len(inputs),60)
        self.assertEqual(sum(1 for p in inputs for _ in jobs.read(p,'input:'+p.stem)),50003)

    def test_throttle(self):
        self.plan({'9':('US',0)})
        Path('partitions/0.enc').rename('0.enc')
        with patch.object(flow,'peer_stopped',return_value=False),patch.object(ios_metadata,'_read',
                   side_effect=ios_metadata.Throttled(429,7200)):
            jobs.worker()
        Path('delivered-0').touch()
        jobs.finalize()
        summary,=jobs.read('summary.enc','summary')
        self.assertEqual((summary['remaining'],summary['retry'],summary['checked']),(1,7200,0))
        self.assertEqual(list(jobs.read('result.enc','result:0')),[])

    def test_conflicting_update_not_delivered(self):
        self.plan({},[('9','US',0)])
        queue=self.run_worker([dict(kind='software',wrapperType='software',trackId=9,trackName='changed',primaryGenreId=6001)])
        self.assertEqual(queue,{})
        self.assertEqual(list(jobs.read('result.enc','result:0')),[])

    def test_empty(self):
        self.plan({})
        jobs.finalize()
        summary,=jobs.read('summary.enc','summary')
        self.assertEqual(summary['assigned'],0)
        self.assertFalse(summary['partial'])

    def test_independent_refresh(self):
        import time
        now=int(time.time())
        with patch.dict(os.environ,GITHUB_RUN_ID='43'):
            jobs.save_queue({'10':('US',0),'20':('US',now+jobs.DAY),'30':('US',now+90*jobs.DAY)},now+jobs.DAY)
        with flow.envelope('assignment.enc','assignment') as f:
            flow.emit(f,dict(charts=False,count=1,refresh_all=True))
            flow.emit(f,['40','US',now+jobs.DAY])
        jobs.prepare()
        records=list(jobs.read('partitions/0.enc','input:0'))
        self.assertEqual({r['id']:r['update'] for r in records},{'10':False,'20':False,'40':True})
