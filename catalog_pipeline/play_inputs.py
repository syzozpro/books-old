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
from .supplemental_sitemaps import SOURCES, TASKS

SLOTS = 60
DIRECTORY = Path('play-inputs')


def descriptor():
    return json.loads(os.environ['PLAY_SNAPSHOT'])


def snapshot_info():
    info = descriptor()
    return info['snapshot'], info['pages'], info['epoch']


def index(stage):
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
        for source, discover in TASKS.items():
            urls = list(dict.fromkeys(discover()))
            if source not in SOURCES or not urls:
                raise ValueError('Incomplete supplemental source')
            info['tasks'].extend([source, url] for url in urls)
            print(wire(dict(source=source, downloads=len(urls))), flush=True)
        count = len(info['tasks'])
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
        leaves = list(SOURCES[name]([url]))
        if not leaves:
            raise ValueError('Empty supplemental sitemap task')
        return number, leaves

    with ThreadPoolExecutor(max_workers=min(parallelism, len(numbers))) as pool:
        # Bound the number of outstanding responses even for a large source.
        for offset in range(0, len(numbers), parallelism):
            yield from pool.map(read, numbers[offset:offset + parallelism])


def download(stage, slot):
    info = descriptor()
    parallelism = int(os.environ.get('PLAY_REQUEST_PARALLELISM', '50'))
    if not 1 <= parallelism <= 100:
        raise ValueError('Invalid request concurrency')
    numbers = _numbers(info, stage, slot)
    print(wire(dict(stage=stage, slot=slot, files=len(numbers),
                    parallelism=min(len(numbers), parallelism))), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'ids.gz'
        with gzip.open(path, 'wt', compresslevel=3, encoding='utf8') as output:
            for expected, (number, data) in zip(numbers, _download(info, stage, numbers, parallelism), strict=True):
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
    for number, leaves in _records(info, 'extra'):
        source = info['tasks'][number][0]
        for label, packages in leaves:
            yield source, label, packages


if __name__ == '__main__':
    command, stage = sys.argv[1:]
    if stage not in ('google', 'extra'):
        raise ValueError('Invalid download stage')
    if command == 'index':
        info = index(stage)
        with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
            print('snapshot=' + json.dumps(info, separators=(',', ':')), file=output)
    elif command == 'download':
        download(stage, int(os.environ['DOWNLOAD_SLOT']))
    else:
        raise ValueError('Invalid download command')
