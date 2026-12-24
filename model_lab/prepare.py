"""Build anonymous UTC panels. Only sealed arrays leave this machine."""
import sys, os, secrets, gzip, io, base64, json, datetime
from pathlib import Path
from itertools import groupby
import numpy as np
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

def rows(name):
    n=0
    with gzip.open(root/(name+'.gz')) as f:
        for line in f:
            if line.startswith(b'#complete\t'):
                if int(line.split()[1])!=n or f.read(1): raise ValueError(name)
                return
            n+=1
            yield line.rstrip(b'\n').split(b'\t')
    raise ValueError('Incomplete export '+name)

def seal(task,ids,days,counts,**extra):
    if not np.all(np.diff(days)==1): raise ValueError("Expected UTC date axis")
    if len(ids)!=len(counts) or len(np.unique(ids))!=len(ids):raise ValueError("Invalid IDs")
    np.save(root/(task+'.ids.npy'),ids)
    buf=io.BytesIO()
    np.savez_compressed(buf,days=days,counts=counts,**extra)
    data=buf.getvalue()
    nonce=os.urandom(12)
    (root/(task+'.bin')).write_bytes(nonce+AESGCM(key).encrypt(nonce,data,task.encode()))
    print(task,counts.shape,'valid observations',int((counts>=0).sum()),'bytes',len(data),flush=True)

def timeline(task,lo):
    days=np.arange(lo,day+1)
    # Compact one record per game and day. The SQL export is chronological within each game.
    mobile=None
    if task=='installs':
        mobile=np.zeros(1+max_id,bool)
        mobile[mobile_ids]=True
    ids=[]; chunks=[]
    for k,g in groupby(rows(task),lambda r:int(r[0])):
        if mobile is not None and (k>=len(mobile) or not mobile[k]):continue
        v=[-1]*len(days)
        for r in g:
            date=int(r[1])//86400
            if lo<=date<=day and r[2]:v[date-lo]=int(r[2])
        ids.append(k);chunks.append(v)
    mat=np.asarray(chunks,dtype=np.int64)
    has=(mat>=0).sum(axis=1)>=2
    seal(task,np.array(ids)[has],days,mat[has])

def wishlist():
    snaps=[(int(a),int(b or 0),int(c)) for a,b,c in rows('snapshots')]
    if any(b!=snaps[i-1][0] for i,(a,b,c) in enumerate(snaps) if i):raise ValueError('Broken snapshot chain')
    days=np.array([a//86400 for a,b,c in snaps])
    ids=[];data=[]
    for game,items in groupby(rows('wishlist'),lambda r:int(r[0])):
        changes={int(t):int(v or -1) for _,t,v in items}
        last=-1; obs=[]
        for stamp,_,_ in snaps:
            last=changes.get(stamp,last);obs.append(last)
        ids.append(game);data.append(obs)
    v=np.array(data)
    assert np.array_equal((v>0).sum(axis=0),[s[2] for s in snaps])
    # Join only observations up through each chart's exact capture time.
    reviews=np.full_like(v,-1)
    positions={i:j for j,i in enumerate(ids)}
    for game,items in groupby(rows('reviews'),lambda r:int(r[0])):
        if game not in positions:continue
        hist=[(int(t),int(c)) for _,t,c in items]
        for k,(stamp,_,_) in enumerate(snaps):
            reviews[positions[game],k]=next((c for t,c in reversed(hist) if t<=stamp),-1)
    seal('wishlist',np.array(ids),days,v,reviews=reviews)

def ratings(task):
    dates,fields={},{}
    for r in rows(task):
        i,t=int(r[0]),int(r[1])//86400
        dates[t]=True
        fields.setdefault(i,{})[t]=[float(v) if v else np.nan for v in r[2:]]
    days=np.array(sorted(dates))
    charts={}
    for i,c,d,p in rows(task+'_chart'):
        d=int(d) if task=='ms' else (datetime.date.fromisoformat(d.decode())-datetime.date(1970,1,1)).days
        k=(int(i),d)
        charts[k]=min(charts.get(k,10000),int(p))
    values=np.full((len(fields),len(days),5),np.nan)
    for j,(i,byday) in enumerate(fields.items()):
        for col,d in enumerate(days):
            if d in byday:
                row=byday[d]
                values[j,col,:len(row)]=row
                values[j,col,-1]=charts.get((i,d),np.nan)
    seal(task,np.array(list(fields)),days,np.nan_to_num(values[:,:,0],nan=-1),aux=values[:,:,1:].astype('f'))

if __name__=='__main__':
    root=Path(sys.argv[1])
    keyfile=root/'key'
    if not keyfile.exists():
        with keyfile.open('xb') as f:f.write(base64.b64encode(secrets.token_bytes(32)))
    key=base64.b64decode(keyfile.read_bytes())
    day=max(int(a)//86400 for a,b,c in rows('snapshots'))
    mobile_ids=np.array([int(r[0]) for r in rows('games') if r[1]==b'mobile'],dtype=np.int64)
    max_id=int(mobile_ids.max())
    for t in sys.argv[2:] or ['wishlist','ms','apple','reviews','installs']:
        if t=='wishlist':wishlist()
        elif t in ('ms','apple'):ratings(t)
        else:timeline(t,day-44)
