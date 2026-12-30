"""GitHub job entry points for the two provider workflows."""
import argparse
from contextlib import contextmanager
from collections import deque
import json
import os
import re
from pathlib import Path
import time
from urllib.parse import urlencode
from urllib.request import urlopen

from . import checkpoint_transport
import steam_rankings
from .worker import Worker, PendingWork, BudgetExhausted, CheckpointWait, CheckpointUnavailable
from .discovery import PlayDiscovery
from .steam_discovery import SteamDiscovery
from .steam_worker import SteamWorker
from .steam_enrichment import ListingStatus
from .steam_free import store_listing_status
from .steam_followers import GameFollowers
from .steam_developers import GameDevelopers
from .steam_fields import parse_store_tags
from .rankings import database_snapshots

WORKERS = 60
PLAN = Path('pipeline-plan.json')
RANKS = Path('pipeline-rankings')


@contextmanager
def steam_sources(provider):
    if provider != 'steam':
        yield {}
        return
    with (ListingStatus(store_listing_status) as free_status, GameFollowers() as followers,
          GameDevelopers() as developers):
        yield {'free_status':free_status, 'followers':followers, 'developers':developers}


def provenance():
    run = os.environ.get('GITHUB_RUN_ID', '')
    sha = os.environ.get('GITHUB_SHA', '')
    attempt = os.environ.get('GITHUB_RUN_ATTEMPT', '1')
    if not re.fullmatch(r'[1-9][0-9]{0,29}', run) or not re.fullmatch(r'[a-f0-9]{40}', sha) or not re.fullmatch(r'[1-9][0-9]{0,4}', attempt) or int(attempt)>10000:
        raise ValueError('GitHub run provenance required')
    return {'run_id': run, 'sha': sha, 'attempt': int(attempt)}


def rpc(payload, timeout):
    payload = {**payload, 'github': provenance(), 'dispatch_token': os.environ['PIPELINE_DISPATCH_TOKEN']}
    return checkpoint_transport.request(payload, os.environ['STEAM_SYNC_TOKEN'], timeout)


def tags():
    url = 'https://api.steampowered.com/IStoreService/GetTagList/v1/?' + urlencode({'input_json': json.dumps({'language': 'english'})})
    with urlopen(url, timeout=30) as response:
        raw = response.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError('Tag dictionary exceeds limit')
    return parse_store_tags(json.loads(raw))


def bind_run(cycle, provider, deadline=None):
    worker = Worker(cycle, rpc)
    # Give transient host blocks time to clear, while reserving time for the
    # caller to checkpoint before GitHub's hard job timeout.
    deadline = min(deadline, time.monotonic()+1200) if deadline is not None else time.monotonic()+1200
    payload = {'schema': 2, 'action': 'bind-run', 'cycle': cycle, 'provider': provider}
    while True:
        try:
            return worker.request(payload, min(deadline, time.monotonic()+90))
        except (CheckpointWait, CheckpointUnavailable) as error:
            # Retry transport failures within the job budget, never origin
            # authentication/validation errors or a superseded run.
            remaining = deadline-time.monotonic()
            print(json.dumps({'phase':'startup_pending', 'provider':provider,
                              'remaining_seconds':max(0, int(remaining)),
                              'error':str(error)[:250]}), flush=True)
            if remaining <= 1:
                raise


def prepare(cycle, provider):
    deadline = time.monotonic()+900
    bind_run(cycle, provider, deadline-300)
    status = Worker(cycle, rpc).request({'schema':2,'action':'status','cycle':cycle,'provider':provider}, min(deadline,time.monotonic()+90))
    if status.get('ready') is True:
        PLAN.write_text(json.dumps({'cycle':cycle,'provider':provider,'github':provenance(),
                                    'workers':WORKERS,'provider_complete':True,'discovery':{'pages':0}}), encoding='utf8')
        print(json.dumps({'prepared':provider,'cycle':cycle,'provider_complete':True}), flush=True)
        return
    discovery = PlayDiscovery(cycle, rpc) if provider == 'google_play' else SteamDiscovery(cycle, rpc)
    plan = {'cycle': cycle, 'provider': provider, 'github': provenance(), 'workers': WORKERS,
            'discovery': discovery.plan(min(deadline,time.monotonic()+300))}
    plan['retry_discovery'] = True
    if provider == 'google_play':
        plan['release_search'] = False  # Existing dates belong to the standalone backfill.
    if provider == 'steam':
        plan['tags'] = tags()
        steam_rankings.plan(RANKS,deadline=deadline)
    PLAN.write_text(json.dumps(plan), encoding='utf8')
    print(json.dumps({'prepared': provider, 'cycle': cycle, 'workers': WORKERS, 'discovery_pages': plan['discovery']['pages']}))


