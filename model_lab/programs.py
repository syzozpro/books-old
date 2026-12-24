"""Search a typed subset of Board. Replay uses only history through the decision day."""
from math import log1p,log2,copysign,isfinite
from itertools import zip_longest,chain
from random import Random
from functools import lru_cache

METRICS=('wishlist','installs','reviews')
RANKS=('momentum','acceleration','breakout')
OPS=RANKS+('sort_games','positive','unique','limit')
FIELDS=list(METRICS)+['branches','priority','intersection','global_ops','window','max_window','multiple',
    'depth','retention','source_count','output_count','studio_ratio','matched_fraction']+list(OPS)
STATS=['peer','observed','level','daily','weekly','change','rising','active','days','relative']
FIELDS+=[k+'_'+stat for k in STATS for stat in ('avg','first','weighted','range')]

def pace(h,start,end):
    while start<end and h[start]<0:start+=1
    while end>start and h[end]<0:end-=1
    if end<=start:return None,None
    return (h[end]-h[start])/(end-start),(start+end)/2

def signal(hist,sign,kind,d,multiple):
    t=len(hist)-1
    if t<d:return None
    a,u=pace(hist,t-d,t)
    if a is None:return None
    if kind=='momentum':return sign*a
    if t<2*d:return None
    b,v=pace(hist,t-2*d,t-d)
    if b is None:return None
    if kind=='acceleration':return sign*(a-b)/(u-v)
    value=sign*a-max(0,sign*b)*multiple
    return value if value>0 else None

def discount(i):return 1/log2(2+i)

def objective(order,records,tomorrow):
    # Missing observations are not losses. Each studio can contribute once.
    seen=set();gain=0.;mass=0.
    for i,key in enumerate(order):
        studio=records[key][0];p=tomorrow[key]
        if studio in seen or not isfinite(p):continue
        seen.add(studio)
        w=discount(i)
        gain+=w*(p-.5);mass+=w
    return .5+gain/(1+mass) if mass else None

def describe(record):
    _,peer,h,metric=record
    sign=-1 if metric=='wishlist' else 1
    def span(d):
        return (pace(h,max(0,len(h)-1-d),len(h)-1)[0] or 0)*sign
    a=span(1);b=span(7)
    def scale(v):return copysign(log1p(abs(v)),v)
    return (peer if isfinite(peer) else .5,float(isfinite(peer)),log1p(h[-1]),scale(a),
        scale(b),scale(a-b),a>0,b>0,sum(x>=0 for x in h),scale(a/(1+h[-1])))

