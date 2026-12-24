"""Build query groups from historical panels, holding back the last two outcomes."""
from pathlib import Path
import sys,os,base64
import numpy as np
from programs import METRICS,FIELDS,proposals,objective

def run(root):
    rng=np.random.default_rng(166)
    panels={}
    for m in METRICS:
        p=dict(np.load(root/(m+'.history.npz')))
        p.update(dict(np.load(root/(m+'.map.npz'))))
        size=np.diff(p['starts'])
        p['topics']=np.flatnonzero((size>=4)&(size<=5000))
        panels[m]=p
    end=min(p['days'][-1] for p in panels.values())
    rows=[];q=0
    for day in range(int(end)-12,int(end)+1):
        available=[m for m,p in panels.items() if day>=p['days'][1]+1]
        for group in available+['mixed']:
            for _ in range(115):
                records={};future={};sources=[]
                for j in range(rng.integers(2,6)):
                    m=group if group!='mixed' else str(rng.choice(available))
                    p=panels[m];t=int(day-p['days'][0])-1
                    topic=rng.choice(p['topics'])
                    lo,hi=p['starts'][topic:topic+2];ids=p['row'][lo:hi]
                    h=p['h']
                    ids=ids[h[ids,t]>=0]
                    ids=ids[np.argsort(h[ids,t] * (1 if m=='wishlist' else -1),kind='stable')]
                    if len(ids)>160:ids=ids[np.sort(rng.choice(len(ids),160,replace=False))]
                    if not len(ids):continue
                    keys=[(m,int(i)) for i in ids]
                    sources.append(keys)
                    for k,hist in zip(keys,h[ids,max(0,t-14):t+1].tolist()):
                        i=k[1]
                        records[k]=(int(p['studio'][i]),float(p['peer'][i,t]),hist,m)
                        future[k]=float(p['peer'][i,t+1])
                if not sources:continue
                q+=1
                for plan,order,f in proposals(sources,records,50,seed=q):
                    y=objective(order,records,future)
                    if y is not None:rows.append((q,day,y,*f))
        print(day,q,len(rows),flush=True)
    data=np.array(rows,dtype='f')
    assert data.shape[1]==3+len(FIELDS) and np.isfinite(data).all()
    payload={'names':np.array(FIELDS)}
    for split,mask in [('train',data[:,1]<end-1),('val',data[:,1]==end-1),('test',data[:,1]==end)]:
        block=data[mask]
        payload.update({split+'_x':block[:,3:],split+'_y':block[:,2],
            split+'_day':block[:,1].astype('i'),split+'_query':block[:,0].astype('i')})
    np.savez(root/'examples.npz',**payload)
    (root/'trial').write_bytes(base64.b64encode(os.urandom(32)))
if __name__=='__main__':run(Path(sys.argv[1]))
