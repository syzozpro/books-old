"""Scripted Store discovery. Only a sealed data file leaves the runner."""
import argparse
import gzip
import json
import os
from pathlib import Path
import subprocess
import tempfile

from . import microsoft_sources as sources, microsoft_products as products
from .artifact_crypto import transform


def gather(root, smoke=False):
    sources.snapshot(root)
    directory = root/'discovery'
    env = os.environ.copy()
    if smoke:
        env['MS_PC_PAGES'] = '1'
    subprocess.run(['node','microsoft_pc.cjs',str(directory/'pc.json')],check=True,env=env)
    pc = json.loads((directory/'pc.json').read_text())
    if not smoke and len(pc['products']) < pc['total']:
        for tag, sort in [('za','Title: Z-A'),('az','Title: A-Z')]:
            subprocess.run(['node','microsoft_pc.cjs',str(directory/('pc-'+tag+'.json')),sort],
                           check=True,env=dict(env,MS_PC_PAGES='12'))
    sources.collect(root,limit=2 if smoke else None)
    sources.combine(root)
    products.collect(root)


def package(root, output):
    # Fixed JSON sections, no extraction of runner-supplied file names or executable code.
    with gzip.open(output, 'wb') as dst:
        dst.write(json.dumps(json.loads((root/'inventory.json').read_text())).encode()+b'\n')
        with gzip.open(root/'inventory.jsonl.gz','rb') as src:
            for line in src:
                dst.write(line)
        with (root/'discovery/products.jsonl').open('rb') as src:
            for line in src:
                dst.write(line)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['sample','discover','seal'])
    args = parser.parse_args()
    root = Path('ms-discovery')
    if args.action == 'seal':
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'snapshot.gz'
            package(root,path)
            transform(path,'ms-discovery.enc',os.environ['ARTIFACT_KEY'],
                      'microsoft-discovery/'+os.environ['GITHUB_RUN_ID'])
    else:
        gather(root,args.action=='sample')
