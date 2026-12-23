from contextlib import closing, redirect_stdout
import gzip
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from catalog_pipeline import microsoft_products as products, microsoft_sources as sources
from host import microsoft_stage as stage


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