def read_plan(cycle, provider):
    plan = json.loads(PLAN.read_text())
    current = provenance();saved = plan.get('github')
    if os.environ.get('CATALOG_REPAIR_ORIGIN_FILE'):
        from .artifact_repair import read_origin
        current=read_origin(cycle,provider)['github']
    if plan.get('cycle') != cycle or plan.get('provider') != provider or plan.get('workers') != WORKERS or not isinstance(saved, dict) or saved.get('run_id') != current['run_id'] or saved.get('sha') != current['sha'] or type(saved.get('attempt')) is not int or not 1 <= saved['attempt'] <= current['attempt']:
        raise ValueError('Plan belongs to another run')
    plan['tags'] = {int(k): v for k, v in plan.get('tags', {}).items()}
    return plan


def work(cycle, provider, slot, seconds, *, rankings_external=False):
    if not 0 <= slot < WORKERS or not 120 <= seconds <= 21000:
        raise ValueError('Invalid worker bounds')
    plan = read_plan(cycle, provider)
    if plan.get('provider_complete') is True:
        return {'state':'complete','discovery_pages':0,'phases':[]}
    pages = None
    if provider == 'google_play' and 'prepared_play' in plan:
        from .prepared_play import fetch_slot
        pages = fetch_slot(plan, slot)
    parallelism = int(os.environ.get('PLAY_REQUEST_PARALLELISM', '1')) if provider == 'google_play' else 1
    if not 1 <= parallelism <= 100:
        raise ValueError('Play request parallelism must be 1–100')
    if parallelism == 1:
        return work_lane(cycle, provider, slot, seconds, prepared=pages,
                         rankings_external=rankings_external)
    from .parallel import run_lanes
    deadline = time.monotonic()+seconds
    bind_run(cycle, provider, deadline-70)
    return run_lanes(parallelism, rpc, lambda lane, host_rpc, fetch, deadline:
        work_lane(cycle, provider, slot, seconds, lane=lane, lanes=parallelism,
                  plan=plan, prepared=pages, host_rpc=host_rpc, fetch=fetch, deadline=deadline),
        max(0, deadline-time.monotonic()))


