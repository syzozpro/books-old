"""Bounded batches of public US Microsoft Store products. Missing IDs stay unresolved."""
import argparse
from collections import Counter
import gzip
import json
from pathlib import Path
import re
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from .microsoft_recovery import Recovery

ROOT = 'https://displaycatalog.mp.microsoft.com/v7.0/products?market=US&languages=en-US&bigIds='


def https(url):
    if not isinstance(url,str):
        return None
    if url.startswith('//'):
        url = 'https:'+url
    return url if url.startswith('https://') else None


def convert(product):
    pid = product['ProductId'].lower()
    row = dict(id=pid, state='unknown')
    if product.get('ProductKind') != 'Game':
        if product.get('ProductKind') in ('Application','Durable','Consumable','Pass'):
            row['state'] = 'non_game'
        return row
    local = next((p for p in product.get('LocalizedProperties',[])
                  if 'US' in p.get('Markets',[]) and p.get('ProductTitle')),None)
    if not local:
        return row
    market = next((p for p in product.get('MarketProperties',[]) if 'US' in p.get('Markets',[])),{})
    props = product.get('Properties') or {}
    usage = next((s for s in market.get('UsageData') or [] if s.get('AggregateTimeSpan')=='AllTime'),{})
    sku = next((p['Sku'] for p in product.get('DisplaySkuAvailabilities',[])
                if p.get('Sku',{}).get('SkuId')==product.get('PreferredSkuId')), {})
    art = {}
    for image in local.get('Images') or []:
        uri = https(image.get('Uri'))
        if uri:
            art.setdefault(image.get('ImagePurpose'),[]).append(uri)
    icon = next((art[k][0] for k in ('Logo','BoxArt','Tile','Poster') if art.get(k)),None)
    trailers = [https(v.get('DASH')) for v in local.get('CMSVideos') or [] if https(v.get('DASH'))]
    record = dict(productId=pid, url='https://apps.microsoft.com/detail/'+pid,
                  title=local['ProductTitle'], description=local.get('ProductDescription'),
                  shortDescription=local.get('ShortDescription'), developerName=local.get('DeveloperName'),
                  publisherName=local.get('PublisherName'), categories=props.get('Categories'),
                  categoryId=props.get('Category'), releaseDateUtc=market.get('OriginalReleaseDate'),
                  ratingCount=usage.get('RatingCount'), averageRating=usage.get('AverageRating'),
                  iconUrl=icon, screenshots=list(dict.fromkeys(art.get('Screenshot',[]))),
                  trailers=list(dict.fromkeys(trailers)), isBundle=sku.get('Properties',{}).get('IsBundle'),
                  language=local.get('Language'))
    for span, key in [('7Days','ratings7'),('30Days','ratings30')]:
        window = next((s for s in market.get('UsageData') or [] if s.get('AggregateTimeSpan')==span),{})
        count = window.get('RatingCount')
        if type(count) is int and count>=0:
            record[key]=count
    row.update(state='game',record={k:v for k,v in record.items() if v is not None and v!=''})
    return row


def fetch(ids):
    if not 0 < len(ids) <= 50 or any(not re.fullmatch('[a-z0-9]{12}',x) for x in ids):
        raise ValueError('Invalid batch')
    request = Request(ROOT+','.join(ids).upper(),headers={
        'User-Agent':'SyzozCatalog/1.0 (+https://syzoz.com)','Accept-Encoding':'gzip'})
    with urlopen(request,timeout=45) as response:
        if response.status!=200 or not response.url.startswith(ROOT):
            raise ValueError('Unexpected catalog response')
        source = gzip.GzipFile(fileobj=response) if response.headers.get('Content-Encoding')=='gzip' else response
        raw = source.read(32*1024*1024+1)
        if len(raw)>32*1024*1024:
            raise ValueError('Response too large')
        return parse(ids,json.loads(raw)['Products'])


def parse(ids,products):
    rows = {}
    for product in products:
        try:
            row = convert(product)
        except (TypeError,AttributeError,KeyError,ValueError):
            # One bad record stays unresolved without dropping its neighbors.
            continue
        pid = row['id']
        if pid not in ids or pid in rows:
            raise ValueError('Unexpected product in batch')
        rows[pid] = row
    return [rows.get(pid,dict(id=pid,state='unreturned')) for pid in ids]


