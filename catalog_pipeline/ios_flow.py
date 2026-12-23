"""Encrypted App Store discovery, centrally paced lookup and worker enrichment."""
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
import zlib

from .artifact_crypto import transform

SLOTS = 60
LANES = 50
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
    with envelope('plan.enc', 'plan') as dest:
        for n, (app, country) in enumerate(seeds.items()):
            validate(app, country)
            emit(dest, dict(id=app, country=country, slot=n % slots if slots else -1))
    failures = info.get('failures', {})
    stopped = info.get('stopped', False)
    with envelope('status.enc', 'status') as dest:
        emit(dest, dict(complete=bool(count and not stopped and not failures and
                                     info.get('complete', True)), stopped=stopped,
                        failures=failures, count=count, slots=slots))
    output('slots', list(range(slots)))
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
    # One clock controls the whole workflow. Never multiply Apple's lookup
    # budget by the number of runners or retry a throttled request here.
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
    {'prepare': prepare, 'collect': collect, 'work': work}[sys.argv[1]]()
