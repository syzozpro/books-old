"""Measure catalog storage using only the records verified by this run."""
from collections import Counter
from contextlib import closing
import gzip
import json
import os
from pathlib import Path
import sqlite3
import sys

from .artifact_crypto import transform
from .itch import encode


def envelope(label, decrypt=False):
    path = Path(f'{label}.jsonl.gz')
    wrapped = Path(f'{label}.enc')
    context = f"itch/{os.environ['GITHUB_RUN_ID']}/{label}"
    source, target = (wrapped, path) if decrypt else (path, wrapped)
    transform(source, target, os.environ['ARTIFACT_KEY'], context, decrypt=decrypt)


def measure(plan=Path('plan'), encrypted=True):
    with closing(sqlite3.connect('itch.sqlite')) as db:
        return build(db, plan, encrypted)


def build(db, plan, encrypted):
    info = json.loads((plan / 'info.json').read_text())
    counts = Counter()
    coverage = Counter()
    db.executescript("""
        CREATE TABLE games(id INTEGER PRIMARY KEY, body BLOB NOT NULL);
        CREATE VIRTUAL TABLE search USING fts5(title, developer, tags, description,
                                              content='', detail=column);
    """)
    raw = 0
    with gzip.open('games.jsonl.gz', 'wb', compresslevel=6) as games:
        for slot in range(info['slots']):
            if encrypted:
                envelope(slot, decrypt=True)
            with gzip.open(plan / f'{slot}.gz', 'rt') as urls, gzip.open(f'{slot}.jsonl.gz') as rows:
                for source, line in zip(urls, rows, strict=True):
                    row = json.loads(line)
                    if row['source'] != source.strip():
                        raise ValueError('Result does not match plan')
                    counts[row['state']] += 1
                    if row['state'] != 'game':
                        continue
                    r = row['record']
                    data = encode(r)
                    # RSS entries are already deduplicated by canonical URL.
                    # A generated SQLite rowid stays local and never becomes an itch ID.
                    game_id = None if info.get('source') == 'newest RSS' else r['id']
                    cursor = db.execute('INSERT OR IGNORE INTO games VALUES(?,?)', (game_id, data))
                    if not cursor.rowcount:
                        continue
                    db.execute('INSERT INTO search(rowid,title,developer,tags,description) VALUES(?,?,?,?,?)',
                               (cursor.lastrowid, r['title'], r.get('developer') or r.get('creator_slug'),
                                ' '.join(r.get('tags', [])), r.get('description') or r.get('summary')))
                    games.write(data)
                    coverage.update(k for k, value in r.items() if value is not None and value != [])
                    raw += len(data)
    if sum(counts.values()) != info['selected']:
        raise ValueError('Incomplete result count')
    db.execute("INSERT INTO search(search) VALUES('optimize')")
    db.commit()
    db.execute('VACUUM')
    n = db.execute('SELECT count(*) FROM games').fetchone()[0]
    db.execute("INSERT INTO search(search) VALUES('integrity-check')")
    db.commit()
    if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
        raise ValueError('SQLite integrity check failed')
    space = dict(db.execute('SELECT name,sum(pgsize) FROM dbstat GROUP BY name'))
    sizes = dict(jsonl=raw, gzip=Path('games.jsonl.gz').stat().st_size,
                 sqlite_rows=space['games'], fts5=sum(v for k,v in space.items() if k.startswith('search_')),
                 sqlite_total=Path('itch.sqlite').stat().st_size)
    report = dict(plan=info, outcomes=dict(counts), games=n, duplicates=counts['game']-n,
                  coverage=dict(coverage), bytes=sizes)
    Path('report.json').write_text(json.dumps(report, indent=2) + '\n')
    return report


def publish(report):
    print(json.dumps(report, indent=2))
    info = report['plan']
    counts = report['outcomes']
    n = report['games']
    classified = counts.get('game', 0) + counts.get('non_game', 0)
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a') as out:
        print('## itch.io catalog measurement', file=out)
        if 'source' in info:
            print(f"Newest RSS · {info['pages']}/{info['pages_requested']} pages · "
                  f"{info['requests']} requests · {info['rate_limits']} rate limits · {n:,} unique URLs\n", file=out)
            print('Listing summaries only. No numeric game IDs or full game descriptions.\n', file=out)
        else:
            print(f"{info['sitemaps']} sitemaps · {info['unique_urls']:,} unique URLs · "
                  f"{info['selected']:,} selected · {classified:,} classified · {n:,} unique games\n", file=out)
        print('| Format | Bytes measured | Bytes per game | GiB per million games |',
              '|---|---:|---:|---:|', sep='\n', file=out)
        if n:
            for k, v in report['bytes'].items():
                print(f'| {k} | {v:,} | {v/n:,.1f} | {v/n*1e6/2**30:.3f} |', file=out)
        print('\nSQLite total includes rows and FTS5. Formats are alternatives. '
              'Excludes images, similarity pairs and production indexes.\n', file=out)
        for k, v in sorted(counts.items()):
            print(f'- {k} · {v:,}', file=out)
    if n:
        envelope('games')
    if not n or classified < info['selected'] * .8 or info.get('status','complete') != 'complete':
        raise SystemExit('Insufficient project coverage. Inspect report.json before scaling.')


if __name__ == '__main__':
    if sys.argv[1] == 'seal':
        envelope(int(os.environ['SLOT']))
    elif sys.argv[1] == 'restore':
        slot = int(os.environ['SLOT'])
        transform(f'{slot}.enc', 'previous.gz', os.environ['ARTIFACT_KEY'],
                  f"itch/{int(os.environ['PREVIOUS_RUN'])}/{slot}", decrypt=True)
    elif sys.argv[1] == 'report':
        publish(measure())
    elif sys.argv[1] == 'feed':
        publish(measure(encrypted=False))
    else:
        raise SystemExit('Expected seal, restore, report or feed')
