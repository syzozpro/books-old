"""One private, recoverable base job. Keep live indexing on the existing catalog schedule."""
import argparse
from collections import Counter
import fcntl
import gzip
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import zipfile

from microsoft_sync import ROOT, retry_read
from microsoft_stage import merge_assignments
sys.path.insert(0,str(ROOT.parent/'catalog-migration'))
from pipeline_artifact_scheduler import ArtifactGitHub, GitHubRejected, atomic_json
from catalog_pipeline.artifact_crypto import transform

FLOW = '/actions/workflows/catalog-artifact-microsoft-base.yml'
parser = argparse.ArgumentParser(description=__doc__)
mode = parser.add_mutually_exclusive_group()
mode.add_argument('--deferred', action='store_true',help='Only unattempted IDs left by the base job')
mode.add_argument('--new', action='store_true',help='Collect pending IDs and recheck unknown outcomes once per pass')
mode.add_argument('--ratings', action='store_true',help='Refresh the daily Microsoft ratings and public charts')
parser.add_argument('--scheduled',action='store_true',help='Respect the production pause and daily refresh gate')
parser.add_argument('--apply',action='store_true',help='Load verified data while the server loop is paused')
args = parser.parse_args()
REPAIR = args.deferred
BASE = ROOT/('ratings-job' if args.ratings else 'deferred-job' if REPAIR else 'new-job' if args.new else 'base-job')
STATE = BASE/'current.json'


def setup(gh,key):
    if STATE.exists():
        current = json.loads(STATE.read_text())
        if args.ratings and not current.get('applied') and current['time']//86400 < int(time.time())//86400:
            # A terminal failed run must not block all subsequent days. Preserve its
            # receipts for diagnosis. Never replace a live or unconfirmed dispatch.
            if current.get('run'):
                status=retry_read(lambda:gh.call('GET','/actions/runs/'+str(current['run'])))
                if (status['status']=='completed' and status['conclusion']!='success'
                        and status['head_sha']==current['sha']
                        and status['display_title']=='Microsoft base '+current['ticket']):
                    STATE.replace(BASE/current['ticket']/'failed.json')
                    return setup(gh,key)
        if args.ratings and current.get('applied'):
            retire(gh,current)
            if current['time']//86400 >= int(time.time())//86400:
                return current
            STATE.replace(BASE/current['ticket']/'completed.json')
            return setup(gh,key)
        if not args.new or not current.get('applied'):
            return current
        STATE.replace(BASE/current['ticket']/'completed.json')
    ticket = secrets.token_hex(12)
    tag = 'ms-input-'+ticket
    directory = BASE/ticket
    db = sqlite3.connect((ROOT/'catalog.sqlite3').as_uri()+'?mode=ro',uri=True)
    try:
        if args.ratings:
            ids = [row[0] for row in db.execute("SELECT id FROM games ORDER BY id")]
        elif args.new:
            for name in ('base-job','deferred-job'):
                previous=ROOT/name/'current.json'
                if previous.exists() and not json.loads(previous.read_text()).get('applied'):
                    raise RuntimeError('Complete and apply outstanding assignments first')
            # A temporary transport error can leave a valid game classified as unknown.
            # Take one snapshot per pass. Do not keep retrying unresolved IDs in a loop.
            ids = [row[0] for row in db.execute(
                "SELECT id FROM candidates WHERE state IN ('pending','unknown') ORDER BY id")]
        elif REPAIR:
            source=ROOT/'base-job'
            ticket0=json.loads((source/'current.json').read_text())['ticket']
            progress=json.loads((source/ticket0/'progress.json').read_text())
            if progress['missing'] or progress.get('conclusion')!='success':
                raise RuntimeError('Base results still pending')
            db.execute('ATTACH DATABASE ? AS prior',((source/ticket0/'base.sqlite3').as_uri()+'?mode=ro',))
            ids = [row[0] for row in db.execute("""SELECT c.id FROM candidates c LEFT JOIN prior.results r ON r.id=c.id
                WHERE c.state IN ('pending','deferred') AND (r.state='deferred' OR r.id IS NULL) ORDER BY c.id""")]
        else:
            ids = [row[0] for row in db.execute("""SELECT id FROM candidates
              WHERE state IN ('pending','deferred','ValueError','unknown','unreturned') ORDER BY id""")]
    finally:
        db.close()
    if not ids:
        print('No pending products')
        return None
    directory.mkdir()
    with gzip.open(directory/'pending.gz','wt') as out:
        json.dump(ids,out,separators=(',',':'))
    transform(directory/'pending.gz',directory/'pending.enc',key,'ms-input/'+ticket)
    sha = gh.call('GET','/commits/main')['sha']
    info = dict(ticket=ticket,tag=tag,sha=sha,products=len(ids),time=int(time.time()))
    atomic_json(STATE,info)
    print('Planned',len(ids),dict(Counter(map(len,ids))),flush=True)
    return info


