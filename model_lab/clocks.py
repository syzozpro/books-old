"""UTC capture times from the same rows as the count panels."""
from train import *
import gzip
root=Path(sys.argv[1])
for task in ('wishlist','reviews','installs'):
    ids=np.load(root/(task+'.ids.npy'))
    panel=unpack((root/(task+'.bin')).read_bytes(),base64.b64decode((root/'key').read_bytes()),task)
    h=panel['counts'];days=panel['days']
    if task=='wishlist':
        stamps=[int(s.split()[0]) for s in gzip.open(root/'snapshots.gz') if not s.startswith(b'#')]
        a=np.where(h>=0,np.array(stamps),0)
    else:
        index={int(v):i for i,v in enumerate(ids)}
        a=np.zeros(h.shape,dtype=np.int32)
        first=int(days[0]);last=int(days[-1])
        with gzip.open(root/(task+'.gz')) as f:
            for line in f:
                if line.startswith(b'#complete'):break
                k,t,v=line.rstrip(b'\n').split(b'\t')
                i=index.get(int(k))
                if i is None or not v:continue
                now=int(t)
                if first<=now//86400<=last:a[i,now//86400-first]=now
    if not np.array_equal(a>0,h>=0):raise ValueError('Panel clocks disagree')
    np.save(root/(task+'.clock.npy'),a)
    for t in range(len(days)-5,len(days)):
        valid=(a[:,t]>0)&(a[:,t-1]>0)
        print(task,int(days[t]),int(valid.sum()),float(np.median(a[valid,t]-a[valid,t-1])/3600),float((h[valid,t]!=h[valid,t-1]).mean()),flush=True)
