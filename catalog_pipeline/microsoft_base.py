"""Classify immutable, disjoint Microsoft Store assignments. No runner-to-host network."""
from collections import Counter
import gzip
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from urllib.error import HTTPError

from .artifact_crypto import transform
from .jobs import WORKERS
from .microsoft_products import fetch, extended_product
from .parallel import run_lanes

LANES = int(os.getenv('PLAY_REQUEST_PARALLELISM','50'))


def partition(ids, slot, kind):
    if kind not in ('catalog','pages') or not 0 <= slot < WORKERS:
        raise ValueError('Invalid assignment')
    length = 12 if kind == 'catalog' else 14
    return [pid for pid in ids if len(pid)==length][slot::WORKERS]


def collect(ids, kind, slot):
    chunk = 50 if kind=='catalog' else 1
    rows = {}
    lock = threading.Lock()
    stopped = threading.Event()
    failures = Counter()
    started = time.monotonic()
    next_start = started + slot/WORKERS
    consecutive = 0
    done = threading.Event()

    def progress():
        with lock:
            states = Counter(row['state'] for row in rows.values())
            message = dict(phase=kind, slot=slot, checked=len(rows), total=len(ids),
                           games=states['game'], non_games=states['non_game'],
                           remaining=len(ids)-len(rows), errors=dict(failures),
                           elapsed_seconds=round(time.monotonic()-started))
        print(json.dumps(message),flush=True)

    def heartbeat():
        while not done.wait(30):
            progress()

    def lane(n, _rpc, _play, deadline):
        nonlocal next_start, consecutive
        for start in range(n*chunk,len(ids),LANES*chunk):
            with lock:
                now = time.monotonic()
                when = max(now,next_start)
                next_start = when + (1 if kind=='catalog' else 0.5)
            if when >= deadline or stopped.wait(when-now):
                break
            batch = ids[start:start+chunk]
            try:
                result = fetch(batch) if kind=='catalog' else [extended_product(batch[0])]
                if [x['id'] for x in result]!=batch:
                    raise ValueError('Wrong product identities')
                if os.getenv('MS_METRICS')=='true':
                    for row in result:
                        if row['state']=='game':
                            row['record']={k:v for k,v in row['record'].items() if k in
                                ('productId','url','title','ratingCount','averageRating','ratings7','ratings30')}
                            row['record']['observedAt']=int(time.time())
            except Exception as exc:
                code = exc.code if isinstance(exc,HTTPError) else None
                with lock:
                    failures[str(code or type(exc).__name__)] += len(batch)
                    consecutive += 1
                    if code in (401,403,429,503) or consecutive>=3:
                        stopped.set()
                    for pid in batch:
                        rows[pid]=dict(id=pid,state='http_403' if code==403 else 'unknown')
                continue
            with lock:
                consecutive = 0
                rows.update((item['id'],item) for item in result)
        return dict(phases=[kind],discovery_pages=0)

    progress()
    monitor = threading.Thread(target=heartbeat,daemon=True)
    monitor.start()
    try:
        run_lanes(LANES,None,lane,4800)
    finally:
        done.set()
        monitor.join()
        progress()
    print('Outcomes',dict(Counter(r['state'] for r in rows.values())),
          'errors',dict(failures),'deferred',len(ids)-len(rows))
    return [rows.get(pid,dict(id=pid,state='deferred')) for pid in ids]


def main(action,kind):
    slot = int(os.environ['WORKER_SLOT'])
    ticket = os.environ['MS_TICKET']
    if not re.fullmatch('[a-f0-9]{24}',ticket):
        raise ValueError('Invalid ticket')
    stem = f'ms-{kind}-{slot}'
    if action=='open':
        transform('pending.enc','pending.gz',os.environ['ARTIFACT_KEY'],'ms-input/'+ticket,decrypt=True)
        with gzip.open('pending.gz','rt') as source:
            ids = json.load(source)
        if (len(ids)!=len(set(ids)) or not ids or
                not all(re.fullmatch('(?:[a-z0-9]{12}|xp[a-z0-9]{12})',pid) for pid in ids)):
            raise ValueError('Invalid manifest')
        Path('assigned.json').write_text(json.dumps(partition(ids,slot,kind)))
    elif action=='collect':
        rows = collect(json.loads(Path('assigned.json').read_text()),kind,slot)
        with gzip.open(stem+'.gz','wt') as out:
            for row in rows:
                print(json.dumps(row,ensure_ascii=False,separators=(',',':')),file=out)
    elif action=='seal':
        context = 'ms-output/{}/{}/{}'.format(ticket,os.environ['GITHUB_RUN_ID'],stem)
        transform(stem+'.gz',stem+'.enc',os.environ['ARTIFACT_KEY'],context)
    else:
        raise ValueError('Invalid action')


if __name__=='__main__':
    main(*sys.argv[1:])