def storefront(pid, product):
    if str(product.get('ProductId')).lower()!=pid:
        raise ValueError('Wrong Store product')
    kind = str(product.get('ProductType','')).lower()
    if product.get('IsPrivatePreview') or not product.get('Title'):
        return dict(id=pid,state='unknown')
    if kind not in ('game','games'):
        return dict(id=pid,state='non_game' if kind in ('application','applications','app','apps') else 'unknown')
    record = dict(productId=pid,url='https://apps.microsoft.com/detail/'+pid)
    for field in ('Title','Description','DeveloperName','PublisherName','PublisherId','LastUpdateDateUtc',
                  'CategoryId','Categories','AverageRating','RatingCount','ShortDescription','Price',
                  'DisplayPrice','HasAddOns','HasThirdPartyIAPs','SupportedLanguages','Language'):
        if product.get(field) not in (None,'',[]):
            record[field[0].lower()+field[1:]] = product[field]
    art = {}
    for image in product.get('Images') or []:
        url = https(image.get('Url'))
        if url:
            art.setdefault(str(image.get('ImageType')).lower(),[]).append(url)
    for key, field in [('logo','iconUrl'),('boxart','boxArtUrl'),('poster','posterArtUrl')]:
        if key in art:
            record[field]=art[key][0]
    record['screenshots']=list(dict.fromkeys(art.get('screenshot',[])))
    return dict(id=pid,state='game',record=record)


def extended_product(pid):
    if not re.fullmatch('xp[a-z0-9]{12}',pid):
        raise ValueError('Unexpected extended ID')
    url = 'https://storeedgefd.dsx.mp.microsoft.com/v9.0/products/'+pid+'?market=US&locale=en-us&deviceFamily=Windows.Desktop'
    try:
        with urlopen(Request(url,headers={'User-Agent':'SyzozCatalog/1.0 (+https://syzoz.com)'}),timeout=25) as response:
            raw = response.read(5_000_001)
            if response.url!=url or response.status!=200 or len(raw)>5_000_000:
                raise ValueError('Unexpected Store response')
            return storefront(pid,json.loads(raw)['Payload'])
    except HTTPError as exc:
        if exc.code not in (404,410):
            raise
        return dict(id=pid,state='unreturned')


def collect(directory, sitemap_batches=0, xp_pages=0, plan=None, recovery=None, pending=()):
    recovery = recovery or Recovery()
    pending = set(pending)
    ids, regular, extended = [], [], []
    sampled = set(json.loads(plan.read_text())['sample']) if plan else set()
    with gzip.open(directory/'inventory.jsonl.gz','rt') as source:
        for row in map(json.loads,source):
            if len(row['id']) != 12:
                if (xp_pages or row['id'] in pending) and row['id'] not in sampled and row['id'].startswith('xp'):
                    extended.append(row['id'])
                continue
            if row['id'] in pending or 'collection' in row['sources'] or 'xbox_pc' in row['sources']:
                ids.append(row['id'])
            elif sitemap_batches and row['id'] not in sampled:
                regular.append(row['id'])
    output = directory/'discovery/products.jsonl'
    rows = {}
    if output.exists():
        # Descriptions may contain Unicode line separators inside a JSON string.
        with output.open(encoding='utf8') as lines:
            for row in map(json.loads, lines):
                if row['id'] in rows:
                    raise ValueError('Duplicate saved product')
                rows[row['id']] = row['state']
    todo = [pid for pid in ids if pid not in rows]
    todo.extend([pid for pid in regular if pid not in rows][:50*sitemap_batches])
    deadline = time.monotonic()+1800
    with output.open('a', encoding='utf8') as fp:
        for start in range(0,len(todo),50):
            if 'products' in recovery.stopped or time.monotonic() >= deadline:
                recovery.failures['products/deferred_ids'] += len(todo)-start
                break
            time.sleep(1.5)
            batch = todo[start:start+50]
            results = recovery.get('products',lambda:fetch(batch))
            if results is None:
                recovery.failures['products/failed_ids'] += len(batch)
                continue
            for row in results:
                fp.write(json.dumps(row,ensure_ascii=False,separators=(',',':'))+'\n')
                rows[row['id']] = row['state']
            fp.flush()
            if start%500==0:
                print(len(rows),'processed',flush=True)
        for pid in [key for key in extended if key not in rows][:xp_pages+len(pending)]:
            if 'store_pages' in recovery.stopped or time.monotonic() >= deadline:
                recovery.failures['store_pages/deferred'] += 1
                continue
            time.sleep(2)
            row = recovery.get('store_pages',lambda:extended_product(pid))
            if row is None:
                continue
            fp.write(json.dumps(row,ensure_ascii=False,separators=(',',':'))+'\n')
            fp.flush()
            rows[pid] = row['state']
    counts = dict(Counter(rows.values()))
    print(counts,dict(recovery.failures))
    return counts


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory',type=Path)
    parser.add_argument('--sitemap-batches',type=int,default=0)
    parser.add_argument('--xp-pages',type=int,default=0)
    parser.add_argument('--pilot-plan',type=Path)
    args = parser.parse_args()
    if args.sitemap_batches < 0 or args.xp_pages < 0:
        parser.error('Limits must be nonnegative')
    collect(args.directory,args.sitemap_batches,args.xp_pages,args.pilot_plan)
