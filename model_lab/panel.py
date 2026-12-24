"""Local replay panels. No titles, keys or member lists go to the trainer."""
from pathlib import Path
import base64,sqlite3,sys,zlib,struct,array,os
import numpy as np
from plans import beat,TASKS,unpack

def build(root):
    db=sqlite3.connect(root/'replay.db')
    db.executescript("""PRAGMA synchronous=OFF; PRAGMA journal_mode=OFF;
      CREATE TABLE members(metric TEXT,topic INTEGER,items BLOB,PRIMARY KEY(metric,topic)) WITHOUT ROWID;
      CREATE TABLE observations(metric TEXT,idx INTEGER,hist BLOB,PRIMARY KEY(metric,idx)) WITHOUT ROWID;""")
    db.execute('ATTACH ? AS catalog',(str(root/'discovery.db'),))
    key=base64.b64decode((root/'key').read_bytes())
    active=np.zeros(1+db.execute('SELECT max(id) FROM catalog.game').fetchone()[0],bool)
    for i, in db.execute('SELECT id FROM catalog.game WHERE available'):active[i]=True
    for metric in TASKS:
        ids=np.load(root/(metric+'.ids.npy'))
        panel=unpack((root/(metric+'.bin')).read_bytes(),key,metric)
        h=panel['counts'][:,-29:]
        sign=-1 if metric=='wishlist' else 1
        studio,row,topic=[np.load(root/(metric+'.links.npz'))[k] for k in ('owner','row','topic')]
        assert len(studio)==len(h)==len(ids)
        # Percentile among all monitored games in the same initial size band.
        peer=np.full(h.shape,np.nan,'f')
        for j in range(max(1,h.shape[1]-14),h.shape[1]):
            peer[:,j]=beat(h[:,j-1].astype(float),h[:,j].astype(float),sign)
        np.savez(root/(metric+'.history.npz'),h=h,peer=peer,studio=studio,days=panel['days'][-29:])
        order=np.argsort(topic,kind='stable')
        n=np.bincount(topic)
        starts=np.r_[0,n.cumsum()]
        ordered=row[order]
        np.savez(root/(metric+'.map.npz'),row=ordered,starts=starts)
        visible=active[np.minimum(ids,len(active)-1)]&(ids<len(active))&(h[:,-1]>=0)
        def entries():
            for t in np.flatnonzero(n):
                group=ordered[starts[t]:starts[t+1]]
                group=group[visible[group]]
                if len(group):
                    yield metric,int(t),zlib.compress(group.astype('<i4').tobytes(),1)
        db.executemany('INSERT INTO members VALUES(?,?,?)',entries())
        def observations():
            for i in np.flatnonzero(visible):
                yield metric,int(i),zlib.compress(struct.pack('<if',int(studio[i]),peer[i,-1])+h[i,-15:].astype('<i8').tobytes(),1)
        db.executemany('INSERT INTO observations VALUES(?,?,?)',observations())
        db.commit()
        print(metric,h.shape,visible.sum(),flush=True)
    db.close()
if __name__=='__main__':build(Path(sys.argv[1]))
