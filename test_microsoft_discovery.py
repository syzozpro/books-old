from contextlib import closing, redirect_stdout
import gzip
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch, Mock
from urllib.error import HTTPError
from xml.etree.ElementTree import ParseError

from catalog_pipeline import microsoft_products as products, microsoft_sources as sources
from host import microsoft_stage as stage
from host import microsoft_sync as sync
from catalog_pipeline.microsoft_recovery import Recovery
from catalog_pipeline.microsoft_discovery_job import package


class DiscoveryTest(unittest.TestCase):
    pid = '9abcdefghijk'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'inputs'
        (self.root / 'discovery').mkdir(parents=True)
        self.product = dict(ProductId=self.pid.upper(), ProductKind='Game',
            LocalizedProperties=[dict(Markets=['US'], ProductTitle='Snowbound',
                ProductDescription='Caves\u2028and ruins', Images=[dict(ImagePurpose='Logo',Uri='//example.org/icon')])],
            PreferredSkuId='01', DisplaySkuAvailabilities=[dict(Sku=dict(SkuId='01', Properties=dict(IsBundle=False)))])
        self.game = products.convert(self.product)

    def snapshot(self, rows):
        with gzip.open(self.root / 'inventory.jsonl.gz','wt') as stream:
            print(json.dumps(dict(id=self.pid,sources=['xbox_pc'])),file=stream)
        (self.root / 'inventory.json').write_text(json.dumps(dict(unique=1,pc_ids=1,sitemap=0,collection_ids=0)))
        with gzip.open(self.root / 'products.jsonl.gz','wt') as stream:
            for row in rows:
                print(json.dumps(row),file=stream)

    def test_reconcile_assignments(self):
        self.snapshot([self.game])
        with redirect_stdout(io.StringIO()):
            stage.publish(self.root,None)
        with closing(sqlite3.connect(self.root.parent/'catalog.sqlite3')) as db:
            db.execute("INSERT INTO candidates(id,sitemap) VALUES('bbbbbbbbbbbb',1)")
            db.commit()
        job = self.root.parent/'base-job'/'test'
        job.mkdir(parents=True)
        with closing(sqlite3.connect(job/'base.sqlite3')) as db:
            db.execute('CREATE TABLE results(id TEXT PRIMARY KEY,state TEXT,data TEXT)')
            db.execute('CREATE TABLE receipts(count INTEGER)')
            db.execute('INSERT INTO receipts VALUES(1)')
            other=json.dumps(self.game['record']).replace(self.pid,'bbbbbbbbbbbb')
            db.execute('INSERT INTO results VALUES(?,?,?)',('bbbbbbbbbbbb','game',other))
            db.commit()
        info=dict(run=10,products=1)
        report=dict(run=10,expected=1,received=1,conclusion='success',missing=['slot'],failed={},counts={'game':1})
        path=job/'progress.json'
        path.write_text(json.dumps(report))
        with self.assertRaises(ValueError):
            stage.merge_assignments(job,info)
        path.write_text(json.dumps(dict(report,missing=[])))
        for _ in range(2):
            self.assertEqual(stage.merge_assignments(job,info),{'game':2})
        with closing(sqlite3.connect(self.root.parent/'catalog.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT title FROM games').fetchall(),[('Snowbound',)]*2)

    def test_collection(self):
        url = sources.APP+'detail/'+self.pid
        items = [{'url':url+'?gl=US','name':'Example'},'https://example.org/detail/'+self.pid]
        doc = json.dumps({'@type':'ItemList','itemListElement':items})
        self.assertEqual(sources.listing('<script type="application/ld+json">'+doc+'</script>'),{self.pid:'Example'})

    def test_validation(self):
        self.assertEqual(self.game['record']['iconUrl'],'https://example.org/icon')
        self.assertIs(self.game['record']['isBundle'],False)
        self.assertEqual(products.parse([self.pid],[])[0]['state'],'unreturned')
        with self.assertRaises(ValueError):
            products.parse([self.pid],[self.product,self.product])
        with self.assertRaises(ValueError):
            products.parse(['9xxxxxxxaaaa'],[self.product])

    def test_resume_unicode(self):
        self.snapshot([])
        with patch.object(products,'fetch',return_value=[self.game]) as fetch, redirect_stdout(io.StringIO()):
            products.collect(self.root)
            products.collect(self.root)
            fetch.assert_called_once_with([self.pid])

    def test_conflict(self):
        self.snapshot([self.game])
        with closing(sqlite3.connect(':memory:')) as db:
            with self.assertRaisesRegex(ValueError,'Invalid staged index'):
                stage.build(db,self.root,[dict(id=self.pid,state='non_game')])
            self.assertEqual(db.execute('SELECT state FROM candidates').fetchone()[0],'conflict')

    def test_publish_and_protect(self):
        self.snapshot([self.game])
        with redirect_stdout(io.StringIO()):
            stage.publish(self.root,None)
            stage.publish(self.root,None)
        path = self.root.parent/'catalog.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT title FROM search WHERE search MATCH 'ruins'").fetchone()[0],'Snowbound')
        original = path.read_bytes()
        for bad in [[self.game,self.game], [dict(self.game,id='x'*12)], []]:
            self.snapshot(bad)
            with self.assertRaises(ValueError):
                stage.publish(self.root,None)
            self.assertEqual(path.read_bytes(),original)

    @patch('time.sleep')
    def test_partial_and_retry(self, sleep):
        recovery = Recovery()
        reader = Mock(side_effect=[TimeoutError(),ParseError('partial'),42])
        self.assertEqual(recovery.get('sitemap',reader),42)
        self.assertEqual(reader.call_count,3)
        for status in [403,429,503]:
            reader = Mock(side_effect=HTTPError('test',status,'',{},None))
            for _ in range(2):
                self.assertIsNone(recovery.get(str(status),reader))
            reader.assert_called_once()
        self.assertEqual(recovery.get('other',lambda:7),7)

    @patch('time.sleep')
    def test_batch_failure_isolated(self, sleep):
        with gzip.open(self.root/'inventory.jsonl.gz','wt') as f:
            for i in range(51):
                print(json.dumps(dict(id=str(i).zfill(12),sources=['xbox_pc'])),file=f)
        recovery = Recovery()
        with patch.object(products,'fetch',side_effect=[ValueError(),[dict(id='000000000050',state='non_game')]]):
            counts = products.collect(self.root,recovery=recovery)
        self.assertEqual(counts,{'non_game':1})
        self.assertEqual(recovery.failures['products/failed_ids'],50)
        self.assertEqual(products.parse([self.pid],[None,self.product])[0]['state'],'game')

    def test_server_partial_merge(self):
        self.snapshot([self.game])
        with redirect_stdout(io.StringIO()):
            stage.publish(self.root,None)
        incoming = self.root/'discovery/products.jsonl'
        incoming.write_text('')
        report = json.loads((self.root/'inventory.json').read_text())
        report.update(outcomes={},pc_ids=0,sitemap=1)
        (self.root/'inventory.json').write_text(json.dumps(report))
        with gzip.open(self.root/'inventory.jsonl.gz','wt') as f:
            print(json.dumps(dict(id='b'*12,sources=['sitemap'])),file=f)
        path = self.root/'sealed-test.gz'
        package(self.root,path)
        other = self.root.parent/'received'
        other.mkdir()
        sync.unpack(path,other)
        with redirect_stdout(io.StringIO()):
            stats = stage.publish(other,None,merge=True)
        self.assertEqual(stats['states'],{'game':1,'pending':1})
        path.write_bytes(path.read_bytes()[:-5])
        with self.assertRaises((EOFError,ValueError,OSError)):
            sync.unpack(path,other)

    def test_xbox_only(self):
        pc = dict(url=sources.PC,total=3,links=1,products={
            self.pid:dict(url='https://www.xbox.com/en-us/games/store/game/'+self.pid)})
        (self.root/'discovery/pc.json').write_text(json.dumps(pc))
        sources.combine(self.root,Recovery())
        report = json.loads((self.root/'inventory.json').read_text())
        self.assertEqual(report['pc_ids'],1)
        self.assertFalse(report['pc_listing_finished'])

    def test_segment_only(self):
        (self.root/'root.xml').write_text('<sitemapindex><sitemap><loc>'+sources.APP+
            'sitemap/segmented?segment=sitemap-part-1</loc></sitemap></sitemapindex>')
        (self.root/'part-1.xml').write_text('<urlset><url><loc>'+sources.APP+'detail/'+self.pid+'</loc></url></urlset>')
        sources.combine(self.root,Recovery())
        report = json.loads((self.root/'inventory.json').read_text())
        self.assertEqual(report['sitemap'],1)
        self.assertEqual(report['pc_ids'],0)

    def test_corrupt_collection_does_not_hide_valid_ids(self):
        url = sources.APP+'collections/curated/new-games'
        cache = self.root/'collections'
        cache.mkdir()
        (cache/sources.cache_name(url)).write_text('{')
        with patch.object(sources,'inventory',return_value=({self.pid},[url])):
            sources.combine(self.root,Recovery())
        report = json.loads((self.root/'inventory.json').read_text())
        self.assertEqual(report['collection_errors'],{'invalid':1})
        self.assertEqual(report['unique'],1)

    def test_time_budget_keeps_jobs_resumable(self):
        self.snapshot([])
        recovery = Recovery()
        with patch('time.monotonic',side_effect=[0,2000]),patch.object(products,'fetch') as fetch:
            products.collect(self.root,recovery=recovery)
            fetch.assert_not_called()
        self.assertEqual(recovery.failures['products/deferred_ids'],1)

    @patch('time.sleep')
    def test_read_retry_not_dispatch(self, sleep):
        fn = Mock(side_effect=[TimeoutError(),'ok'])
        self.assertEqual(sync.retry_read(fn),'ok')
        self.assertEqual(fn.call_count,2)
