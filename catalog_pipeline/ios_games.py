"""GitHub owns sitemap candidates. Only verified listings and aggregate counts leave Actions."""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from . import ios_discovery, ios_flow as flow

DAY = 86400


def read(path, kind):
    with flow.envelope(path, kind, read=True) as f:
        for line in f:
            yield json.loads(line)


def write(path, kind, data):
    with flow.envelope(path, kind) as f:
        flow.emit(f, data)


def save_queue(queue, next_discovery):
    # Each checkpoint belongs to its own workflow run, including across cycles.
    with flow.envelope('queue.enc', 'queue', identity='queue-'+os.environ['GITHUB_RUN_ID']) as f:
        flow.emit(f, dict(count=len(queue), discovery=next_discovery))
        for app, (cc, due) in queue.items():
            flow.emit(f, [app, cc, due])


def restore():
    if not os.getenv('PREVIOUS'):
        return {}, 0
    with flow.envelope('queue.enc', 'queue', read=True, identity='queue-'+os.environ['PREVIOUS']) as f:
        info = json.loads(next(f))
        queue = {}
        for line in f:
            app, cc, due = json.loads(line)
            flow.validate(app, cc)
            queue[app] = (cc, due)
        if len(queue) != info['count']:
            raise ValueError('Checkpoint count mismatch')
        return queue, info['discovery']


def migrate():
    """One-time recovery from encrypted legacy GitHub artifacts, without Apple requests."""
    spec = json.loads(os.environ['LEGACY'])
    cycle = os.environ['PIPELINE_CYCLE']
    queue = {}
    for kind in ('discovery', 'seed', 'full'):
        run, key, at = spec[kind]
        os.environ['DISPATCH_KEY'] = key
        name = f'catalog-plan-{cycle}-ios'
        args = ['gh','run','download',str(int(run)),'-D',kind,'-n',name]
        subprocess.run(args, check=True)
        if kind == 'full':
            subprocess.run(args[:-2]+['-p',f'catalog-result-{cycle}-ios-*'],check=True)
        folder = Path(kind)
        if (folder/name).is_dir():
            folder /= name
        info, = read(folder/'status.enc','status')
        pairs = {r['id']:r['country'] for r in read(folder/'plan.enc','plan')}
        if len(pairs) != info['count']:
            raise ValueError('Incomplete historical plan')
        if kind == 'discovery':
            queue = {app:(cc,0) for app,cc in pairs.items()}
            due = at + (7 if info['complete'] else 1)*DAY
        elif kind == 'seed':
            # Seed was already confirmed in the game catalog.
            for app in pairs:
                queue.pop(app,None)
        else:
            for s in range(info['slots']):
                path = Path(kind)/f'catalog-result-{cycle}-ios-{s}'/'result.enc'
                for row in read(path,f'result:{s}'):
                    app, cc = row['id'], row['country']
                    if pairs.pop(app) != cc or queue[app][0] != cc:
                        raise ValueError('Historical assignment mismatch')
                    if row['state']=='game':
                        del queue[app]
                    else:
                        queue[app] = (cc, at+{'unknown':1,'non_game':90}[row['state']]*DAY)
            if pairs:
                raise ValueError('Historical results missing')
    save_queue(queue,due)
    os.environ['PREVIOUS'] = os.environ['GITHUB_RUN_ID']
    restored, stamp = restore()
    if restored != queue or stamp != due:
        raise ValueError('Checkpoint replay failed')
    digest = hashlib.sha256()
    for app in sorted(queue):
        cc, stamp = queue[app]
        digest.update(f'{app} {cc} {stamp}\n'.encode())
    print('Verified checkpoint',len(queue),'pending',sum(t==0 for _,t in queue.values()),digest.hexdigest())


def prepare():
    queue, discovery = restore()
    now = int(time.time())
    known = {}
    with flow.envelope('assignment.enc','assignment',read=True) as f:
        options=json.loads(next(f))
        for line in f:
            app,cc,due=json.loads(line)
            flow.validate(app,cc)
            known[app]=(cc,due)
    if len(known)!=options['count']:
        raise ValueError('Invalid game list')
    charts = {}
    partial = stopped = False
    if options['charts']:
        report = ios_discovery.collect_charts(genres=ios_discovery.GAME_GENRES)
        charts = report['charts']
        for app,cc in report['seeds'].items():
            queue[app]=(cc,0)
        partial = not report['complete']
        stopped = report['stopped']
    if now>=discovery and not stopped:
        report = ios_discovery.collect_sitemaps('ios-sitemaps')
        for app,cc in report['seeds'].items():
            if app not in queue or queue[app][0]!=cc:
                queue[app]=(cc,0)
        discovery = now+(7 if report['complete'] else 1)*DAY
        partial |= not report['complete']
        stopped = report['stopped']
    # The server supplies only the known game IDs and their next refresh time.
    # Remove them from discovery even when their refresh is not due yet.
    for app in known:
        queue.pop(app,None)
    # An independent full refresh includes all known games and the one-day
    # unresolved queue. Exclude the 90-day non-game entries.
    refresh=options.get('refresh_all') is True
    updates={app:cc for app,(cc,due) in known.items() if refresh or due<=now}
    candidates={app:cc for app,(cc,due) in queue.items() if due<=now+(DAY if refresh else 0)}
    chunks = flow.listing_batches({**updates,**candidates})
    slots = min(flow.SLOTS,len(chunks)) if not stopped else 0
    Path('partitions').mkdir(exist_ok=True)
    with ExitStack() as stack:
        files=[stack.enter_context(flow.envelope(f'partitions/{s}.enc',f'input:{s}')) for s in range(slots)]
        if slots:
            for n,(cc,ids) in enumerate(chunks):
                for app in ids:
                    flow.emit(files[n%slots],dict(id=app,country=cc,update=app in updates))
    with flow.envelope('internal.enc','internal') as f:
        flow.emit(f,dict(discovery=discovery, partial=partial, stopped=stopped, charts=charts,
                         slots=slots, count=len(updates)+len(candidates), at=now,
                         known=list(known),updates=updates))
        for app,(cc,due) in queue.items():
            flow.emit(f,[app,cc,due])
    flow.output('slots',list(range(slots)))
    flow.output('collect',bool(slots))
    print('Discovery candidates',len(candidates),'game updates',len(updates),'slots',slots)


