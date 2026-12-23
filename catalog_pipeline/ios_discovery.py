"""Apple game charts and public App Store sitemap discovery.

Sitemap IDs are candidates, including non-games. Use one directory per snapshot.
Rerunning with the same directory resumes only its missing/invalid shards.
"""
import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import lru_cache
from http.client import HTTPException
from itertools import product
import json
from pathlib import Path
import re
import sys
import tempfile
from threading import Lock
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree
import zlib

from .ios_metadata import select_storefront


GAME_GENRES = (6014, 7001, 7002, 7003, 7004, 7005, 7006, 7009,
               7011, 7012, 7013, 7014, 7015, 7016, 7017, 7018, 7019)
CHARTS = ('topfree', 'toppaid', 'topgrossing')
INDEX = 'https://apps.apple.com/sitemaps_apps_index_{}_1.xml'
ID = re.compile(r'[1-9][0-9]{0,18}')
COUNTRY = re.compile('[A-Z]{2}')
APP = re.compile(rb'https://apps\.apple\.com/([a-z]{2})/app/(?:[^/?#<"]+/)?id([1-9][0-9]{0,18})(?:[?#][^"<]*)?')
SHARD = re.compile(r'https://apps\.apple\.com/sitemaps_apps_(app|new-app)_[0-9]+_[0-9]+\.xml\.gz')
STOP = (401, 403, 429, 503)
ERRORS = (OSError, HTTPException, ValueError, TypeError, KeyError, EOFError,
          ElementTree.ParseError, zlib.error)


def _download(url):
    request = Request(url, headers={'User-Agent': 'SyzozCatalog/1.0 (+https://syzoz.com)'})
    with urlopen(request, timeout=30) as response:
        if response.status != 200:
            raise HTTPError(url, response.status, 'Unexpected status', response.headers, None)
        if response.url != url:
            raise ValueError('Unexpected Apple redirect')
        size = 16 * 1024 * 1024
        data = response.read(size + 1)
        if len(data) > size:
            raise ValueError('Oversized Apple response')
        return data


class _Requests:
    """Keep successful sources and stop requests to Apple on access or rate limits."""

    def __init__(self, delay, budget=None):
        self.delay = delay
        self.deadline = None if budget is None else time.monotonic() + budget
        self.gate = Lock()
        self.next_start = 0
        self.attempts = 0
        self.limit = None
        self.failures = {}
        self.stopped = False

    def get(self, url, parse):
        with self.gate:
            if self.stopped or self.attempts == self.limit:
                return None
            wait = self.next_start - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            if self.stopped:
                return None
            if self.deadline is not None and time.monotonic() >= self.deadline:
                self.failures[url] = 'deadline'
                self.stopped = True
                return None
            self.next_start = time.monotonic() + self.delay
            self.attempts += 1
        try:
            return parse(_download(url))
        except ERRORS as error:
            reason = error.code if isinstance(error, HTTPError) else type(error).__name__
            self.failures[url] = reason
            if reason in STOP:
                self.stopped = True
            if isinstance(error, HTTPError):
                error.close()
            return None


@lru_cache(maxsize=4096)
def _preferred(current, candidate):
    if not current or current == candidate or candidate == 'US':
        return sys.intern(candidate)
    return sys.intern(select_storefront((current, candidate)).upper())


def _merge(seeds, additions):
    for app_id, country in additions.items():
        seeds[app_id] = _preferred(seeds.get(app_id), country)


def parse_chart(data, url):
    """Apple sometimes serves fewer than 100 rows even for a limit of 200."""
    feed = json.loads(data)['feed']
    if feed['id']['label'] != url:
        raise ValueError('Wrong chart')
    updated = datetime.fromisoformat(str(feed['updated']['label']).replace('Z', '+00:00'))
    if updated.tzinfo is None:
        raise ValueError('Missing feed timezone')
    country, genre = url.split('/')[3], url.split('genre=')[1].split('/')[0]
    positions = {}
    entries = feed['entry']
    if isinstance(entries, dict):
        entries = [entries]
    if not isinstance(entries, list) or not 1 <= len(entries) <= 200:
        raise ValueError('Missing chart entries')
    for rank, row in enumerate(entries, 1):
        app_id = row['id']['attributes']['im:id']
        link = APP.fullmatch(str(row['id']['label']).encode())
        if (not ID.fullmatch(app_id) or app_id in positions or not link
                or link.groups() != (country.encode(), app_id.encode())
                or row['category']['attributes']['im:id'] not in ('6014', genre)):
            raise ValueError('Invalid chart row')
        positions[app_id] = rank
    return dict(at=int(updated.timestamp()), positions=positions)


def collect_charts(countries=('US',), genres=(6014,), ipad=False):
    """Expand seeds across requested markets. Only US Games feeds supply US ranks."""
    countries = tuple(dict.fromkeys(c.upper() for c in countries))
    genres = tuple(dict.fromkeys(int(g) for g in genres))
    if (not countries or not genres or any(not COUNTRY.fullmatch(c) for c in countries)
            or not set(genres) <= set(GAME_GENRES)):
        raise ValueError('Expected country codes and Apple game genre IDs')
    requests = _Requests(0.5)
    seeds, charts = {}, {}
    devices = ('', 'ipad') if ipad else ('',)
    for country, genre, device, key in product(countries, genres, devices, CHARTS):
        url = (f'https://itunes.apple.com/{country.lower()}/rss/'
               f'{key}{device}applications/limit=100/genre={genre}/json')
        chart = requests.get(url, lambda data: parse_chart(data, url))
        if requests.stopped:
            break
        if chart:
            _merge(seeds, dict.fromkeys(chart['positions'], country))
            if country == 'US' and genre == 6014:
                charts[('ipad_' if device else '') + key] = chart
    return dict(market='US', charts=charts, seeds=seeds, failures=requests.failures,
                stopped=requests.stopped, complete=not requests.failures, requests=requests.attempts)


