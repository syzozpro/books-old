"""Prepare immutable Play XML in source order. Workers consume only their own partition."""
from collections import Counter
from contextlib import ExitStack
import hashlib
from itertools import groupby
import os
from pathlib import Path
import tempfile
from zipfile import ZipFile, ZIP_STORED

from .artifact_crypto import transform
from .artifact_rpc import wire
from .google_sitemaps import iter_google
from .play_xml import encode_page, decode_page, MAX_BYTES
from .supplemental_sitemaps import iter_supplemental

DIRECTORY = Path('prepared-play')


def _collect(snapshot, count):
    # Keep references to the clean Google IDs, never a second copy of the XML.
    pages, known, stats = [], set(), {}
    if 'PLAY_SNAPSHOT' in os.environ:
        from .play_inputs import read_inputs
        google = read_inputs(snapshot, count)
    else:
        google = iter_google(snapshot, count, int(os.environ.get('PLAY_REQUEST_PARALLELISM', '50')))
    for number, ids in google:
        if number != len(pages):
            raise ValueError('Missing or repeated Google Play sitemap')
        pages.append(ids)
        known.update(ids)
        if len(pages) % 2000 == 0:
            print(wire(dict(phase='google_sitemaps', completed=len(pages), pages=count, unique=len(known))), flush=True)
    if len(pages) != count or not known:
        raise ValueError('Incomplete Google Play snapshot')
    stats['google_play'] = dict(files=count, entries=sum(map(len, pages)), unique=len(known))
    print(wire(stats), flush=True)
    # A later source cannot displace an ID from Google or any earlier source.
    extra = set()
    # Distributed inputs arrive in registration order. Only commit a source
    # after every one of its files has been accounted for.
    for source, rows in groupby(iter_supplemental(), key=lambda row: row[0]):
        totals = Counter()
        pending, new_pages = set(), []
        for _, label, ids in rows:
            if ids is None:
                stats[source] = dict(skipped=True, reason=label, added=0)
                print(f'::warning::Discarded {source} results for this run ({label}).', flush=True)
                break
            totals['files'] += 1
            totals['entries'] += len(ids)
            additions = []
            for package in ids:
                if package in known:
                    totals['on_google'] += 1
                elif package in extra or package in pending:
                    totals['duplicate'] += 1
                else:
                    pending.add(package)
                    additions.append(package)
            added = len(additions)
            # Keep the source boundary and the original Google page numbers.
            # A short remainder becomes its own file, never mixed with the next source.
            additions.sort()
            for start in range(0, added, 50):
                new_pages.append(additions[start:start + 50])
            totals['added'] += added
            print(wire(dict(phase='supplemental', source=source, file=label,
                            entries=len(ids), added=added, totals=totals)), flush=True)
        else:
            extra.update(pending)
            pages.extend(new_pages)
            stats[source] = totals
    return pages, stats


def _context(plan, slot):
    gh = plan['github']
    return f"sitemaps/{plan['cycle']}/google_play/{gh['run_id']}/{gh['attempt']}/{plan['discovery']['snapshot']}/{slot}"


def _name(plan, page):
    d = plan['discovery']
    return f"play_sitemaps_{d['snapshot']}-{page:05}-of-{d['pages']}.xml.gz"


def _digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def prepare_pages(plan, directory=DIRECTORY):
    d = plan['discovery']
    pages, sources = _collect(d['snapshot'], d['pages'])
    d['pages'] = len(pages)
    slots = range(plan['workers'])
    directory.mkdir(exist_ok=True)
    hashes = []
    with tempfile.TemporaryDirectory() as tmp:
        paths = [Path(tmp) / f'{slot}.zip' for slot in slots]
        with ExitStack() as stack:
            outputs = [stack.enter_context(ZipFile(p, 'w', compression=ZIP_STORED)) for p in paths]
            for number, ids in enumerate(pages):
                outputs[number % len(outputs)].writestr(_name(plan, number), encode_page(ids))
        for slot, path in enumerate(paths):
            out = directory / f'{slot}.enc'
            transform(path, out, os.environ['STEAM_SYNC_TOKEN'], _context(plan, slot))
            hashes.append(_digest(out))
    plan['prepared_play'] = dict(version=1, sha256=hashes, sources=sources)
    print(wire(dict(phase='prepared_play', sources=sources, pages=len(pages),
                    slots=len(hashes), entries=sum(map(len, pages)))), flush=True)


def read_slot(plan, slot, path):
    """Verify all pages once, before opening the collection journal or starting lanes."""
    info = plan['prepared_play']
    if (info['version'] != 1 or len(info['sha256']) != plan['workers']
            or not 0 <= slot < plan['workers'] or _digest(path) != info['sha256'][slot]):
        raise ValueError('Incorrect prepared Play partition')
    numbers = range(slot, plan['discovery']['pages'], plan['workers'])
    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / 'pages.zip'
        transform(path, archive, os.environ['STEAM_SYNC_TOKEN'], _context(plan, slot), decrypt=True)
        with ZipFile(archive) as pages:
            if pages.namelist() != [_name(plan, n) for n in numbers]:
                raise ValueError('Prepared partition does not match worker assignment')
            result = {}
            for number, member in zip(numbers, pages.infolist()):
                if member.compress_type != ZIP_STORED or member.file_size > MAX_BYTES:
                    raise ValueError('Invalid prepared Play member')
                result[number] = decode_page(pages.read(member))
            return result


def fetch_slot(plan, slot):
    """Repairs and retries must read the artifact from the original prepare job."""
    from .artifact_restore import list_artifacts, download_artifact
    origin = plan['github']
    name = f"play-sitemaps-{plan['cycle']}-{origin['attempt']}-{slot}"
    repository, artifacts = list_artifacts(origin['run_id'])
    matches = [a for a in artifacts if a['name'] == name]
    if len(matches) != 1 or matches[0].get('expired'):
        raise RuntimeError('Missing, expired or ambiguous prepared Play partition')
    with tempfile.TemporaryDirectory() as folder:
        member = f'{slot}.enc'
        path = Path(folder) / member
        download_artifact(repository, matches[0]['id'], path, member)
        return read_slot(plan, slot, path)