def work_lane(cycle, provider, slot, seconds, *, lane=0, lanes=1, plan=None, prepared=None,
              host_rpc=None, fetch=None, deadline=None, rankings_external=False):
    if not 0 <= slot < WORKERS or not 120 <= seconds <= 21000:
        raise ValueError('Invalid worker bounds')
    deadline = deadline if deadline is not None else time.monotonic()+seconds
    if plan is None:
        plan = read_plan(cycle, provider)
        bind_run(cycle, provider, deadline-70)
    host_rpc = host_rpc or rpc
    pages = deque(range(slot+WORKERS*lane, plan['discovery']['pages'], WORKERS*lanes))
    page_attempts, exhausted_pages = {}, []
    errors = {}
    refresh_done = False
    retry_done = lane != 0 or not plan.get('retry_discovery', False)
    rankings_done = provider != 'steam' or rankings_external
    release_search = None
    release_done = True
    if provider == 'google_play' and lane == 0 and plan.get('release_search'):
        from .play_release_search import PlayReleaseSearch
        release_search = PlayReleaseSearch(cycle, host_rpc)
        release_done = False
    ranking_attempts = 0
    final_discovery_attempted = False
    with steam_sources(provider) as sources:
        if provider == 'google_play':
            if 'prepared_play' in plan and prepared is None:
                raise ValueError('Prepared Play partition required')
            discovery = PlayDiscovery(cycle, host_rpc, page_stride=WORKERS*lanes,
                                      fetch=fetch, prepared=prepared)
        else:
            discovery = SteamDiscovery(cycle, host_rpc, plan['tags'], **sources)
        if provider == 'steam':
            from .steam_enrichment import PublicBuilds
            from collect import fetch_engines
            worker = SteamWorker(cycle, host_rpc, plan['tags'], builds=PublicBuilds(), engines_fn=fetch_engines, **sources)
        else:
            worker = Worker(cycle, host_rpc, **({'fetch':fetch} if fetch is not None else {}))
        def discover(until, final=False):
            # Visit each currently queued page at most once in this slice. A bad
            # page goes behind the others; its durable host receipt stays pending.
            for _ in range(len(pages)):
                if time.monotonic() > until-65:
                    break
                page = pages.popleft()
                page_attempts[page] = page_attempts.get(page, 0)+1
                try:
                    print(json.dumps(discovery.run_page(plan['discovery'], page, until)), flush=True)
                    errors.pop('page:'+str(page), None)
                except (PendingWork, OSError) as error:
                    if isinstance(error, (CheckpointWait, CheckpointUnavailable)):
                        # Admission delays do not spend the provider's finite
                        # failure allowance. The overall job deadline still wins.
                        page_attempts[page] -= 1
                        pages.append(page)
                        if isinstance(error, CheckpointUnavailable):
                            # A short host retry slice must not spend the page's
                            # provider failure allowance. Keep trying within the
                            # job budget, but retain real outages until an ack.
                            errors['page:'+str(page)] = str(error)[:250]
                    else:
                        if not isinstance(error, BudgetExhausted):errors['page:'+str(page)] = str(error)[:250]
                        (exhausted_pages if final or page_attempts[page]>=2 else pages).append(page)
                    print(json.dumps({'phase':'discovery_pending','page':page,'error':str(error)[:250]}), flush=True)

        while time.monotonic() < deadline-70:
            round_started = time.monotonic()
            # Saved-game writes begin before the first sitemap page. Bounded
            # slices then alternate with discovery instead of waiting hours.
            if not refresh_done:
                budget = min(180, max(80, int((deadline-time.monotonic()-5)/3)))
                budget = min(budget, int(deadline-time.monotonic()-5))
                if budget >= 70:
                    try:
                        result = worker.run(budget)
                        if not isinstance(result, dict) or result.get('state') != 'drained':
                            raise RuntimeError('Unexpected refresh slice result')
                        refresh_done = True
                        errors.pop("refresh", None)
                        print(json.dumps(result), flush=True)
                    except PendingWork as error:
                        if not isinstance(error, (BudgetExhausted, CheckpointWait)):errors["refresh"] = str(error)[:250]
                        # A slice deadline is not completion. Only the explicit
                        # host-drained response can clear this pending lane.
                        print(json.dumps({'phase':'refresh_pending','error':str(error)[:250]}), flush=True)
                        # A fetched batch must reach durable intake before this
                        # lane spends another slice on discovery/region work.
                        if worker.pending_payload is not None:
                            continue
            if not retry_done and time.monotonic() < deadline-70:
                try:
                    result = discovery.retry_pending(slot, min(deadline-5, time.monotonic()+180))
                    if not isinstance(result, dict) or result.get('state') != 'drained':
                        raise RuntimeError('Unexpected discovery retry result')
                    retry_done = True
                    errors.pop('discovery_retries', None)
                    print(json.dumps(result), flush=True)
                except (PendingWork, OSError) as error:
                    if not isinstance(error, (BudgetExhausted, CheckpointWait)):
                        errors['discovery_retries'] = str(error)[:250]
                    print(json.dumps({'phase': 'discovery_retry_pending', 'error': str(error)[:250]}), flush=True)
            # Increase a slow ranking partition's
            # allowance on later rounds; give it the rest when other lanes finish.
            if not rankings_done and time.monotonic() < deadline-70:
                alone = refresh_done and not pages and not exhausted_pages
                until = deadline-5 if alone else min(deadline-5, time.monotonic()+min(900,300*2**min(ranking_attempts,2)))
                ranking_attempts += 1
                try:
                    steam_rankings.worker(RANKS, slot, deadline=until)
                    rankings_done = True
                    errors.pop("rankings", None)
                except (PendingWork, OSError, ValueError) as error:
                    if not isinstance(error, (BudgetExhausted, steam_rankings.RankingBudgetExhausted)):errors['rankings'] = str(error)[:250]
                    print(json.dumps({'phase':'rankings_pending','error':str(error)[:250]}), flush=True)
            if pages and time.monotonic() < deadline-70:
                alone = refresh_done and rankings_done and release_search is None
                discover(deadline-5 if alone else min(deadline-5,time.monotonic()+180))
            if release_search is not None and time.monotonic() < deadline-70:
                # This occupies lane zero, not an additional runner or fetch
                # thread. Recheck after each round because discovery can add
                # games. The host finalizer also fences any late queued work.
                release_done = False
                try:
                    result = release_search.run(slot, min(deadline-5, time.monotonic()+180))
                    if result.get('state') != 'drained':
                        raise RuntimeError('Unexpected release search result')
                    release_done = True
                    errors.pop('release_search', None)
                except (PendingWork, OSError) as error:
                    if not isinstance(error, (BudgetExhausted, CheckpointWait)):
                        errors['release_search'] = str(error)[:250]
                    print(json.dumps({'phase': 'release_search_pending', 'error': str(error)[:250]}), flush=True)
            if refresh_done and retry_done and rankings_done and release_done and not pages:
                if exhausted_pages and not final_discovery_attempted and time.monotonic() < deadline-70:
                    # A legitimate slow page must not be trapped forever by the
                    # fairness quantum. Once all other work has drained, allow
                    # one final pass with the complete remaining job budget.
                    pages.extend(exhausted_pages);exhausted_pages.clear()
                    final_discovery_attempted = True
                    discover(deadline-5, final=True)
                if not pages:
                    break
            # A source/host may reject immediately. Avoid an unbounded tight
            # retry loop when no lane spent meaningful wall time this round.
            elapsed = time.monotonic()-round_started
            if elapsed < 5 and time.monotonic() < deadline-70:
                time.sleep(min(5-elapsed,max(0,deadline-time.monotonic()-70)))
        pending_phases = [name for name,done in [('refresh',refresh_done),('rankings',rankings_done),('discovery_retries',retry_done),('release_search',release_done)] if not done]
        if errors:
            raise PendingWork('Worker has unresolved failures: '+json.dumps(errors))
        return {'state':'checkpointed' if pages or exhausted_pages or pending_phases else 'complete',
                'discovery_pages':len(pages)+len(exhausted_pages), 'phases':pending_phases}


