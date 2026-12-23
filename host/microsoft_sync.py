"""Run a Microsoft discovery pass from the private host. No changes to the main scheduler."""
import argparse
import fcntl
import gzip
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import tempfile
import time
import zipfile

if __package__:
    from .microsoft_stage import publish
else:
    from microsoft_stage import publish

ROOT = Path(__file__).resolve().parent
FLOW = 'catalog-artifact-microsoft-discovery.yml'


def unpack(path, directory):
    with gzip.open(path, 'rb') as source:
        report = json.loads(source.readline(16384))
        if not 0 < report['unique'] <= 2_000_000:
            raise ValueError('Invalid source counts')
        (directory/'inventory.json').write_text(json.dumps(report))
        with gzip.open(directory/'inventory.jsonl.gz', 'wb', compresslevel=1) as inventory:
            for _ in range(report['unique']):
                line = source.readline(1_000_000)
                if not line.endswith(b'\n'):
                    raise ValueError('Truncated product inventory')
                inventory.write(line)
        with gzip.open(directory/'products.jsonl.gz', 'wb', compresslevel=1) as products:
            size = 0
            counts = {}
            for line in iter(lambda:source.readline(5_000_001),b''):
                size += len(line)
                if size > 1024**3 or len(line) > 5_000_000 or not line.endswith(b'\n'):
                    raise ValueError('Oversized product data')
                key = json.loads(line)['state']
                counts[key] = counts.get(key,0)+1
                products.write(line)
        if report.get('outcomes') != counts:
            raise ValueError('Product count mismatch')
    return report


def download(github, run, directory):
    from catalog_pipeline.artifact_crypto import transform
    matches = [a for a in github.artifacts(run) if a['name']=='ms-discovery' and not a['expired']]
    if len(matches)!=1:
        raise ValueError('Missing or ambiguous Microsoft artifact')
    archive = directory/'result.zip'
    github.download('/actions/artifacts/{}/zip'.format(int(matches[0]['id'])),archive)
    sealed = directory/'snapshot.enc'
    with zipfile.ZipFile(archive) as z:
        if z.namelist()!=['ms-discovery.enc'] or z.infolist()[0].file_size>512*1024**2:
            raise ValueError('Unexpected artifact contents')
        with z.open('ms-discovery.enc') as source, sealed.open('wb') as dest:
            shutil.copyfileobj(source,dest)
    key = json.loads((ROOT.parent/'steam-catalog/private.json').read_text())['upload_token']
    snapshot = directory/'snapshot.gz'
    transform(sealed,snapshot,key,'microsoft-discovery/'+str(run),decrypt=True)
    return unpack(snapshot,directory)


def next_batch(mode):
    path = ROOT/'catalog.sqlite3'
    if not path.exists():
        return []
    db = sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)
    try:
        # Mix both ID formats. Random rotation prevents stale/absent listings blocking the queue.
        selected = []
        for length, limit in ((12,50),(14,2)) if mode=='sample' else ((12,2900),(14,100)):
            selected.extend(r[0] for r in db.execute("""
                SELECT id FROM candidates WHERE state IN ('pending','deferred','unreturned','unknown')
                AND length(id)=? ORDER BY state='pending' DESC, random() LIMIT ?
            """,(length,limit)))
        return selected
    finally:
        db.close()


def retry_read(read):
    for delay in (0,5,20):
        time.sleep(delay)
        try:
            return read()
        except (OSError,RuntimeError,zipfile.BadZipFile) as exc:
            if delay==20 or getattr(exc,'status',None) in (401,403,429):
                raise


def sync(mode):
    sys.path.insert(0,str(ROOT.parent/'catalog-migration'))
    from pipeline_artifact_scheduler import ArtifactGitHub, atomic_json
    from pipeline_scheduler import GitHubRejected
    config = json.loads((ROOT.parent/'catalog-migration/pipeline-settings.json').read_text())
    token = json.loads((ROOT.parent/'apkpure-catalog/play-history-control-private.json').read_text())['dispatch_token']
    github = ArtifactGitHub(token,config['repository'])
    pending = ROOT/'pending.json'
    route = '/actions/workflows/'+FLOW
    if pending.exists():
        intent = json.loads(pending.read_text())
        if intent['mode'] != mode:
            raise RuntimeError('Finish pending '+intent['mode']+' job first')
    else:
        intent = dict(ticket=secrets.token_hex(16),mode=mode)
        inputs = dict(intent,pending=' '.join(next_batch(mode)))
        atomic_json(pending,intent)
        try:
            github.call('POST',route+'/dispatches',dict(ref='main',inputs=inputs))
        except GitHubRejected:
            pending.replace(ROOT/'last-failed.json')
            raise
    for attempt in range(360):
        if 'run' not in intent:
            query = route+'/runs?event=workflow_dispatch&branch=main&per_page=50'
            matches = [r for r in retry_read(lambda:github.call('GET',query))['workflow_runs']
                       if r['display_title']=='Microsoft discovery '+intent['ticket']]
            if len(matches)>1:
                raise RuntimeError('Ambiguous workflow dispatch')
            if not matches:
                if attempt>=15:
                    pending.replace(ROOT/'last-unconfirmed.json')
                    raise RuntimeError('Unconfirmed dispatch archived. No data changed.')
                time.sleep(5)
                continue
            intent['run'] = int(matches[0]['id'])
            atomic_json(pending,intent)
            print('Microsoft discovery run',intent['run'],flush=True)
        run = intent['run']
        status = retry_read(lambda:github.call('GET','/actions/runs/'+str(run)))
        if status['status'] != 'completed':
            time.sleep(10 if mode=='sample' else 20)
            continue
        if status['conclusion'] != 'success':
            pending.rename(ROOT/'last-failed.json')
            raise RuntimeError('Discovery run {} ended with {}'.format(run,status['conclusion']))
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            directory = Path(tmp)
            report = retry_read(lambda:download(github,run,directory))
            print('Source coverage',json.dumps(report),flush=True)
            stats = publish(directory,None,merge=True)
            atomic_json(ROOT/'last-success.json',dict(**intent,coverage=report,staged=stats))
        pending.unlink()
        return
    raise RuntimeError('Job still pending. Run the same command to resume.')


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode',choices=['sample','discover'])
    os.umask(0o077)
    with (ROOT/'sync.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        mode = parser.parse_args().mode
        try:
            sync(mode)
        except Exception:
            # Keep interrupted deliveries resumable, but bound retries for a bad artifact.
            state = ROOT/'pending.json'
            if state.exists():
                from pipeline_artifact_scheduler import atomic_json
                intent = json.loads(state.read_text())
                intent['failures'] = intent.get('failures',0)+1
                atomic_json(state,intent)
                if intent['failures']>=3:
                    state.replace(ROOT/'last-failed.json')
            raise
