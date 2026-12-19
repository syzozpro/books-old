"""Read-only membership audit of a fixed Google Play sitemap snapshot."""
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
import hashlib
import json
import os
from pathlib import Path
import re
import time
from play_discovery import PACKAGE, sitemap, sitemap_url


def audit(snapshot, pages, targets, parallelism=50, fetch=sitemap, report=None):
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}_\d{8,12}', snapshot) or type(pages) is not int or pages < 1:
        raise ValueError('Invalid snapshot')
    if not targets or len(targets)>50 or any(not isinstance(p,str) or len(p)>250 or not PACKAGE.fullmatch(p) for p in targets):
        raise ValueError('Invalid target packages')
    if type(parallelism) is not int or not 1<=parallelism<=100:
        raise ValueError('Invalid concurrency')
    targets=set(targets);found={};failures=[];checked=0;next_page=0;started=time.monotonic()
    def read(number):
        packages,state=fetch(sitemap_url(snapshot,number,pages),deadline=time.monotonic()+90)
        if packages is None:raise ValueError('Full sitemap contents required')
        return packages,state
    with ThreadPoolExecutor(max_workers=parallelism) as pool:
        pending={}
        while pending or next_page<pages:
            while len(pending)<parallelism and next_page<pages and set(found)!=targets:
                future=pool.submit(read,next_page);pending[future]=next_page;next_page+=1
            if not pending:break
            done,_=wait(pending,return_when=FIRST_COMPLETED)
            for future in done:
                number=pending.pop(future)
                try:packages,state=future.result()
                except Exception as error:
                    failures.append({'page':number,'error_class':type(error).__name__});continue
                checked+=1
                for package in targets.intersection(packages):
                    found.setdefault(package,{'page':number,'url':sitemap_url(snapshot,number,pages),
                                             'content_hash':state.get('packages_sha256') or hashlib.sha256('\n'.join(packages).encode()).hexdigest()})
                if report and (checked%1000==0 or targets.intersection(packages)):
                    report({'snapshot':snapshot,'checked':checked,'total':pages,'found':found,'failed_pages':len(failures),'seconds':round(time.monotonic()-started,1)})
            if set(found)==targets:
                for future in pending:future.cancel()
                break
    complete=checked==pages and not failures
    return {'snapshot':snapshot,'total_pages':pages,'checked_pages':checked,'all_pages_checked':complete,
            'found':found,'absent':sorted(targets-set(found)) if complete else [],
            'unresolved':sorted(targets-set(found)) if not complete else [],'failures':failures,
            'seconds':round(time.monotonic()-started,1),'database_writes':False}


def main():
    snapshots=json.loads(os.environ['AUDIT_SNAPSHOTS'])
    if not isinstance(snapshots,list) or not 1<=len(snapshots)<=3:raise ValueError('Expected 1–3 snapshots')
    targets=[p.strip() for p in os.environ['AUDIT_PACKAGES'].split(',') if p.strip()]
    reports=[]
    for snapshot in snapshots:
        result=audit(snapshot['snapshot'],snapshot['pages'],targets,report=lambda r:print(json.dumps(r),flush=True))
        reports.append(result);Path('sitemap-membership-audit.json').write_text(json.dumps(reports,indent=2))
        print(json.dumps({'audit_result':result}),flush=True)
    with open(os.environ.get('GITHUB_STEP_SUMMARY','sitemap-membership-audit-summary.txt'),'a') as output:
        output.write('```json\n'+json.dumps(reports,indent=2)+'\n```\n')
    if any(r['unresolved'] for r in reports):raise RuntimeError('Incomplete audit; absence is not established')


if __name__=='__main__':main()
