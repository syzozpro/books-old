"""Build the private, offline experiment review page. No third-party assets or scripts."""
import json,sys,sqlite3
from html import escape
from pathlib import Path

out=Path(sys.argv[1])
read=lambda file:json.loads((out/file).read_text())
meta=read('replay.json')
u=meta['utility']
groups=''
files=[out/'Boards/Auto-Trends.json']+sorted((out/'Website tests').glob('Discovery-*.json'))
for i,file in enumerate(files,1):
    data=read(file)
    graph=data['graph'];nodes=graph['nodes']
    title=escape(data['name'].split(' · ',1)[-1])
    link=escape(str(file.relative_to(out)).replace(' ','%20'))
    sources=' &nbsp; / &nbsp; '.join(escape(g['name']) for g in graph['groups'])
    steps=' → '.join(escape(n['type'].replace('_',' ').title())+(' '+str(n['options']['count']) if n['type']=='limit' else '') for n in nodes)
    groups+=f"""<details><summary><span class="n">{i:02}</span><strong>{title}</strong><span>{len(graph['groups'])} sources</span><span>{len(nodes)} nodes</span><b>＋</b></summary><p>{sources}</p><p>{steps}</p><p><a href="{link}" download>Download JSON ↓</a></p></details>"""
html=f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>THE EYE · Discovery preview</title><style>
*{{box-sizing:border-box}}body{{background:#0b111d;color:#ebf1ff;font:15px/1.5 system-ui;margin:0}}main{{max-width:1050px;margin:auto;padding:45px 5% 80px}}header,li,section,footer{{display:flex;gap:16px;align-items:center;justify-content:space-between;flex-wrap:wrap}}header{{border-bottom:1px solid #354256;padding-bottom:19px;color:#99ffd6;font-size:12px;font-weight:700;letter-spacing:1.6px}}h1{{margin:30px 0 8px;letter-spacing:-.05em;font-size:clamp(34px,5vw,52px)}}h2{{margin:36px 0 8px;letter-spacing:-.025em}}p,small,summary span{{color:#b4c7df}}p{{max-width:80ch;margin:6px 0 15px}}section{{background:#172539;border:1px solid #304567;border-radius:16px;margin-top:24px;padding:22px}}section strong{{display:block;font-size:24px}}a{{color:#a0cbff}}section a{{background:#73e6c1;color:#092426;text-decoration:none;border-radius:9px;font-weight:700;padding:12px 17px}}b{{color:#74e7c1}}details,.scroll{{background:#121d2d;border:1px solid #283a53;border-radius:12px;margin:9px 0}}details[open]{{border-color:#5d85bc}}summary{{cursor:pointer;display:grid;grid-template-columns:30px 1fr 24% 18% 45px;align-items:center;gap:12px;padding:16px}}summary strong{{font-size:16px;text-transform:capitalize;overflow-wrap:anywhere}}summary b{{text-align:right}}.n{{font-size:12px;color:#83b9ff}}ol,details p{{padding:0 22px}}li{{padding:9px 0;border-top:1px solid #26384f}}.scroll{{overflow:auto}}table{{border-collapse:collapse;width:100%;text-align:left;font-variant-numeric:tabular-nums}}th,td{{padding:13px;white-space:nowrap}}th{{color:#afc3df;font-size:13px}}td{{border-top:1px solid #26384f}}aside{{margin-top:20px;border-left:3px solid #e9b567;padding:13px 18px;background:#211f24}}footer{{margin-top:30px}}@media(max-width:610px){{summary{{grid-template-columns:23px 1fr 45px}}summary span:not(.n){{display:none}}}}
</style><main><header><span>THE EYE &nbsp; / &nbsp; DISCOVERY LAB</span><span>SNAPSHOT &nbsp; {meta['test_day']}</span></header>
<h1>Blueprint search</h1>
<p>Open Generate Blueprint.command and press Return for automatic discovery. Enter one or more game IDs or links to focus the search. Import the resulting JSON file in Board.</p>
<section><div><small>Training examples</small><strong>{meta['training']:,}</strong></div><div><small>Test searches</small><strong>{meta['queries']}</strong></div><div><small>Model utility</small><strong>{u['model']:.3f}</strong></div><a href="Boards/Auto-Trends.json" download>Automatic Board ↓</a></section>
<h2>Example blueprints</h2><p>Expand an example to inspect its topics and nodes. On refresh each Board searches the live catalog. Run the generator again to choose a new strategy from the saved snapshot.</p>
{groups}
<h2>Next-day replay</h2><p>Each method picked a graph for the same historical queries. The score rewards growth relative to peers of a similar size. Higher placements count more, each studio counts once, and tiny lists are pulled toward neutral (0.5).</p>
<div class="scroll"><table><tr><th>Outcome day</th><th>Average graph</th><th>Prior peer rank</th><th>Daily pace</th><th>Model</th></tr><tr><td>{meta['test_day']}</td><td>{u['average']:.3f}</td><td>{u['peer_weighted']:.3f}</td><td>{u['daily_weighted']:.3f}</td><td><b>{u['model']:.3f}</b></td></tr></table></div>
<aside>Research preview. This score measures historical performance. One test day cannot establish future results or the probability of a viral hit. Previous experiments used this date.</aside>
<h2>How it works</h2>
<p>The first model retrieves topics. A second model scores candidate graphs using 63 features. It learned from outcomes through {meta['last_training_outcome']}. Twelve configurations were compared on {meta['validation_day']} before testing on {meta['test']:,} candidates.</p>
<p>The generator searches supported Board operations over Google Play installs, Steam reviews and Steam wishlist ranks. Launch dates provide reference context. The Board always needs a Trend results node. A final merge or limit is optional.</p>
<footer><a href="replay.json">Graph evaluation</a><a href="evaluation.json">Topic evaluation</a><a href="https://github.com/syzozpro/books-old/actions/runs/{meta['run']}">GitHub training</a></footer></main></html>"""
(out/'Report.html').write_text(html)
