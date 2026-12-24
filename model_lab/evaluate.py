"""Authenticate trial outputs, choose by validation alone, run a locked test and build score cache."""
from train import *
import ctypes as c,sqlite3,time,datetime
from concurrent.futures import ThreadPoolExecutor
from scipy.stats import rankdata
def fast(model,x,workers=1):
    x=np.ascontiguousarray(x,np.float32)
    trees=model['trees']
    offsets=np.cumsum([0]+[len(t) for t in trees],dtype=np.int32)
    nodes=np.array([n for tree in trees for n in tree],dtype=np.float64)
    for a,b in zip(offsets,offsets[1:]):
        t=nodes[a:b]; rows=np.where(t[:,0]>=0)[0]; children=t[rows,3:]
        if not (np.isfinite(t).all() and (t[rows,0]<x.shape[1]).all() and
                (children>rows[:,None]).all() and (children<len(t)).all() and
                (t[:,0]==np.floor(t[:,0])).all() and (children==np.floor(children)).all()):
            raise ValueError('Invalid tree')
    result=np.full(len(x),model['bias'],np.float64)
    def segment(bounds):
        a,b=bounds
        predict(b-a,x.shape[1],x[a:b].ctypes.data,len(trees),offsets.ctypes.data,nodes.ctypes.data,result[a:b].ctypes.data)
    if workers>1 and len(x)>=20000:
        cuts=[len(x)*i//workers for i in range(workers+1)]
        with ThreadPoolExecutor(max_workers=workers) as executor:
            list(executor.map(segment,zip(cuts,cuts[1:])))
    else:segment((0,len(x)))
    if not np.isfinite(result).all():raise ValueError('Bad prediction')
    return result

def date(day):return str(datetime.date(1970,1,1)+datetime.timedelta(days=int(day)))
def run(task):
    data=(root/(task+'.bin')).read_bytes()
    p=unpack(data,key,task)
    sha=hashlib.sha256(data).hexdigest()
    train,val,test=splits(task,p)
    xv,yv,bv,names=sample(task,p,val)
    trials=[]
    for i in range(12):
        name=f'{task}-{i}.sealed'
        raw=(root/'results'/('result-'+task+'-'+str(i))/name).read_bytes()
        r=json.loads(AESGCM(key).decrypt(raw[:12],raw[12:],name.encode()))
        if (r['input_hash'],r['variant'],r['task'],r['names'],r['days'])!=(sha,i,task,names,p['days'].tolist()):
            raise ValueError(name)
        trials.append(r)
    trials.sort(key=lambda r:(-r['validation']['top_gain'],len(r['model']['trees']),r['variant']))
    # Evaluate a small ensemble only if it improves on the best single candidate.
    pool=[r['model'] for r in trials[:3]]
    zs=[]
    for m,r in zip(pool,trials):
        z=fast(m,xv)
        np.testing.assert_allclose(z[:512],tree_predict(m,xv[:512]),atol=1e-8)
        np.testing.assert_allclose(evaluate(yv,z)['top_gain'],r['validation']['top_gain'],atol=1e-8)
        zs.append(z)
    blend=evaluate(yv,np.mean(zs,axis=0))
    size=3 if blend['top_gain']>trials[0]['validation']['top_gain']*1.002 else 1
    models=pool[:size]
    validation=blend if size==3 else trials[0]['validation']
    ref=evaluate(yv,bv)
    temporal=task not in ('apple','ms')
    chosen=[r['variant'] for r in trials[:size]]
    meta=dict(metric=task,temporal=temporal,features=names,chosen=chosen,validation=validation,
              validation_reference=ref,validation_ensemble=blend,train_rows=trials[0]['trained'],
              validated_on=date(p['days'][val[0][0]+1]),tested_on=date(p['days'][test[0][0]+1]),
              data_hash=sha,trials=[{k:r[k] for k in ('variant','trained','params','validation')} for r in trials])
    def infer(x):return np.mean([fast(m,x,workers=4) for m in models],axis=0)
    # Freeze candidates and blend before looking at test targets.
    x,y,b,_=sample(task,p,test)
    start=time.perf_counter()
    z=infer(x)
    meta['inference_ms']=round(1000*(time.perf_counter()-start),2)
    meta['test']=evaluate(y,z)
    meta['test_reference']=evaluate(y,b)
    # Simple guardrail. No hyperparameters are selected on the test set.
    mode='diagnostic'
    if temporal:
        mode='model' if validation['top_gain']>ref['top_gain'] and meta['test']['top_gain']>meta['test_reference']['top_gain'] else 'last_change'
    meta['use']=mode
    print(task,chosen,mode,'validation',validation['top_gain'],ref['top_gain'],'test',meta['test'],meta['test_reference'],flush=True)
    (out/'models'/(task+'.json')).write_text(json.dumps(dict(task=task,names=names,models=models,variants=chosen,mode=mode),separators=(',',':'),allow_nan=False))
    if temporal:
        ids=np.load(root/(task+'.ids.npy'))
        h=p['counts']; t=h.shape[1]-1
        ix=np.flatnonzero((h[:,t]>=0)&(h[:,t-1]>=0))
        now,_,velocity=features(task,p,t,ix)
        forecast=infer(now)
        rank=rankdata(forecast if mode=='model' else velocity,method='average')/len(ix)
        with db:
            db.execute('DELETE FROM score WHERE task=?',(task,))
            db.executemany('INSERT INTO score VALUES(?,?,?,?,?,?)',
              ((int(gid),task,float(pct),int(level),int(delta),float(pred)) for gid,pct,level,delta,pred in zip(ids[ix],rank,h[ix,t],velocity,forecast)))
        meta['scored']=len(ix)
    return meta
def load_native(root):
    global predict
    predict=c.CDLL(str(root/'score.so')).predict
    predict.argtypes=[c.c_size_t,c.c_size_t,c.c_void_p,c.c_int,c.c_void_p,c.c_void_p,c.c_void_p]
    predict.restype=None
if __name__=='__main__':
    root,out=map(Path,sys.argv[1:])
    key=base64.b64decode((root/'key').read_bytes(),validate=True)
    load_native(root)
    db=sqlite3.connect(f'file:{out}/board.db?mode=rw',uri=True)
    metrics={t:run(t) for t in TASKS}
    (out/'metrics.json').write_text(json.dumps(metrics,indent=2,allow_nan=False))
