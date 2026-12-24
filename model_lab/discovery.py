"""A single predictor for candidate plans across all input signals."""
import os,sys,base64,hashlib,json
from pathlib import Path
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from train import AESGCM,unpack,export_model,tree_predict

def fit(data,variant):
    x,y=data['x'],data['y']
    vx,vy=data['vx'],data['vy']
    if not np.isfinite(y).all() or not np.isfinite(vy).all():raise ValueError('Missing target')
    options=dict(max_iter=[48,96][variant//6],max_leaf_nodes=[7,15,31][variant%3],
        min_samples_leaf=50,l2_regularization=3,learning_rate=.07,early_stopping=False,
        random_state=100+variant)
    # Compare ordinary pooled fitting against equalizing the influence of each
    # observed source-day. No manual preference for one store or metric.
    weight=None
    if (variant//3)%2:
        bucket=data['day']*3+np.argmax(x[:,:3],axis=1)
        _,ix,n=np.unique(bucket,return_inverse=True,return_counts=True)
        weight=len(x)/(len(n)*n[ix])
    est=HistGradientBoostingRegressor(**options).fit(x,y,sample_weight=weight)
    model=export_model(est)
    z=est.predict(vx)
    np.testing.assert_allclose(tree_predict(model,vx[::128]),z[::128],atol=1e-9,rtol=0)
    top=np.argsort(-z,kind='stable')[:max(1,len(z)//100)]
    return dict(variant=variant,params=options,balanced=weight is not None,n=len(x),
        fields=data['names'].tolist(),model=model,top=float(vy[top].mean()),mae=float(np.abs(vy-z).mean()))

if __name__=='__main__':
    shard,variant=sys.argv[1:3]
    if shard not in ['plans'+str(i) for i in range(5)] or not 0<=int(variant)<12:raise ValueError('Unknown trial')
    key=base64.b64decode(os.environ.pop('TRIAL_KEY'),validate=True)
    raw=Path(shard+'.bin').read_bytes()
    r=fit(unpack(raw,key,shard),int(variant))
    r.update(shard=shard,digest=hashlib.sha256(raw).hexdigest())
    name=shard+'-'+variant+'.sealed'
    nonce=os.urandom(12)
    Path(name).write_bytes(nonce+AESGCM(key).encrypt(nonce,json.dumps(r,allow_nan=False,separators=(',',':')).encode(),name.encode()))
    print('Fitted and verified portable plan predictor.')
