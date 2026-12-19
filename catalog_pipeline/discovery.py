"""Play sitemap discovery sharing the canonical listing parser and database writer."""
from http.client import HTTPException
import hashlib
import json
import os
import time
from play_discovery import manifest, sitemap, sitemap_url
from .worker import Worker, fetch_play, PendingWork, BudgetExhausted
from .play import PACKAGE


class PlayDiscovery:
    def __init__(self, cycle, rpc, clock=time.monotonic, sleep=time.sleep, page_stride=1, fetch=None, prepared=None):
        if type(page_stride) is not int or not 1 <= page_stride <= 100000:
            raise ValueError("Invalid discovery page stride")
        self.cycle = cycle
        self.page_stride = page_stride
        self.page_states = {}
        self.fetch = fetch or fetch_play
        self.prepared = prepared
        self.worker = Worker(cycle, rpc, clock=clock, sleep=sleep)
        self.trace_packages = {p.strip() for p in os.environ.get('PLAY_TRACE_PACKAGES', '').split(',')[:20]
                               if len(p.strip()) <= 250 and PACKAGE.fullmatch(p.strip())}

    def call(self, action, deadline, **fields):
        return self.worker.request({'schema': 2, 'cycle': self.cycle, 'provider': 'google_play',
                                    'action': action, **fields}, min(deadline, self.worker.clock()+90))

    def plan(self, deadline):
        saved = self.call('discovery-current', deadline).get('manifest')
        if saved is not None:
            return saved
        tag, pages = manifest()
        return self.call('discovery-plan', deadline, manifest={'snapshot': tag, 'pages': pages})

    def run_page(self, plan, number, deadline):
        if number not in self.page_states:
            requested = list(range(number, min(plan['pages'], number+50*self.page_stride), self.page_stride))
            reply = self.call('discovery-pages-current', deadline, pages=requested).get('pages')
            if not isinstance(reply, list):
                raise ValueError('Invalid discovery page batch reply')
            states = dict.fromkeys(requested)
            seen = set()
            for state in reply:
                page = state.get('page') if isinstance(state, dict) else None
                if type(page) is not int or page not in states or page in seen:
                    raise ValueError('Invalid discovery page batch identity')
                seen.add(page)
                if type(state.get('processed')) is not int or type(state.get('total')) is not int or not 0 <= state['processed'] <= state['total'] <= 100000:
                    raise ValueError('Invalid saved discovery page')
                states[page] = {'processed':state['processed'], 'total':state['total']}
            self.page_states.update(states)
        saved = self.page_states[number]
        if saved is not None:
            if not isinstance(saved, dict) or type(saved.get('processed')) is not int or type(saved.get('total')) is not int or not 0 <= saved['processed'] <= saved['total'] <= 100000:
                raise ValueError('Invalid saved discovery page')
            if saved['processed'] == saved['total']:
                return {'page': number, 'processed': saved['processed']}
        if self.worker.clock() > deadline-65:
            raise BudgetExhausted('Discovery page remains unfinished')
        if self.prepared is None:
            url = sitemap_url(plan['snapshot'], number, plan['pages'])
            packages, _ = sitemap(url, deadline=deadline-35)
        else:
            packages = self.prepared.get(number)
        if packages is None:
            raise ValueError('Expected full discovery page')
        for package in self.trace_packages.intersection(packages):
            print(json.dumps({'phase':'sitemap_membership','cycle':self.cycle,'snapshot':plan['snapshot'],
                              'sitemap':number,'package':package,'state':'present'}),flush=True)
        digest = hashlib.sha256('\n'.join(packages).encode()).hexdigest()
        registration = {'page':number, 'content_hash':digest, 'total':len(packages)}
        if len(packages) <= 1000:
            registration['packages'] = packages
        state = self.call('discovery-page', deadline, **registration)
        offset = state['processed']
        if type(offset) is not int or not 0 <= offset <= len(packages):
            raise ValueError('Invalid discovery cursor')
        while offset < len(packages):
            if self.worker.clock() > deadline-65:
                raise BudgetExhausted('Discovery page remains unfinished')
            chunk = packages[offset:offset+50]
            if state.get('known_offset') == offset and 'known' in state:
                known = state['known']
            else:
                known = self.call('discovery-known', deadline, packages=chunk)['packages']
            if not isinstance(known, list) or set(known)-set(chunk):
                raise ValueError('Invalid known identity reply')
            needed = [p for p in chunk if p not in known]
            records, excluded, deferred = self.resolve(needed, deadline, number)
            receipt = self.call('discovery-submit', deadline, page=number, offset=offset,
                                packages=chunk, records=records, excluded=excluded, deferred=deferred)
            if receipt.get('processed') != offset+len(chunk):
                raise ValueError('Invalid discovery receipt')
            for package in self.trace_packages.intersection(chunk):
                outcome = 'already_saved' if package in known else 'saved' if package in records else 'deferred' if package in deferred else 'excluded'
                evidence = (deferred.get(package) or excluded.get(package) or {})
                print(json.dumps({'phase':'sitemap_outcome','cycle':self.cycle,'snapshot':plan['snapshot'],
                                  'sitemap':number,'package':package,'state':outcome,
                                  'evidence':evidence.get('code',evidence.get('evidence'))}),flush=True)
            offset = receipt['processed']
        self.page_states[number] = {'processed':offset, 'total':len(packages)}
        return {'page': number, 'processed': offset}

    def resolve(self, needed, deadline, number="retry"):
        records, excluded = {}, {}
        for attempt in range(3):
            if not needed:
                break
            if self.worker.clock() >= deadline-35:
                raise PendingWork('Discovery listing reads reached deadline')
            try:
                found, errors = self.fetch(needed, timeout=min(30, deadline-self.worker.clock()-15), discovery=True)
            except (OSError, ValueError, HTTPException) as error:
                print(json.dumps({'phase':'provider_retry','lane':'discovery','page':number,'attempt':attempt+1,
                                  'error_class':type(error).__name__,'http_status':getattr(error,'code',None),
                                  'packages':len(needed)}),flush=True)
                found, errors = {}, {p: 'Provider response unavailable' for p in needed}
            if set(found)-set(needed) or set(errors)-set(needed) or set(found)&set(errors):
                raise ValueError('Invalid discovery response coverage')
            for p, row in found.items():
                if row.get('availability') in ('removed', 'excluded'):
                    excluded[p] = row
                else:
                    records[p] = row
            needed = [p for p in needed if p not in found]
            if needed and attempt < 2:
                delay=2**(attempt+1)
                if self.worker.clock()+delay >= deadline-35:
                    raise PendingWork('Discovery retry reached deadline')
                self.worker.sleep(delay)
        deferred = {p: errors[p] for p in needed if isinstance(errors.get(p), dict) and errors[p].get('code') == 'play_category_unavailable'}
        needed = [p for p in needed if p not in deferred]
        if needed:
            summary = {p: errors.get(p, 'Missing provider observation') for p in needed[:8]}
            raise PendingWork(f'Page {number}: {len(needed)} discovery identities unresolved: '+json.dumps(summary, ensure_ascii=True))
        return records, excluded, deferred

    def retry_pending(self, slot, deadline):
        """Revisit durable unknown-category identities once per later cycle."""
        total = 0
        while self.worker.clock() < deadline-65:
            reply = self.call('discovery-retry-current', deadline, slot=slot)
            packages = reply.get('packages')
            if (not isinstance(packages, list) or len(packages) > 50 or
                    any(not isinstance(p, str) for p in packages) or
                    len(set(packages)) != len(packages)):
                raise ValueError('Invalid discovery retry identities')
            if not packages:
                return {'state': 'drained', 'retried_discovery_identities': total}
            records, excluded, deferred = self.resolve(packages, deadline)
            result = self.call('discovery-retry-submit', deadline, slot=slot,
                               packages=packages, records=records, excluded=excluded, deferred=deferred)
            if result.get('state') == 'superseded' and result.get('processed') == 0:
                continue  # A concurrent discovery writer changed the pending set.
            if result.get('state') not in ('committed', 'staged') or result.get('processed') != len(packages):
                raise ValueError('Invalid discovery retry receipt')
            total += len(packages)
        raise BudgetExhausted('Discovery retries retain unfinished work')
