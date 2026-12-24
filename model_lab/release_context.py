"""Current dates are for display only, never backfilled into past training inputs."""
import gzip,sqlite3,sys,json
from datetime import date,timezone,datetime
from pathlib import Path
from collections import Counter
def build(root,out):
    snapshot=json.loads((out/'evaluation.json').read_text())['snapshot']
    day=(date.fromisoformat(snapshot)-date(1970,1,1)).days
    db=sqlite3.connect(f'file:{out}/discovery.db?mode=rw',uri=True)
    counts=Counter()
    def rows():
        for line in gzip.open(root/'games.gz','rt'):
            a=line.rstrip('\n').split('\t')
            if a[0]=='#complete':return
            if a[13]=='removed':continue
            ts=int(a[4]) if a[4] and int(a[4])>0 else None
            delta=ts//86400-day if ts else None
            status=a[5]
            counts[(a[1],status,'missing' if ts is None else 'future' if delta>0 else 'today' if delta==0 else 'past')]+=1
            yield int(a[0]),a[1],status,ts,delta
    with db:
        db.execute('BEGIN')
        db.execute('DROP TABLE IF EXISTS timing')
        db.execute('CREATE TABLE timing(id INTEGER PRIMARY KEY,platform TEXT, status TEXT, catalog_ts INTEGER, days_from_snapshot INTEGER)')
        db.executemany('INSERT INTO timing VALUES (?,?,?,?,?)',rows())
    print(counts)
    db.close()
    (out/'dates.json').write_text(json.dumps([dict(platform=k[0],status=k[1],date=k[2],count=v) for k,v in sorted(counts.items())],indent=2))
if __name__=='__main__':build(*map(Path,sys.argv[1:]))
