"""Form point-in-time candidates. Only anonymous numeric matrices leave the device."""
import base64,ctypes as c,sys,io,os,json
from pathlib import Path
import numpy as np
from scipy.stats import rankdata
from train import unpack,AESGCM
from evaluate import date
TASKS=('wishlist','installs','reviews')
WIDTH=10
def beat(a,b,sign):
    """Midrank relative to games in the same store and size band. Ties count half."""
    score=np.full(len(a),np.nan)
    valid=(a>=0)&(b>=0)
    scale=np.floor(np.log10(1+np.maximum(a,0)))
    for k in np.unique(scale[valid]):
        ix=np.flatnonzero(valid&(scale==k))
        score[ix]=(rankdata((b[ix]-a[ix])*sign)-.5)/len(ix)
    return score

def markets(root,key):
    tables={}
    for task in TASKS:
        p=unpack((root/(task+'.bin')).read_bytes(),key,task)
        with np.load(root/(task+'.links.npz')) as f:
            ix,topic=f['row'],f['topic']
        h=p['counts']
        for j in range(max(1,len(p['days'])-18),len(p['days'])):
            ok=(h[:,j]>=0)&(h[:,j-1]>=0)
            if not ok.any():continue
            up=(h[:,j]<h[:,j-1] if task=='wishlist' else h[:,j]>h[:,j-1])&ok
            n=np.bincount(topic[ok[ix]],minlength=int(topic.max()+1))
            rises=np.bincount(topic[up[ix]],minlength=len(n))
            breadth=np.where(n>0,rises/np.maximum(n,1)-up.sum()/ok.sum(),np.nan)
            tables[task,int(p['days'][j])]=(n,breadth)
    return tables
def batches(root,task,db,pick,key,markets):
    hdata=unpack((root/(task+'.bin')).read_bytes(),key,task)
    h=hdata['counts'];days=hdata['days'];last=len(days)-1
    ids=np.load(root/(task+'.ids.npy'))
    clocks=np.load(root/(task+'.clock.npy'),mmap_mode='r')
    if clocks.shape!=h.shape:raise ValueError('Time axis mismatch')
    with np.load(root/(task+'.links.npz')) as f:
        studio,row,topic=[np.ascontiguousarray(f[s],np.int32) for s in ('owner','row','topic')]
    if not (row.shape==topic.shape and row.min()>=0 and row.max()<len(ids) and topic.min()>=0 and len(studio)==len(h)==len(ids)):raise ValueError('Invalid links')
    nt=int(topic.max()+1)
    predicates=list(db.execute('SELECT kind,label FROM topic ORDER BY id'))
    structure=np.array([(kind=='pair',kind=='title',len(label.split()) if kind=='title' else 0)
                        for kind,label in predicates],dtype='f')
    sign=-1 if task=='wishlist' else 1
    active=np.zeros(int(ids.max())+1,bool)
    for g, in db.execute('SELECT id FROM game WHERE available=1 AND id<=?',(int(ids.max()),)):active[g]=True
    scores={}
    for t in range(max(1,last-15),last+1):
        a=h[:,t].astype(float)
        if (a>=0).sum()<100:continue
        present=(h[:,t-1]>=0)&(a>=0)
        if not present.any():continue
        elapsed=(clocks[:,t].astype(float)-clocks[:,t-1])/3600
        activity=(a[present]!=h[present,t-1]).mean()
        age=t-np.argmax(h[:,:t+1]>=0,axis=1)
        studio_n=np.bincount(studio[present]+1,minlength=int(studio.max())+2)
        studio_up=np.bincount(studio[present&((a-h[:,t-1])*sign>0)]+1,minlength=len(studio_n))
        other=studio_n[studio+1]-1
        other_up=studio_up[studio+1]-(((a-h[:,t-1])*sign)>0)
        sister_rate=np.where(other>0,other_up/np.maximum(other,1),np.nan)
        for j in (t-1,t):
            if j>=0 and j<last and j not in scores:scores[j]=beat(h[:,j],h[:,j+1],sign)
        for span in (1,3,7):
            if t<span:continue
            past=h[:,t-span:t+1]
            ok=(past>=0).all(axis=1)
            if t==last:ok&=active[ids]
            if ok.sum()<50:continue
            g=np.ascontiguousarray(np.where(ok,(a-h[:,t-span])*sign,-1e18),np.float64)
            top=np.full((nt,WIDTH),-1,np.int32)
            count=np.zeros(nt,np.int32);members=np.zeros_like(count)
            pick(len(row),WIDTH,*[v.ctypes.data for v in (row,topic,studio,g,top,count,members)])
            groups=np.flatnonzero(top[:,3]>=0)
            if len(groups)==0:continue
            ix=top[groups];mask=ix>=0
            safe=np.where(mask,ix,0)
            def vals(v):return np.where(mask,v[safe],np.nan)
            def mean(v):return np.nanmean(vals(v),axis=1)
            def col(n):return np.full(len(ix),n)
            changes=vals(g)
            recent=(a-h[:,t-1])*sign
            peer=mean(scores[t-1])
            level=vals(np.log1p(np.maximum(a,0)))
            stats={s:col(float(task==s)) for s in TASKS}
            stats.update(days=col(span),size=np.log1p(members[groups]),coverage=count[groups]/members[groups],
                 studios=mask.sum(1),log_level=np.nanmean(level,axis=1),level_spread=np.nanstd(level,axis=1),
                 pace=np.nanmean(np.log1p(changes/span),axis=1),slowest=np.log1p(np.nanmin(changes,axis=1)/span),
                 median=np.log1p(np.nanmedian(changes,axis=1)/span),peak_share=changes[:,0]/np.nansum(changes,axis=1),
                 peer=peer,peer_sd=np.nanstd(vals(scores[t-1]),axis=1),today=mean(recent>0),
                 relative=np.nanmean(np.log1p(changes/np.maximum(vals(a),1)),axis=1))
            # Histories have uneven capture times, even when the UTC dates are consecutive.
            hours=(clocks[safe,t].astype(float)-clocks[safe,t-span])/3600.
            if np.any(hours[mask]<=0):raise ValueError('Nonchronological observations')
            stats.update(hours_since_last=mean(elapsed),window_hours=np.nanmean(np.where(mask,hours,np.nan),1),
                clock_pace=np.nanmean(np.log1p(changes*24/np.where(mask,hours,np.nan)),1),
                source_change_fraction=col(activity),history_days=mean(age),
                source_hours=col(np.median(elapsed[present])),capture_hour=mean((clocks[:,t]%86400)/3600.))
            stats.update(studio_depth=mean(np.log1p(np.maximum(other,0))),related_growth=mean(sister_rate),
                studio_breadth=mean(other>0),recent_entries=mean(age<=span),
                typical_gain=np.nanmedian(np.log1p(changes),axis=1),
                peer_leaders=mean(scores[t-1]>.5))
            segment=h[safe,t-span:t+1]
            jumps=np.diff(segment,axis=2)*sign
            stats['spike_ratio']=np.nanmean(np.where(mask,np.maximum(0,jumps).max(2)/np.maximum(1,np.maximum(0,jumps).sum(2)),np.nan),1)
            stats['reversal_days']=np.nanmean(np.where(mask,(jumps<0).mean(2),np.nan),1)
            for lag in (3,7,14):
                # Compute at cohort size. Future data is never used for feature construction.
                if t>=lag:
                    segment=h[safe,t-lag:t+1]
                    keep=(segment>=0).all(2)&mask
                    move=(segment[:,:,-1].astype(float)-segment[:,:,0])*sign
                    delta=np.diff(segment,axis=2)*sign
                    stats['pace'+str(lag)]=np.nanmean(np.where(keep,np.sign(move)*np.log1p(np.abs(move)/lag),np.nan),axis=1)
                    stats['regular'+str(lag)]=np.nanmean(np.where(keep,(delta>0).mean(2),np.nan),axis=1)
                else:stats['pace'+str(lag)]=stats['regular'+str(lag)]=col(np.nan)
            # Yesterday's closed UTC bucket avoids comparing an early morning
            # capture to another store's later capture on the same date.
            for source in TASKS:
                n,rate=markets.get((source,int(days[t])-1),([],[]))
                size=col(np.nan);breadth=col(np.nan)
                if len(n):
                    where=groups<len(n)
                    size[where]=np.log1p(n[groups[where]])
                    breadth[where]=rate[groups[where]]
                stats[source+'_pool']=size
                stats[source+'_breadth']=breadth
            stats.update(intersection=structure[groups,0],title_filter=structure[groups,1],
                         phrase_words=structure[groups,2],market_share=members[groups]/ok.sum(),
                         winner_share=mask.sum(1)/count[groups])
            x=np.column_stack(list(stats.values())).astype('f')
            current=np.where(mask,ids[safe],-1)
            if t==last:
                yield 'live',x,None,days[t],list(stats),groups,current,span
            else:
                # Only score groups with complete next-day observations. Never substitute zero for missing data.
                complete=(~mask|np.isfinite(scores[t][safe])).all(1)
                y=mean(scores[t])
                split='test' if t>=last-2 else 'val' if t==last-3 else 'train'
                yield split,x[complete],y[complete],days[t+1],list(stats),groups[complete],current[complete],span
