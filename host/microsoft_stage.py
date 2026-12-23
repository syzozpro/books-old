"""Build the private, independently searchable Microsoft Store snapshot (Python 3.6+)."""
import argparse
from collections import Counter
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile


def pilot(root, run):
    if not run:
        return
    sys.path.insert(0, str(Path.home() / 'catalog-migration'))
    from catalog_pipeline.artifact_crypto import transform
    secret = json.loads((Path.home() / 'steam-catalog/private.json').read_text())['upload_token']
    plan = (root / run / 'store-plan.json').read_bytes()
    sample = json.loads(plan)['sample']
    if len(sample) != 3000 or len(set(sample)) != len(sample):
        raise ValueError('Invalid sample plan')
    counts = Counter()
    with tempfile.TemporaryDirectory(dir=str(root)) as tmp:
        for slot in range(60):
            encrypted = root / 'verified' / ('ms-sample-%d' % slot) / ('store-%d.enc' % slot)
            context = 'microsoft-size/{}/{}/{}'.format(run, hashlib.sha256(plan).hexdigest(), slot)
            plain = Path(tmp) / 'part.gz'
            transform(str(encrypted), str(plain), secret, context, decrypt=True)
            with gzip.open(str(plain), 'rt', encoding='utf8') as f:
                rows = list(map(json.loads, f))
            if [r['id'] for r in rows] != sample[slot::60]:
                raise ValueError('Sample assignment mismatch')
            for row in rows:
                counts[row['state']] += 1
                yield row
    if dict(counts) != json.loads((root / run / 'store-size.json').read_text())['counts']:
        raise ValueError('Sample outcomes mismatch')


def apply_result(db, row):
    pid, state = row['id'], row['state']
    prior = db.execute('SELECT state FROM candidates WHERE id=?', (pid,)).fetchone()
    if not prior:
        raise ValueError('Product outside inventory')
    known = ('game', 'non_game')
    if prior[0] in known and state not in known:
        return
    if prior[0] in known and prior[0] != state:
        db.execute('DELETE FROM games WHERE id=?', (pid,))
        state = 'conflict'
    if state == 'game':
        r = row['record']
        if (r.get('productId') != pid or not r.get('title', '').strip()
                or r.get('url') != 'https://apps.microsoft.com/detail/' + pid):
            raise ValueError('Product identity mismatch')
        if prior[0] == 'game':
            old = json.loads(db.execute('SELECT data FROM games WHERE id=?', (pid,)).fetchone()[0])
            old.update({k:v for k,v in r.items() if v is not None and v != '' and v != []})
            r = old
        db.execute('INSERT OR REPLACE INTO games VALUES(?,?,?,?,?,?,?)', (
            pid, 'ms:' + pid, r['title'], r.get('developerName') or r.get('publisherName'),
            r.get('categoryId'), r.get('isBundle'), json.dumps(r, ensure_ascii=False, separators=(',', ':'))))
    db.execute('UPDATE candidates SET state=? WHERE id=?', (state, pid))


