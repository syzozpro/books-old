"""Encrypted App Store discovery, partitioned listing lookup and enrichment."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import gzip
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from threading import Event, Lock
import time
from urllib.request import Request, urlopen
import zlib

from .artifact_crypto import transform
from .ios_metadata import MAX_BATCH

SLOTS = 60
LANES = int(os.environ.get('PLAY_REQUEST_PARALLELISM', '50'))
if not 1 <= LANES <= 100:
    raise ValueError('Invalid worker parallelism')
BATCH = 100
MAX_IDS = 50_000
LOOKUP_INTERVAL = 3.2
PAGE_INTERVAL = 10
CHART_MODES = ('smoke', 'seed')
REQUEST_ERRORS = (OSError, HTTPException, EOFError, zlib.error, ValueError)


def binding(kind):
    cycle, key = os.environ['PIPELINE_CYCLE'], os.environ['DISPATCH_KEY']
    if not all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', s) for s in (cycle, key)):
        raise ValueError('Invalid iOS artifact identity')
    return f'{cycle}:{key}:ios:{kind}'


@contextmanager
def envelope(path, kind, read=False):
    secret, context = os.environ['STEAM_SYNC_TOKEN'], binding(kind)
    with tempfile.TemporaryDirectory() as tmp:
        plain = Path(tmp) / 'rows.gz'
        if read:
            transform(path, plain, secret, context, decrypt=True)
        with gzip.open(plain, 'rt' if read else 'wt', encoding='utf8', compresslevel=3) as stream:
            yield stream
        if not read:
            transform(plain, path, secret, context)


def emit(stream, row):
    print(json.dumps(row, ensure_ascii=False, allow_nan=False, separators=(',', ':')), file=stream)


def output(name, value):
    with open(os.environ['GITHUB_OUTPUT'], 'a') as dest:
        print(name + '=' + json.dumps(value, separators=(',', ':')), file=dest)


def validate(app, country):
    if not re.fullmatch('[1-9][0-9]{0,18}', app) or not re.fullmatch('[A-Z]{2}', country):
        raise ValueError('Invalid Apple ID or storefront')


def assignments():
    pending = {}
    with envelope('assignment.enc', 'assignment', read=True) as src:
        for line in src:
            row = json.loads(line)
            app, country = str(row['id']), row['country'].upper()
            validate(app, country)
            if app in pending or len(pending) >= MAX_IDS:
                raise ValueError('Duplicate ID or oversized assignment')
            pending[app] = country
    return pending


def listing_batches(seeds):
    # Split only inside a storefront. Distributing IDs individually would
    # turn small storefronts into dozens of almost empty requests.
    stores = defaultdict(list)
    for app, country in seeds.items():
        stores[country].append(app)
    chunks = [(country, ids[i:i+MAX_BATCH]) for country, ids in stores.items()
              for i in range(0, len(ids), MAX_BATCH)]
    return sorted(chunks, key=lambda pair: -len(pair[1]))


def prepare():
    from . import ios_discovery
    mode = os.environ['IOS_MODE']
    limit = int(os.environ.get('IOS_LIMIT') or 0)
    if limit < 0:
        raise ValueError('Negative limit')
    info = {}
    if mode == 'discovery':
        info = ios_discovery.collect_sitemaps('ios-sitemaps', limit=limit or None)
        seeds = info['seeds']
    elif mode in CHART_MODES:
        country = (os.environ.get('IOS_COUNTRY') or 'US').upper()
        if not re.fullmatch('[A-Z]{2}', country):
            raise ValueError('Invalid country')
        info = ios_discovery.collect_charts(
            countries=('US',) if country == 'US' else ('US', country),
            genres=(6014,) if mode == 'smoke' else ios_discovery.GAME_GENRES)
        with envelope('charts.enc', 'charts') as dest:
            emit(dest, {k: info[k] for k in ('market', 'charts', 'failures', 'stopped')})
        seeds = info['seeds']
        if mode == 'smoke':
            limit = min(limit or 10, 100)
        if limit:
            seeds = dict(list(seeds.items())[:limit])
    elif mode in ('full', 'incremental'):
        seeds = assignments()
    else:
        raise ValueError('Unknown iOS mode')

    count = len(seeds)
    if mode != 'discovery' and count > MAX_IDS:
        raise ValueError('Split large assignments into smaller runs')
    slots = 0 if mode == 'discovery' else (SLOTS if count >= SLOTS else (count + LANES - 1) // LANES)
    distributed = mode in ('full', 'incremental')
    if distributed:
        chunks = listing_batches(seeds)
        slots = min(SLOTS, len(chunks))
        plan = ((app, country, n % slots) for n, (country, ids) in enumerate(chunks) for app in ids)
        print(f'Assigned {len(chunks)} storefront batches to {slots} collectors')
    else:
        plan = ((app, country, n % slots if slots else -1) for n, (app, country) in enumerate(seeds.items()))
    with envelope('plan.enc', 'plan') as dest:
        for app, country, slot in plan:
            validate(app, country)
            emit(dest, dict(id=app, country=country, slot=slot))
    failures = info.get('failures', {})
    stopped = info.get('stopped', False)
    with envelope('status.enc', 'status') as dest:
        emit(dest, dict(complete=bool(count and not stopped and not failures and
                                     info.get('complete', True)), stopped=stopped,
                        failures=failures, count=count, slots=slots,
                        layout='storefront-batches-v1' if distributed else 'round-robin'))
    output('slots', list(range(slots)))
    output('batches', len(chunks) if distributed else 0)
    output('collect', bool(slots and not stopped))
    print(f'Prepared {count} iOS IDs for {slots} slots, {len(failures)} source errors')
    if not count or stopped:
        raise RuntimeError('Discovery empty or throttled')


def batches():
    pending = defaultdict(list)
    with envelope('plan.enc', 'plan', read=True) as src:
        for line in src:
            row = json.loads(line)
            pending[row['country']].append(row)
    for country, rows in pending.items():
        for start in range(0, len(rows), BATCH):
            yield country, rows[start:start+BATCH]


def collect():
    from . import ios_metadata
    slots = json.loads(os.environ['IOS_SLOTS'])
    if not slots or slots != list(range(len(slots))) or len(slots) > SLOTS:
        raise ValueError('Invalid iOS worker slots')
    Path('partitions').mkdir(exist_ok=True)
    if os.environ['IOS_MODE'] in ('full', 'incremental'):
        with ExitStack() as stack:
            files = [stack.enter_context(envelope(f'partitions/{s}.enc', f'input:{s}')) for s in slots]
            with envelope('plan.enc', 'plan', read=True) as src:
                for line in src:
                    row = json.loads(line)
                    emit(files[row.pop('slot')], row)
        output('stopped', False)
        return
    # Chart seeds keep the centralized lookup so their metadata is available
    # to the host before optional page enrichment.
    deadline = time.monotonic() + 18_000
    next_call = 0
    stopped = {}
    with ExitStack() as stack:
        files = [stack.enter_context(envelope(f'partitions/{slot}.enc', f'input:{slot}'))
                 for slot in slots]
        for country, rows in batches():
            found, error = {}, {}
            if not stopped:
                if max(next_call, time.monotonic()) >= deadline:
                    stopped = dict(error='deadline')
                else:
                    time.sleep(max(0, next_call - time.monotonic()))
                    next_call = time.monotonic() + LOOKUP_INTERVAL
                    try:
                        found = ios_metadata.lookup([r['id'] for r in rows], country.lower())
                    except ios_metadata.Throttled as exc:
                        stopped = dict(error=f'http_{exc.status}', throttled=True,
                                       retry_after=exc.retry_after)
                    except REQUEST_ERRORS as exc:
                        error = dict(error=type(exc).__name__)
            for row in rows:
                slot = row.pop('slot')
                result = found.get(row['id'], {'state': 'unknown'})
                emit(files[slot], {**row, **result, **error, **stopped})
    output('stopped', bool(stopped))
    if stopped:
        print('::warning::Lookup stopped early. Remaining IDs are retryable.')


def schedule():
    # The matrix can start immediately. Give parallel collectors a shared
    # request budget independent of runner count or startup order.
    total = int(os.environ['IOS_BATCHES'])
    output('schedule', [int(time.time()) + 45, total])


def lookup_window(epoch, total, slot, count, now):
    # Pack whole collectors into windows of at most 20 calls, including
    # shorter partitions at the end. Late jobs keep their own reservation.
    slots = min(total, SLOTS)
    if not 0 <= slot < slots:
        raise ValueError('Missing lookup slot')
    width = (total + slots - 1) // slots
    if count != (total - 1 - slot) // slots + 1 or width > 20:
        raise ValueError('Invalid lookup batch count')
    wave = used = 0
    for worker in range(slots):
        size = (total - 1 - worker) // slots + 1
        if used + size > 20:
            wave += 1
            used = 0
        if worker == slot:
            target = epoch + wave * 68
        used += size
    period = (wave + 1) * 68
    if now > target + 6:
        target += (int((now - target - 6) // period) + 1) * period
    return target


def peer_stopped():
    # Scope the stop signal to this workflow run, including rerun attempts.
    repo = os.environ['GITHUB_REPOSITORY']
    run = int(os.environ['GITHUB_RUN_ID'])
    url = f'https://api.github.com/repos/{repo}/actions/runs/{run}/artifacts?name=ios-lookup-stop'
    request = Request(url, headers={'Authorization': 'Bearer ' + os.environ['IOS_ACTION_TOKEN']})
    with urlopen(request, timeout=10) as response:
        return json.load(response)['total_count'] > 0


def lookup_partition(rows):
    from . import ios_metadata
    seeds = {row['id']: row['country'] for row in rows}
    if not rows or len(rows) != len(seeds):
        raise ValueError('Invalid listing partition')
    chunks = listing_batches(seeds)
    epoch, total = json.loads(os.environ['IOS_SCHEDULE'])
    slot = int(os.environ['WORKER_SLOT'])
    target = lookup_window(epoch, total, slot, len(chunks), time.time())
    wait = max(0, target - time.time())
    print(f'Collector {slot}: {len(rows)} IDs, {len(chunks)} batches, lookup in {wait:.1f}s', flush=True)
    found = {}
    stopped = Event()
    if wait > 60 and peer_stopped():
        stopped.set()
    else:
        time.sleep(wait)
    if not stopped.is_set() and peer_stopped():
        stopped.set()

    def fetch(batch):
        country, ids = batch
        if stopped.is_set():
            return {}, dict(error='workflow_stop', throttled=True)
        if time.time() > target + 6:
            raise TimeoutError('Missed lookup window')
        try:
            return ios_metadata.lookup(ids, country.lower()), {}
        except ios_metadata.Throttled as exc:
            stopped.set()
            Path('lookup-stop.txt').write_text(str(exc.status))
            print('::warning::Apple requested a stop. Unchecked IDs remain retryable.', flush=True)
            return {}, dict(error=f'http_{exc.status}', throttled=True, retry_after=exc.retry_after)
        except REQUEST_ERRORS as exc:
            return {}, dict(error=type(exc).__name__)

    with ThreadPoolExecutor(max_workers=min(LANES, len(chunks))) as pool:
        results = list(pool.map(fetch, chunks))
    for n, ((country, ids), (matches, error)) in enumerate(zip(chunks, results, strict=True), 1):
        for app in ids:
            found[app] = matches.get(app, dict(state='unknown', **error))
        print(f'Batch {n}/{len(chunks)} · {country} · {len(ids)} IDs · '
              f'{error.get("error", "processed")}', flush=True)
    return [{**row, **found[row['id']]} for row in rows], stopped.is_set()


def work():
    from . import ios_metadata
    slot = int(os.environ['WORKER_SLOT'])
    if not 0 <= slot < SLOTS:
        raise ValueError('Invalid slot')
    with envelope(f'{slot}.enc', f'input:{slot}', read=True) as src:
        rows = [json.loads(line) for line in src]
    choice = os.getenv('IOS_ENRICH', 'auto')
    enabled = (choice == 'yes' or choice == 'auto' and os.environ['IOS_MODE'] in CHART_MODES)
    stopped = Event()
    if os.environ['IOS_MODE'] in ('full', 'incremental'):
        rows, halted = lookup_partition(rows)
        if halted:
            stopped.set()
    if os.getenv('IOS_STOPPED') == 'true':
        stopped.set()
    lock = Lock()
    next_call = time.monotonic() + PAGE_INTERVAL * slot / SLOTS
    deadline = time.monotonic() + 18_000

    def process(row):
        nonlocal next_call
        if not enabled or row['state'] != 'game':
            return row
        # Stagger page starts across jobs. Preserve all known game data if
        # pages are unavailable or the storefront asks us to stop.
        with lock:
            if max(next_call, time.monotonic()) >= deadline or stopped.wait(
                    max(0, next_call - time.monotonic())):
                return dict(row, enrichment='deferred')
            next_call = time.monotonic() + PAGE_INTERVAL
        try:
            record = ios_metadata.enrich(row['record'])
            return dict(row, record=record, enrichment='missing' if record is row['record'] else 'ok')
        except ios_metadata.Throttled as exc:
            stopped.set()
            return dict(row, enrichment='deferred', throttled=True, retry_after=exc.retry_after,
                        error=f'http_{exc.status}')
        except REQUEST_ERRORS as exc:
            return dict(row, enrichment='failed', error=type(exc).__name__)

    with ThreadPoolExecutor(max_workers=LANES) as pool, envelope('result.enc', f'result:{slot}') as dest:
        for row in pool.map(process, rows):
            emit(dest, row)


if __name__ == '__main__':
    {'prepare': prepare, 'collect': collect, 'schedule': schedule, 'work': work}[sys.argv[1]]()
