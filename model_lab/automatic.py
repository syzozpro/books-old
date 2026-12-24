"""Build one locally ranked Board from zero or more catalog references."""
import argparse,hashlib,json,os,re,sqlite3,sys,tempfile
from collections import Counter,defaultdict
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
    if field not in ('score','peer'):raise ValueError('Invalid model status')
    # Topic membership constrains a seeded query. No seeds means the full universe.
    support=Counter();owners=defaultdict(set)
    for row in seeds:
        terms=json.loads(row['topics'])
        title=' '+' '.join(re.findall(r'[^\W_]+',row['title'].casefold()))+' '
        matches=[k for k,label in db.execute('SELECT DISTINCT t.id,t.label FROM topic t JOIN plan p ON p.topic=t.id WHERE t.id IN ('+
            ','.join('?'*len(terms))+')',terms) if ' '+label+' ' in title]
        support.update(matches or terms)
        for term in matches or terms:owners[term].add(row['id'])
    if seeds and not support:raise ValueError('No catalog topics found for those games.')
    ranked='SELECT p.*,t.label,w.observed FROM plan p JOIN topic t ON p.topic=t.id JOIN confirmation w USING(topic,metric,days) '
    if seeds:
        db.execute('CREATE TEMP TABLE requested(id INTEGER PRIMARY KEY,support INTEGER)')
        db.executemany('INSERT INTO requested VALUES(?,?)',support.items())
        ranked+='JOIN requested q ON p.topic=q.id ORDER BY q.support DESC,'
    else:ranked+='ORDER BY '
    ranked+='p.'+field+' DESC, p.topic,p.metric,p.days'
    def identity(title):return ''.join(c for c in title.casefold() if c.isalnum())
    seen={r['studio'] for r in seeds}
    titles={identity(r['title']) for r in seeds}
    chosen=[];topics=set();total=0;covered=set()
    def ordered():
        skipped=[]
        for candidate in db.execute(ranked):
            if seeds and len(covered)<len(seeds) and not owners[candidate['topic']]-covered:
                skipped.append(candidate)
                continue
            yield candidate
            if seeds and len(covered)==len(seeds) and skipped:
                yield from skipped
                skipped.clear()
        yield from skipped
    for r in ordered():
        if total>=limit and not (owners[r['topic']]-covered):continue
        # A preview must show real movement as well as modeled potential.
        if r['observed']<=.5 or r[field]<=.5:continue
        concept=(r['topic'],r['metric'] if seeds else None)
        if concept in topics:continue
        ids=list(map(int,r['ids'].split(',')))
        lookup={k:(s,identity(title)) for k,s,title in db.execute('SELECT id,studio,title FROM game WHERE available AND id IN ('+','.join('?'*len(ids))+')',ids)}
        keep=[];local=set()
        for g in ids:
            if g not in lookup:continue
            studio,title=lookup[g]
            if not title or title in local or title in titles or studio in seen:continue
            local.add(title);keep.append(g)
        if len(keep)<4 or (not seeds and len(keep)!=len(ids)):continue
        seen.update(lookup[g][0] for g in keep)
        titles.update(local)
        topics.add(concept)
        covered.update(owners[r['topic']])
        chosen.append(dict(r,keys=keep))
        total+=len(keep)
        if total>=limit and (len(covered)==len(seeds) or len(chosen)>=limit):break
    if not chosen:raise ValueError('No supported trends for that selection. Try a different group.')
    for row in seeds:
        if row['id'] not in covered:print('No eligible match in the shortlist for '+row['title'],file=sys.stderr)
    return chosen

def graph(choices,seeds,limit,stamp):
    nodes=[];edges=[];groups=[]
    def add(n,t,x,y,o,*links):
        nodes.append(dict(id=n,type=t,x=x,y=y,options=o))
        for link in links:edges.append([link[0],n,*link[1:]])
    def builtin(n,t,x,y,settings,*links):
        add(n,t,x,y,dict(values={k:json.dumps(v) for k,v in settings.items()}),*links)
    outputs=[]
    for i,row in enumerate(choices):
        y=100+i*360
        key='p'+str(i)
        ids=[key+'_'+x for x in ('topic','pace','positive','keep')]
        src,pace,pos,keep=ids
        label=' '.join(row['label'].split())[:54]
        metric=row['metric']
        title=f"{label} · {metric} · {row['days']}d"
        pin=dict(id='pool',name='Candidates',type='games',default=','.join(map(str,row['keys'])))
        outlet=dict(id='games',name='Games',type='games')
        # No executable text from the catalog is interpolated into the script.
        add(src,'custom',220,y,dict(runtime='javascript',name=label,inputs=[],output='Games',
            ports=dict(inputs=[pin],outputs=[outlet]),
            script='// Candidate snapshot '+stamp+'\nreturn games.filter(g => g.availability !== "removed");'))
        builtin(pace,'momentum',585,y,dict(metric=metric,days=row['days']),(src,'games','games'))
        builtin(pos,'compare',935,y+130,dict(operator='>',b=0),(pace,'value','a'))
        builtin(keep,'branch',1280,y,{},(pace,'games','games'),(pos,'result','condition'))
        outputs.append((keep,'true',''))
        groups.append(dict(id=key,name=title,color={'wishlist':'#ad94ff','reviews':'#73b6ef','installs':'#53c9b2'}[metric],members=ids))
    y=100+180*(len(choices)-1)
    if len(outputs)>1:
        add('combine','merge',1630,y,dict(mode='balanced' if len(seeds)>1 else 'priority',view='groups'),*outputs)
        outputs=[('combine',)]
    add('take','limit',1950,y,dict(count=limit),*outputs)
    add('out','output',2270,y,dict(mode='priority',view='games'),('take',))
    name='Discovery preview · '+(seeds[0]['title'] if len(seeds)==1 else str(len(seeds))+' games' if seeds else stamp)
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
    for row in choices:print(f"{row['label']} · {row['metric']} · {row['days']}d · {len(row['keys'])} games",file=sys.stderr)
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
