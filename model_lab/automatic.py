"""Build one locally ranked Board from zero or more catalog references."""
import argparse,hashlib,json,os,re,sqlite3,sys,tempfile
from collections import defaultdict
from pathlib import Path
from urllib.parse import urlparse,parse_qs
HOME=Path(__file__).resolve().parent

def reference(db,raw):
    key=raw.strip()
    url=urlparse(key)
    if url.hostname=='store.steampowered.com':
        match=re.search(r'/app/(\d+)',url.path)
        if match:key='steam:'+match[1]
    elif url.hostname=='apps.apple.com':
        match=re.search(r'/id(\d+)',url.path)
        if match:key='ios:'+match[1]
    elif url.hostname=='play.google.com':key=parse_qs(url.query).get('id',[''])[0]
    if key.isdecimal():key='steam:'+key
    game=db.execute('SELECT * FROM game WHERE package=?',(key,)).fetchone()
    if not game:raise ValueError('Unknown saved game. Check the package or store ID.')
    return game

def choose(db,seeds,limit,field):
    """Rank executable predicates, never games. References influence relevance only."""
    import math
    if field not in ('score','peer'):raise ValueError('Invalid model status')
    owners=defaultdict(set)
    words=defaultdict(set)
    support={}
    for i,s in enumerate(seeds):
        for k in json.loads(s['topics']):owners[k].add(i)
    sql="""SELECT p.*,t.label,t.kind,t.second,t.support,w.observed FROM plan p
            JOIN topic t ON p.topic=t.id JOIN confirmation w USING(topic,metric,days) """
    if seeds:
        db.execute('CREATE TEMP TABLE requested(id INTEGER PRIMARY KEY)')
        db.executemany('INSERT INTO requested VALUES(?)',((k,) for k in owners))
        sql+=' JOIN requested q ON p.topic=q.id '
        for label,kind,count,key in db.execute('SELECT label,kind,support,t.id FROM topic t JOIN requested q USING(id)'):
            if kind=='title':words[label].update(owners[key])
            elif kind=='tag':support[label]=count
    else:
        sql+=' JOIN discovery d USING(topic,metric,days) WHERE d.method=? ORDER BY d.position'
    if seeds:sql+=' WHERE w.observed>0.5 AND p.'+field+'>0.5 ORDER BY p.'+field+' DESC,p.topic,p.metric,p.days'
    def fields(r):
        return {r['label'],r['second']}-{''}
    def objective(r):
        # Inverse frequency downweights ubiquitous attributes. A title term backed
        # by an actual tag is stronger evidence than the same word on its own.
        attrs=fields(r)
        ids=owners[r['topic']]
        agreement=sum(len(words[a]&ids) for a in attrs if a in support)
        info=sum(math.log1p(population/support[a]) for a in attrs if a in support)
        if not info:info=math.log1p(population/r['support'])
        return (r[field]-.5)*info*(len(ids)+agreement)
    ranked=db.execute(sql,() if seeds else (field,))
    if seeds:
        population=db.execute('SELECT COUNT(*) FROM game').fetchone()[0]
        ranked=sorted(ranked,key=objective,reverse=True)
    used=[];chosen=[];covered=set();capacity=0
    def order():
        deferred=[]
        for r in ranked:
            if len(covered)<len(seeds) and not (owners[r['topic']]-covered):
                deferred.append(r)
                continue
            yield r
            if len(covered)==len(seeds) and deferred:
                yield from deferred
                deferred.clear()
        yield from deferred
    for r in order():
        attrs=fields(r)
        if seeds and r['kind']=='tag' and r['label'].startswith('game_') and owners[r['topic']]<=covered:
            # A store-wide genre is a fallback for an otherwise uncovered seed.
            continue
        if any((attrs<=old or old<=attrs) and r['metric']==m for old,m in used) and not (owners[r['topic']]-covered):continue
        if seeds and r['kind']=='title' and not attrs.intersection(support):
            # Require corroboration for a solitary word when a taxonomy match exists.
            if len(r['label'].split())==1 and owners[r['topic']]<=covered and support:continue
        chosen.append(dict(r))
        used.append((attrs,r['metric']));covered.update(owners[r['topic']])
        capacity+=r['breadth']
        if (capacity>=limit and len(covered)==len(seeds)) or len(chosen)>=min(limit,10):break
    if not chosen:raise ValueError('No supported trends for that selection. Try a different group.')
    for i,s in enumerate(seeds):
        if i not in covered:print('No eligible rule in the shortlist for '+s['title'],file=sys.stderr)
    return chosen

