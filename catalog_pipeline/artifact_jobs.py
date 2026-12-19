"""GitHub collection entrypoints with no HTTP or SSH calls to the catalog host."""
import argparse
from contextlib import closing
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tarfile
import tempfile
import time

from .artifact_crypto import transform
from .artifact_rpc import ArtifactRPC, wire


def digest(path):
    with Path(path).open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def pack(files, destination, context):
    with tempfile.TemporaryDirectory() as folder:
        archive=Path(folder)/'payload.tar.gz'
        with tarfile.open(archive,'w:gz',compresslevel=3) as output:
            for name,path in files.items():
                output.add(path,arcname=name,recursive=False)
        transform(archive,destination,os.environ['STEAM_SYNC_TOKEN'],context)


def unpack(source, destination, context, allowed):
    destination=Path(destination);destination.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory() as folder:
        archive=Path(folder)/'payload.tar.gz'
        transform(source,archive,os.environ['STEAM_SYNC_TOKEN'],context,decrypt=True)
        with tarfile.open(archive,'r:gz') as incoming:
            seen=set();total=0
            for member in incoming:
                if not member.isfile() or member.name not in allowed or member.name in seen:
                    raise ValueError('Unexpected artifact member')
                seen.add(member.name);total+=member.size
                if total>2*1024**3:
                    raise ValueError('Expanded artifact exceeds limit')
                with incoming.extractfile(member) as reader, (destination/member.name).open('wb') as writer:
                    shutil.copyfileobj(reader,writer,1024*1024)
            return seen