def proposals(sources,records,budget,required=(),owners=None,seed=0,aliases=None):
    rng=Random(seed)
    @lru_cache(None)
    def measure(key,op,d,m):
        _,_,h,metric=records[key]
        return signal(h,-1 if metric=='wishlist' else 1,op,d,m)
    @lru_cache(None)
    def info(key):return describe(records[key])
    @lru_cache(None)
    def weights(n):
        w=list(map(discount,range(n)))
        return w,sum(w)
    def transform(items,metric,variants=None):
        ops=[]
        if not items:return items,ops
        if metric:
            span=len(records[items[0]][2])-1
            ranks=[None,'sort_games']
            if span:ranks+=['momentum']
            if span>=2:ranks+=['acceleration','breakout']
            op=rng.choice(ranks)
            if op=='sort_games':
                asc=rng.choice([True,False])
                out=sorted(items,key=lambda k:records[k][2][-1],reverse=not asc)
                if out!=items:
                    ops.append((op,metric,'ascending' if asc else 'descending'))
                    items=out
            elif op:
                d=rng.randint(1,span if op=='momentum' else span//2)
                m=round(rng.uniform(1,3),2) if op=='breakout' else 1
                scores={k:measure(k,op,d,m) for k in items}
                out=sorted([k for k in items if scores[k] is not None],key=scores.get,reverse=True)
                ops.append((op,metric,d,m))
                if op!='breakout' and rng.getrandbits(1) and any(scores[k]<=0 for k in out):
                    out=[k for k in out if scores[k]>0]
                    ops.append(('positive',))
                items=out
        order=['unique','limit'];rng.shuffle(order)
        for op in order:
            if len(items)<2 or not rng.getrandbits(1):continue
            if variants is not None:variants.append((items,ops.copy()))
            if op=='unique':
                seen=set()
                out=[k for k in items if records[k][0] not in seen and not seen.add(records[k][0])]
                if len(out)<len(items):ops.append((op,));items=out
            else:
                n=rng.randint(1,len(items)-1)
                items=items[:n];ops.append((op,n))
        return items,ops
    done=set()
    for j in range(budget):
        if j<len(sources):idx=[j]
        else:idx=rng.sample(range(len(sources)),rng.randint(1,len(sources)))
        if required:
            missing=set(required)
            for i in idx:missing-=owners[i]
            for i in sorted(set(range(len(sources)))-set(idx),key=lambda k:-len(owners[k]&missing)):
                if owners[i]&missing:idx.append(i);missing-=owners[i]
            if missing:continue
        metrics={records[sources[k][0]][3] for k in idx}
        mode=rng.choice(['balanced','priority']) if len(idx)>1 else 'balanced'
        if len(idx)==2 and len(metrics)==1 and rng.randrange(3)==0:mode='intersection'
        parts=[];lists=[];variants=[] if aliases is not None else None
        global_rank=len(idx)>1 and len(metrics)==1 and rng.getrandbits(1)
        for i in idx:
            items=sources[i]
            items,ops=(items,[]) if global_rank or j<len(sources) else transform(items,records[items[0]][3],variants if len(idx)==1 else None)
            if not items:break
            parts.append((i,ops));lists.append(items)
        if len(lists)!=len(idx):continue
        if mode=='intersection':
            common=set(lists[1])
            out=[k for k in lists[0] if k in common]
            if not out:continue
        else:
            seq=chain.from_iterable(zip_longest(*lists)) if mode=='balanced' else chain.from_iterable(lists)
            if aliases and {'wishlist','reviews'}<=metrics:
                combined={}
                for k in seq:
                    if k is not None:combined.setdefault(aliases.get(k,k),k)
                out=list(combined.values())
            else:out=list(dict.fromkeys(k for k in seq if k is not None))
        post=[]
        if len(idx)>1 and (global_rank or rng.getrandbits(1)):
            out,post=transform(out,next(iter(metrics)) if global_rank else None,variants)
        if not out:continue
        # At inference compare final refinements to their actual uncut predecessors.
        candidates=[(parts,post,out,lists)]
        for raw,ops in variants or ():
            if not raw:continue
            if len(idx)==1:candidates.append(([(idx[0],ops)],[],raw,[raw]))
            else:candidates.append((parts,ops,raw,lists))
        for parts,post,out,lists in candidates:
            plan=(parts,mode,post)
            sig=repr(plan)
            if sig in done:continue
            done.add(sig)
            ops=[o for _,os in parts for o in os]+post
            kinds=[o[0] for o in ops]
            days=[o[2] for o in ops if o[0] in RANKS]
            total=sum(len(sources[i]) for i in idx)
            n=len(out)
            f=[sum(records[sources[i][0]][3]==m for i in idx)/len(idx) for m in METRICS]
            f.extend([len(idx),mode=='priority',mode=='intersection',len(post),sum(days)/max(1,len(days)),
                max(days,default=0),max((o[3] for o in ops if o[0]=='breakout'),default=0),
                len(ops),n/total,log1p(total),log1p(n),len({records[k][0] for k in out})/n,
                len(set(chain.from_iterable(lists)))/total])
            f.extend(kinds.count(k) for k in OPS)
            w,mass=weights(n)
            for vals in zip(*map(info,out)):
                f.extend([sum(vals)/n,vals[0],sum(x*y for x,y in zip(vals,w))/mass,max(vals)-min(vals)])
            yield plan,out,f
