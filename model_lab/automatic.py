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

def exclusions(db,r):
    """Find short exclusions that exactly reproduce the saved title membership."""
    term=r['label']
    token=re.compile(r'[^\W_]'+re.escape(term)+r'|'+re.escape(term)+r'[^\W_]')
    want=[];reject=[]
    for title,topics in db.execute('SELECT title,topics FROM game WHERE available AND instr(lower(title),?)',(term,)):
        (want if r['topic'] in json.loads(topics) else reject).append(title.casefold())
    parts={w for t in reject for w in token.findall(t)}
    parts={w for w in parts if not any(w in t for t in want)}
    if not parts or any(not any(w in t for w in parts) for t in reject):return []
    return sorted(parts)

def choose(db,seeds,field,width):
    """Retrieve high-scoring rules. Width bounds the search, never the Board result."""
    import math
    from programs import METRICS
    if field not in ('score','peer'):raise ValueError('Invalid model status')
    owners=defaultdict(set)
    for i,s in enumerate(seeds):
        for k in json.loads(s['topics']):owners[k].add(i)
    sql="""SELECT p.*,t.label,t.kind,t.second,t.support,w.observed FROM plan p
            JOIN topic t ON p.topic=t.id JOIN confirmation w USING(topic,metric,days) """
    if seeds:
        db.execute('CREATE TEMP TABLE requested(id INTEGER PRIMARY KEY)')
        db.executemany('INSERT INTO requested VALUES(?)',((k,) for k in owners))
        sql+=' JOIN requested q ON p.topic=q.id '
    # Skip oversized historical queries before generation instead of truncating a live stream.
    sql+=" WHERE (p.metric='wishlist' OR t.support<=5000) AND w.observed IS NOT NULL "
    fallback=sql
    sql+=' AND NOT EXISTS (SELECT 1 FROM replay.collisions c WHERE c.topic=p.topic AND c.metric=p.metric) '
    sql+=' ORDER BY p.'+field+' DESC,p.topic,p.metric,p.days'
    ranked=db.execute(sql)
    if seeds:
        population=db.execute('SELECT COUNT(*) FROM game').fetchone()[0]
        def objective(r):
            return r[field]*math.log1p(population/r['support'])*len(owners[r['topic']])
        ranked=sorted(ranked,key=objective,reverse=True)
    chosen=[];seen=set();covered=set();counts=defaultdict(int)
    for r in ranked:
        key=(r['topic'],r['metric'])
        if key in seen:continue
        if counts[r['metric']]>=width and not owners[r['topic']]-covered:continue
        chosen.append(dict(r));seen.add(key)
        counts[r['metric']]+=1
        covered.update(owners[r['topic']])
        if all(counts[m]>=width for m in METRICS) and len(covered)==len(seeds):break
    if len(covered)<len(seeds):
        for r in sorted(db.execute(fallback+" AND t.kind='title'"),key=objective,reverse=True):
            if not owners[r['topic']]-covered or r['topic'] in seen:continue
            seen.add(r['topic'])
            terms=exclusions(db,r)
            if not terms:continue
            chosen.append(dict(r,exclude=terms))
            covered.update(owners[r['topic']])
            if len(covered)==len(seeds):break
    if not chosen:raise ValueError('No supported trends for that selection. Try a different group.')
    return chosen

