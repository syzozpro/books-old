"""Build a local vocabulary of executable Board predicates. Never ship catalog text to CI."""
import gzip,sys,json,re,sqlite3
from itertools import combinations
from collections import Counter
from pathlib import Path
import numpy as np
from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS

def slices(row):
    _,platform,category,tags=row[:4]
    attrs={s.strip().casefold() for s in [category]+(json.loads(tags) if tags.startswith('[') else [])
           if s and len(s)<=80 and s.isprintable() and s.strip()}
    words=list(re.finditer(r'[^\W_]+',row[15].casefold()))
    phrases=set()
    for i,word in enumerate(words):
        if word.group() in ENGLISH_STOP_WORDS:continue
        for end in words[i:i+3]:
            if end.group() in ENGLISH_STOP_WORDS:continue
            text=word.string[word.start():end.end()]
            if 3<=len(text)<=70 and text.isprintable() and not text.isnumeric():phrases.add(text)
    return sorted(attrs),phrases

def records(root):
    with gzip.open(root/'games.gz','rt') as f:
        for k,line in enumerate(f):
            r=line.rstrip('\n').split('\t')
            if r[0]=='#complete':
                if k!=int(r[1]) or f.read(1):raise ValueError('Corrupt catalog')
                return
            yield r
    raise ValueError('Incomplete catalog')

def create(root,out):
    ids={t:np.load(root/(t+'.ids.npy')) for t in ('wishlist','reviews','installs')}
    interest=set(np.concatenate(list(ids.values())).tolist())
    tags=Counter();phrases=Counter();pairs=Counter()
    for r in records(root):
        if int(r[0]) not in interest:continue
        attrs,text=slices(r)
        tags.update(attrs);phrases.update(text)
        if r[1]=='windows':pairs.update(combinations(attrs,2))
    # Fit intersections with enough catalog support, then match all tags regardless of order.
    vocab={}
    for kind,table,support in [('tag',tags,4),('pair',pairs,100),('title',phrases,4)]:
        for key in sorted(k for k,count in table.items() if count>=support):
            vocab[kind,key]=len(vocab)
        print(kind,len(vocab),flush=True)
    db=sqlite3.connect(out/'discovery.tmp')
    db.executescript("""
      PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;
      CREATE TABLE game(id INTEGER PRIMARY KEY,package TEXT,title TEXT,studio INTEGER,available INTEGER,topics TEXT);
      CREATE TABLE topic(id INTEGER PRIMARY KEY,label TEXT,kind TEXT,second TEXT,support INTEGER);
    """)
    def vocabrows():
        for (kind,key),i in vocab.items():
            a,b=key if kind=='pair' else (key,'')
            yield i,a,kind,b,{'pair':pairs,'title':phrases,'tag':tags}[kind][key]
    db.executemany('INSERT INTO topic VALUES(?,?,?,?,?)',vocabrows())
    dev={};mapped={}
    def fill():
        for r in records(root):
            gid=int(r[0]);live=r[13]=='live'
            if gid not in interest and r[13]=='removed':continue
            attrs,text=slices(r)
            keys=[vocab['tag',a] for a in attrs if ('tag',a) in vocab]
            keys.extend(vocab['title',a] for a in text if ('title',a) in vocab)
            keys.extend(vocab['pair',ab] for ab in combinations(attrs,2) if ('pair',ab) in vocab)
            keys.sort()
            code=dev.setdefault(r[16] or r[14],len(dev))
            if gid in interest:mapped[gid]=(code,keys)
            if r[13]!='removed':yield gid,r[14],r[15],code,live,json.dumps(keys,separators=(',',':'))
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
        print(t,len(keys),len(gi),flush=True)
if __name__=='__main__':create(*map(Path,sys.argv[1:]))
