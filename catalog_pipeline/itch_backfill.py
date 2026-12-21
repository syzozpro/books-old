"""Standalone, resumable itch.io backfill. No production credentials or scheduler."""
import argparse
import fcntl
from collections import Counter
from contextlib import closing
import gzip
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from xml.etree import ElementTree as ET

from .itch import Collector, MAP, PROJECT, ROOT, cooldown, encode, get, requests


def connect(path):
    db = sqlite3.connect(path)
    db.execute('PRAGMA cache_size=-131072')
    db.executescript("""
    CREATE TABLE IF NOT EXISTS sources(name TEXT PRIMARY KEY, digest TEXT, rows INTEGER);
    CREATE TABLE IF NOT EXISTS projects(
      seq INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE,
      priority INTEGER NOT NULL DEFAULT 0, due INTEGER NOT NULL DEFAULT 0,
      state TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS work ON projects(due,priority DESC,seq) WHERE due>=0;
    CREATE INDEX IF NOT EXISTS retries ON projects(due,seq) WHERE due>0;
    CREATE TABLE IF NOT EXISTS candidates(
      id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, data BLOB NOT NULL);
    CREATE TABLE IF NOT EXISTS games(
      id INTEGER PRIMARY KEY, data BLOB NOT NULL, checked INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS pacing(id INTEGER PRIMARY KEY, resume REAL NOT NULL);
    INSERT OR IGNORE INTO pacing VALUES(1,0);
    """)
    return db


def cached(path, url, limit):
    if path.exists():
        with gzip.open(path) as f:
            raw = f.read(limit+1)
        if len(raw)>limit:
            raise ValueError('Oversized cache file')
        return raw
    time.sleep(3)
    raw = get(url,limit,timeout=45)
    tmp = path.with_suffix('.tmp')
    tmp.write_bytes(gzip.compress(raw,5))
    tmp.replace(path)
    return raw


def snapshot(directory):
    """Use a separate directory for each crawl. Finish interrupted downloads in place."""
    directory.mkdir(exist_ok=True, parents=True)
    root = ET.fromstring(cached(directory/'root.xml.gz', ROOT, 4_000_000))
    urls = sorted({v for item in root if MAP.fullmatch(v:=item.findtext('{*}loc') or '')})
    if not urls:
        raise ValueError('Empty project sitemap index')
    for url in urls:
        cached(directory/(url.split('/')[-1]+'.gz'), url, 55_000_000)
    return urls


def seed(db, directory):
    counts = Counter()
    for url in snapshot(directory):
        path = directory/(url.split('/')[-1]+'.gz')
        data = cached(path,url,55_000_000)
        digest = hashlib.sha256(data).hexdigest()
        if db.execute('SELECT 1 FROM sources WHERE name=? AND digest=?',(path.name,digest)).fetchone():
            counts['unchanged_maps'] += 1
            continue
        root = ET.fromstring(data)
        if root.tag.split('}')[-1]!='urlset' or not len(root):
            raise ValueError('Invalid project map')
        rows = []
        for item in root:
            value = item.findtext('{*}loc')
            if not value:
                raise ValueError('Incomplete sitemap')
            if len(value)<=1024 and PROJECT.fullmatch(value):
                rows.append((value.rstrip('/'),))
            else:
                counts['invalid'] += 1
        with db:
            counts['new'] += db.executemany(
                'INSERT OR IGNORE INTO projects(url) VALUES(?)',rows).rowcount
            db.execute('INSERT OR REPLACE INTO sources VALUES(?,?,?)',(path.name,digest,len(root)))
        counts['entries'] += len(root)
    if counts['new']:
        with db:
            db.execute('''UPDATE projects SET priority=1 WHERE priority=0 AND due>=0
                          AND url IN (SELECT url FROM candidates)''')
    return dict(counts)


def jam(db, raw):
    """Jam participation is a hint. Never treat it as game classification or a release."""
    entries = json.loads(raw)['jam_games']
    if not isinstance(entries,list) or not entries:
        raise ValueError('No jam entries')
    counts = Counter(entries=len(entries))
    with db:
        for entry in entries:
            g = entry.get('game') if isinstance(entry,dict) else None
            if not isinstance(g,dict):
                counts['invalid'] += 1
                continue
            key, url, title = (g.get(k) for k in ('id','url','title'))
            if (type(key) is not int or not 0<key<=4294967295 or not isinstance(url,str)
                    or len(url)>1024 or not PROJECT.fullmatch(url)
                    or not isinstance(title,str) or not title.strip()):
                counts['invalid'] += 1
                continue
            url = url.rstrip('/')
            hint = dict(id=key,url=url,title=title,summary=g.get('short_text'),cover=g.get('cover'))
            added = db.execute('INSERT OR IGNORE INTO candidates VALUES(?,?,?)',
                               (key,url,encode(hint))).rowcount
            counts['new' if added else 'duplicate'] += 1
            if added:
                counts['prioritized'] += db.execute(
                    'UPDATE projects SET priority=1 WHERE url=? AND due>=0 AND priority=0',(url,)).rowcount
    return dict(counts)


