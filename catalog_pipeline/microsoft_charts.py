"""Keep the positions Microsoft exposes on each US chart, including gaps in our own catalog."""
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from .microsoft_sources import APP

LISTS = ('topfree','toppaid','mostpopular','topgrossing','toptrending')


def positions(body, key):
    lists = []
    for block in re.findall(r'<script[^>]*application/ld[^>]*>(.*?)</script>',body,re.I|re.S):
        data = json.loads(block)
        if isinstance(data,dict) and data.get('@type')=='ItemList':
            lists.append(data)
    data, = lists
    name = re.sub('[^a-z]','',data['name'].lower())
    entries = data['itemListElement']
    if (name != key+'games' or not isinstance(entries,list) or not 1<=len(entries)<=5000
            or int(data['numberOfItems'])!=len(entries)):
        raise ValueError('Incomplete or mislabeled list')
    result = {}
    for expected,item in enumerate(entries,1):
        pid = item['url'].split('?')[0].lower().removeprefix(APP+'detail/')
        if (type(item['position']) is not int or item['position']!=expected or pid in result
                or not re.fullmatch('(?:[a-z0-9]{12}|xp[a-z0-9]{12})',pid)
                or not item['url'].startswith(APP+'detail/')):
            raise ValueError('Invalid product or position')
        result[pid]=expected
    return result


def collect():
    charts, failures = {}, {}
    for key in LISTS:
        url = APP+'collections/computed/games/'+key+'?gl=US&hl=en-US'
        try:
            with urlopen(Request(url,headers={'User-Agent':'SyzozCatalog/1.0 (+https://syzoz.com)'}),timeout=25) as r:
                if r.status!=200 or r.url.split('?')[0].lower()!=url.split('?')[0]:
                    raise ValueError('Wrong collection')
                ranks=positions(r.read(4000000).decode(),key)
                charts[key]=dict(at=int(time.time()),positions=ranks)
        except Exception as e:
            failures[key]=e.code if isinstance(e,HTTPError) else type(e).__name__
            if failures[key] in (401,403,429,503):
                break
        time.sleep(1)
    print('Charts', {k:len(v['positions']) for k,v in charts.items()}, 'Skipped',failures,flush=True)
    return dict(market='US', charts=charts, failures=failures)


if __name__=='__main__':
    if sys.argv[1:]==['seal']:
        from .artifact_crypto import transform
        transform('ms-ranks.json','ms-ranks.enc',os.environ['ARTIFACT_KEY'],
                  'ms-ranks/'+os.environ['MS_TICKET']+'/'+os.environ['GITHUB_RUN_ID'])
    else:
        Path('ms-ranks.json').write_text(json.dumps(collect()))
