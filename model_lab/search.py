"""Local graph inference. No external runtime dependencies."""
from array import array
from pathlib import Path
import json,sqlite3,struct,zlib
from contextlib import closing
from programs import FIELDS,proposals

def score(models,features):
    x=array('f',features)
    total=0.
    for m in models:
        s=m['bias']
        for tree in m['trees']:
            i=0
            while True:
                f,v,_,a,b=tree[i]
                if f<0:
                    s+=v
                    break
                i=a if x[f]<=v else b
        total+=s
    return total/len(models)

def inputs(db,choices):
    sources=[];records={};rules=[]
    for r in choices:
        metric=r['metric']
        row=db.execute('SELECT items FROM members WHERE metric=? AND topic=?',(metric,r['topic'])).fetchone()
        if not row:continue
        ids=[i for i, in struct.iter_unpack('<i',zlib.decompress(row[0]))]
        if not ids:continue
        pending=[i for i in ids if (metric,i) not in records]
        for a in range(0,len(pending),500):
            chunk=pending[a:a+500]
            query='SELECT idx,hist FROM observations WHERE metric=? AND idx IN ('+','.join('?'*len(chunk))+')'
            for idx,buf in db.execute(query,[metric]+chunk):
                raw=zlib.decompress(buf)
                studio,peer=struct.unpack_from('<if',raw)
                hist=struct.unpack_from('<'+'q'*((len(raw)-8)//8),raw,8)
                records[metric,idx]=(studio,peer,hist,metric)
        keys=[(metric,i) for i in ids]
        keys.sort(key=lambda k:records[k][2][-1],reverse=metric!='wishlist')
        sources.append(keys);rules.append(r)
    return sources,records,rules

def solve(home,choices,seeds,budget):
    policy=json.loads((home/'policy.json').read_text())
    if policy['fields']!=FIELDS:raise ValueError('Incompatible graph model.')
    with closing(sqlite3.connect((home/'replay.db').as_uri()+'?mode=ro',uri=True)) as db:
        sources,records,rules=inputs(db,choices)
        aliases={('wishlist',w):('reviews',r) for w,r in db.execute('SELECT * FROM overlap')}
    if not rules:raise ValueError('No observations for this search.')
    topics=[set(json.loads(s['topics'])) for s in seeds]
    owners=[{i for i,t in enumerate(topics) if r['topic'] in t} for r in rules]
    required=set().union(*owners)
    for i,s in enumerate(seeds):
        if i not in required:raise ValueError('No replayable topic for '+s['title']+'. Try a related game.')
    best=None;tested=0
    for plan,order,f in proposals(sources,records,budget,required,owners,aliases=aliases):
        parts,mode,post=plan
        tested+=1
        key=(score(policy['models'],f),-sum(len(o) for _,o in parts)-len(post),-len(parts))
        if best is None or key>best:
            best=key;winner=plan
    if best is None:raise ValueError('No compatible graph covers all references in this search.')
    return rules,winner,tested
