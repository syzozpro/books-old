"""Local binary format and candidate tests. No network, server or catalog data."""
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from concurrent.futures import Future

from catalog_similarity import run, worker


@unittest.skipUnless(shutil.which('c++'), 'requires C++20')
class SimilarityStores(unittest.TestCase):
    def test_distinct_weights_and_candidate_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('pack', 'index'):
                subprocess.run(['c++', '-std=c++20', run.HERE/(name+'.cpp'), '-o', root/name], check=True)
            (root/'catalog-migration').mkdir()
            words = [f'word{i}'.encode() for i in range(8)]
            dictionary = root/'catalog-migration/related-frequency.json'
            for stores in [run.STORES[:2], run.STORES[:3], run.STORES]:
                # Only the last added store has common words. The eight-term copy must reach
                # the common-word prefix, and a four-term overlap must not.
                dictionary.write_text(json.dumps({
                    s: {w.decode(): weight for w in words}
                    for s, weight in zip(stores, (9., 8., 1. if len(stores)==3 else 9., 1.))
                }))
                chunk = root/'test.tokens'
                with chunk.open('wb') as f:
                    for identity, store, count in [(2, 0, 8), (3, 1, 4), (5, 3, 8), (6, 3, 4), (7, 2, 4)]:
                        f.write(struct.pack('<7I', identity, store, 0, 0, 0, 0, count))
                        for w in words[:count]:
                            f.write(struct.pack('<I', len(w)) + w)
                chunk.with_suffix('.profiles').write_bytes(b'[2,0]\n[3,1]\n[5,3]\n[6,3]\n[7,2]\n')
                future = Future()
                future.set_result(chunk)
                image = run.pack(root/'pack', root, [future], 5)
                output = subprocess.check_output([root/'index', image, '0', '1'])
                matches = {key: [x for x, in struct.iter_unpack('<I', row[8:])]
                           for key, row in worker.records(io.BytesIO(output), 4)}
                self.assertEqual(matches[2], {2:[3,5,6,7], 3:[3,5,6], 4:[3,5,7]}[len(stores)])
                self.assertIn(2, matches[7])
                self.assertIn(2, matches[5])
                self.assertIn(3, matches[5])
                self.assertIn(2, matches[3])


if __name__ == '__main__':
    unittest.main()