def graph(choices,seeds,limit,stamp):
    """Compile only editable native Board sources, filters and runtime calculations."""
    nodes=[];edges=[];groups=[]
    def add(n,t,x,y,o,*links):
        nodes.append(dict(id=n,type=t,x=x,y=y,options=o))
        for link in links:edges.append([link[0],n,*link[1:]])
    def builtin(n,t,x,y,settings,*links):
        add(n,t,x,y,dict(values={k:json.dumps(v) for k,v in settings.items()}),*links)
    outputs=[]
    for i,r in enumerate(choices):
        y=120+i*480
        key='p'+str(i)
        start=len(nodes)
        metric=r['metric']
        src=key+'_source'
        if metric=='wishlist':
            add(src,'wishlists',100,y,dict(order='primary'))
        else:
            platform,order={'installs':('mobile','installs_desc'),'reviews':('windows','rating_count_desc')}[metric]
            options=dict(platform=platform,order=order,availability='live',category='game')
            # Use the indexed catalog search before checking the title column.
            if r['kind']=='title' and len(r['label'].encode())<=200:
                options['q']=r['label']
            add(src,'catalog',100,y,options)
        prev=src
        for j,term in enumerate(filter(None,(r['label'],r['second']))):
            n=key+'_match'+str(j)
            if r['kind']=='title':
                add(n,'keywords',420,y,dict(terms=[term],match='all',field='title'),(prev,))
            else:
                add(n,'category',420+j*310,y,dict(value=term),(prev,))
            prev=n
        # Keep large history reads bounded after both filters. This cap never
        # limits which IDs may enter the source, and is visible on the canvas.
        if metric!='wishlist' and r['support']>5000:
            add(key+'_bound','limit',1040,y,dict(count=5000),(prev,))
            prev=key+'_bound'
        x=1440 if prev.endswith('_bound') else (1140 if r['second'] else 835)
        pace,pos,keep,one,top=[key+'_'+a for a in ('pace','positive','keep','studio','top')]
        builtin(pace,'momentum',x,y,dict(metric=metric,days=r['days']),(prev,'','games'))
        builtin(pos,'compare',x+365,y+155,dict(operator='>',b=0),(pace,'value','a'))
        builtin(keep,'branch',x+690,y,{},(pace,'games','games'),(pos,'result','condition'))
        builtin(one,'unique',x+1060,y,dict(field='developer'),(keep,'true','games'))
        add(top,'limit',x+1380,y,dict(count=min(limit,10)),(one,'games',''))
        outputs.append((top,))
        name=' + '.join(filter(None,[r['label'],r['second']]))[:54]
        groups.append(dict(id=key,name=f"{name} · {metric} · {r['days']}d",
            color={'wishlist':'#ad94ff','reviews':'#73b6ef','installs':'#53c9b2'}[metric],
            members=[n['id'] for n in nodes[start:]]))
    y=120+240*(len(choices)-1)
    x=max(n['x'] for n in nodes)+375
    if len(outputs)>1:
        add('combine','merge',x,y,dict(mode='balanced',view='groups'),*outputs)
        outputs=[('combine',)]
        x+=315
    add('take','limit',x,y,dict(count=limit),*outputs)
    add('out','output',x+315,y,dict(mode='priority',view='games'),('take',))
    name='Live discovery · '+(seeds[0]['title'] if len(seeds)==1 else str(len(seeds))+' games' if seeds else 'Automatic')
    return dict(format='the-eye-flow',version=1,name=name[:80],graph=dict(version=3,nodes=nodes,edges=edges,groups=groups))

def create(raw,folder,limit,preview=False):
    if not 1<=limit<=40:raise ValueError('Select 1–40 games.')
    meta=json.loads((HOME/'evaluation.json').read_text())
    db=sqlite3.connect((HOME/'discovery.db').as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    try:
        byid={}
        for item in raw:
            for text in re.split(r'[,\s]+',item):
                if not text:continue
                row=reference(db,text)
                byid[row['id']]=row
        seeds=[byid[k] for k in sorted(byid)]
        for seed in seeds:
            status,delta=db.execute('SELECT status,days_from_snapshot FROM timing WHERE id=?',(seed['id'],)).fetchone()
            if status=='upcoming':
                timing='date unannounced' if delta is None else (f'in {delta} days' if delta>0 else 'scheduled today' if delta==0 else 'date needs verification')
            else:timing=f'catalog date {abs(delta)} days ago' if delta is not None and delta<=0 else 'date needs verification'
            print(f"{seed['title']} · {timing} as of {meta['snapshot']}",file=sys.stderr)
        field='score' if meta['passed'] or preview else 'peer'
        choices=choose(db,seeds,limit,field)
    finally:db.close()
    flow=graph(choices,seeds,limit,meta['snapshot'])
    name='Auto-Trends' if not seeds else 'Discovery-'+hashlib.sha256(','.join(s['package'] for s in seeds).encode()).hexdigest()[:10]
    folder.mkdir(parents=True,exist_ok=True)
    file=folder/(name+'.json')
    content=json.dumps(flow,indent=2,ensure_ascii=False,allow_nan=False)
    with tempfile.NamedTemporaryFile('w',encoding='utf-8',dir=folder,delete=False) as f:f.write(content)
    os.replace(f.name,file)
    print('Model-ranked plans' if meta['passed'] else 'Experimental model · manual review' if preview else 'Observed trends · model held for review',file=sys.stderr)
    for group in flow['graph']['groups']:print(group['name'],file=sys.stderr)
    return file

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('seeds',nargs='*',help='Optional Steam IDs, saved packages or store links')
    parser.add_argument('--limit',type=int,default=25)
    parser.add_argument('--output',type=Path,default=HOME/'Boards')
    parser.add_argument('--preview',action='store_true',help='Generate a model-ranked research Board even if evaluation was mixed.')
    args=parser.parse_args()
    try:print(create(args.seeds,args.output,args.limit,args.preview))
    except ValueError as e:sys.exit(str(e))