def _valid_index(urls, kind):
    return isinstance(urls, list) and all(
        (match := SHARD.fullmatch(url)) and match[1] == kind for url in urls)


def parse_index(data, kind):
    root = ElementTree.fromstring(data)
    nodes = root.findall('{*}sitemap')
    urls = [node.findtext('{*}loc', '').strip() for node in nodes]
    if (root.tag.split('}')[-1] != 'sitemapindex' or not urls or len(nodes) != len(root)
            or not _valid_index(urls, kind)):
        raise ValueError('Invalid Apple sitemap index')
    return list(dict.fromkeys(urls))


def parse_shard(data):
    # Each ~40 MiB document can contain >300k alternate links. Avoid retaining
    # their XML elements. Read through gzip EOF to validate the CRC before caching.
    size = 52 * 1024 * 1024
    stream = zlib.decompressobj(16 + zlib.MAX_WBITS)
    xml = stream.decompress(data, size + 1)
    if (not stream.eof or stream.unused_data or len(xml) > size or b'<urlset' not in xml[:1024]
            or not xml[-1024:].rstrip().endswith(b'</urlset>')):
        raise ValueError('Incomplete sitemap')
    locations = re.findall(rb'<loc>\s*([^<\s]+)\s*</loc>', xml)
    if not locations or len(locations) != xml.count(b'<url>') or len(locations) != xml.count(b'</url>'):
        raise ValueError('Missing listing locations')
    seeds = {}
    for location in locations:
        match = APP.fullmatch(location)
        if not match:
            raise ValueError('Invalid app location')
        country, app_id = match.groups()
        key = app_id.decode()
        seeds[key] = _preferred(seeds.get(key), country.decode().upper())
    # Some US listings appear only as alternate links for a different storefront.
    for value in re.findall(rb'href="(https://apps\.apple\.com/us/app/[^"]+)"', xml):
        match = APP.fullmatch(value)
        if match and match[2].decode() in seeds:
            seeds[match[2].decode()] = 'US'
    return seeds


def _write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        try:
            json.dump(data, f, separators=(',', ':'))
            f.close()
            Path(f.name).replace(path)
        finally:
            Path(f.name).unlink(missing_ok=True)


def _cached(requests, directory, url, parse, validate):
    path = directory / (url.rsplit('/', 1)[1] + '.json')
    if path.exists():
        try:
            cached = json.loads(path.read_text())
            if cached and validate(cached):
                return cached
        except (ValueError, TypeError):
            pass
    result = requests.get(url, parse)
    if result:
        _write_json(path, result)
    return result


def _valid_shard(values):
    return isinstance(values, dict) and all(
        ID.fullmatch(key) and COUNTRY.fullmatch(country) for key, country in values.items())


def collect_sitemaps(directory, limit=None, budget=18000):
    """Limit counts uncached shard attempts. Partial snapshots never report complete."""
    if limit is not None and limit < 0:
        raise ValueError('Negative shard limit')
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    requests = _Requests(0.12, budget)
    urls = []
    for kind in ('app', 'new-app'):
        index = _cached(requests, directory, INDEX.format(kind), lambda data: parse_index(data, kind),
                        lambda rows: _valid_index(rows, kind))
        if index:
            urls.extend(index)
    seeds = {}
    processed = 0
    if limit is not None:
        requests.limit = requests.attempts + limit
    # Overlap downloads, but only inflate one shard at a time. Keep the number
    # of futures bounded even when a slow response blocks the front of the queue.
    parsing = Lock()

    def parse(data):
        with parsing:
            return parse_shard(data)

    with ThreadPoolExecutor(max_workers=4) as pool:
        pending = deque()
        remaining = iter(urls)
        while True:
            while len(pending) < 4:
                url = next(remaining, None)
                if url is None:
                    break
                pending.append(pool.submit(_cached, requests, directory, url, parse, _valid_shard))
            if not pending:
                break
            rows = pending.popleft().result()
            if rows:
                _merge(seeds, rows)
                processed += 1
    return dict(seeds=seeds, failures=requests.failures, stopped=requests.stopped,
                complete=not requests.failures and processed == len(urls), shards=len(urls),
                processed=processed, requests=requests.attempts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest='source')
    charts = commands.add_parser('charts')
    charts.add_argument('--countries', nargs='+', default=['US'])
    charts.add_argument('--genres', nargs='+', type=int, default=[6014])
    charts.add_argument('--all-genres', action='store_true')
    charts.add_argument('--ipad', action='store_true')
    sitemaps = commands.add_parser('sitemaps')
    sitemaps.add_argument('--directory', required=True, type=Path)
    sitemaps.add_argument('--limit', type=int)
    for command in (charts, sitemaps):
        command.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    if args.source == 'charts':
        result = collect_charts(args.countries, GAME_GENRES if args.all_genres else args.genres, args.ipad)
    else:
        result = collect_sitemaps(args.directory, args.limit)
    _write_json(args.output, result)
    print(json.dumps(dict(seeds=len(result['seeds']), requests=result['requests'],
                          failures=result['failures'], complete=result['complete'])))
    return 0 if result['complete'] else 2


if __name__ == '__main__':
    sys.exit(main())
