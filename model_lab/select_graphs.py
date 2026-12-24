"""Freeze the ensemble on validation queries, then measure next-day utility."""
import numpy as np
import sys,base64,json,hashlib
from pathlib import Path
from train import AESGCM
from evaluate import load_native,date
from select_plans import predict
from programs import FIELDS

def by_query(y,q,z=None):
    edges=np.r_[0,1+np.flatnonzero(np.diff(q)),len(q)]
    return np.array([y[a:b].mean() if z is None else y[a:b][z[a:b].argmax()] for a,b in zip(edges,edges[1:])])

def select(root,run):
    load_native(root)
    key=base64.b64decode((root/'trial').read_bytes(),validate=True)
    p=np.load(root/'examples.npz')
    assert p['names'].tolist()==FIELDS
    assert max(p['train_day'])<min(p['val_day'])<=max(p['val_day'])<min(p['test_day'])
    digests={f'plans{i}':hashlib.sha256((root/f'plans{i}.bin').read_bytes()).hexdigest() for i in range(5)}
    results=[];best=None
    for v in range(12):
        models=[];n=0
        for shard,digest in digests.items():
            name=f'{shard}-{v}.sealed'
            blob=(root/'results'/f'result-{shard}-{v}'/name).read_bytes()
            r=json.loads(AESGCM(key).decrypt(blob[:12],blob[12:],name.encode()))
            if (r['shard'],r['variant'],r['digest'],r['fields'])!=(shard,v,digest,FIELDS):raise ValueError(name)
            models.append(r['model']);n+=r['n']
        if n!=len(p['train_y']):raise ValueError('Incomplete shards')
        score=predict(models,p['val_x'])
        utility=float(by_query(p['val_y'],p['val_query'],score).mean())
        mae=float(np.abs(score-p['val_y']).mean())
        results.append(dict(variant=v,utility=utility,mae=mae))
        if best is None or (utility,-mae)>best:
            best=(utility,-mae);winner=models;selected=v
    policy=dict(run=run,variant=selected,fields=FIELDS,models=winner)
    (root/'policy.json').write_text(json.dumps(policy,allow_nan=False,separators=(',',':')))
    x,y,q=p['test_x'],p['test_y'],p['test_query']
    z=predict(winner,x)
    test={'model':by_query(y,q,z),'average':by_query(y,q)}
    for k in ('peer_weighted','daily_weighted'):
        test[k]=by_query(y,q,x[:,FIELDS.index(k)])
    report=dict(run=run,training=n,validation=len(p['val_y']),test=len(y),queries=len(test['model']),
        last_training_outcome=date(max(p['train_day'])),validation_day=date(max(p['val_day'])),
        test_day=date(max(p['test_day'])),selected=selected,
        utility={k:float(v.mean()) for k,v in test.items()},variants=results)
    print({k:v for k,v in report.items() if k!='variants'})
    (root/'replay.json').write_text(json.dumps(report,allow_nan=False,indent=2))
    np.savez(root/'parity.npz',x=x,z=z)
if __name__=='__main__':select(Path(sys.argv[1]),int(sys.argv[2]))