def read_slot(gh,info,key,artifact,assigned):
    name = artifact['name']
    with tempfile.TemporaryDirectory(dir=BASE) as temp:
        directory = Path(temp)
        archive = directory/'results.zip'
        gh.download('/actions/artifacts/{}/zip'.format(int(artifact['id'])),archive)
        with zipfile.ZipFile(archive) as z:
            if z.namelist()!=[name+'.enc'] or z.infolist()[0].file_size>128*1024**2:
                raise ValueError('Unexpected worker artifact')
            (directory/'sealed').write_bytes(z.read(name+'.enc'))
        transform(directory/'sealed',directory/'data.gz',key,
                  'ms-output/{}/{}/{}'.format(info['ticket'],info['run'],name),decrypt=True)
        with gzip.open(directory/'data.gz','rt') as src:
            rows = []
            for pid,line in zip(assigned,src,strict=True):
                row=json.loads(line)
                if row['id']!=pid or row['state'] not in ('game','non_game','unknown','deferred','unreturned','http_403'):
                    raise ValueError('Assignment mismatch')
                data=None
                if row['state']=='game':
                    record=row['record']
                    if (record['productId']!=pid or record['url']!='https://apps.microsoft.com/detail/'+pid
                            or not record['title'].strip()):
                        raise ValueError('Game identity mismatch')
                    data=json.dumps(record,separators=(',',':'),ensure_ascii=False)
                rows.append((pid,row['state'],data))
        return rows


def ingest(gh,info,key,db,assigned):
    run=info['run']
    artifacts=retry_read(lambda:gh.artifacts(run))
    completed={r[0] for r in db.execute('SELECT name FROM receipts')}
    failures={}
    valid={'ms-{}-{}'.format(kind,slot) for kind in ('catalog','pages') for slot in range(60)}
    for artifact in artifacts:
        name=artifact['name']
        if name not in valid or name in completed or artifact['expired']:
            continue
        _,kind,slot=name.split('-')
        try:
            rows=read_slot(gh,info,key,artifact,assigned[kind][int(slot)::60])
            with db:
                db.executemany('INSERT INTO results VALUES(?,?,?)',rows)
                db.execute('INSERT INTO receipts VALUES(?,?,?)',(name,artifact['id'],len(rows)))
            completed.add(name)
        except Exception as exc:
            failures[name]=type(exc).__name__
    counts=dict(db.execute('SELECT state,count(*) FROM results GROUP BY state'))
    report=dict(run=run,expected=info['products'],received=len(completed),counts=counts,
                failed=failures,missing=sorted(valid-completed))
    atomic_json(BASE/info['ticket']/'progress.json',report)
    print('Verified',len(completed),'of',len(valid),counts,failures,flush=True)
    return report


