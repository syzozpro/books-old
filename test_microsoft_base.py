import io
import json
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from catalog_pipeline import microsoft_base as ms


class BaseTest(TestCase):
    def test_progress(self):
        ids = ['a'*12,'b'*12]
        rows = [dict(id=pid,state='non_game') for pid in ids]
        with patch.object(ms,'fetch',return_value=rows), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(ms.collect(ids,'catalog',0),rows)
        progress = [json.loads(s) for s in output.getvalue().splitlines() if '"checked":' in s]
        self.assertEqual([x['remaining'] for x in progress],[2,0])
        self.assertEqual(progress[-1]['non_games'],2)
        self.assertNotIn(ids[0],output.getvalue())

    def test_storefront(self):
        from catalog_pipeline.microsoft_products import storefront
        pid = 'xp'+'x'*12
        record = dict(ProductId=pid.upper(),Title='Demo',ProductType='games',Price=0,
                      Images=[dict(ImageType='logo',Url='https://example.com/logo.png')])
        game = storefront(pid,record)['record']
        self.assertEqual(game['price'],0)
        self.assertEqual(game['iconUrl'],'https://example.com/logo.png')
        self.assertNotIn('releaseDateUtc',game)
        self.assertEqual(storefront(pid,dict(record,ProductType='APPLICATION'))['state'],'non_game')
        self.assertEqual(storefront(pid,dict(record,IsPrivatePreview=True))['state'],'unknown')
        with self.assertRaises(ValueError):
            storefront('xp'+'y'*12,record)

    def test_coverage(self):
        ids = [str(n).zfill(12) for n in range(4031)]
        ids += ['xp'+str(n).zfill(12) for n in range(311)]
        parts = [pid for k in ('pages','catalog') for slot in range(ms.WORKERS)
                 for pid in ms.partition(ids,slot,k)]
        self.assertCountEqual(parts,ids)
        self.assertEqual((ms.WORKERS, ms.LANES),(60,50))

    def test_isolation(self):
        with patch.object(ms,'fetch',side_effect=TimeoutError()):
            self.assertEqual(ms.collect(['a'*12],'catalog',0)[0]['state'],'unknown')
        with patch.object(ms,'extended_product',side_effect=HTTPError('x',429,'',{},None)):
            self.assertEqual([r['state'] for r in ms.collect(['xp'+'a'*12,'xp'+'b'*12],'pages',0)],
                             ['unknown','deferred'])
