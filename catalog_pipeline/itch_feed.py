"""Batch discovery from itch.io's documented public games RSS feed."""
from collections import Counter
from email.utils import parsedate_to_datetime
import gzip
import json
import os
from pathlib import Path
import time
from xml.etree import ElementTree as ET

from bs4 import BeautifulSoup
import requests

from .itch import PROJECT, get, cooldown, encode


def entries(raw):
    root = ET.fromstring(raw)
    if root.tag != 'rss':
        raise ValueError('Expected RSS')
    for item in root.findall('channel/item'):
        url = (item.findtext('link') or '').rstrip('/')
        title = (item.findtext('plainTitle') or item.findtext('title') or '').strip()
        if not PROJECT.fullmatch(url) or not title:
            yield None
            continue
        summary = BeautifulSoup(item.findtext('description') or '', 'html.parser').get_text(' ', strip=True)
        record = dict(platform='itch', url=url, title=title, creator_slug=url.split('//')[1].split('.')[0],
                      summary=summary or None, cover=item.findtext('imageurl'),
                      price_display=item.findtext('price'), currency=item.findtext('currency'),
                      platforms=[p.tag for p in item.findall('platforms/*') if p.text == 'yes'])
        for field, name in [('pubDate', 'published'), ('createDate', 'created'), ('updateDate', 'updated')]:
            value = item.findtext(field)
            if value:
                try:
                    record[name] = parsedate_to_datetime(value).isoformat()
                except (TypeError, ValueError, OverflowError):
                    pass
        yield record


def collect(pages, directory=Path('plan')):
    if not 1 <= pages <= 200:
        raise ValueError('Select 1–200 newest pages')
    stats = Counter(requests=0, rate_limits=0, retries=0, entries=0, pages=0)
    found = {}
    reason = 'complete'
    for page in range(1, pages + 1):
        url = 'https://itch.io/games/newest.xml' + (f'?page={page}' if page > 1 else '')
        if page > 1:
            time.sleep(5)
        rows = []
        for attempt in range(4):
            stats['requests'] += 1
            try:
                raw = get(url, 4_000_000, timeout=45)
                rows = list(entries(raw))
                stats['feed_bytes'] += len(raw)
                break
            except (requests.RequestException, ET.ParseError, ValueError) as exc:
                response = getattr(exc, 'response', None)
                code = getattr(response, 'status_code', None)
                delay = 10 * (attempt + 1)
                if code == 429:
                    stats['rate_limits'] += 1
                    delay = cooldown(response, attempt)
                if attempt == 3 or delay > 600 or (code and code < 500 and code != 429):
                    reason = f'HTTP {code}' if code else type(exc).__name__
                    break
                stats['retries'] += 1
                print(f'Page {page} · {code or type(exc).__name__} · wait {delay:.1f}s', flush=True)
                time.sleep(delay)
        if not rows:
            if reason == 'complete':
                reason = 'empty page'
            break
        before = len(found)
        for record in rows:
            stats['entries'] += 1
            if record is None:
                stats['invalid'] += 1
                continue
            key = record['url']
            if key in found:
                stats['overlap'] += 1
                if found[key].get('updated', '') >= record.get('updated', ''):
                    continue
            found[key] = record
        if len(found) == before:
            reason = 'no new URLs'
            break
        stats['pages'] += 1
        print(f'RSS {page}/{pages} · {len(found)} distinct URLs', flush=True)
    directory.mkdir(exist_ok=True)
    info = dict(stats, source='newest RSS', slots=1, pages_requested=pages, status=reason,
                unique_urls=len(found), selected=len(found))
    (directory / 'info.json').write_text(json.dumps(info))
    with gzip.open(directory / '0.gz', 'wt') as plan, gzip.open('0.jsonl.gz', 'wb') as rows:
        for url, record in found.items():
            plan.write(url + '\n')
            rows.write(encode({'source': url, 'state': 'game', 'record': record}))
    return info


if __name__ == '__main__':
    print(json.dumps(collect(int(os.environ['PAGES']))))