def receive(gh,info,key):
    directory=BASE/info['ticket']
    with gzip.open(directory/'pending.gz','rt') as src:
        ids=json.load(src)
    assigned={kind:[pid for pid in ids if len(pid)==length] for kind,length in [('catalog',12),('pages',14)]}
    db=sqlite3.connect(directory/'base.sqlite3')
    db.executescript("""
       CREATE TABLE IF NOT EXISTS results(id TEXT PRIMARY KEY,state TEXT NOT NULL,data TEXT) WITHOUT ROWID;
       CREATE TABLE IF NOT EXISTS receipts(name TEXT PRIMARY KEY,artifact_id INTEGER,count INTEGER);
    """)
    try:
        while True:
            status=retry_read(lambda:gh.call('GET','/actions/runs/'+str(info['run'])))
            if status['head_sha']!=info['sha'] or status['display_title']!='Microsoft base '+info['ticket']:
                raise ValueError('Run mismatch')
            report=ingest(gh,info,key,db,assigned)
            if status['status']=='completed':
                if report['missing']:
                    for delay in [15,30]:
                        time.sleep(delay)
                        report=ingest(gh,info,key,db,assigned)
                        if not report['missing']:
                            break
                if db.execute('PRAGMA integrity_check').fetchone()!=('ok',):
                    raise RuntimeError('Base database verification failed')
                report['conclusion']=status['conclusion']
                atomic_json(directory/'progress.json',report)
                if (report['missing'] and status['conclusion']=='failure'
                        and status.get('run_attempt')==1 and not info.get('retry_requested')):
                    info['retry_requested']=int(time.time())
                    atomic_json(STATE,info)
                    gh.call('POST',f"/actions/runs/{info['run']}/rerun-failed-jobs",{})
                    time.sleep(30)
                    continue
                if report['missing'] or status['conclusion']!='success':
                    raise RuntimeError('Incomplete delivery. Saved healthy assignments.')
                return
            time.sleep(60)
    finally:
        db.close()


def dispatch(gh,info):
    tag = info['tag']
    if 'release' not in info:
        rel = gh.call('POST','/releases',dict(tag_name=tag,target_commitish=info['sha'],name=tag,
            body='Encrypted temporary Microsoft Store assignments.',prerelease=True,make_latest='false'))
        info['release'] = int(rel['id'])
        atomic_json(STATE,info)
    if not info.get('sent'):
        if gh.call('GET','/commits/'+tag)['sha']!=info['sha']:
            raise RuntimeError('Unexpected input ref')
        path = BASE/info['ticket']/'pending.enc'
        assets = gh.call('GET',f"/releases/{info['release']}/assets")
        if not assets:
            assets = [gh.upload(info['release'],path)]
        if len(assets)!=1 or assets[0]['name']!='pending.enc' or assets[0]['size']!=path.stat().st_size:
            raise RuntimeError('Bad assignment upload')
        info['sent']=True
        atomic_json(STATE,info)
        try:
            inputs=dict(ticket=info['ticket'])
            if args.ratings:
                inputs['metrics']='true'
            gh.call('POST',FLOW+'/dispatches',dict(ref=tag,inputs=inputs))
        except GitHubRejected:
            info['sent']=False
            atomic_json(STATE,info)
            raise
    for _ in range(24):
        runs = retry_read(lambda:gh.call('GET',FLOW+'/runs?event=workflow_dispatch&per_page=50'))
        found = [r for r in runs['workflow_runs'] if r['display_title']=='Microsoft base '+info['ticket']
                 and r['head_sha']==info['sha']]
        if len(found)==1:
            info['run']=int(found[0]['id'])
            atomic_json(STATE,info)
            print('Base run',info['run'],flush=True)
            return
        time.sleep(5)
    raise RuntimeError('Dispatch unresolved. Saved ticket for reconciliation.')


def retire(gh,info):
    """Only retire the ephemeral input that belongs to this completed and applied ticket."""
    if info.get('retired') or not info.get('applied'):
        return
    ticket=info['ticket']
    tag='ms-input-'+ticket
    if not re.fullmatch('[0-9a-f]{24}',ticket) or info['tag']!=tag:
        raise ValueError('Unexpected input tag')
    report=json.loads((BASE/ticket/'progress.json').read_text())
    if (report.get('conclusion')!='success' or report['missing'] or report['failed']
            or report['run']!=info['run'] or sum(report['counts'].values())!=info['products']):
        raise ValueError('Missing delivery evidence')
    release='/releases/'+str(int(info['release']))
    try:
        item=gh.call('GET',release)
        if (item['tag_name']!=tag or item['name']!=tag or not item['prerelease']
                or [a['name'] for a in item['assets']]!=['pending.enc']
                or gh.call('GET','/commits/'+tag)['sha']!=info['sha']):
            raise ValueError('Input release changed')
        gh.call('DELETE',release)
    except GitHubRejected as exc:
        if exc.status!=404:
            raise
    try:
        if gh.call('GET','/git/ref/tags/'+tag)['object']['sha']!=info['sha']:
            raise ValueError('Input tag changed')
        gh.call('DELETE','/git/refs/tags/'+tag)
    except GitHubRejected as exc:
        if exc.status!=404:
            raise
    info['retired']=int(time.time())
    atomic_json(STATE,info)