def graph(choices,seeds,limit,plan):
    nodes=[];edges=[];groups=[]
    parts,mode,post=plan
    def add(n,t,x,y,o,*links):
        nodes.append(dict(id=n,type=t,x=x,y=y,options=o))
        def builtin(k):return next(a['type'] for a in nodes if a['id']==k) in (
            'momentum','acceleration','breakout','unique','intersection','difference','compare','branch','sort_games')
        for link in links:
            src=link[0]
            if len(link)>1:edges.append([src,n,*link[1:]])
            elif builtin(n) or builtin(src):
                port='true' if src.endswith('_keep') else 'games'
                edges.append([src,n,port if builtin(src) else '','games' if builtin(n) else ''])
            else:edges.append([src,n])
    def builtin(n,t,x,y,settings,*links):
        add(n,t,x,y,dict(values={k:json.dumps(v) for k,v in settings.items()}),*links)
    def chain(prev,ops,x,y):
        for op,*args in ops:
            n='v'+str(len(nodes))
            if op=='positive':
                builtin(n,'compare',x,y+150,dict(operator='>',b=0),(prev,'value','a'))
                x+=380
                builtin(n+'_keep','branch',x,y,{},(prev,'games','games'),(n,'result','condition'))
                n+='_keep'
            elif op=='limit':add(n,'limit',x,y,dict(count=args[0]),(prev,))
            else:
                if op=='unique':opts=dict(field='developer')
                elif op=='sort_games':opts=dict(field=args[0],direction=args[1])
                else:
                    opts=dict(metric=args[0],days=args[1])
                    if op=='breakout':opts['multiple']=args[2]
                builtin(n,op,x,y,opts,(prev,))
            prev=n;x+=410
        return prev,x
    outputs=[]
    for i,(ridx,ops) in enumerate(parts):
        r=choices[ridx]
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
        x=1150 if r['second'] else 830
        terms=r.get('exclude',[])
        for a in range(0,len(terms),20):
            bad=key+'_omit'+str(a)
            add(bad,'keywords',x,y+160,dict(terms=terms[a:a+20],match='any',field='title'),(prev,))
            builtin(bad+'_diff','difference',x+340,y,{},(prev,'games' if a else '','a'),(bad,'','b'))
            prev=bad+'_diff';x+=735
        prev,_=chain(prev,ops,x,y)
        outputs.append((prev,))
        name=' + '.join(filter(None,[r['label'],r['second']]))[:54]
        groups.append(dict(id=key,name=f"{name} · {metric}",
            color={'wishlist':'#ad94ff','reviews':'#73b6ef','installs':'#53c9b2'}[metric],
            members=[n['id'] for n in nodes[start:]]))
    y=120+240*(len(parts)-1)
    x=max(n['x'] for n in nodes)+430
    if mode=='intersection':
        def wire(port,pin):
            src=port[0];typ=next(n['type'] for n in nodes if n['id']==src)
            return (src,'true' if typ=='branch' else '' if typ in ('category','keywords','limit') else 'games',pin)
        builtin('both','intersection',x,y,{},wire(outputs[0],'a'),wire(outputs[1],'b'))
        outputs=[('both',)];x+=410;mode='balanced'
    if post or limit is not None:
        if len(outputs)>1:
            add('combine','merge',x,y,dict(mode=mode,view='groups'),*outputs)
            outputs=[('combine',)];x+=370
        prev,x=chain(outputs[0][0],post,x,y)
        if limit is not None:
            add('requested','limit',x,y,dict(count=limit),(prev,))
            prev='requested';x+=350
        outputs=[(prev,)]
    add('out','output',x,y,dict(mode=mode,view='games'),*outputs)
    name='Live discovery · '+(seeds[0]['title'] if len(seeds)==1 else str(len(seeds))+' games' if seeds else 'Automatic')
    return dict(format='the-eye-flow',version=1,name=name[:80],graph=dict(version=3,nodes=nodes,edges=edges,groups=groups))

def create(raw,folder,limit=None,preview=False,budget=320):
    from search import solve
    if limit is not None and not 1<=limit<=10000000:raise ValueError('Invalid Take first count.')
    if budget<1:raise ValueError('Search budget must be positive.')
    meta=json.loads((HOME/'evaluation.json').read_text())
    db=sqlite3.connect((HOME/'discovery.db').as_uri()+'?mode=ro',uri=True)
    db.row_factory=sqlite3.Row
    db.execute('ATTACH ? AS replay',((HOME/'replay.db').as_uri()+'?mode=ro',))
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
        choices=choose(db,seeds,field,4)
    finally:db.close()
    choices,plan,tested=solve(HOME,choices,seeds,budget)
    flow=graph(choices,seeds,limit,plan)
    print(f'Evaluated {tested} candidate graphs.',file=sys.stderr)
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
    parser.add_argument('--limit',type=int,help='Optional explicit final cap')
    parser.add_argument('--budget',type=int,default=320,help='Graph search trials')
    parser.add_argument('--output',type=Path,default=HOME/'Boards')
    parser.add_argument('--preview',action='store_true',help='Generate a model-ranked research Board even if evaluation was mixed.')
    args=parser.parse_args()
    try:print(create(args.seeds,args.output,args.limit,args.preview,args.budget))
    except ValueError as e:sys.exit(str(e))
