"""Build the private, offline experiment review page. No third-party assets or scripts."""
import json,sys,sqlite3
from html import escape
from pathlib import Path

out=Path(sys.argv[1])
read=lambda file:json.loads((out/file).read_text())
db=sqlite3.connect((out/'discovery.db').as_uri()+'?mode=ro',uri=True)
db.row_factory=sqlite3.Row
meta=read('evaluation.json')
graph=read('Boards/Auto-Trends.json')['graph']
nodes={n['id']:n['options'] for n in graph['nodes']}
groups=''
for i,g in enumerate(graph['groups'],1):
    members=[n for n in graph['nodes'] if n['id'] in g['members']]
    terms=[n['options']['value'] for n in members if n['type']=='category']
    kind='pair' if len(terms)==2 else 'tag'
    if not terms:
        terms=next(n['options']['terms'] for n in members if n['type']=='keywords')
        kind='title'
    opts=next(n['options']['values'] for n in members if n['type']=='momentum')
    duration=int(opts['days']);metric=json.loads(opts['metric'])
    data=db.execute('SELECT p.score,w.observed FROM plan p JOIN topic t ON t.id=p.topic JOIN confirmation w USING(topic,metric,days) WHERE t.label=? AND t.kind=? AND t.second=? AND p.metric=? AND p.days=?',(terms[0],kind,terms[1] if len(terms)>1 else '',metric,duration)).fetchone()
    steps=' → '.join(escape(n['type'].replace('_',' ').title()) for n in members)
    groups+=f"""<details><summary><span class="n">{i:02}</span><strong>{escape(' + '.join(terms))}</strong><span>{escape(metric)} · {duration}d</span><span>{kind}</span><b>{data['score']*100:.1f}</b></summary><p>{steps}</p><p>Observed peer score during the selected window &nbsp; {data['observed']*100:.1f}</p></details>"""
test=''
for last in meta['test']:
    test+=f"<tr><td>{last['day']}</td><td>{last['n']:,}</td><td>{last['pace']*100:.2f}</td><td>{last['recent_peer']*100:.2f}</td><td><b>{last['model']*100:.2f}</b></td></tr>"
html=f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>THE EYE · Discovery preview</title><style>
*{{box-sizing:border-box}}body{{background:#0b111d;color:#ebf1ff;font:15px/1.5 system-ui;margin:0}}main{{max-width:1050px;margin:auto;padding:45px 5% 80px}}header,li,section,footer{{display:flex;gap:16px;align-items:center;justify-content:space-between;flex-wrap:wrap}}header{{border-bottom:1px solid #354256;padding-bottom:19px;color:#99ffd6;font-size:12px;font-weight:700;letter-spacing:1.6px}}h1{{margin:30px 0 8px;letter-spacing:-.05em;font-size:clamp(34px,5vw,52px)}}h2{{margin:36px 0 8px;letter-spacing:-.025em}}p,small,summary span{{color:#b4c7df}}p{{max-width:80ch;margin:6px 0 15px}}section{{background:#172539;border:1px solid #304567;border-radius:16px;margin-top:24px;padding:22px}}section strong{{display:block;font-size:24px}}a{{color:#a0cbff}}section a{{background:#73e6c1;color:#092426;text-decoration:none;border-radius:9px;font-weight:700;padding:12px 17px}}b{{color:#74e7c1}}details,.scroll{{background:#121d2d;border:1px solid #283a53;border-radius:12px;margin:9px 0}}details[open]{{border-color:#5d85bc}}summary{{cursor:pointer;display:grid;grid-template-columns:30px 1fr 24% 18% 45px;align-items:center;gap:12px;padding:16px}}summary strong{{font-size:16px;text-transform:capitalize;overflow-wrap:anywhere}}summary b{{text-align:right}}.n{{font-size:12px;color:#83b9ff}}ol,details p{{padding:0 22px}}li{{padding:9px 0;border-top:1px solid #26384f}}.scroll{{overflow:auto}}table{{border-collapse:collapse;width:100%;text-align:left;font-variant-numeric:tabular-nums}}th,td{{padding:13px;white-space:nowrap}}th{{color:#afc3df;font-size:13px}}td{{border-top:1px solid #26384f}}aside{{margin-top:20px;border-left:3px solid #e9b567;padding:13px 18px;background:#211f24}}footer{{margin-top:30px}}@media(max-width:610px){{summary{{grid-template-columns:23px 1fr 45px}}summary span:not(.n){{display:none}}}}
</style><main><header><span>THE EYE &nbsp; / &nbsp; DISCOVERY LAB</span><span>SNAPSHOT &nbsp; {meta['snapshot']}</span></header>
<h1>Trends without a seed game</h1>
<p>Press Return with the game field empty to scan the saved catalog. Enter game links or IDs to focus the search. The generator writes one Board file for each selection.</p>
<section><div><small>Candidate plans</small><strong>{meta['plans']:,}</strong></div><div><small>Topics selected</small><strong>{len(graph['groups'])}</strong></div><div><small>Result limit</small><strong>{nodes['take']['count']}</strong></div><a href="Boards/Auto-Trends.json" download>Download Board ↓</a></section>
<h2>Inside this live Board</h2><p>Each branch searches the catalog again on refresh. Expand it to see the editable steps. The green score estimates the next-day percentile among similar-size games on the same store. It is not a probability of going viral.</p>
{groups}
<h2>Historical replay</h2><p>Each column shows the next-day peer score of the top 1% of rules selected by that method, before applying the final result limit. Higher is better.</p>
<div class="scroll"><table><tr><th>Target day</th><th>Rules</th><th>Raw pace</th><th>Prior peer rank</th><th>Learned ranking</th></tr>{test}</table></div>
<aside>Research preview. Both replay dates were used in earlier experiments. New dates are needed to measure performance on unseen data.</aside>
<h2>What updates automatically</h2>
<p>The model learned from {meta['selected']['train']:,} examples through {meta['trained_through']}. Its {len(meta['features'])} inputs include time between observations, spikes, developer activity and the shape of each rule. Twelve configurations were compared on {meta['validated_on']}.</p>
<p>Rules are chosen when you generate the Board. Refresh data in Board to pick up new matching games and rerank momentum. Each branch keeps up to ten growing games from distinct studios. Regenerate to change the rules. Training and the server pipeline remain separate.</p>
<p>Launch dates are reference context only. The training sources cover Steam wishlist ranks and reviews and Google Play installs. There is insufficient history for Apple, Microsoft or itch.io forecasts.</p>
<footer><a href="evaluation.json">Metrics and inputs</a><a href="https://github.com/syzozpro/books-old/actions/runs/{meta['run']}">GitHub training</a></footer></main></html>"""
(out/'Report.html').write_text(html)