def ranks(gh,info,key,directory):
    run=info['run']
    artifact, = [a for a in gh.artifacts(run) if a['name']=='ms-ranks' and not a['expired']]
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        path=Path(tmp)
        gh.download('/actions/artifacts/{}/zip'.format(int(artifact['id'])),path/'data.zip')
        with zipfile.ZipFile(path/'data.zip') as z:
            if z.namelist()!=['ms-ranks.enc'] or z.infolist()[0].file_size>2**20:
                raise ValueError('Unexpected ranking artifact')
            (path/'sealed').write_bytes(z.read('ms-ranks.enc'))
        transform(path/'sealed',directory/'ranks.json',key,'ms-ranks/'+info['ticket']+'/'+str(run),decrypt=True)
    print('Charts', {k:len(v['positions']) for k,v in json.loads((directory/'ranks.json').read_text())['charts'].items()})


def prune_deliveries():
    """Only discard regenerable transport files for old, successfully applied chart jobs."""
    for path in BASE.glob('*/completed.json'):
        folder=path.parent
        if folder.is_symlink() or not re.fullmatch('[0-9a-f]{24}',folder.name):
            continue
        state=json.loads(path.read_text())
        if (state.get('ticket')!=folder.name or not state.get('retired')
                or not state.get('applied') or state['applied']>time.time()-7*86400):
            continue
        for name in ['pending.gz','pending.enc','base.sqlite3']:
            (folder/name).unlink(missing_ok=True)
        path.rename(folder/'archived.json')


def main():
    os.umask(0o077)
    loader=ROOT.parent/'catalog-migration/microsoft-history-load.php'
    if args.scheduled:
        if not args.ratings or not args.apply:
            raise ValueError('Scheduled mode requires --ratings --apply')
        if subprocess.check_output(['php',loader,'status'],text=True).strip()!='ready':
            return
    BASE.mkdir(exist_ok=True)
    key=json.loads((ROOT.parent/'steam-catalog/private.json').read_text())['upload_token']
    token=json.loads((ROOT.parent/'apkpure-catalog/play-history-control-private.json').read_text())['dispatch_token']
    repo=json.loads((ROOT.parent/'catalog-migration/pipeline-settings.json').read_text())['repository']
    gh=ArtifactGitHub(token,repo)
    with (BASE/'base.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            if args.scheduled:
                return
            raise
        if args.ratings:
            prune_deliveries()
        info=setup(gh,key)
        if info is None:
            return
        if info.get('applied'):
            if args.apply:
                retire(gh,info)
            return
        if 'run' not in info:
            dispatch(gh,info)
        directory = BASE/info['ticket']
        path = directory/'progress.json'
        progress = json.loads(path.read_text()) if path.exists() else {}
        if progress.get('conclusion')!='success' or progress.get('missing'):
            print('Attached',info['run'])
            receive(gh,info,key)
        if args.ratings:
            if not (directory/'ranks.json').exists():
                retry_read(lambda:ranks(gh,info,key,directory))
            if args.apply:
                subprocess.run(['php',loader,'scheduled' if args.scheduled else 'apply'],check=True)
                info['applied']=int(time.time())
                atomic_json(STATE,info)
                retire(gh,info)
            return
        if args.apply:
            loader=ROOT.parent/'catalog-migration/microsoft-load.php'
            if not loader.is_file():
                raise RuntimeError('Native loader not installed')
            with (ROOT/'sync.lock').open('a') as gate:
                fcntl.flock(gate,fcntl.LOCK_EX|fcntl.LOCK_NB)
                states=merge_assignments(directory,info)
                print('Merged',states,flush=True)
                for flag in ('--probe','--apply'):
                    subprocess.run(['php',loader,'discovery',flag],check=True)
                info['applied']=int(time.time())
                atomic_json(STATE,info)
            retire(gh,info)


if __name__=='__main__':
    main()