def verify():
    from unittest.mock import patch
    write('assignment.enc','assignment',dict(charts=False,count=0))
    with patch.object(ios_discovery,'collect_sitemaps',return_value=dict(
            seeds={},complete=True,stopped=False)):
        prepare()
    info=next(read('internal.enc','internal'))
    assigned=set()
    for slot in range(info['slots']):
        for row in read(f'partitions/{slot}.enc',f'input:{slot}'):
            if row['id'] in assigned or row['update']:
                raise ValueError('Unexpected partition entry')
            assigned.add(row['id'])
    if len(assigned)!=info['count']:
        raise ValueError('Missing partition entries')
    print('Unique assigned IDs',len(assigned),'in',info['slots'],'partitions')


def worker():
    s=int(os.environ['WORKER_SLOT'])
    rows=list(read(f'{s}.enc',f'input:{s}'))
    results, stopped = flow.lookup_partition(rows)
    with flow.envelope('result.enc',f'result:{s}') as games, flow.envelope(f'marks-{s}.enc',f'marks:{s}') as marks:
        for row in results:
            state=row['state']
            if state=='game':
                record=row['record']
                if (record['id']!=row['id'] or record['country'].upper()!=row['country'] or
                        '6014' not in record['genre_ids'] or not record.get('title')):
                    raise ValueError('Invalid game evidence')
                record['country']=row['country']
                flow.emit(games,dict(id=row['id'],country=row['country'],state='game',record=record))
            # Classification never goes into the host-facing file.
            flow.emit(marks,[row['id'],row['country'],state,int(row.get('retry_after') or 0),bool(row.get('throttled'))])
    print('Game records',sum(r['state']=='game' for r in results),'stopped',stopped)


def finalize():
    src=read('internal.enc','internal')
    info=next(src)
    queue={app:(cc,due) for app,cc,due in src}
    now=info['at']
    updates=info['updates']
    known=set(info['known'])
    seen=set()
    checked=unknown=retry=0
    slots={}
    for s in range(info['slots']):
        path=Path(f'marks-{s}.enc')
        # A lost worker leaves its IDs in the checkpoint.
        if not path.is_file() or not Path(f'delivered-{s}').is_file():
            continue
        game_count=0
        for app,cc,state,delay,blocked in read(path,f'marks:{s}'):
            if app in seen or cc != updates.get(app,queue.get(app,(None,))[0]):
                raise ValueError('Unexpected classification')
            seen.add(app)
            if blocked:
                retry=max(retry,3600,delay)
                continue
            checked+=1
            if state=='game':
                known.add(app)
                queue.pop(app,None)
                game_count+=1
            elif state in ('non_game','unknown'):
                if state=='unknown' or app in updates:
                    unknown+=1
                if app not in updates:
                    queue[app]=(cc,now+(DAY if state=='unknown' else 90*DAY))
            else:
                raise ValueError('Unknown classification')
        slots[str(s)]=game_count
    charts={name:c for name,c in info['charts'].items() if set(c['positions'])<=known}
    partial=(info['partial'] or checked!=info['count'] or unknown>0 or len(charts)!=len(info['charts']))
    save_queue(queue,info['discovery'])
    write('summary.enc','summary',dict(assigned=info['count'],checked=checked,unknown=unknown,
          slots=slots,charts=charts,partial=partial,remaining=info['count']-checked,
          retry=max(retry,3600 if info['stopped'] else 0),discovery=info['discovery']))
    print('Checked',checked,'of',info['count'],'games',sum(slots.values()),'unresolved',unknown)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a') as report:
            print('## App Store results',file=report)
            print(f"Checked {checked:,} of {info['count']:,} listings. Verified {sum(slots.values()):,} games. "
                  f"Unresolved {unknown:,}. Pending {info['count']-checked:,}.",file=report)


if __name__=='__main__':
    {'migrate':migrate,'verify':verify,'prepare':prepare,'worker':worker,'finalize':finalize}[sys.argv[1]]()