def merge_assignments(directory, info):
    """Reconcile sealed worker results without starting a search rebuild."""
    source = directory / 'base.sqlite3'
    root = directory.parent.parent
    report = json.loads((directory/'progress.json').read_text())
    if (report['run'] != info['run'] or report['expected'] != info['products']
            or report.get('conclusion') != 'success' or report['missing'] or report['failed']):
        raise ValueError('Incomplete assignment receipts')
    with (root/'stage.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        db = sqlite3.connect((root/'catalog.sqlite3').as_uri()+'?mode=rw', uri=True)
        try:
            db.execute('ATTACH DATABASE ? AS incoming', (source.as_uri()+'?mode=ro',))
            with db:
                db.execute('BEGIN')
                counts = dict(db.execute('SELECT state,count(*) FROM incoming.results GROUP BY state'))
                if (counts != report['counts'] or sum(counts.values()) != info['products']
                        or db.execute('SELECT count(*),sum(count) FROM incoming.receipts').fetchone()
                        != (report['received'], info['products'])):
                    raise ValueError('Inconsistent assignment totals')
                if db.execute('SELECT id FROM incoming.results EXCEPT SELECT id FROM candidates LIMIT 1').fetchone():
                    raise ValueError('Missing discovery inventory')
                db.execute('CREATE TABLE IF NOT EXISTS staged_runs(run INTEGER PRIMARY KEY)')
                if not db.execute('SELECT 1 FROM staged_runs WHERE run=?',(info['run'],)).fetchone():
                    db.execute("""UPDATE candidates SET state=r.state FROM incoming.results r
                        WHERE candidates.id=r.id AND r.state!='game'
                        AND candidates.state NOT IN ('game','non_game','http_403','http_410')""")
                    for pid,data in db.execute("""SELECT id,data FROM incoming.results
                            WHERE state='game' AND id NOT IN (SELECT id FROM games)"""):
                        apply_result(db,dict(id=pid,state='game',record=json.loads(data)))
                    db.execute('INSERT INTO staged_runs VALUES(?)',(info['run'],))
                states = dict(db.execute('SELECT state,count(*) FROM candidates GROUP BY state'))
                if db.execute('SELECT count(*) FROM games').fetchone()[0]!=states.get('game',0):
                    raise ValueError('Inconsistent game count')
                if db.execute('PRAGMA main.quick_check').fetchone()!=('ok',):
                    raise ValueError('Private snapshot failed integrity check')
            return states
        finally:
            db.close()


def build(db, root, sample, previous=False):
    db.executescript("""
      CREATE TABLE candidates(id TEXT PRIMARY KEY, sitemap INTEGER, collection INTEGER,
                              xbox_pc INTEGER, state TEXT DEFAULT 'pending') WITHOUT ROWID;
      CREATE TABLE games(id TEXT PRIMARY KEY, game_key TEXT UNIQUE, title TEXT, developer TEXT,
                         category TEXT, bundle INTEGER, data TEXT);
      CREATE VIEW search_content AS
        SELECT rowid AS docid,title,developer,json_extract(data,'$.description') AS description FROM games;
      CREATE VIRTUAL TABLE search USING fts5(title, developer, description,
        content='search_content', content_rowid='docid', tokenize='unicode61');
    """)
    with gzip.open(str(root / 'inventory.jsonl.gz'), 'rt', encoding='utf8') as f:
        for item in map(json.loads, f):
            pid, sources = item['id'], set(item['sources'])
            if (not re.fullmatch('[a-z0-9]{12,14}', pid) or not sources
                    or sources - {'sitemap', 'collection', 'xbox_pc'}):
                raise ValueError('Bad inventory entry')
            db.execute('INSERT INTO candidates(id,sitemap,collection,xbox_pc) VALUES(?,?,?,?)',
                       (pid, 'sitemap' in sources, 'collection' in sources, 'xbox_pc' in sources))
    report = json.loads((root / 'inventory.json').read_text())
    totals = db.execute('SELECT count(*), sum(sitemap), sum(collection), sum(xbox_pc) FROM candidates').fetchone()
    if not totals[0] or totals != tuple(report[k] for k in ('unique','sitemap','collection_ids','pc_ids')):
        raise ValueError('Inventory totals mismatch')
    if previous:
        db.execute("""INSERT INTO candidates SELECT * FROM previous.candidates WHERE 1
            ON CONFLICT(id) DO UPDATE SET sitemap=max(sitemap,excluded.sitemap),
            collection=max(collection,excluded.collection),xbox_pc=max(xbox_pc,excluded.xbox_pc),
            state=excluded.state""")
        db.execute('INSERT INTO games SELECT * FROM previous.games')
    for row in sample:
        apply_result(db, row)
    seen = set()
    rejected = 0
    with gzip.open(str(root / 'products.jsonl.gz'), 'rt', encoding='utf8') as f:
        for row in map(json.loads, f):
            if row['id'] in seen or row['state'] not in ('game','non_game','unknown','unreturned'):
                raise ValueError('Invalid batch result')
            seen.add(row['id'])
            if previous:
                old = db.execute('SELECT state FROM candidates WHERE id=?',(row['id'],)).fetchone()
                if old and old[0] in ('game','non_game') and row['state'] in ('game','non_game') and old[0]!=row['state']:
                    rejected += 1
                    continue
            if row['state']=='game':
                record = row.get('record')
                if (not isinstance(record,dict) or not isinstance(record.get('title'),str)
                        or not record['title'].strip() or any(not isinstance(record.get(k),str)
                        for k in ('description','categoryId','developerName','publisherName','releaseDateUtc')
                        if record.get(k) is not None) or record.get('isBundle') not in (None,True,False)):
                    rejected += 1
                    continue
            apply_result(db, row)
    db.execute("INSERT INTO search(search) VALUES('rebuild')")
    db.execute("INSERT INTO search(search) VALUES('optimize')")
    db.execute("INSERT INTO search(search) VALUES('integrity-check')")
    for table, field in [('candidates','state'), ('games','title'), ('games','developer'), ('games','category')]:
        db.execute('CREATE INDEX by_{0} ON {1}({0} COLLATE NOCASE)'.format(field, table))
    stats = dict(db.execute('SELECT state,count(*) FROM candidates GROUP BY state'))
    games, extra, bundles, unknown = db.execute("""
      SELECT count(*),sum(1-sitemap),sum(bundle=1),sum(bundle IS NULL)
      FROM games JOIN candidates USING(id)
    """).fetchone()
    if (not games or games != stats.get('game') or db.execute('PRAGMA integrity_check').fetchone() != ('ok',)):
        raise ValueError('Invalid staged index')
    db.commit()
    return dict(states=stats, games=games, extra=extra, bundles=bundles, unknown_bundle=unknown,
                rejected=rejected, candidates=sum(stats.values()))


def publish(root, run, merge=False):
    os.umask(0o077)
    target = root.parent / 'catalog.sqlite3'
    with (root.parent / 'stage.lock').open('a') as lock, tempfile.TemporaryDirectory(dir=str(root)) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        path = Path(tmp) / 'catalog.sqlite3'
        db = sqlite3.connect(str(path))
        try:
            if target.exists():
                db.execute('ATTACH DATABASE ? AS previous', (str(target),))
            stats = build(db, root, pilot(root, run), merge and target.exists())
            if target.exists():
                for table in ['games', 'candidates']:
                    if db.execute('SELECT id FROM previous.{0} EXCEPT SELECT id FROM main.{0} LIMIT 1'.format(table)).fetchone():
                        raise ValueError('Incomplete replacement for ' + table)
        finally:
            db.close()
        stats['bytes'] = path.stat().st_size
        path.replace(target)
        print(json.dumps(stats, sort_keys=True))
        return stats


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('directory', type=Path)
    parser.add_argument('--pilot-run', type=int)
    args = parser.parse_args()
    publish(args.directory.resolve(), str(args.pilot_run) if args.pilot_run else None, merge=True)
