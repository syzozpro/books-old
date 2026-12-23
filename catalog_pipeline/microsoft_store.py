"""Microsoft Store size pilot. No production assignments, database or host writes."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from .artifact_crypto import transform
from .artifact_rpc import wire
from .jobs import WORKERS
from .parallel import run_lanes
from .play_inputs import SLOTS

ROOT = 'https://apps.microsoft.com/sitemap'
PART = re.compile(re.escape(ROOT) + r'/segmented\?segment=sitemap-part-[1-9]\d*')
DETAIL = 'https://apps.microsoft.com/detail/'
PRODUCT = re.compile('[a-z0-9]{12,14}')
LANES = int(os.environ.get('PLAY_REQUEST_PARALLELISM', '50'))
PLAN = Path('store-plan.json')
FIELDS = ('title description shortDescription developerName publisherName publisherId '
          'categoryId categories subcategoryName releaseDateUtc lastUpdateDateUtc '
          'packageLastUpdateDateUtc version packageFamilyNames features supportedLanguages '
          'platforms allowedPlatforms approximateSizeInBytes maxInstallSizeInBytes '
          'price displayPrice currencyCode hasAddOns hasThirdPartyIAPs averageRating '
          'ratingCount iconUrl posterArtUrl boxArtUrl appWebsiteUrl privacyUrl').split()


def read(url, limit):
    req = Request(url, headers={'User-Agent': 'SyzozCatalog/1.0 (+https://syzoz.com)',
                                'Accept-Language': 'en-US'})
    with urlopen(req, timeout=45) as response:
        if response.status != 200 or not response.url.startswith('https://apps.microsoft.com/'):
            raise ValueError('Unexpected store response')
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError('Response too large')
        return body


def locations(raw, root):
    doc = ET.fromstring(raw)
    if doc.tag.split('}')[-1] != root or not len(doc):
        raise ValueError('Empty or invalid sitemap')
    urls = [child.findtext('{*}loc') for child in doc]
    if not all(urls):
        raise ValueError('Missing location')
    return urls


def index():
    parts = locations(read(ROOT, 2_000_000), 'sitemapindex')
    if len(set(parts)) != len(parts) or not all(PART.fullmatch(u) for u in parts):
        raise ValueError('Unexpected sitemap index')
    snapshot = dict(parts=parts, slots=list(range(min(SLOTS, len(parts)))))
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        print('snapshot=' + wire(snapshot), file=output)


def download():
    info = json.loads(os.environ['STORE_SNAPSHOT'])
    slot = int(os.environ['DOWNLOAD_SLOT'])
    def segment(number):
        url = info['parts'][number]
        if not PART.fullmatch(url):
            raise ValueError('Invalid sitemap URL')
        raw = read(url, 55_000_000)
        urls = locations(raw, 'urlset')
        ids = [u[len(DETAIL):].lower() for u in urls if u.startswith(DETAIL)]
        if not ids or not all(PRODUCT.fullmatch(i) for i in ids):
            raise ValueError('Unexpected product ID')
        return dict(part=number, urls=len(urls), xml_bytes=len(raw), ids=ids)

    numbers = range(slot, len(info['parts']), len(info['slots']))
    with ThreadPoolExecutor(max_workers=min(LANES, len(numbers))) as pool:
        with gzip.open(f'part-{slot}.gz', 'wt', compresslevel=3) as out:
            for item in pool.map(segment, numbers):
                print(wire(item), file=out)


def prepare():
    info = json.loads(os.environ['STORE_SNAPSHOT'])
    ids, seen = set(), set()
    urls = products = size = 0
    for slot in info['slots']:
        with gzip.open(f'part-{slot}.gz', 'rt') as source:
            for line in source:
                data = json.loads(line)
                if data['part'] in seen:
                    raise ValueError('Duplicate sitemap')
                seen.add(data['part'])
                urls += data['urls']
                size += data['xml_bytes']
                products += len(data['ids'])
                ids.update(data['ids'])
    if seen != set(range(len(info['parts']))) or len(ids) < WORKERS * LANES:
        raise ValueError('Incomplete Store sample frame')
    # Use a stable hash order, independent of file order and the product ID prefix.
    sample = sorted(ids, key=lambda s: hashlib.sha256(('ms-v1/' + s).encode()).digest())[:WORKERS * LANES]
    inventory = dict(sitemaps=len(seen), xml_bytes=size, urls=urls, products=products,
                     unique=len(ids), duplicates=products-len(ids), other=urls-products,
                     id_list_gzip_bytes=len(gzip.compress('\n'.join(sorted(ids)).encode())))
    PLAN.write_text(wire(dict(inventory=inventory, sample=sample)))
    print(wire(inventory))


def parse(pid, raw):
    html = raw.decode('utf-8')
    start = re.search(r'window\.pageMetadata\s*=\s*', html)
    if not start:
        return {'state': 'missing_metadata'}
    item, _ = json.JSONDecoder().raw_decode(html, start.end())
    if not isinstance(item, dict) or str(item.get('productId')).lower() != pid:
        return {'state': 'unmatched_id'}
    if item.get('isGame') is False:
        return {'state': 'non_game'}
    if item.get('isGame') is not True or not item.get('title'):
        return {'state': 'unclassified'}
    record = {k: item[k] for k in FIELDS if item.get(k) not in (None, '', [])}
    record.update(productId=pid, url=DETAIL + pid)
    for field in ('screenshots', 'trailers'):
        record[field] = [m['url'] for m in item.get(field) or []
                         if isinstance(m, dict) and isinstance(m.get('url'), str)
                         and m['url'].startswith('https://')]
    return {'state': 'game', 'record': record}


def envelope(slot, decrypt=False, source_run=None):
    plain, encrypted = f'store-{slot}.gz', f'store-{slot}.enc'
    src, dst = (encrypted, plain) if decrypt else (plain, encrypted)
    context = 'microsoft-size/{}/{}/{}'.format(source_run or os.environ['GITHUB_RUN_ID'],
                 hashlib.sha256(PLAN.read_bytes()).hexdigest(), slot)
    transform(src, dst, os.environ['ARTIFACT_KEY'], context, decrypt=decrypt)


def restored_rows(slot, assigned):
    if not os.getenv('PREVIOUS_RUN'):
        return [None] * len(assigned)
    with gzip.open(f'store-{slot}.gz', 'rt') as source:
        rows = []
        for pid, line in zip(assigned, source, strict=True):
            row = json.loads(line)
            if row['id'] != pid:
                raise ValueError('Incorrect assignment in previous run')
            rows.append(None if row['state'] == 'deferred' else row)
        return rows


def work(slot, seconds):
    assigned = json.loads(PLAN.read_text())['sample'][slot::WORKERS]
    if (not 0 <= slot < WORKERS or len(assigned) != LANES
            or not all(PRODUCT.fullmatch(pid) for pid in assigned)):
        raise ValueError('Invalid sample assignment')
    stop = threading.Event()
    rows = restored_rows(slot, assigned)
    print(wire({'reused': len(rows) - rows.count(None), 'pending': rows.count(None)}))

    def lane(n, _rpc, _play_fetch, deadline):
        if rows[n] is not None:
            return {'discovery_pages': 0, 'phases': ['restored']}
        pid = assigned[n]
        # Stagger page requests for the pilot. A block stops pending requests in this job.
        if stop.wait(n + slot / WORKERS) or time.monotonic() >= deadline:
            result = {'state': 'deferred'}
        else:
            try:
                raw = read(DETAIL + pid + '?hl=en-US&gl=US', 5_000_000)
                result = parse(pid, raw)
            except HTTPError as exc:
                if exc.code in (403, 429, 503):
                    stop.set()
                result = {'state': f'http_{exc.code}'}
            except (OSError, HTTPException, ValueError) as exc:
                result = {'state': type(exc).__name__}
        rows[n] = dict(result, id=pid)
        return {'discovery_pages': 0, 'phases': ['store_sample']}

    run_lanes(LANES, None, lane, seconds)
    with gzip.open(f'store-{slot}.gz', 'wt') as out:
        for row in rows:
            print(wire(row), file=out)
    print(wire(Counter(r['state'] for r in rows)))


def storage(records):
    db = sqlite3.connect(':memory:')
    try:
        db.executescript("""
          CREATE TABLE games(id INTEGER PRIMARY KEY, product TEXT UNIQUE, body BLOB);
          CREATE TABLE facets(id INTEGER PRIMARY KEY, developer TEXT, category TEXT,
                              released TEXT, rating REAL, ratings INTEGER);
          CREATE VIRTUAL TABLE search USING fts5(package,title,developer,
                                                content='',tokenize='trigram',detail=none);
          CREATE VIRTUAL TABLE similar USING fts5(package,title,developer,
                                                 content='',tokenize='trigram');
          CREATE VIRTUAL TABLE descriptions USING fts5(t,content='',tokenize='unicode61 remove_diacritics 0');
        """)
        lines = []
        for i, game in enumerate(records, 1):
            line = wire(game).encode()
            lines.append(line)
            developer = game.get('developerName') or game.get('publisherName')
            db.execute('INSERT INTO games VALUES(?,?,?)', (i, game['productId'], line))
            db.execute('INSERT INTO facets VALUES(?,?,?,?,?,?)', (i, developer,
                game.get('categoryId'), game.get('releaseDateUtc'),
                game.get('averageRating'), game.get('ratingCount')))
            for table in ('search', 'similar'):
                db.execute(f'INSERT INTO {table}(rowid,package,title,developer) VALUES(?,?,?,?)',
                           (i, 'ms:' + game['productId'], game['title'], developer))
            db.execute('INSERT INTO descriptions(rowid,t) VALUES(?,?)', (i, game.get('description')))
        for key in ('developer', 'category', 'released', 'ratings', 'rating'):
            db.execute(f'CREATE INDEX by_{key} ON facets({key})')
        for table in ('search', 'similar', 'descriptions'):
            db.execute(f"INSERT INTO {table}({table}) VALUES('optimize')")
        db.commit()
        db.execute('VACUUM')
        tables = dict(db.execute('SELECT name,sum(pgsize) FROM dbstat GROUP BY name'))
        raw = b'\n'.join(lines)
        indexes = {t+'_bytes': sum(v for k,v in tables.items() if k.startswith(t+'_'))
                   for t in ('search', 'similar', 'descriptions')}
        return dict(json_bytes=len(raw), gzip_bytes=len(gzip.compress(raw)),
                    record_pages=tables['games'], fts_bytes=sum(indexes.values()),
                    indexed_bytes=sum(tables.values()), **indexes)
    finally:
        db.close()


def report():
    plan = json.loads(PLAN.read_text())
    sample = plan['sample']
    if len(sample) != len(set(sample)) or len(sample) != WORKERS * LANES:
        raise ValueError('Invalid sample')
    counts, records = Counter(), []
    for slot in range(WORKERS):
        envelope(slot, True)
        with gzip.open(f'store-{slot}.gz', 'rt') as source:
            for pid, line in zip(sample[slot::WORKERS], source, strict=True):
                row = json.loads(line)
                if row['id'] != pid:
                    raise ValueError('Wrong result order')
                counts[row['state']] += 1
                if row['state'] == 'game':
                    if row['record']['productId'] != pid:
                        raise ValueError('Mismatched game')
                    records.append(row['record'])
    known = counts['game'] + counts['non_game']
    result = dict(inventory=plan['inventory'], sample=len(sample), counts=counts,
                  unknown=len(sample)-known, coverage={k:sum(bool(r.get(k)) for r in records)
                   for k in ('description','screenshots','iconUrl','trailers','releaseDateUtc')})
    if records:
        result['measured'] = storage(records)
    if known >= len(sample)*0.95 and records:
        factor = plan['inventory']['unique']/known
        result['estimate_assuming_same_game_share_among_unknowns'] = {
            k: round(v * factor) for k, v in dict(result['measured'], games=len(records)).items()}
    text = json.dumps(result, indent=2)
    Path('store-size.json').write_text(text)
    print(text)
    if 'GITHUB_STEP_SUMMARY' in os.environ:
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
            print('### Microsoft Store size pilot\n\nMedia URLs only. SQLite with FTS5, not production storage.\n', file=out)
            print('\n'.join('    '+line for line in text.splitlines()), file=out)
    if 'estimate_assuming_same_game_share_among_unknowns' not in result:
        raise ValueError('Insufficient classified sample for extrapolation')


if __name__ == '__main__':
    if sys.argv[1] == 'work':
        work(int(os.environ['WORKER_SLOT']), int(sys.argv[2]))
    elif sys.argv[1] == 'seal':
        envelope(int(os.environ['WORKER_SLOT']))
    elif sys.argv[1] == 'restore':
        envelope(int(os.environ['WORKER_SLOT']), decrypt=True, source_run=os.environ['PREVIOUS_RUN'])
    else:
        {'index': index, 'download': download, 'prepare': prepare, 'report': report}[sys.argv[1]]()
