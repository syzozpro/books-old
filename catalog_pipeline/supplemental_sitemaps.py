"""Public app sitemap sources. Each source yields (page label, package IDs)."""
from collections import deque
import gzip
from http.client import HTTPException
import io
import os
import re
import time
from urllib.error import HTTPError
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET
import zlib

from .play import PACKAGE


ORIGIN = 'https://appsxray.com'
DEFAULT_ROOTS = (
    ORIGIN + '/sitemap-apps-0.xml',
    ORIGIN + '/sitemap-apps-1.xml',
    ORIGIN + '/sitemap-apps-2.xml',
)
APP_SITEMAP = re.compile(
    re.escape(ORIGIN) + r'/(?:sitemap-apps-|sitemaps/apps-)(?:[A-Za-z0-9_-]+\.)+xml(?:\.gz)?'
)
MAX_BYTES = 52_428_800
# Only errors raised while reading an optional provider are recoverable.
SOURCE_ERRORS = (OSError, HTTPException, EOFError, ValueError, ET.ParseError,
                 zlib.error, LookupError)


def warn_skip(name, phase, error):
    reason = f'HTTP {error.code}' if isinstance(error, HTTPError) else type(error).__name__
    if isinstance(error, HTTPError):
        error.close()
    print(f'::warning::Skipping {name} for this run ({phase}, {reason}).', flush=True)
    return reason


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class _LimitedReader(io.RawIOBase):
    """Bound both the transfer and the expanded XML while reading in chunks."""

    def __init__(self, stream):
        self.stream = stream
        self.size = 0

    def readable(self):
        return True

    def readinto(self, buffer):
        chunk = self.stream.read(min(len(buffer), MAX_BYTES + 1 - self.size))
        self.size += len(chunk)
        if self.size > MAX_BYTES:
            raise ValueError('Sitemap exceeds size limit')
        buffer[:len(chunk)] = chunk
        return len(chunk)


def _validate_url(url):
    if not APP_SITEMAP.fullmatch(url):
        raise ValueError('Expected an AppsXray application sitemap URL')
    return url


def _parse_apps(stream):
    children, packages = [], []
    parser = ET.iterparse(stream, events=('start', 'end'))
    _, root = next(parser)
    entry = {'sitemapindex': 'sitemap', 'urlset': 'url'}.get(root.tag.split('}')[-1])
    if not entry:
        raise ValueError('Expected sitemap XML')
    depth = 0
    for event, item in parser:
        if event == 'start':
            depth += 1
            continue
        if item is root:
            continue
        depth -= 1
        if depth != 0:
            continue
        locations = item.findall('{*}loc')
        if item.tag.split('}')[-1] != entry or len(locations) != 1 or len(locations[0]):
            raise ValueError('Invalid sitemap entry')
        loc = (locations[0].text or '').strip()
        if entry == 'sitemap':
            children.append(_validate_url(loc))
        else:
            if not loc.startswith(ORIGIN + '/app/'):
                raise ValueError('Unexpected non-application URL in app sitemap')
            package = unquote(urlsplit(loc).path[5:].removesuffix('/'))
            if len(package) <= 250 and PACKAGE.fullmatch(package):
                packages.append(package)
        root.clear()
    if not children and not packages:
        raise ValueError('Empty sitemap or no valid packages')
    return children, packages


def _download(opener, url, *, timeout=40):
    request = Request(url, headers={
        'User-Agent': 'SyzozSitemapCheck/1.0 (+https://github.com/syzozpro/books-old)',
        'Accept-Encoding': 'gzip',
    })
    try:
        response = opener.open(request, timeout=timeout)
    except HTTPError as error:
        error.close()
        raise
    with response:
        if response.status != 200 or response.geturl() != url:
            raise ValueError(f'Unexpected sitemap response (HTTP {response.status})')
        length = response.headers.get('Content-Length')
        transfer = _LimitedReader(response)
        with io.BufferedReader(transfer) as wire:
            if wire.peek(2).startswith(b'\x1f\x8b'):
                with gzip.GzipFile(fileobj=wire) as xml:
                    result = _parse_apps(_LimitedReader(xml))
            else:
                result = _parse_apps(wire)
        if length is not None and transfer.size != int(length):
            raise ValueError('Incomplete sitemap response')
        return result


def appsxray_tasks():
    """Discover the current child URLs once, before assigning independent subtrees."""
    roots = os.environ.get('APPSXRAY_SITEMAP_ROOTS', '').split() or DEFAULT_ROOTS
    tasks = {}
    opener = build_opener(_NoRedirect)
    for number, root in enumerate(dict.fromkeys(roots)):
        if number:
            time.sleep(1)
        # The actual XML index is the availability probe. Reuse its validated
        # links and stop at the first unavailable index before dispatching jobs.
        children, packages = _download(opener, _validate_url(root), timeout=10)
        tasks.update(dict.fromkeys(children if children else [root]))
    return list(tasks)


def iter_appsxray(roots=None):
    if roots is None:
        roots = os.environ.get('APPSXRAY_SITEMAP_ROOTS', '').split() or DEFAULT_ROOTS
    queue = deque(_validate_url(url) for url in roots)
    seen = set()
    opener = build_opener(_NoRedirect)
    found = False
    while queue:
        url = queue.popleft()
        if url in seen:
            continue
        if seen:
            time.sleep(1)
        seen.add(url)
        children, packages = _download(opener, url)
        queue.extend(children)
        if packages:
            found = True
            yield urlsplit(url).path, packages
    if not found:
        raise ValueError('No AppsXray app sitemap leaves found')


SOURCES = {'appsxray': iter_appsxray}
TASKS = {'appsxray': appsxray_tasks}


def iter_supplemental():
    """Yield (source, page label, valid IDs) in publication order, retaining duplicates."""
    if 'PLAY_SNAPSHOT' in os.environ:
        from .play_inputs import read_supplemental
        yield from read_supplemental()
    for name, pages in SOURCES.items():
        if 'PLAY_SNAPSHOT' in os.environ and name in TASKS:
            continue
        try:
            for label, packages in pages():
                yield name, label, packages
        except SOURCE_ERRORS as error:
            yield name, warn_skip(name, 'download', error), None
