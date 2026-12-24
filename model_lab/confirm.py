"""Compare current growth over each plan's actual window to peers over that same window."""
from plans import *
import sqlite3
def confirm(root,out):
    db=sqlite3.connect(f'file:{out}/discovery.db?mode=rw',uri=True)
    key=base64.b64decode((root/'key').read_bytes())
    p=np.load(root/'examples.npz')
    x,topics,ids=[p['live_'+k] for k in ('x','topic','ids')]
    with db:
        db.execute('BEGIN')
        db.execute('DROP TABLE IF EXISTS confirmation')
        db.execute('CREATE TABLE confirmation(topic INTEGER,metric TEXT,days INTEGER,observed REAL,PRIMARY KEY(topic,metric,days)) WITHOUT ROWID')
        for i,metric in enumerate(TASKS):
            h=unpack((root/(metric+'.bin')).read_bytes(),key,metric)['counts']
            keys=np.load(root/(metric+'.ids.npy'))
            lookup=np.full(int(keys.max())+1,-1,np.int32)
            lookup[keys]=np.arange(len(keys))
            for span in np.unique(x[x[:,i]==1,3]).astype(int):
                ok=(x[:,i]==1)&(x[:,3]==span)
                hist=h[:,-span-1:]
                values=beat(np.where((hist>=0).all(1),hist[:,0],-1),hist[:,-1],-1 if metric=='wishlist' else 1)
                ix=ids[ok]
                members=lookup[np.maximum(ix,0)]
                if ((members<0)&(ix>=0)).any():raise ValueError('Unmapped game')
                observed=np.nanmean(np.where(ix>=0,values[members],np.nan),axis=1)
                db.executemany('INSERT INTO confirmation VALUES(?,?,?,?)',((int(t),metric,int(span),float(value)) for t,value in zip(topics[ok],observed)))
        assert db.execute('SELECT count(*) FROM confirmation').fetchone()[0]==len(x)
    db.close()
if __name__=='__main__':confirm(*map(Path,sys.argv[1:]))
