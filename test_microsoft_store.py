import json
import gzip
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from catalog_pipeline import microsoft_store as ms


class StoreTest(unittest.TestCase):
    def test_resume_never_retries_denied_pages(self):
        saved = [{'id': 'a', 'state': 'http_403'}, {'id': 'b', 'state': 'deferred'},
                 {'id': 'c', 'state': 'game'}]
        stream = ''.join(json.dumps(row)+'\n' for row in saved)
        with patch.dict(os.environ, PREVIOUS_RUN='42'), patch.object(gzip, 'open', return_value=io.StringIO(stream)):
            self.assertEqual(ms.restored_rows(0, ['a','b','c']), [saved[0], None, saved[2]])

    def test_worker_settings(self):
        workflows = Path('.github/workflows')
        play, store = [(workflows / f'catalog-artifact-{p}.yml').read_text()
                       for p in ('google_play', 'microsoft-store')]
        def config(source):
            return source.split('  workers:\n')[1].split('    needs:')[1].split('    env:')[0]
        self.assertEqual(config(play), config(store))
        for wf in (play, store):
            self.assertIn(f"PLAY_REQUEST_PARALLELISM: '{ms.LANES}'", wf)
            self.assertIn('worker: ' + str(list(range(ms.WORKERS))), wf)

    def test_store_types(self):
        def page(**kwargs):
            obj = dict(productId='A12345678901', productType='Application', title='Test')
            obj.update(kwargs)
            return ms.parse('a12345678901', ('window.pageMetadata = '+json.dumps(obj)+';').encode())
        self.assertEqual(page(isGame=False)['state'], 'non_game')
        self.assertEqual(page(isGame=True, productId='other')['state'], 'unmatched_id')
        self.assertEqual(page()['state'], 'unclassified')
        game = page(isGame=True, price=0, description='Game description',
                    screenshots=[{'url':'https://example.org/img'}, {}])['record']
        self.assertEqual(game['price'], 0)
        self.assertEqual(game['screenshots'], ['https://example.org/img'])
        self.assertGreater(ms.storage([game])['fts_bytes'], 0)

    def test_sitemap(self):
        self.assertEqual(ms.locations(b'<urlset xmlns="urn:test"><url><loc>abc</loc></url></urlset>',
                                      'urlset'), ['abc'])
        with self.assertRaises(ValueError):
            ms.locations(b'<urlset><url/></urlset>', 'urlset')

    def test_partitions_and_duplicates(self):
        parts = [ms.ROOT+'/segmented?segment=sitemap-part-1']
        urls = [ms.DETAIL+f'{n:012d}' for n in range(ms.WORKERS*ms.LANES)]
        urls += [urls[0], 'https://apps.microsoft.com/home']
        data = ('<urlset>'+''.join(f'<url><loc>{url}</loc></url>' for url in urls)+'</urlset>').encode()
        with TemporaryDirectory() as tmp, patch.dict(os.environ, DOWNLOAD_SLOT='0',
                STORE_SNAPSHOT=json.dumps(dict(parts=parts, slots=[0]))), patch.object(ms,'read',return_value=data):
            cwd = os.getcwd()
            try:
                os.chdir(tmp)
                ms.download()
                ms.prepare()
                plan = json.loads(ms.PLAN.read_text())
            finally:
                os.chdir(cwd)
        self.assertEqual(plan['inventory']['duplicates'], 1)
        self.assertEqual(plan['inventory']['other'], 1)
        self.assertEqual(len(set(plan['sample'])), ms.WORKERS * ms.LANES)
