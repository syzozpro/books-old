"""Stage a bounded catalog slice. Only the owner host can authorize an import."""
from collections import Counter
import gzip
import json
import os
from pathlib import Path
import re
import sys
import time
from xml.etree import ElementTree

from bs4 import BeautifulSoup
import requests

from .artifact_crypto import transform
from .itch import PROJECT, MAP, ROOT, Collector, encode, sitemap
from .itch_feed import entries

SLOTS = 60


def plan(page, offset, refresh):
    if page < 1 or offset < 0 or not isinstance(refresh, list) or len(refresh) > SLOTS:
        raise ValueError('Bad cursor or refresh list')
    if any(not isinstance(u, str) or len(u)>1024 or not PROJECT.fullmatch(u) for u in refresh):
        raise ValueError('Invalid project URL')
    result = dict(cursor=[page, offset], next_cursor=[page, offset], urls=[], refresh=refresh)
    try:
        maps = sorted({u for u in sitemap(ROOT)[0] if MAP.fullmatch(u)},
                      key=lambda u: int((re.search(r'_(\d+)\.xml', u) or [None,1])[1]))
        if not maps:
            raise ValueError('Missing project maps')
        if page > len(maps):
            page, offset = 1, 0
        urls = sitemap(maps[page-1])[0]
        stop = min(offset + SLOTS, len(urls))
        result['urls'] = [u.rstrip('/') for u in urls[offset:stop] if len(u)<=1024 and PROJECT.fullmatch(u)]
        result['next_cursor'] = [page, stop] if stop < len(urls) else [page % len(maps) + 1, 0]
    except (RuntimeError, ValueError):
        print('Sitemap unavailable. Retaining cursor and continuing listing collection.')
    return result


def listing_cards(html):
    doc = BeautifulSoup(html, 'html.parser', from_encoding='utf-8')
    for card in doc.select('.game_cell[data-game_id]'):
        def text(selector):
            el = card.select_one(selector)
            return el.get_text(' ', strip=True) if el else None
        link = card.select_one('.game_title a[href]')
        url = link['href'].rstrip('/') if link else ''
        title = text('.game_title a')
        creator = text('.game_author a')
        identity = card['data-game_id']
        if not (title and creator and len(url)<=1024 and PROJECT.fullmatch(url)
                and re.fullmatch(r'[1-9][0-9]{0,9}', identity) and int(identity)<=4294967295):
            continue
        image = card.select_one('.game_thumb img')
        genre = text('.game_genre')
        platforms = [p['title'] for p in card.select('.game_platform [title]')]
        if card.select_one('.game_platform .web_flag'):
            platforms.append('HTML5')
        yield dict(platform='itch', profile='listing', id=int(identity), url=url,
                   title=title, developer=creator, authors=[creator], genres=[genre] if genre else [],
                   platforms=platforms, summary=text('.game_text'),
                   cover=(image.get('data-lazy_src') or image.get('src')) if image else None,
                   price_display=text('.game_price'))