def build(root,out):
    import sqlite3,warnings
    warnings.filterwarnings('ignore',message='Mean of empty slice')
    key=base64.b64decode((root/'key').read_bytes())
    # Use a separate transport key. No raw history files are sent to CI.
    keyfile=root/'trial'
    if not keyfile.exists():keyfile.write_bytes(base64.b64encode(os.urandom(32)))
    pick=c.CDLL(str(root/'pool.so')).pick
    pick.argtypes=[c.c_size_t,c.c_int]+[c.c_void_p]*7;pick.restype=None
    db=sqlite3.connect(f'file:{out}/discovery.db?mode=ro',uri=True)
    bag={}; labels=None
    context=markets(root,key)
    for task in TASKS:
        for kind,x,y,d,names,groups,ids,span in batches(root,task,db,pick,key,context):
            if labels is None:labels=names
            if labels!=names:raise ValueError('Unstable features')
            def add(k,v):bag.setdefault(kind+'_'+k,[]).append(v)
            add('x',x);add('day',np.full(len(x),d))
            if y is not None:add('y',y.astype('f'))
            if kind!='train':
                add('topic',groups);add('ids',ids)
        print(task,{k:sum(map(len,v)) for k,v in bag.items() if k.endswith('_x')},flush=True)
    arrays={k:np.concatenate(v) for k,v in bag.items()}
    if not arrays['train_day'].max()<arrays['val_day'].min()<=arrays['val_day'].max()<arrays['test_day'].min():raise ValueError('Time overlap')
    np.savez(root/'examples.npz',names=labels,**arrays)
    buf=io.BytesIO()
    np.savez_compressed(buf,names=labels,**{k:v for k,v in arrays.items() if k.startswith(('train_','val_')) and not k.endswith(('ids','topic'))})
    nonce=os.urandom(12)
    (root/'plans.bin').write_bytes(nonce+AESGCM(base64.b64decode(keyfile.read_bytes())).encrypt(nonce,buf.getvalue(),b'plans'))
    print('bytes',buf.tell(),flush=True)
if __name__=='__main__':build(*map(Path,sys.argv[1:]))
