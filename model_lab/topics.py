"""Private catalog vocabulary, never uploaded. Keep indexes usable with standard sqlite3."""
import gzip,sys,json,sqlite3,re
import numpy as np
from collections import Counter
from pathlib import Path
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS

def tokens(title,tags,category):
    words=re.findall(r'[^\W_]+',title.casefold())
    groups=set()
    for n in range(1,min(3,len(words))+1):
        for i in range(len(words)-n+1):
            terms=words[i:i+n]
            if terms[0] in ENGLISH_STOP_WORDS or terms[-1] in ENGLISH_STOP_WORDS:continue
            phrase=' '.join(terms)
            if len(phrase)>=3 and not phrase.isnumeric():groups.add(phrase)
    groups.update(v.strip().casefold() for v in tags if v.strip())
    if category:groups.add(category.casefold().removeprefix('game_').replace('_',' '))
    return sorted(g for g in groups if g and len(g)<64)
def records(root):
    with gzip.open(root/'games.gz','rt') as f:
        for k,line in enumerate(f):
            r=line.rstrip('\n').split('\t')
            if r[0]=='#complete':
                if k!=int(r[1]) or f.read(1):raise ValueError('Corrupt snapshot')
                return
            tags=json.loads(r[3]) if r[3].startswith('[') else []
            yield int(r[0]),r[14],r[15],r[16] or r[14],r[13],tokens(r[15],tags,r[2])
    raise ValueError('Incomplete snapshot')
if __name__=='__main__':
    root,out=map(Path,sys.argv[1:])
    tasks=['wishlist','reviews','installs']
    ids={t:np.load(root/(t+'.ids.npy')) for t in tasks}
    interesting=set(np.concatenate(list(ids.values())).tolist())
    counts=Counter()
    for gid,_,_,_,_,tags in records(root):
        if gid in interesting:counts.update(tags)
    vocab={g:i for i,g in enumerate(sorted(g for g,n in counts.items() if n>=4))}
    del counts
    db=sqlite3.connect(out/'discovery.tmp')
    db.executescript("""
      PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
      CREATE TABLE game(id INTEGER PRIMARY KEY,package TEXT,title TEXT,studio INTEGER,available INTEGER,topics TEXT);
      CREATE TABLE topic(id INTEGER PRIMARY KEY,label TEXT);
    """)
    db.executemany('INSERT INTO topic VALUES (?,?)',((i,g) for g,i in vocab.items()))
    dev={}; mapped={}
    def fill():
        for gid,pkg,title,studio,status,tags in records(root):
            keys=sorted(vocab[t] for t in tags if t in vocab)
            code=dev.setdefault(studio,len(dev))
            if gid in interesting:mapped[gid]=(code,keys)
            if status!='removed':yield gid,pkg,title,code,status=='live',json.dumps(keys)
    db.executemany('INSERT INTO game VALUES(?,?,?,?,?,?)',fill())
    db.execute('CREATE INDEX package_index ON game(package)')
    db.commit();db.close()
    (out/'discovery.tmp').replace(out/'discovery.db')
    for t,keys in ids.items():
        publishers=np.zeros(len(keys),np.int32)
        ti=[];gi=[]
        for i,key in enumerate(keys):
            publishers[i],gs=mapped.get(int(key),(-1,[]))
            gi.extend([i]*len(gs));ti.extend(gs)
        np.savez(root/(t+'.links.npz'),owner=publishers,row=np.asarray(gi,np.int32),topic=np.asarray(ti,np.int32))
        print(t,len(keys),len(gi),len(vocab),flush=True)
