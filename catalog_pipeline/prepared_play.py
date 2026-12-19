"""Prepare immutable Play XML in source order. Workers consume only their own partition."""
from collections import Counter
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
import tempfile
from zipfile import ZipFile, ZIP_STORED

from .artifact_crypto import transform
from .artifact_rpc import wire
from .google_sitemaps import iter_google
from .play_xml import encode_page, decode_page, MAX_BYTES
from .supplemental_sitemaps import iter_supplemental

# Existing host manifest and registration bounds. Repack, never truncate.
HOST_PAGES = 100_000
REGISTRATION_SIZE = 1000
DIRECTORY = Path('prepared-play')


def _collect(snapshot, count):
    # Keep references to the clean Google IDs, never a second copy of the XML.
    pages, known, stats = [], set(), {}
    for number, ids in iter_google(snapshot, count, int(os.environ.get('PLAY_REQUEST_PARALLELISM', '50'))):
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
    for source, label, ids in iter_supplemental():
        totals = stats.setdefault(source, Counter())
        totals['files'] += 1
        totals['entries'] += len(ids)
        additions = []
        for package in ids:
            if package in known:
                totals['on_google'] += 1
            elif package in extra:
                totals['duplicate'] += 1
            else:
                extra.add(package)
                additions.append(package)
        totals['added'] += len(additions)
        if additions:
            pages.append(sorted(additions))
        print(wire(dict(phase='supplemental', source=source, file=label,
                        entries=len(ids), added=len(additions), totals=totals)), flush=True)
    return pages, stats


def _split(pages):
    """Keep source page boundaries unless the existing host needs denser pages."""
    size = REGISTRATION_SIZE
    count = sum(max(1, (len(p) + size - 1) // size) for p in pages)
    if count <= HOST_PAGES:
        return [p[i:i + size] for p in pages for i in range(0, max(1, len(p)), size)]
    from itertools import chain, islice
    ids = chain.from_iterable(pages)
    packed = []
    while batch := list(islice(ids, size)):
        packed.append(sorted(set(batch)))
    if len(packed) > HOST_PAGES:
        raise ValueError('Prepared data exceeds the existing host manifest capacity')
    return packed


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
    clean, sources = _collect(d['snapshot'], d['pages'])
    pages = _split(clean)
    del clean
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