def prepare(cycle,provider):
    if int(os.environ.get('GITHUB_RUN_ATTEMPT','1'))>1:
        from .artifact_restore import restore_plan
        if restore_plan(cycle,provider):
            Path('plan-restored').touch()
            print(wire({'phase':'artifact_plan','cycle':cycle,'provider':provider,'state':'restored'}),flush=True)
            return
    from . import jobs
    from play_discovery import manifest
    from .steam import query_page
    import steam_rankings
    deadline=time.monotonic()+1500
    if provider=='google_play':
        if 'PLAY_SNAPSHOT' in os.environ:
            from .play_inputs import snapshot_info
            snapshot,pages,_=snapshot_info()
        else:
            snapshot,pages=manifest()
        discovery={'snapshot':snapshot,'pages':pages}
    else:
        _,total=query_page(0)
        discovery={'total':total,'page_size':100,'pages':(total+99)//100}
        jobs.RANKS.mkdir(exist_ok=True)
        steam_rankings.plan(jobs.RANKS,deadline=deadline)
    plan={'cycle':cycle,'provider':provider,'github':jobs.provenance(),'workers':60,
          'discovery':discovery,'retry_discovery':True,'release_search':False,
          'delivery':'artifact-v1'}
    if provider=='steam':plan['tags']=jobs.tags()
    if provider=='google_play':
        from .prepared_play import prepare_pages
        prepare_pages(plan)
    jobs.PLAN.write_text(wire(plan),encoding='utf8')
    print(wire({'phase':'artifact_plan','cycle':cycle,'provider':provider,'pages':discovery['pages']}),flush=True)


def decrypt_inputs(cycle,provider,slot):
    for name in ('known',f'slot-{slot}'):
        target=Path(name+'.gz')
        transform(name+'.enc',target,os.environ['STEAM_SYNC_TOKEN'],f'input/{cycle}/{provider}/{name}',decrypt=True)
        destination='known.jsonl' if name=='known' else 'assignment.json'
        with gzip.open(target,'rb') as source,open(destination,'wb') as output:
            shutil.copyfileobj(source,output,1024*1024)
        target.unlink()


def collect_concurrently(cycle,provider,slot,seconds):
    from . import jobs
    if provider!='steam':return jobs.work(cycle,provider,slot,seconds)
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    import steam_rankings
    deadline=time.monotonic()+seconds-70
    cancelled=Event()
    def ranking_lane():
        attempt=0
        while time.monotonic()<deadline and not cancelled.is_set():
            attempt+=1
            try:
                steam_rankings.worker(jobs.RANKS,slot,deadline=deadline,cancel_event=cancelled)
                return
            except (OSError,ValueError) as error:
                print(wire({'phase':'ranking_partition_retry','slot':slot,'attempt':attempt,
                            'error_class':type(error).__name__}),flush=True)
                remaining=deadline-time.monotonic()
                if remaining<=15:raise
                cancelled.wait(min(15,remaining))
        raise RuntimeError('Ranking partition deadline exhausted')
    # This lane starts before game collection and uses the same finite job
    # deadline. A collector cannot publish success until BOTH lanes finish.
    with ThreadPoolExecutor(max_workers=1,thread_name_prefix='steam-ranking') as pool:
        ranking=pool.submit(ranking_lane)
        try:
            result=jobs.work(cycle,provider,slot,seconds,rankings_external=True)
            ranking.result()
            return result
        finally:cancelled.set()


def work(cycle,provider,slot,seconds):
    from . import jobs
    Path('result.enc').unlink(missing_ok=True)
    assignment=json.loads(Path('assignment.json').read_text())
    if (assignment['cycle'],assignment['provider'],assignment['slot'])!=(cycle,provider,slot):
        raise ValueError('Wrong worker input')
    if digest('known.jsonl')!=assignment['known_sha256']:
        raise ValueError('Known identity snapshot checksum mismatch')
    input_hash=digest('assignment.json')
    plan=jobs.read_plan(cycle,provider)
    if plan.get('delivery')!='artifact-v1':raise ValueError('Not an artifact plan')
    plan_hash=digest(jobs.PLAN)
    context=f'{cycle}/{provider}/{slot}'
    if int(os.environ.get('GITHUB_RUN_ATTEMPT','1'))>1:
        from .artifact_restore import restore_completed_result
        if restore_completed_result(cycle,provider,slot):
            with tempfile.TemporaryDirectory() as temporary:
                unpack('result.enc',temporary,'results/'+context,{'manifest.json','commands.jsonl'})
                meta=json.loads((Path(temporary)/'manifest.json').read_text());g=meta.get('github',{})
                if (meta.get('cycle')!=cycle or meta.get('provider')!=provider or meta.get('slot')!=slot or
                        meta.get('state')!='collected' or meta.get('input_sha256')!=input_hash or
                        meta.get('plan_sha256')!=plan_hash or g.get('run_id')!=os.environ['GITHUB_RUN_ID'] or
                        g.get('sha')!=os.environ['GITHUB_SHA'] or type(g.get('attempt')) is not int or
                        not 1<=g['attempt']<=int(os.environ['GITHUB_RUN_ATTEMPT']) or
                        meta.get('sha256')!=digest(Path(temporary)/'commands.jsonl')):
                    raise ValueError('Published worker result provenance/checksum mismatch')
            Path('result-restored').touch()
            print(wire({'phase':'artifact_result_restored','cycle':cycle,'provider':provider,'slot':slot}),flush=True)
            return
    journal=Path('collection.sqlite')
    if Path('resume.enc').is_file():
        with tempfile.TemporaryDirectory() as temporary:
            unpack('resume.enc',temporary,'checkpoint/'+context,{'collection.sqlite','manifest.json'})
            prior=json.loads((Path(temporary)/'manifest.json').read_text())
            if prior['input_sha256']!=input_hash or prior['plan_sha256']!=plan_hash:
                raise ValueError('Checkpoint belongs to another input or discovery snapshot')
            shutil.copyfile(Path(temporary)/'collection.sqlite',journal)
    with open('known.jsonl') as source:known={json.loads(line) for line in source}
    rpc=ArtifactRPC(journal,assignment,known)
    jobs.rpc=rpc
    os.environ['PLAY_CHECKPOINT_BATCHING']='0'  # No network queue; SQLite serializes journal commits.
    identity={'cycle':cycle,'provider':provider,'slot':slot,'input_sha256':input_hash,
              'plan_sha256':plan_hash,'github':jobs.provenance()}
    try:
        result=collect_concurrently(cycle,provider,slot,seconds)
        if result.get('state')!='complete':
            raise RuntimeError('Collection remains unfinished; resume the saved journal')
        info=rpc.export('commands.jsonl',plan['discovery']['pages'])
        metadata={**identity,**info}
        Path('result-manifest.json').write_text(wire(metadata))
        files={'manifest.json':Path('result-manifest.json'),'commands.jsonl':Path('commands.jsonl')}
        if provider=='steam':
            ranking_path=jobs.RANKS/f'worker-{slot}.json'
            metadata['rankings_sha256']=digest(ranking_path)
            Path('result-manifest.json').write_text(wire(metadata))
            # The ranking finalizer needs only this small partition, not every
            # worker's full catalog journal (which can exhaust runner storage).
            pack({'manifest.json':Path('result-manifest.json'),'rankings.json':ranking_path},
                 'ranking.enc','ranking-part/'+context)
        pack(files,'result.enc','results/'+context)
        print(wire({'phase':'artifact_collected',**metadata}),flush=True)
    finally:
        # A GitHub retry downloads this immutable local state instead of fetching
        # already staged batches again. A failed collector never uploads result.enc.
        with closing(sqlite3.connect('checkpoint.sqlite')) as backup:
            rpc.db.backup(backup)
        Path('checkpoint-manifest.json').write_text(wire(identity))
        pack({'collection.sqlite':Path('checkpoint.sqlite'),'manifest.json':Path('checkpoint-manifest.json')},
             'checkpoint.enc','checkpoint/'+context)
        rpc.close()


def rankings(cycle):
    """Merge/verify all sixty list partitions and collect missing ranked games."""
    # The workflow allows 60 minutes. Keep five minutes outside this budget for
    # setup/upload and reserve ten minutes for resolving new ranked identities;
    # a long list recheck must not consume the entire resolution window.
    deadline=time.monotonic()+3300
    from . import jobs
    from .rankings import database_snapshots
    from .steam_discovery import SteamDiscovery
    from .steam_enrichment import ListingStatus
    from .steam_free import store_listing_status
    import steam_rankings
    provider='steam';plan=jobs.read_plan(cycle,provider);jobs.RANKS.mkdir(exist_ok=True)
    if int(os.environ.get('GITHUB_RUN_ATTEMPT','1'))>1:
        from .artifact_restore import restore_ranking_result
        if restore_ranking_result(cycle):
            with tempfile.TemporaryDirectory() as temporary:
                unpack('result.enc',temporary,f'results/{cycle}/{provider}/60',{'manifest.json','commands.jsonl'})
                meta=json.loads((Path(temporary)/'manifest.json').read_text())
                current=jobs.provenance();prior=meta.get('github',{})
                if (meta.get('cycle')!=cycle or meta.get('provider')!=provider or meta.get('slot')!=60 or
                    meta.get('state')!='collected' or meta.get('plan_sha256')!=digest(jobs.PLAN) or
                    prior.get('run_id')!=current['run_id'] or prior.get('sha')!=current['sha'] or
                    type(prior.get('attempt')) is not int or not 1<=prior['attempt']<=current['attempt'] or
                    meta.get('sha256')!=digest(Path(temporary)/'commands.jsonl')):
                    raise ValueError('Published ranking result does not match current run')
            Path('result-restored').touch()
            print(wire({'phase':'ranking_result_restored','cycle':cycle}),flush=True)
            return
    for slot in range(60):
        with tempfile.TemporaryDirectory() as temporary:
            unpack(Path('results')/str(slot)/'ranking.enc',temporary,f'ranking-part/{cycle}/{provider}/{slot}',
                   {'manifest.json','rankings.json'})
            meta=json.loads((Path(temporary)/'manifest.json').read_text())
            if meta['cycle']!=cycle or meta['provider']!=provider or meta['slot']!=slot or meta['state']!='collected' or meta['plan_sha256']!=digest(jobs.PLAN):
                raise ValueError('Wrong ranking worker result')
            path=Path(temporary)/'rankings.json'
            if digest(path)!=meta['rankings_sha256']:raise ValueError('Ranking checksum mismatch')
            shutil.copyfile(path,jobs.RANKS/f'worker-{slot}.json')
    assembled=steam_rankings.assemble(jobs.RANKS,deadline=deadline-600)
    snapshots=database_snapshots(assembled)
    with open('known.jsonl') as source:known={json.loads(line) for line in source}
    needed=sorted({entry['package'] for snapshot in snapshots for entry in snapshot['entries']}-known)
    excluded={};seq=0
    with open('commands.jsonl','w') as output,ListingStatus(store_listing_status) as free:
        resolver=SteamDiscovery(cycle,None,plan['tags'],free_status=free)
        def save(action,**fields):
            nonlocal seq
            seq+=1;output.write(wire({'seq':seq,'request':{'schema':2,'cycle':cycle,'provider':provider,'action':action,**fields}})+'\n')
        for offset in range(0,len(needed),50):
            chunk=needed[offset:offset+50]
            rows,details,omitted,at=resolver.resolve(chunk,[],deadline)
            save('ranking-resolve',packages=chunk,records=list(rows.values()),details=list(details.values()),excluded=omitted,checked_at=at)
            excluded.update(omitted)
        for snapshot in database_snapshots(assembled,excluded):save('ranking-publish',snapshot=snapshot)
    metadata={'cycle':cycle,'provider':provider,'slot':60,'state':'collected','commands':seq,
              'sha256':digest('commands.jsonl'),'plan_sha256':digest(jobs.PLAN),'github':jobs.provenance()}
    Path('result-manifest.json').write_text(wire(metadata))
    pack({'manifest.json':Path('result-manifest.json'),'commands.jsonl':Path('commands.jsonl')},
         'result.enc',f'results/{cycle}/{provider}/60')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('action',choices=['prepare','decrypt-inputs','work','rankings'])
    parser.add_argument('--cycle',type=int,required=True)
    parser.add_argument('--provider',choices=['google_play','steam'],required=True)
    parser.add_argument('--slot',type=int,default=0)
    parser.add_argument('--seconds',type=int,default=19800)
    args=parser.parse_args()
    if args.action=='prepare':prepare(args.cycle,args.provider)
    elif args.action=='decrypt-inputs':decrypt_inputs(args.cycle,args.provider,args.slot)
    elif args.action=='work':work(args.cycle,args.provider,args.slot,args.seconds)
    else:
        if args.provider!='steam':raise ValueError('Rankings require Steam')
        rankings(args.cycle)


if __name__=='__main__':main()