def recover_refresh(cycle, provider, plan, deadline):
    """Use normal fenced claims: live leases wait; expired leases are reclaimed."""
    with steam_sources(provider) as sources:
        if provider == 'steam':
            from .steam_enrichment import PublicBuilds
            from collect import fetch_engines
            worker = SteamWorker(cycle, rpc, plan['tags'], builds=PublicBuilds(),
                                 engines_fn=fetch_engines, **sources)
        else:
            worker = Worker(cycle, rpc)
        while time.monotonic() < deadline-70:
            try:
                worker.run(min(180, int(deadline-time.monotonic()-5)))
                return
            except PendingWork as error:
                # Keep the same worker and pending payload for identical replay.
                print(json.dumps({'phase':'finalize_refresh_pending',
                                  'error':str(error)[:250]}), flush=True)
                time.sleep(min(5, max(0, deadline-time.monotonic()-70)))
        raise BudgetExhausted('Refresh recovery saved checkpoints for continuation')


def finalize(cycle, provider, reports=None):
    plan = read_plan(cycle, provider)
    deadline = time.monotonic()+1500
    bind_run(cycle, provider, deadline-300)
    worker = Worker(cycle, rpc)
    def call(action, **fields):
        if time.monotonic() > deadline-5:
            raise BudgetExhausted('Finalizer checkpointed before runtime limit')
        # Keep the identical request through transport retries for the remaining
        # finalizer budget; a 90-second connection outage is not lost work.
        return worker.request({'schema': 2, 'cycle': cycle, 'provider': provider, 'action': action, **fields}, deadline-5)
    if reports is not None and any(report['state']=='checkpointed' for report in reports):
        status = call('status')
        print(json.dumps({'provider':provider,'cycle':cycle,'state':'checkpointed','ready':False,'status':status}), flush=True)
        return
    if call('discovery-finish')['state'] != 'done':
        raise PendingWork('Discovery pages remain incomplete')
    if provider == 'steam':
        status = call('status')
        if status.get('ready'):
            print(json.dumps({'provider':provider,'cycle':cycle,'ready':True,'status':status}))
            return
        result = steam_rankings.assemble(RANKS, deadline=deadline-300)
        # Validate all lists before resolving newly ranked apps in bounded chunks.
        snapshots = database_snapshots(result)
        packages = sorted({entry['package'] for snapshot in snapshots for entry in snapshot['entries']})
        with steam_sources(provider) as sources:
            resolver = SteamDiscovery(cycle, rpc, plan['tags'], **sources)
            excluded = {}
            for offset in range(0, len(packages), 1000):
                candidates = packages[offset:offset+1000]
                known = call('ranking-known', packages=candidates)['packages']
                if not isinstance(known, list) or len(set(known))!=len(known) or set(known)-set(candidates):
                    raise ValueError('Invalid ranking identity reply')
                known_set=set(known)
                missing=[package for package in candidates if package not in known_set]
                for start in range(0,len(missing),50):
                    chunk=missing[start:start+50]
                    rows, details, omitted, at = resolver.resolve(chunk, [], min(deadline,time.monotonic()+180))
                    receipt = call('ranking-resolve', packages=chunk, records=list(rows.values()),
                                   details=list(details.values()), excluded=omitted, checked_at=at)
                    if receipt.get('state') != 'resolved' or receipt.get('packages') != chunk:
                        raise ValueError('Invalid ranked-game resolution receipt')
                    excluded.update(omitted)
        for snapshot in database_snapshots(result, excluded):
            published = call('ranking-status')['lists']
            if snapshot['list'] not in published:
                call('ranking-publish', snapshot=snapshot)
    status = call('status')
    while (not status.get('ready') and
           (status.get('batches', {}).get('queued', 0) > 0 or
            status.get('batches', {}).get('leased', 0) > 0)
           and status.get('scan_done') and status.get('discovery_done')
           and time.monotonic() < deadline - 15):
        if status.get('batches', {}).get('leased', 0) > 0:
            print(json.dumps({'phase':'finalize_recover_refresh', 'provider':provider,
                              'batches':status['batches']}), flush=True)
            recover_refresh(cycle, provider, plan, deadline)
        time.sleep(5)
        status = call('status')
    if (provider == 'google_play' and not status.get('ready')
            and status.get('scan_done') and status.get('discovery_done')
            and not status.get('pending')
            and not status.get('batches', {}).get('queued', 0)
            and not status.get('batches', {}).get('leased', 0)
            and status.get('release_search_due', 0) > 0):
        # Any discovery lane (or the async saver) can enqueue a game after its
        # assigned release worker has drained. All producers have now finished;
        # the finalizer can safely visit those same slots without racing workers.
        from .play_release_search import PlayReleaseSearch
        search = PlayReleaseSearch(cycle, rpc)
        for slot in range(WORKERS):
            result = search.run(slot, deadline-5)
            if result.get('state') != 'drained':
                raise RuntimeError('Unexpected final release search result')
        status = call('status')
    if not status.get('ready') and time.monotonic() >= deadline-70:
        raise BudgetExhausted('Provider remains pending; durable checkpoints preserved')
    if not status.get('ready'):
        raise PendingWork('Database receipts show unfinished provider work: '+json.dumps(status))
    print(json.dumps({'provider': provider, 'cycle': cycle, 'ready': True, 'status': status}))


