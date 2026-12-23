"""Build a deduplicated Microsoft product inventory. Discovery does not imply game status."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
from http.client import HTTPException
import json
from pathlib import Path
import re
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET
from .microsoft_recovery import Recovery

APP = 'https://apps.microsoft.com/'
PC = 'https://www.xbox.com/en-us/games/all-games/pc?PlayWith=PC'
PID = re.compile('[a-z0-9]{12,14}')
COLLECTION = re.compile(r'https://apps\.microsoft\.com/collections/(?:computed/games/|curated/)[a-zA-Z0-9%&.\-_/]+')


def snapshot(directory, recovery=None):
    """Use a fresh directory per snapshot. Never mix segments from different inventories."""
    from .microsoft_store import ROOT, PART, locations, read
    directory.mkdir(parents=True, exist_ok=False)
    (directory/'discovery').mkdir()
    recovery = recovery or Recovery()
    def get_index():
        urls = locations(read(ROOT, 2_000_000), 'sitemapindex')
        if len(set(urls)) != len(urls) or not all(PART.fullmatch(url) for url in urls):
            raise ValueError('Invalid sitemap index')
        return urls
    urls = recovery.get('sitemap', get_index) or []
    index = ET.Element('sitemapindex')
    for url in urls:
        def segment():
            body = read(url,55_000_000)
            locations(body,'urlset')
            return body
        body = recovery.get('sitemap',segment)
        if body is None:
            continue
        (directory/('part-'+url.rsplit('-',1)[1]+'.xml')).write_bytes(body)
        ET.SubElement(ET.SubElement(index,'sitemap'),'loc').text = url
    if len(index):
        ET.ElementTree(index).write(directory/'root.xml')
    return len(index)


def inventory(directory, recovery=None):
    def locs(path):
        return [x.findtext('{*}loc') for x in ET.parse(path).getroot()]
    ids, urls = set(), set()
    if recovery and not (directory/'root.xml').exists():
        return ids, []
    parts = locs(directory/'root.xml')
    if not parts or len(set(parts)) != len(parts):
        raise ValueError('Invalid index')
    for url in parts:
        match = re.fullmatch(re.escape(APP)+'sitemap/segmented[?]segment=sitemap-part-([0-9]+)',url)
        if not match:
            raise ValueError('Unexpected sitemap')
        for link in locs(directory/('part-'+match[1]+'.xml')):
            if link.startswith(APP+'detail/'):
                pid = link.split('/')[-1].lower()
                if not PID.fullmatch(pid):
                    if recovery:
                        recovery.failures['sitemap/invalid_id'] += 1
                        continue
                    raise ValueError('Unexpected ID')
                ids.add(pid)
            if COLLECTION.fullmatch(link) and ('/computed/games/' in link or 'game' in link.split('/')[-1]):
                urls.add(link)
    return ids, sorted(urls)


def listing(body):
    products = {}
    for block in re.findall(r'<script[^>]*application/ld[^>]*>(.*?)</script>',body,re.I|re.S):
        data = json.loads(block)
        if not isinstance(data,dict) or data.get('@type') != 'ItemList':
            continue
        entries = data.get('itemListElement') or []
        for item in entries if isinstance(entries,list) else [entries]:
            if isinstance(item,str):
                item = {'url':item}
            if not isinstance(item,dict):
                continue
            target = str(item.get('url','')).split('?')[0].lower()
            pid = target.split('/')[-1]
            if target == APP+'detail/'+pid and PID.fullmatch(pid):
                products[pid] = item.get('name','')
    return products


def cache_name(url):
    return hashlib.sha256(url.encode()).hexdigest()+'.json'


def collect(directory, start=0, limit=None, recovery=None):
    _, urls = inventory(directory,recovery)
    cache = directory/'collections'
    cache.mkdir(exist_ok=True)
    stop = threading.Event()
    deadline = time.monotonic()+600
    forbidden = []
    def page(url):
        target = cache/cache_name(url)
        if target.exists() or target.with_suffix('.status').exists():
            return 'cached'
        if time.monotonic() >= deadline or stop.wait(0.6):
            return 'deferred'
        try:
            request = Request(url+'?gl=US&hl=en-US', headers={'User-Agent':'SyzozCatalog/1.0 (+https://syzoz.com)'})
            with urlopen(request, timeout=20) as response:
                if not response.url.startswith(APP):
                    return 'redirect'
                items = listing(response.read(4000000).decode())
        except HTTPError as exc:
            if exc.code == 403:
                forbidden.append(time.monotonic())
            if exc.code in (429,503) or (len(forbidden)>=2 and time.monotonic()-forbidden[-2]<10):
                stop.set()
            if exc.code in (403,404,410):
                target.with_suffix('.status').write_text(str(exc.code))
            return 'http_'+str(exc.code)
        except (ValueError,TypeError,OSError,AttributeError,HTTPException) as exc:
            return type(exc).__name__
        if not items:
            return 'no_list'
        tmp = target.with_suffix('.tmp')
        tmp.write_text(json.dumps(dict(url=url,items=items)))
        tmp.replace(target)
        return 'parsed'
    totals = Counter()
    queue = sorted(urls[start:], key=lambda u: ('/curated/' not in u, '/gamepass' in u, u.count('/')))
    with ThreadPoolExecutor(max_workers=1) as pool:
        for i,status in enumerate(pool.map(page,queue[:limit]),1):
            totals[status] += 1
            if i%25==0:
                print(i,dict(totals),flush=True)
    print('Collection outcomes',dict(totals))
    if recovery and stop.is_set():
        recovery.stopped.add('store_pages')
    if recovery:
        recovery.failures.update({'collections/'+k:v for k,v in totals.items() if k not in ('parsed','cached')})


def combine(directory, recovery=None):
    original, urls = inventory(directory,recovery)
    candidates = {pid:{'sources':['sitemap']} for pid in original}
    collections = set()
    pages = 0
    errors = Counter()
    for url in urls:
        path = directory/'collections'/cache_name(url)
        if not path.exists():
            status = path.with_suffix('.status')
            errors[status.read_text() if status.exists() else 'unresolved'] += 1
            continue
        try:
            data = json.loads(path.read_text())
            if data['url'] != url or not isinstance(data['items'],dict):
                raise ValueError('Unexpected collection')
        except (OSError,ValueError,TypeError,KeyError):
            if not recovery:
                raise
            errors['invalid'] += 1
            continue
        pages += 1
        for pid,name in data['items'].items():
            if not PID.fullmatch(pid):
                errors['invalid_id'] += 1
                continue
            collections.add(pid)
            row = candidates.setdefault(pid,dict(sources=[]))
            if 'collection' not in row['sources']:
                row['sources'].append('collection')
            row['name'] = name
            row.setdefault('collections',[]).append(url.split('/collections/')[1])
    def listing_file(path):
        data = json.loads(path.read_text())
        if data['url'] != PC or not isinstance(data['products'],dict) or not data['products']:
            raise ValueError('Invalid PC listing')
        return data
    path = directory/'discovery/pc.json'
    pc = None
    if path.exists() or not recovery:
        pc = recovery.get('pc_file',lambda:listing_file(path)) if recovery else listing_file(path)
    if not pc:
        pc = dict(products={},links=0,total=None)
    products = pc['products'].copy()
    for path in sorted((directory/'discovery').glob('pc-*.json')):
        extra = recovery.get('pc_file',lambda:listing_file(path)) if recovery else listing_file(path)
        if not extra:
            continue
        products.update(extra['products'])
    for pid,item in products.items():
        link = str(item.get('url','')).lower() if isinstance(item,dict) else ''
        if not PID.fullmatch(pid) or not link.startswith('https://www.xbox.com/en-us/games/store/') or link.rstrip('/').split('/')[-1] != pid:
            if recovery:
                recovery.failures['pc/invalid_link'] += 1
                continue
            raise ValueError('Unexpected Xbox product link')
        row = candidates.setdefault(pid,dict(sources=[]))
        row['sources'].append('xbox_pc')
        row.update(name=item.get('name') or row.get('name'), xbox=item['url'])
    products = {pid for pid,row in candidates.items() if 'xbox_pc' in row['sources']}
    if not candidates:
        raise ValueError('No usable source inventory')
    stats = dict(sitemap=len(original), collections_parsed=pages, collections_planned=len(urls),
                 collection_errors=dict(errors), pc_link_gap=pc['links']-len(pc['products']),
                 pc_listing_finished=pc['links']==pc['total'] and not pc.get('unmatched'),
                 collection_ids=len(collections), collection_new=len(collections-original),
                 pc_total=pc['total'], pc_links=pc['links'], pc_ids=len(products),
                 pc_supplemental=len(products)-len(pc['products']),
                 pc_new=len(set(products)-original), new=len(candidates)-len(original),
                 unique=len(candidates))
    with gzip.open(directory/'inventory.jsonl.gz.tmp','wt') as output:
        for pid,row in sorted(candidates.items()):
            if not PID.fullmatch(pid):
                raise ValueError('Invalid product ID')
            output.write(json.dumps(dict(id=pid,**row),ensure_ascii=False,separators=(',',':'))+'\n')
    (directory/'inventory.jsonl.gz.tmp').replace(directory/'inventory.jsonl.gz')
    (directory/'inventory.json').write_text(json.dumps(stats,indent=2))
    print(stats)


if __name__ == '__main__':
    if sys.argv[1] == 'snapshot':
        snapshot(Path(sys.argv[2]))
    elif sys.argv[1] == 'collect':
        collect(Path(sys.argv[2]),int(sys.argv[3]) if len(sys.argv)>3 else 0)
    elif sys.argv[1] == 'combine':
        combine(Path(sys.argv[2]))
    else:
        raise SystemExit('Expected snapshot, collect or combine')
