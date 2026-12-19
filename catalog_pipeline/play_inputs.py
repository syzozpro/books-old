"""Prepare the Google and supplemental inputs in separate Actions matrices."""
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

from play_discovery import manifest
from .artifact_crypto import transform
from .artifact_rpc import wire
from .google_sitemaps import iter_google
from .supplemental_sitemaps import SOURCES, TASKS, SOURCE_ERRORS, warn_skip

SLOTS = 60
DIRECTORY = Path('play-inputs')


def descriptor():
    return json.loads(os.environ['PLAY_SNAPSHOT'])


def snapshot_info():
    info = descriptor()
    return info['snapshot'], info['pages'], info['epoch']


def index(stage, *, timed_out=False):
    if stage == 'google':
        attempt = int(os.environ['GITHUB_RUN_ATTEMPT'])
        info = dict(epoch=attempt)
        if attempt > 1:
            from .artifact_restore import restore_plan
            if restore_plan(int(os.environ['PIPELINE_CYCLE']), 'google_play'):
                return dict(epoch=attempt, restored=True, slots=[0])
        info['snapshot'], info['pages'] = manifest()
        count = info['pages']
    else:
        info = descriptor()
        if info.get('restored'):
            return info
        info['tasks'] = []
        info['skipped'] = {}
        for source, discover in TASKS.items():
            if source not in SOURCES:
                raise ValueError('Missing supplemental reader')
            try:
                if timed_out:
                    raise TimeoutError
                urls = list(dict.fromkeys(discover()))
                if not urls:
                    raise ValueError('Empty supplemental index')
            except SOURCE_ERRORS as error:
                info['skipped'][source] = warn_skip(source, 'index', error)
                continue
            info['tasks'].extend([source, url] for url in urls)
            print(wire(dict(source=source, downloads=len(urls))), flush=True)
        count = len(info['tasks'])
        if not count:
            # GitHub rejects empty matrices. One successful no-op keeps the
            # normal dependency chain and the existing host repair contract.
            return dict(info, slots=[0], no_downloads=True)
    info['slots'] = list(range(min(SLOTS, count)))
    print(wire(dict(stage=stage, pages=count, jobs=len(info['slots']))), flush=True)
    return info


def _numbers(info, stage, slot):
    size = info['pages'] if stage == 'google' else len(info['tasks'])
    workers = min(SLOTS, size)
    if not 0 <= slot < workers:
        raise ValueError('Wrong download slot')
    return range(slot * size // workers, (slot + 1) * size // workers)


def _context(info, stage, slot):
    identity = [info['epoch'], info['snapshot'], info['pages']]
    if stage == 'extra':
        identity.append(info['tasks'])
    digest = hashlib.sha256(wire(identity).encode()).hexdigest()
    return f"play-input/{os.environ['PIPELINE_CYCLE']}/{os.environ['GITHUB_RUN_ID']}/{digest}/{stage}/{slot}"


def _download(info, stage, numbers, parallelism):
    if stage == 'google':
        yield from iter_google(info['snapshot'], info['pages'], parallelism,
                               start=numbers.start, stop=numbers.stop)
        return

    def read(number):
        name, url = info['tasks'][number]
        reader = SOURCES[name]
        try:
            leaves = list(reader([url]))
            if not leaves:
                raise ValueError('Empty supplemental sitemap task')
        except SOURCE_ERRORS as error:
            warn_skip(name, f'download {number}', error)
            # An empty leaf list is an explicit failure receipt. It travels
            # inside the same authenticated archive as successful downloads.
            return number, []
        return number, leaves

    with ThreadPoolExecutor(max_workers=min(parallelism, len(numbers))) as pool:
        # Bound the number of outstanding responses even for a large source.
        for offset in range(0, len(numbers), parallelism):
            yield from pool.map(read, numbers[offset:offset + parallelism])


def download(stage, slot, *, timed_out=False):
    info = descriptor()
    parallelism = int(os.environ.get('PLAY_REQUEST_PARALLELISM', '50'))
    if not 1 <= parallelism <= 100:
        raise ValueError('Invalid request concurrency')
    numbers = _numbers(info, stage, slot)
    print(wire(dict(stage=stage, slot=slot, files=len(numbers),
                    parallelism=min(len(numbers), parallelism))), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'ids.gz'
        rows = _download(info, stage, numbers, parallelism)
        if timed_out and stage == 'extra':
            print(f'::warning::Supplemental slot {slot} exceeded its deadline.', flush=True)
            rows = ((number, []) for number in numbers)
        with gzip.open(path, 'wt', compresslevel=3, encoding='utf8') as output:
            for expected, (number, data) in zip(numbers, rows, strict=True):
                if expected != number:
                    raise ValueError('Invalid sitemap input order')
                output.write(wire([number, data]) + '\n')
                if (number - numbers.start + 1) % 250 == 0:
                    print(wire(dict(slot=slot, downloaded=number - numbers.start + 1)), flush=True)
        transform(path, f'{stage}-{slot}.enc', os.environ['STEAM_SYNC_TOKEN'], _context(info, stage, slot))


def _records(info, stage):
    size = info['pages'] if stage == 'google' else len(info['tasks'])
    for slot in range(min(SLOTS, size)):
        with tempfile.TemporaryDirectory() as tmp:
            archive = DIRECTORY / f'{stage}-{slot}.enc'
            path = Path(tmp) / 'ids.gz'
            transform(archive, path, os.environ['STEAM_SYNC_TOKEN'], _context(info, stage, slot), decrypt=True)
            with gzip.open(path, 'rt', encoding='utf8') as stream:
                for expected, row in zip(_numbers(info, stage, slot), stream, strict=True):
                    number, data = json.loads(row)
                    if number != expected or not isinstance(data, list):
                        raise ValueError('Wrong sitemap download assignment')
                    yield number, data


def read_inputs(snapshot, count):
    info = descriptor()
    if (snapshot, count) != (info['snapshot'], info['pages']):
        raise ValueError('Mismatched Google snapshot')
    yield from _records(info, 'google')


def read_supplemental():
    info = descriptor()
    for source, reason in info.get('skipped', {}).items():
        yield source, reason, None
    for number, leaves in _records(info, 'extra'):
        source = info['tasks'][number][0]
        if not leaves:
            yield source, 'download', None
        for label, packages in leaves:
            yield source, label, packages


if __name__ == '__main__':
    command, stage = sys.argv[1:]
    if stage not in ('google', 'extra'):
        raise ValueError('Invalid download stage')
    timed_out = stage == 'extra' and command.endswith('-timeout')
    if timed_out:
        command = command.removesuffix('-timeout')
    if command == 'index':
        info = index(stage, timed_out=timed_out)
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print('snapshot=' + json.dumps(info, separators=(',', ':')), file=output)
    elif command == 'download':
        download(stage, int(os.environ['DOWNLOAD_SLOT']), timed_out=timed_out)
    else:
        raise ValueError('Invalid download command')