def save_report(cycle, provider, slot, result):
    RANKS.mkdir(parents=True, exist_ok=True)
    report = {**result, 'cycle':cycle, 'provider':provider, 'slot':slot, 'github':provenance()}
    (RANKS/f'checkpoint-{slot}.json').write_text(json.dumps(report), encoding='utf8')
    print(json.dumps(report), flush=True)


def read_reports(cycle, provider):
    current = provenance()
    reports = []
    for slot in range(WORKERS):
        report = json.loads((RANKS/f'checkpoint-{slot}.json').read_text())
        saved = report.get('github', {})
        if (report.get('cycle') != cycle or report.get('provider') != provider or
            type(report.get('slot')) is not int or report['slot'] != slot or
            report.get('state') not in ('complete','checkpointed') or
            saved.get('run_id') != current['run_id'] or saved.get('sha') != current['sha'] or
            type(saved.get('attempt')) is not int or not 1 <= saved['attempt'] <= current['attempt']):
            raise ValueError('Invalid worker checkpoint provenance')
        if type(report.get('discovery_pages')) is not int or report['discovery_pages']<0 or not isinstance(report.get('phases'),list) or any(x not in ('refresh','rankings','discovery_retries','release_search') for x in report['phases']):
            raise ValueError('Invalid worker checkpoint state')
        pending = bool(report['discovery_pages'] or report['phases'])
        if pending != (report['state']=='checkpointed'):
            raise ValueError('Contradictory worker checkpoint state')
        reports.append(report)
    return reports


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['prepare', 'work', 'finalize'])
    parser.add_argument('--provider', choices=['google_play', 'steam'], required=True)
    parser.add_argument('--cycle', type=int, required=True)
    parser.add_argument('--slot', type=int, default=0)
    parser.add_argument('--seconds', type=int, default=21000)
    args = parser.parse_args()
    if args.action == 'prepare':prepare(args.cycle, args.provider)
    elif args.action == 'work':save_report(args.cycle, args.provider, args.slot, work(args.cycle, args.provider, args.slot, args.seconds))
    else:
        reports = read_reports(args.cycle, args.provider)
        try:finalize(args.cycle, args.provider, reports)
        except BudgetExhausted as error:
            print(json.dumps({'provider':args.provider,'cycle':args.cycle,'state':'checkpointed','ready':False,'reason':str(error)}), flush=True)


if __name__ == '__main__':main()