def retrieve_jam(db,directory,slug):
    if not re.fullmatch('[a-zA-Z0-9_-]{1,180}',slug):
        raise ValueError('Invalid jam slug')
    directory.mkdir(exist_ok=True,parents=True)
    raw = cached(directory/(slug+'.html.gz'),f'https://itch.io/jam/{slug}/entries',4_000_000)
    match = re.search(rb'"entries_url"\s*:\s*"/jam/([0-9]+)/entries\.json"', raw.replace(b'\\/',b'/'))
    if not match:
        raise ValueError('No public entries feed on this page')
    number = match[1].decode()
    return jam(db,cached(directory/(number+'.json.gz'),f'https://itch.io/jam/{number}/entries.json',32_000_000))


class Paced(Collector):
    """A single lane for the entire queue. Persist a throttle even across process exit."""
    def __init__(self,db):
        super().__init__(1)
        self.db=db
        self.resume=db.execute('SELECT resume FROM pacing WHERE id=1').fetchone()[0]

    def page(self,url):
        if self.stopped.is_set():
            return None
        time.sleep(max(0,self.resume-time.time()))
        self.resume=time.time()+1
        try:
            return get(url,6_000_000)
        except requests.HTTPError as error:
            if error.response.status_code in (403,429):
                self.stopped.set()
                self.resume=time.time()+max(600,cooldown(error.response,0))
            raise
        finally:
            with self.db:
                self.db.execute('UPDATE pacing SET resume=? WHERE id=1',(self.resume,))


def collect(db, limit, client=None):
    if not 1<=limit<=10000:
        raise ValueError('Expected a finite batch of 1–10000 projects')
    client=client or Paced(db)
    result=Counter()
    if client.resume>time.time()+2:
        return {'paused_until':client.resume}
    # Reserve at least 80% of a large batch for unseen projects when available.
    retry=db.execute('''SELECT seq,url,attempts FROM projects WHERE due>0 AND due<=?
                        ORDER BY due,seq LIMIT ?''',(int(time.time()),limit)).fetchall()
    fresh=db.execute('''SELECT seq,url,attempts FROM projects WHERE due>=0 AND due=0
                        ORDER BY due,priority DESC,seq LIMIT ?''',(limit,)).fetchall()
    n=max(limit-len(fresh),min(len(retry),max(1,limit//5)))
    todo=retry[:n]+fresh[:limit-n]
    for seq,url,attempts in todo:
        state,record=client.fetch(url)
        now=int(time.time())
        if state=='game' and (not 0<record['id']<=4294967295 or len(record['url'])>1024):
            state='invalid_identity'
        # Failed reads remain eligible. Put delayed retries ahead of new work once due.
        due=-1 if state in ('game','non_game') else now+min(86400,600*2**min(attempts,8))
        with db:
            if state=='game':
                db.execute('INSERT OR REPLACE INTO games VALUES(?,?,?)',
                           (record['id'],gzip.compress(encode(record),3),now))
            db.execute('UPDATE projects SET state=?,due=?,attempts=attempts+1 WHERE seq=?',
                       (state,due,seq))
        result[state]+=1
        if client.stopped.is_set():
            break
    return dict(result)


def export(db,path,after,limit):
    """Only send confirmed pages to staging. A numeric ID is unique across aliases."""
    if not 1<=limit<=5000 or after<0:
        raise ValueError('Invalid page')
    last=after
    size=count=0
    with path.open('xb') as output, gzip.GzipFile(fileobj=output,mode='wb') as data:
        for key,packed in db.execute('SELECT id,data FROM games WHERE id>? ORDER BY id LIMIT ?',(after,limit)):
            raw=gzip.decompress(packed)
            if size+len(raw)>40*1024**2:
                break
            data.write(raw)
            last=key
            size+=len(raw)
            count+=1
    return dict(games=count,last=last,bytes=size)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('db',type=Path)
    modes=p.add_subparsers(dest='action',required=True)
    modes.add_parser('status')
    modes.add_parser('seed').add_argument('directory',type=Path)
    j=modes.add_parser('jam')
    j.add_argument('directory',type=Path)
    j.add_argument('slug')
    modes.add_parser('check').add_argument('limit',type=int)
    e=modes.add_parser('export')
    e.add_argument('path',type=Path)
    e.add_argument('--after',type=int,default=0)
    e.add_argument('--limit',type=int,default=2000)
    args=p.parse_args()
    with args.db.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        run(args)


def run(args):
    with closing(connect(args.db)) as db:
        if args.action=='seed':
            print(seed(db,args.directory))
        elif args.action=='jam':
            print(retrieve_jam(db,args.directory,args.slug))
        elif args.action=='check':
            print(collect(db,args.limit))
        elif args.action=='export':
            print(export(db,args.path,args.after,args.limit))
        else:
            print(dict(db.execute('SELECT state,count(*) FROM projects GROUP BY state')))
            print('Candidates',db.execute('SELECT COUNT(*) FROM candidates').fetchone()[0],
                  'confirmed games',db.execute('SELECT COUNT(*) FROM games').fetchone()[0])


if __name__=='__main__':
    main()
