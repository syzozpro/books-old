"""Local replay panels. No titles, keys or member lists go to the trainer."""
from pathlib import Path
import base64,sqlite3,sys,zlib,struct,json
import numpy as np
from plans import beat,TASKS,unpack

def aliases(root,db):
    # Use local identities to collapse duplicate titles across Steam signals.
    _,w,r=np.intersect1d(np.load(root/'wishlist.ids.npy'),np.load(root/'reviews.ids.npy'),return_indices=True)
    db.execute('CREATE TABLE overlap(wishlist INTEGER PRIMARY KEY,reviews INTEGER)')
    db.executemany('INSERT INTO overlap VALUES(?,?)',zip(w.tolist(),r.tolist()))

def title_collisions(root,db):
    """Find literal Board matches outside the token membership used in training."""
    trie={}
    for tid,label in db.execute("SELECT id,label FROM catalog.topic WHERE kind='title'"):
        node=trie
        for c in label:node=node.setdefault(c,{})
        node[None]=tid
    db.execute('CREATE TABLE collisions(metric TEXT,topic INTEGER,PRIMARY KEY(metric,topic)) WITHOUT ROWID')
    for metric in TASKS:
        ids=set(np.load(root/(metric+'.ids.npy')).tolist())
        invalid=set()
        for i,title,topics in db.execute('SELECT id,title,topics FROM catalog.game WHERE available'):
            if i not in ids:continue
            label=title.casefold()
            keys=set(json.loads(topics))
            for j in range(len(label)):
                node=trie
                for k in range(j,len(label)):
                    node=node.get(label[k])
                    if node is None:break
                    if None in node and node[None] not in keys:invalid.add(node[None])
        db.executemany('INSERT INTO collisions VALUES(?,?)',((metric,t) for t in invalid))
        print(metric,len(invalid),flush=True)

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
    aliases(root,db)
    title_collisions(root,db)
    db.commit()
    db.close()
if __name__=='__main__':build(Path(sys.argv[1]))
