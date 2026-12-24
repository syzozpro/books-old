"""Authenticate remote candidates, freeze a family on validation, then replay held-out labels."""
import base64,sys,json,hashlib,sqlite3,time
from pathlib import Path
import numpy as np
from train import AESGCM
from evaluate import load_native,fast,date

def evaluate(y,score):
    k=max(1,len(score)//100)
    threshold=np.partition(score,-k)[-k]
    tied=score==threshold
    above=score>threshold
    return float((y[above].sum(dtype=np.float64)+(k-above.sum())*y[tied].mean(dtype=np.float64))/k)
def predict(models,x):
    return np.mean([fast(m,x,4) for m in models],axis=0)

def coverage(db,p):
    """Measure incremental reach locally. Persist rule order only, never membership."""
    fields=p['names'].tolist()
    x,topics,ids=p['live_x'],p['live_topic'],p['live_ids']
    metrics=np.asarray(fields[:3])[np.argmax(x[:,:3],axis=1)]
    lookup={(int(t),str(m),int(d)):i for i,(t,m,d) in enumerate(zip(topics,metrics,x[:,3]))}
    choices=list(db.execute('SELECT p.topic,p.metric,p.days,p.score,p.peer FROM plan p JOIN confirmation c USING(topic,metric,days) WHERE c.observed>0.5'))
    index=np.asarray([lookup[r[:3]] for r in choices],dtype=np.int64)
    members=ids[index]
    db.execute('DROP TABLE IF EXISTS discovery')
    db.execute('CREATE TABLE discovery(method TEXT,position INTEGER,topic INTEGER,metric TEXT,days INTEGER,PRIMARY KEY(method,position)) WITHOUT ROWID')
    for col,field in enumerate(('score','peer'),3):
        seen=np.zeros(int(ids.max())+1,bool)
        seen[0]=True
        valid=np.maximum(members,0)
        gain=np.asarray([r[col]-.5 for r in choices])
        for position in range(10):
            value=gain*(~seen[valid]).sum(axis=1)
            if not len(value) or value.max()<=0:break
            best=int(value.argmax())
            seen[valid[best]]=True
            row=choices[best]
            db.execute('INSERT INTO discovery VALUES(?,?,?,?,?)',(field,position,*row[:3]))
            gain[topics[index]==row[0]]=0
def select(root,out,run,variants):
    from confirm import confirm
    confirm(root,out)
    load_native(root)
    key=base64.b64decode((root/'trial').read_bytes())
    digests={f'plans{i}':hashlib.sha256((root/f'plans{i}.bin').read_bytes()).hexdigest() for i in range(5)}
    p=np.load(root/'examples.npz',allow_pickle=False)
    fields=p['names'].tolist()
    val=p['val_x'];vy=p['val_y']
    trial=[];best=None
    for v in variants:
        family=[];count=0
        for shard in digests:
            name=f'{shard}-{v}.sealed'
            blob=(root/'results'/('result-'+shard+'-'+str(v))/name).read_bytes()
            r=json.loads(AESGCM(key).decrypt(blob[:12],blob[12:],name.encode()))
            if (r['shard'],r['variant'],r['digest'],r['fields'])!=(shard,v,digests[shard],fields):raise ValueError('Contract mismatch')
            family.append(r['model']);count+=r['n']
        if count!=len(p['train_y']):raise ValueError('Incomplete training shards')
        z=predict(family,val)
        row=dict(variant=v,train=count,top=evaluate(vy,z),mae=float(np.abs(vy-z).mean()),settings=r['params'],balanced=r['balanced'])
        trial.append(row)
        if best is None or (row['top'],-row['mae'])>(best['top'],-best['mae']):
            best=row;winner=family
    (out/'ensemble.json').write_text(json.dumps(dict(run=run,features=fields,models=winner,selected=best),allow_nan=False,separators=(',',':')))
    print('Selected',best,flush=True)
    days=p['test_day'];x=p['test_x'];y=p['test_y']
    pred=predict(winner,x)
    report=dict(run=run,features=fields,trained_through=date(p['train_day'].max()),validated_on=date(p['val_day'].max()),validation_rows=len(val),selected=best,trials=trial,test=[])
    for day in np.unique(days):
        mask=days==day
        actual=y[mask]
        r=dict(day=date(day),n=len(actual),mean=float(actual.mean()),model=evaluate(actual,pred[mask]),
            recent_peer=evaluate(actual,x[mask,fields.index('peer')]),pace=evaluate(actual,x[mask,fields.index('pace')]))
        print(r,flush=True)
        report['test'].append(r)
    # A direct last-day peer ranking remains available if the learned signal fails the replay.
    beats=all(row['model']>max(row['pace'],row['recent_peer']) for row in report['test'])
    report['passed']=beats
    x=p['live_x'];topics=p['live_topic']
    start=time.perf_counter()
    z=predict(winner,x)
    report['prediction_ms']=round((time.perf_counter()-start)*1000,2)
    report['plans']=len(z);report['snapshot']=date(p['live_day'].max())
    if not np.isfinite(z).all():raise ValueError('Nonfinite scores')
    print('Latest',len(z),report['prediction_ms'],flush=True)
    db=sqlite3.connect(f'file:{out}/discovery.db?mode=rw',uri=True)
    with db:
        db.execute('BEGIN')
        db.execute('DROP TABLE IF EXISTS plan')
        db.execute('CREATE TABLE plan(topic INTEGER,metric TEXT,days INTEGER,score REAL,peer REAL,breadth INTEGER,PRIMARY KEY(topic,metric,days)) WITHOUT ROWID')
        db.executemany('INSERT INTO plan VALUES(?,?,?,?,?,?)',((int(t),fields[int(np.argmax(v[:3]))],int(v[3]),float(sc),float(v[fields.index('peer')]),int(v[fields.index('studios')])) for t,v,sc in zip(topics,x,z)))
        db.execute('CREATE INDEX ranked ON plan(score DESC)')
        db.execute('CREATE INDEX past_ranked ON plan(peer DESC)')
        coverage(db,p)
    print(db.execute('SELECT label,metric,days,round(score,3) FROM plan p JOIN topic t ON p.topic=t.id ORDER BY score DESC LIMIT 15').fetchall())
    db.close()
    (out/'evaluation.json').write_text(json.dumps(report,indent=2,allow_nan=False))
if __name__=='__main__':select(Path(sys.argv[1]),Path(sys.argv[2]),int(sys.argv[3]),[int(i) for i in sys.argv[4:]] or range(12))
