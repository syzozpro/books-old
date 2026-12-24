"""One candidate per job. No network or deployment operations."""
import base64, os, io, sys, json, hashlib
from pathlib import Path
import numpy as np
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

TASKS=('installs','reviews','wishlist','apple','ms')
def unpack(data,key,task):
    raw=AESGCM(key).decrypt(data[:12],data[12:],task.encode())
    with np.load(io.BytesIO(raw),allow_pickle=False) as f:
        return {k:f[k] for k in f.files}

def signed(x):
    return np.sign(x)*np.log1p(np.abs(x))

def features(task,p,t,idx):
    # t is the prediction origin. Never use a value from t+1 here.
    h=p['counts']; current=h[idx,t].astype(float)
    data={'log_level':np.log1p(current)}
    if task in ('apple','ms'):
        aux=p['aux'][idx,t]
        data['rating']=aux[:,0]
        if task=='ms':
            data.update(votes_7=aux[:,1],votes_30=aux[:,2])
        data['best_chart']=aux[:,-1]
        base=current
    else:
        for lag in [1,2,3,7,14,28]:
            then=h[idx,t-lag].astype(float) if t>=lag else np.full(len(idx),-1.)
            ok=then>=0
            if task=='wishlist' and lag>1 and t>=lag:
                ok &= (h[idx,t-lag:t]>=0).all(axis=1)
            delta=(current-then)*(-1 if task=='wishlist' else 1)
            per_day=np.where(ok,delta/lag,np.nan)
            data['change_'+str(lag)]=signed(per_day)
            data['relative_'+str(lag)]=per_day/np.maximum(1,then)
            if lag==1:base=per_day
        data['pace_difference']=data['change_1']-data['change_3']
        data['recent_samples']=(h[idx,max(0,t-6):t+1]>=0).sum(axis=1)
        if task=='wishlist':
            r=p['reviews'][idx,t]
            data['reviews']=np.log1p(np.where(r>=0,r,np.nan))
    return np.column_stack(list(data.values())).astype('f'),list(data),np.nan_to_num(base)

def splits(task,p):
    h=p['counts']; last=h.shape[1]-1
    if task in ('ms','apple'):
        # Two snapshots only. Evaluate on different games, never claim temporal performance.
        if last!=1:raise ValueError('Revisit rating split after more history')
        ix=np.flatnonzero((h[:,0]>=0)&(h[:,1]>=0))
        ix=np.random.default_rng(4301).permutation(ix)
        a,b=int(.70*len(ix)),int(.85*len(ix))
        return [[(0,ix[:a])],[(0,ix[a:b])],[(0,ix[b:])]]
    def pair(t):
        ix=np.flatnonzero((h[:,t-1]>=0)&(h[:,t]>=0)&(h[:,t+1]>=0))
        return t,ix
    # Validation and final test are consecutive, disjoint target dates.
    train=[pair(t) for t in range(1,last-2)]
    return [[(t,i) for t,i in train if len(i)], [pair(last-2)], [pair(last-1)]]

def sample(task,p,pairs,seed=None):
    xs=[];ys=[];bs=[]; rng=np.random.default_rng(seed or 0)
    for t,ix in pairs:
        if seed is not None:
            # Stratify by day to limit RAM and retain early history.
            cap=max(20000,900000//len(pairs))
            if len(ix)>cap:ix=rng.choice(ix,cap,replace=False)
        x,names,base=features(task,p,t,ix)
        h=p['counts']
        y=(h[ix,t+1]-h[ix,t]).astype(float)
        if task=='wishlist':y=-y
        xs.append(x);ys.append(y);bs.append(base)
    return np.vstack(xs),np.concatenate(ys),np.concatenate(bs),names

def tree_predict(model,x):
    score=np.full(len(x),model['bias'],dtype=float)
    for tree in model['trees']:
        nodes=np.asarray(tree);state=np.zeros(len(x),np.int32)
        for _ in range(len(tree)):
            rows=np.flatnonzero(nodes[state,0]>=0)
            if not rows.size: break
            f,s,missing,left,right=nodes[state[rows]].T
            value=x[rows,f.astype(int)]
            state[rows]=np.where(np.where(np.isnan(value),missing!=0,value<=s),left,right)
        score+=nodes[state,1]
    return score

def export_model(m):
    trees=[]
    for stage in m._predictors:
        tree=[]
        for n in stage[0].nodes:
            if n['is_leaf']:tree.append([-1,float(n['value']),0,0,0])
            else:
                # A pure missing-value split uses +inf. Keep its finite side
                # above every possible float32 feature when exporting JSON.
                threshold=float(np.clip(n['num_threshold'],-1e100,1e100))
                tree.append([int(n['feature_idx']),threshold,int(n['missing_go_to_left']),int(n['left']),int(n['right'])])
        trees.append(tree)
    return dict(bias=float(m._baseline_prediction.item()),trees=trees)

def evaluate(y,pred):
    # Mean positive log gain in top 5%, fractional inclusion of ties at the boundary.
    k=max(1,int(.05*len(y)))
    threshold=np.partition(pred,len(y)-k)[-k]
    above=pred>threshold; tied=pred==threshold
    gain=np.log1p(np.maximum(0,y))
    def avg(v):return float((v[above].sum()+v[tied].mean()*(k-above.sum()))/k)
    return dict(n=len(y),top_n=k,top_gain=avg(gain),top_positive=avg((y>0).astype(float)),
                all_positive=float((y>0).mean()),pool_gain=float(gain.mean()))

def fit(task,p,variant):
    from sklearn.ensemble import HistGradientBoostingRegressor
    train,val,_=splits(task,p)
    x,y,base,names=sample(task,p,train,141+variant)
    xv,yv,bv,_=sample(task,p,val)
    params=dict(max_leaf_nodes=[7,15,31][variant%3],max_iter=[48,90][variant//6],
        learning_rate=.075,min_samples_leaf=[30,120][(variant//3)%2],l2_regularization=2.,
        early_stopping=False,random_state=912+variant)
    m=HistGradientBoostingRegressor(**params).fit(x,signed(y))
    model=export_model(m)
    z=m.predict(xv)
    np.testing.assert_allclose(tree_predict(model,xv[:1024]),z[:1024],atol=1e-8)
    return dict(version=1,task=task,variant=variant,params=params,names=names,trained=len(y),
                days=p['days'].tolist(),validation=evaluate(yv,z),baseline=evaluate(yv,bv),model=model)

if __name__=='__main__':
    task,variant=sys.argv[1:3]
    assert task in TASKS and 0<=int(variant)<12
    key=base64.b64decode(os.environ.pop('TRIAL_KEY'),validate=True)
    data=Path(task+'.bin').read_bytes()
    result=fit(task,unpack(data,key,task),int(variant))
    result['input_hash']=hashlib.sha256(data).hexdigest()
    nonce=os.urandom(12)
    payload=json.dumps(result,allow_nan=False,separators=(',',':')).encode()
    name=f'{task}-{variant}.sealed'
    Path(name).write_bytes(nonce+AESGCM(key).encrypt(nonce,payload,name.encode()))
    print('Candidate trained and portable prediction parity verified.')
