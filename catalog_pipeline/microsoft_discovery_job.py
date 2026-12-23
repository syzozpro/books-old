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
from .microsoft_recovery import Recovery


def gather(root, smoke=False, pending=()):
    recovery = Recovery()
    sources.snapshot(root,recovery)
    directory = root/'discovery'
    env = {k:v for k,v in os.environ.items() if k in ('HOME','PATH','NODE_PATH','CHROME_PATH','TMPDIR')}
    if smoke:
        env['MS_PC_PAGES'] = '1'
    recovery.get('pc',lambda:subprocess.run(['node','microsoft_pc.cjs',str(directory/'pc.json')],
                                             check=True,env=env,timeout=120 if smoke else 1800))
    pc = directory/'pc.json'
    if not smoke and pc.exists() and not recovery.failures.get('pc/CalledProcessError'):
        for tag, sort in [('za','Title: Z-A'),('az','Title: A-Z')]:
            recovery.get('pc_'+tag,lambda:subprocess.run(
                ['node','microsoft_pc.cjs',str(directory/('pc-'+tag+'.json')),sort],
                check=True,env=dict(env,MS_PC_PAGES='12'),timeout=150))
    if 'sitemap' not in recovery.stopped:
        recovery.get('collections',lambda:sources.collect(root,limit=2 if smoke else None,recovery=recovery))
    else:
        recovery.stopped.add('store_pages')
    sources.combine(root,recovery)
    counts = products.collect(root,recovery=recovery,pending=pending)
    report = json.loads((root/'inventory.json').read_text())
    report.update(failures=dict(recovery.failures), outcomes=counts)
    (root/'inventory.json').write_text(json.dumps(report))
    if recovery.failures or not report['pc_listing_finished'] or report['collection_errors']:
        print('::warning::Partial Microsoft coverage. Valid records retained. See coverage report.')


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
        pending = os.environ.get('MS_PENDING','').split()
        if len(pending)>3000 or any(not sources.PID.fullmatch(pid) for pid in pending):
            raise ValueError('Invalid pending IDs')
        gather(root,args.action=='sample',pending)