def collect(p, slot, client):
    # Two complementary lists. Shift the older pages on each subsequent pass.
    mode = 'newest' if slot < 40 else 'popular'
    width = 40 if mode == 'newest' else 20
    start = slot if mode == 'newest' else slot - 40
    number = 1 + start if start < 4 else 5 + (start - 4 + (p['cursor'][1] // SLOTS) * (width-4)) % 196
    route = 'https://itch.io/games' + ('/newest' if mode == 'newest' else '')
    suffix = '' if number == 1 else f'?page={number}'
    counts = Counter()
    retry, records = [], []
    # Spend the bounded request window on actual descriptions and media first.
    # Keep the same pacing and shared per-worker cooldown for the optional feeds.
    for url in dict.fromkeys(p['refresh'][slot::SLOTS] + p['urls'][slot::SLOTS]):
        state, row = client.fetch(url)
        counts[state] += 1
        if state == 'game':
            if len(row['url'])<=1024 and 0<row['id']<=4294967295:
                records.append(row)
            else:
                counts['invalid_project'] += 1
        elif state not in ('non_game', 'http_404', 'http_410'):
            retry.append(url)
    try:
        raw = client.page(route + suffix)
        cards = list(listing_cards(raw)) if raw else []
    except (requests.RequestException, ValueError):
        cards = []
    counts['listings'] = len(cards)
    counts['pages_missing'] = int(not cards)
    if cards:
        try:
            raw = client.page(route + '.xml' + suffix)
            rss = {r['url']: r for r in entries(raw) if r} if raw else {}
        except (requests.RequestException, ElementTree.ParseError, ValueError):
            rss = {}
        for card in cards:
            # Moving rankings can return different pages. Never join by position.
            extra = rss.get(card['url'])
            if extra:
                counts['matched_rss'] += 1
                for k in ('published','updated','created','currency','price_display','summary'):
                    if extra.get(k):
                        card[k] = extra[k]
            records.append(card)
    counts['rate_limits'] = client.throttles
    return dict(slot=slot, counts=dict(counts), retry=retry, records=records)


def merge(p, shards):
    records = {}
    counts = Counter()
    retry = set()
    if len(shards) != SLOTS:
        raise ValueError('Missing shards')
    for slot, shard in enumerate(shards):
        if shard['slot'] != slot:
            raise ValueError('Shard mismatch')
        counts.update(shard['counts'])
        retry.update(shard['retry'])
        for row in shard['records']:
            old = records.get(row['id'])
            if old:
                detailed = 'profile' not in row or 'profile' not in old
                if old.get('profile') != 'listing':
                    row, old = old, row
                row = {**old, **{k:v for k,v in row.items() if v is not None and v != []}}
                if detailed:
                    row.pop('profile', None)
            records[row['id']] = row
    return dict(cursor=p['cursor'], next_cursor=p['next_cursor'], counts=dict(counts),
                refreshed=p['refresh'], retry=sorted(retry), records=list(records.values()))


def wrap(label, value=None):
    name = f'{label}.gz'
    ctx = f"itch-cycle/{os.environ['CYCLE']}/{os.environ['TICKET']}/{os.environ['GITHUB_RUN_ID']}/{label}"
    secret = os.environ['STEAM_SYNC_TOKEN']
    if value is None:
        transform(label+'.enc',name,secret,ctx,decrypt=True)
        return json.loads(gzip.open(name).read())
    with gzip.open(name,'wb') as f:
        f.write(encode(value))
    transform(name,label+'.enc',secret,ctx)


def main(action):
    cycle = int(os.environ['CYCLE'])
    if cycle < 0 or not re.fullmatch('[0-9a-f]{16}',os.environ['TICKET']):
        raise ValueError('Invalid identity')
    if action == 'plan':
        p = plan(int(os.environ['MAP_NUMBER']),int(os.environ['OFFSET']),json.loads(os.environ['REFRESH']))
        Path('plan.json').write_bytes(encode(p))
        with open(os.environ['GITHUB_OUTPUT'],'a') as out:
            print('slots='+json.dumps(list(range(SLOTS))),file=out)
    elif action == 'collect':
        slot = int(os.environ['SLOT'])
        client = Collector(SLOTS)
        client.deadline = time.monotonic() + 300
        shard = collect(json.loads(Path('plan.json').read_text()), slot, client)
        print(shard['counts'])
        Path('shard.json').write_bytes(encode(shard))
    elif action == 'seal':
        wrap('slot-'+str(int(os.environ['SLOT'])), json.loads(Path('shard.json').read_text()))
    elif action == 'finish':
        payload = merge(json.loads(Path('plan.json').read_text()),[wrap('slot-'+str(i)) for i in range(SLOTS)])
        payload.update(cycle=cycle, ticket=os.environ['TICKET'], run=os.environ['GITHUB_RUN_ID'])
        print('games',len(payload['records']),payload['counts'])
        if not payload['records']:
            raise RuntimeError('Empty collection')
        wrap('catalog',payload)
    else:
        raise ValueError('Invalid action')


if __name__ == '__main__':
    main(sys.argv[1])
