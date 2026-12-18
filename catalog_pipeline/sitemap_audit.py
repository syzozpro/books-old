"""Read-only membership audit of a fixed Google Play sitemap snapshot."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import hashlib
import json
import os
from pathlib import Path
import re
import time
from play_discovery import PACKAGE, sitemap, sitemap_url


def audit(snapshot, pages, targets, parallelism=50, fetch=sitemap, report=None, *, slot=0, workers=1):
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}_\d{8,12}', snapshot) or type(pages) is not int or not 1 <= pages <= 100000:
        raise ValueError('Invalid snapshot')
    if not targets or len(targets)>50 or any(not isinstance(p,str) or len(p)>250 or not PACKAGE.fullmatch(p) for p in targets):
        raise ValueError('Invalid target packages')
    if type(parallelism) is not int or not 1<=parallelism<=100:
        raise ValueError('Invalid concurrency')
    if type(workers) is not int or type(slot) is not int or not 0 <= slot < workers <= 60:
        raise ValueError('Invalid worker partition')
    targets=set(targets);found={};failures=[];checked=0;next_page=slot;started=time.monotonic()
    hashes = {}
    assigned = len(range(slot, pages, workers))
    def read(number):
        packages,state=fetch(sitemap_url(snapshot,number,pages),deadline=time.monotonic()+90)
        if packages is None:raise ValueError('Full sitemap contents required')
        return packages,state
    with ThreadPoolExecutor(max_workers=parallelism) as pool:
        pending={}
        while pending or next_page<pages:
            # A distributed audit also verifies every page against the catalog receipts.
            while len(pending)<parallelism and next_page<pages and (workers>1 or set(found)!=targets):
                future=pool.submit(read,next_page);pending[future]=next_page;next_page+=workers
            if not pending:break
            done,_=wait(pending,return_when=FIRST_COMPLETED)
            for future in done:
                number=pending.pop(future)
                try:packages,state=future.result()
                except Exception as error:
                    failures.append({'page':number,'error_class':type(error).__name__});continue
                checked+=1
                digest=state.get('packages_sha256') or hashlib.sha256('\n'.join(packages).encode()).hexdigest()
                if workers>1:
                    hashes[str(number)]=digest
                for package in targets.intersection(packages):
                    found.setdefault(package,{'page':number,'url':sitemap_url(snapshot,number,pages),
                                             'content_hash':digest})
                if report and (checked%250==0 or targets.intersection(packages)):
                    report({'snapshot':snapshot,'slot':slot,'checked':checked,'total':assigned,'found':found,'failed_pages':len(failures),'seconds':round(time.monotonic()-started,1)})
            if workers==1 and set(found)==targets:
                for future in pending:future.cancel()
                break
    if workers>1:
        return dict(snapshot=snapshot, total_pages=pages, workers=workers, slot=slot,
                    targets=sorted(targets), hashes=hashes, found=found, failures=failures)
    complete=checked==pages and not failures
    return {'snapshot':snapshot,'total_pages':pages,'checked_pages':checked,'all_pages_checked':complete,
            'found':found,'absent':sorted(targets-set(found)) if complete else [],
            'unresolved':sorted(targets-set(found)) if not complete else [],'failures':failures,
            'seconds':round(time.monotonic()-started,1),'database_writes':False}


def combine(snapshot, pages, targets, workers, parts):
    targets = sorted(set(targets))
    if len(parts) != workers:
        raise ValueError('Missing worker report')
    hashes, found, failures = {}, {}, []
    for slot, part in enumerate(parts):
        if (part['snapshot'],part['total_pages'],part['targets'],part['slot'],part['workers']) != (
                snapshot,pages,targets,slot,workers):
            raise ValueError('Unexpected worker inputs')
        expected = set(range(slot,pages,workers))
        for key, digest in part['hashes'].items():
            page = int(key)
            if page not in expected or not re.fullmatch('[0-9a-f]{64}',digest):
                raise ValueError('Invalid page receipt')
            expected.remove(page)
            hashes[page] = digest
        for failure in part['failures']:
            expected.remove(failure['page'])
            failures.append(failure)
        if expected:
            raise ValueError('Incomplete worker coverage')
        for package, hit in part['found'].items():
            if package not in targets or part['hashes'].get(str(hit['page'])) != hit['content_hash']:
                raise ValueError('Invalid package receipt')
            found.setdefault(package,hit)
    complete = len(hashes)==pages and not failures
    missing = sorted(set(targets)-found.keys())
    fingerprint = hashlib.sha256()
    for page in sorted(hashes):
        fingerprint.update(f'{page}:{hashes[page]}\n'.encode())
    return dict(snapshot=snapshot,total_pages=pages,checked_pages=len(hashes),
                all_pages_checked=complete,found=found,absent=missing if complete else [],
                unresolved=[] if complete else missing,failures=failures,database_writes=False,
                page_set_sha256=fingerprint.hexdigest() if complete else None)


def main():
    snapshots=json.loads(os.environ['AUDIT_SNAPSHOTS'])
    if not isinstance(snapshots,list) or not 1<=len(snapshots)<=3:raise ValueError('Expected 1–3 snapshots')
    targets=[p.strip() for p in os.environ['AUDIT_PACKAGES'].split(',') if p.strip()]
    workers=int(os.environ.get('AUDIT_WORKERS','1'))
    if not 1<=workers<=60:
        raise ValueError('Invalid worker count')
    if workers>1 and 'WORKER_SLOT' in os.environ:
        slot=int(os.environ['WORKER_SLOT'])
        parts=[audit(s['snapshot'],s['pages'],targets,slot=slot,workers=workers,
                     parallelism=int(os.environ.get('PLAY_REQUEST_PARALLELISM','50')),
                     report=lambda r:print(json.dumps(r),flush=True)) for s in snapshots]
        Path(f'part-{slot}.json').write_text(json.dumps(parts))
        for part in parts:
            print(json.dumps(dict(slot=slot,checked=len(part['hashes']),found=part['found'],
                                  failed=len(part['failures']))),flush=True)
        if any(part['failures'] for part in parts):
            raise RuntimeError('Sitemap page failures. Retry the failed workers.')
        return
    reports=[]
    shards=[json.loads(Path(f'part-{slot}.json').read_text()) for slot in range(workers)] if workers>1 else []
    for snapshot in snapshots:
        if shards:
            result=combine(snapshot['snapshot'],snapshot['pages'],targets,workers,
                           [shard[len(reports)] for shard in shards])
        else:
            result=audit(snapshot['snapshot'],snapshot['pages'],targets,report=lambda r:print(json.dumps(r),flush=True))
        reports.append(result);Path('sitemap-membership-audit.json').write_text(json.dumps(reports,indent=2))
        print(json.dumps({'audit_result':result}),flush=True)
    with open(os.environ.get('GITHUB_STEP_SUMMARY','sitemap-membership-audit-summary.txt'),'a') as output:
        output.write('```json\n'+json.dumps(reports,indent=2)+'\n```\n')
    if any(r['unresolved'] for r in reports):raise RuntimeError('Incomplete audit; absence is not established')


if __name__=='__main__':main()
