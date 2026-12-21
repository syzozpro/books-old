"""Public itch.io project discovery and game-only metadata collection."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import re
import threading
import time
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
import requests

ROOT = 'https://itch.io/sitemap.xml'
MAP = re.compile(r'https://itch\.io/sitemaps/games(?:_[0-9]+)?\.xml')
PROJECT = re.compile(r'https://[a-zA-Z0-9_-]+\.itch\.io/[a-zA-Z0-9_-]+/?')
HEADERS = {'User-Agent': 'SyzozCatalog/1.0 (+https://syzoz.com)', 'Accept-Language': 'en'}
PARTS = 256


def cooldown(response, attempt):
    retry = response.headers.get('Retry-After', '').strip()
    try:
        seconds = float(retry) if retry.isdigit() else parsedate_to_datetime(retry).timestamp() - time.time()
    except (TypeError, ValueError, OverflowError):
        seconds = 0
    return max(seconds, 60 + 15 * attempt) + random.uniform(0, 6)


def get(url, limit, timeout=18):
    with requests.get(url, headers=HEADERS, allow_redirects=False, stream=True,
                      timeout=(8, timeout)) as response:
        if response.status_code != 200:
            raise requests.HTTPError(f'HTTP {response.status_code}', response=response)
        data = bytearray()
        for block in response.iter_content(65536):
            if len(data) + len(block) > limit:
                raise ValueError('oversize')
            data.extend(block)
        return bytes(data)


def sitemap(url):
    for attempt in range(4):
        try:
            raw = get(url, 55_000_000, timeout=45)
            xml = ET.fromstring(raw)
            tag = 'sitemapindex' if url == ROOT else 'urlset'
            if xml.tag.split('}')[-1] != tag or not len(xml):
                raise ValueError('Empty or invalid sitemap')
            locations = [child.findtext('{*}loc') for child in xml]
            if not all(locations):
                raise ValueError('Missing sitemap location')
            return locations, len(raw), len(gzip.compress(raw, compresslevel=5))
        except (requests.RequestException, ET.ParseError, ValueError) as error:
            response = getattr(error, 'response', None)
            if attempt == 3 or (response is not None and response.status_code == 403):
                raise RuntimeError('Cannot read complete sitemap: ' + url) from error
            print('Retrying sitemap', url, type(error).__name__, getattr(response, 'status_code', ''), flush=True)
            delay = 3 * 2**attempt
            if response is not None and response.status_code == 429:
                delay = cooldown(response, attempt)
            time.sleep(delay)


def discover(size, slots, part, folder=Path('plan')):
    if not 1 <= slots <= 60 or not -1 <= part < PARTS:
        raise ValueError('Invalid matrix or partition')
    if part == -1 and not slots <= size <= 12000:
        raise ValueError('Sample size must be between the slot count and 12000')
    maps = sorted({u for u in sitemap(ROOT)[0] if MAP.fullmatch(u)})
    if not maps:
        raise ValueError('Project sitemap list missing')
    unique = set()
    counts = Counter(sitemaps=len(maps))
    with ThreadPoolExecutor(1) as pool:
        for urls, raw, packed in pool.map(sitemap, maps):
            counts.update(entries=len(urls), xml_bytes=raw, xml_gzip_bytes=packed)
            for url in urls:
                if PROJECT.fullmatch(url):
                    unique.add(url.rstrip('/'))
                else:
                    counts['invalid_urls'] += 1
    counts['unique_urls'] = len(unique)
    counts['duplicates'] = counts['entries'] - len(unique) - counts['invalid_urls']
    if not unique:
        raise ValueError('No usable project URLs')
    # A URL stays in the same partition when itch adds or reorders sitemap files.
    urls = sorted(unique)
    if part == -1:
        urls = random.Random(81273).sample(urls, min(size, len(urls)))
    else:
        urls = [u for u in urls if sha256(u.encode()).digest()[0] % PARTS == part]
    if len(urls) < slots:
        raise ValueError('Not enough URLs for the requested job count')
    folder.mkdir(exist_ok=True)
    for slot in range(slots):
        with gzip.open(folder / f'{slot}.gz', 'wt') as f:
            f.writelines(u + '\n' for u in urls[slot::slots])
    info = dict(counts, slots=slots, selected=len(urls), part=part)
    (folder / 'info.json').write_text(json.dumps(info))
    print(json.dumps(info), flush=True)
    return info


def parse(url, raw):
    doc = BeautifulSoup(raw, 'html.parser', from_encoding='utf-8')
    product = {}
    category = None
    for script in doc.select('script[type="application/ld+json"]'):
        try:
            item = json.loads(script.get_text())
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if item.get('@type') == 'Product':
            product = item
        if item.get('@type') == 'BreadcrumbList':
            for crumb in item.get('itemListElement', []):
                if crumb.get('position') == 1:
                    category = crumb['item']['@id'].rstrip('/')
    if category is None:
        link = doc.select_one('.game_info_panel_widget a[href^="https://itch.io/games/"]')
        if link:
            category = 'https://itch.io/games'
    if not category:
        return 'unclassified', None
    if category != 'https://itch.io/games':
        return 'non_game', None

    def attr(selector, name='content'):
        node = doc.select_one(selector)
        return node.get(name) if node else None

    match = re.fullmatch(r'games/(\d+)', attr('meta[name="itch:path"]') or '')
    heading = doc.select_one('h1.game_title')
    title = product.get('name') or (heading.get_text(strip=True) if heading else None)
    if not match or not title:
        return 'missing_identity', None
    fields = {}
    for row in doc.select('.game_info_panel_widget tr'):
        cells = row.find_all('td')
        if len(cells) == 2:
            fields[cells[0].get_text(strip=True).lower()] = cells[1]

    def values(label):
        cell = fields.get(label)
        return [a.get_text(strip=True) for a in cell.select('a')] if cell else []

    def date(label):
        cell = fields.get(label)
        stamp = cell.select_one('abbr[title],time[datetime]') if cell else None
        return (stamp.get('datetime') or stamp.get('title')) if stamp else None

    desc = doc.select_one('.formatted_description')
    offer = product.get('offers') or {}
    rating = attr('[itemprop="ratingValue"]')
    votes = attr('[itemprop="ratingCount"]')
    return 'game', {
        'platform': 'itch', 'id': int(match[1]), 'url': url, 'title': title,
        'developer': (values('author') or values('authors') or [url.split('//')[1].split('.')[0]])[0],
        'authors': values('author') or values('authors'),
        'description': desc.get_text('\n', strip=True) if desc else None,
        'summary': product.get('description') or attr('meta[property="og:description"]'),
        'cover': attr('meta[property="og:image"]'),
        'screenshots': [a['href'] for a in doc.select('.screenshot_list a[href^="https://img.itch.zone/"]')],
        'trailer': attr('.video_embed iframe[src]', 'src'),
        'genres': values('genre'), 'engines': values('made with'),
        'tags': values('tags'), 'platforms': values('platforms'), 'languages': values('languages'),
        'status': next(iter(values('status')), None),
        'published': date('published'), 'updated': date('updated'), 'release_date': date('release date'),
        'price': offer.get('price'), 'currency': offer.get('priceCurrency'),
        'rating': float(rating) if rating else None, 'rating_count': int(votes) if votes else None,
    }


class Collector:
    """Space requests across the matrix, including redirects and retries."""
    def __init__(self, slots):
        self.delay = slots / 3
        self.lock = threading.Lock()
        self.next = time.monotonic() + random.random() * self.delay
        self.stopped = threading.Event()
        self.throttles = 0
        self.deadline = float('inf')

    def page(self, url):
        # One network lane per job. A throttle must also pause every waiting
        # thread. Parsing runs outside the lock.
        with self.lock:
            for attempt in range(4):
                if max(self.next, time.monotonic()) >= self.deadline:
                    self.stopped.set()
                    return None
                if self.stopped.wait(max(0, self.next - time.monotonic())):
                    return None
                self.next = time.monotonic() + self.delay
                try:
                    return get(url, 6_000_000)
                except requests.HTTPError as exc:
                    if exc.response.status_code != 429:
                        raise
                    self.throttles += 1
                    delay = cooldown(exc.response, attempt)
                    if attempt == 3 or delay > 600:
                        self.stopped.set()
                        raise
                    self.next = time.monotonic() + delay
                    print(f'HTTP 429. Waiting {delay:.1f}s before retry.', flush=True)

    def fetch(self, url):
        for attempt in range(3):
            if not PROJECT.fullmatch(url):
                return 'external_redirect', None
            try:
                raw = self.page(url)
                if raw is None:
                    return 'deferred', None
            except requests.HTTPError as exc:
                response = exc.response
                status = response.status_code
                if status in (301, 302, 307, 308) and attempt < 2:
                    url = urljoin(url, response.headers.get('Location', ''))
                    continue
                if status >= 500 and attempt == 0:
                    time.sleep(3)
                    continue
                return f'http_{status}', None
            except requests.RequestException:
                if attempt == 0:
                    time.sleep(3)
                    continue
                return 'network_error', None
            except ValueError:
                return 'oversize', None
            try:
                return parse(url, raw)
            except (KeyError, ValueError, TypeError, AttributeError):
                return 'parse_error', None


def encode(row):
    return (json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n').encode()


def work(slot, workers, folder=Path('plan'), previous=None):
    if not 1 <= workers <= 50:
        raise ValueError('Invalid worker count')
    slots = json.loads((folder / 'info.json').read_text())['slots']
    with gzip.open(folder / f'{slot}.gz', 'rt') as f:
        urls = f.read().splitlines()
    saved = {}
    if previous:
        with gzip.open(previous, 'rb') as prior:
            for url, line in zip(urls, prior, strict=True):
                row = json.loads(line)
                if row['source'] != url:
                    raise ValueError('Prior shard belongs to a different plan')
                if row['state'] in ('game', 'non_game'):
                    saved[url] = row
    print(f'{len(saved)} reused, {len(urls)-len(saved)} remaining', flush=True)
    counts = Counter()
    collector = Collector(slots)
    with ThreadPoolExecutor(workers) as pool, gzip.open(f'{slot}.jsonl.gz', 'wb', compresslevel=6) as out:
        pending = pool.map(collector.fetch, (url for url in urls if url not in saved))
        for i, url in enumerate(urls, 1):
            if url in saved:
                row = saved[url]
            else:
                kind, record = next(pending)
                row = {'source': url, 'state': kind, 'record': record}
            counts[row['state']] += 1
            out.write(encode(row))
            if i % 100 == 0:
                print(i, dict(counts), flush=True)
    print(json.dumps(dict(counts, rate_limits=collector.throttles)))


if __name__ == '__main__':
    import sys
    if sys.argv[1] == 'plan':
        slots = int(os.environ['SLOTS'])
        previous = os.getenv('PREVIOUS_RUN')
        if previous:
            path = Path('plan/info.json')
            info = json.loads(path.read_text())
            slots = info['slots']
            if not previous.isdigit() or not 1 <= slots <= 60:
                raise ValueError('Invalid previous plan')
            info['previous_run'] = previous
            path.write_text(json.dumps(info))
        else:
            info = discover(int(os.environ['SAMPLE']), slots, int(os.environ['PART']))
        if info['unique_urls'] < 2000000:
            raise ValueError('Unexpected decline in public sitemap coverage')
        with open(os.environ['GITHUB_OUTPUT'], 'a') as f:
            print('slots=' + json.dumps(list(range(slots))), file=f)
    elif sys.argv[1] == 'work':
        work(int(os.environ['SLOT']), int(os.environ['WORKERS']),
             previous='previous.gz' if os.getenv('PREVIOUS_RUN') else None)
    else:
        raise SystemExit('Expected plan or work')
