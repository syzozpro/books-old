"""Resumable Steam query discovery; offset drift is corrected by subsequent full cycles."""
import hashlib
import time
from http.client import HTTPException
from .discovery import PlayDiscovery
from .steam import query_page, fetch_items, listing_record, neutral_listing_issue
from .worker import PendingWork, BudgetExhausted
from .steam_enrichment import apply_listing_status
from .steam_followers import observe_followers
from .steam_developers import observe_developers


class SteamDiscovery(PlayDiscovery):
    def __init__(self, cycle, rpc, tag_names=None, free_status=None, followers=None, developers=None, **kwargs):
        super().__init__(cycle, rpc, **kwargs)
        self.tag_names = tag_names or {}
        self.free_status = free_status
        self.followers = followers
        self.developers = developers

    def call(self, action, deadline, **fields):
        return self.worker.request({'schema': 2, 'cycle': self.cycle, 'provider': 'steam',
                                    'action': action, **fields}, min(deadline, self.worker.clock()+90))

    def plan(self, deadline):
        saved = self.call('discovery-current', deadline).get('manifest')
        if saved is not None:
            return saved
        _, total = query_page(0)
        return self.call('discovery-plan', deadline, manifest={'total': total, 'page_size': 100})

    def run_page(self, plan, number, deadline):
        state = self.call('discovery-page-current', deadline, page=number)['page']
        if state is None:
            try:
                packages, _ = query_page(number * 100, timeout=min(30, max(1, deadline-self.worker.clock()-35)))
            except (ValueError, HTTPException) as error:
                # A malformed/truncated upstream page must remain unregistered
                # and use the bounded page retry path, not kill the entire job.
                raise PendingWork('Steam query page '+str(number)+' unavailable: '+str(error)[:200]) from error
            digest = hashlib.sha256('\n'.join(packages).encode()).hexdigest()
            state = self.call('discovery-page', deadline, page=number, content_hash=digest,
                              total=len(packages), packages=packages)
        packages = state['packages']
        offset = state['processed']
        if type(offset) is not int or not 0 <= offset <= len(packages):
            raise ValueError('Invalid Steam discovery cursor')
        while offset < len(packages):
            if self.worker.clock() > deadline-65:
                raise BudgetExhausted('Steam discovery page unfinished')
            chunk = packages[offset:offset+50]
            known = self.call('discovery-known', deadline, packages=chunk)['packages']
            if not isinstance(known, list) or set(known)-set(chunk):
                raise ValueError('Invalid known identity reply')
            rows, details, excluded, at = self.resolve(chunk, known, deadline)
            receipt = self.call('discovery-submit', deadline, page=number, offset=offset, packages=chunk,
                                records=list(rows.values()), details=list(details.values()),
                                excluded=excluded, checked_at=at)
            if receipt.get('processed') != offset+len(chunk):
                raise ValueError('Invalid Steam discovery receipt')
            offset = receipt['processed']
        return {'page': number, 'processed': offset}

    def resolve(self, chunk, known, deadline):
        needed = [p for p in chunk if p not in known]
        rows, details, excluded, unavailable = {}, {}, {}, {}
        at = int(time.time())
        for attempt in range(3):
            if self.worker.clock() > deadline-35:
                raise PendingWork("Steam resolution deadline reached")
            if not needed:
                break
            try:
                by_id = fetch_items([int(p[6:]) for p in needed], timeout=min(30, deadline-self.worker.clock()-5))
            except (OSError, ValueError):
                by_id = {}
            for package in needed:
                appid = int(package[6:]);item = by_id.get(appid)
                issue = neutral_listing_issue(appid, item)
                if issue is not None:
                    if issue['code'] == 'steam_identity_alias':
                        excluded[package] = {'evidence':'steam_identity_alias','success':1,'appid':appid,
                                             'canonical_appid':issue['canonical_appid'],'store_url_path':issue['store_url_path']}
                    elif issue['code'] == 'steam_platform_unavailable':
                        unavailable[package] = {'evidence':'steam_platform_unavailable','success':1,'appid':appid,'windows':None}
                    elif issue['code'] == 'steam_title_unavailable':
                        unavailable[package] = {'evidence':'steam_title_unavailable','success':1,'appid':appid,'title':''}
                    elif issue['code'] == 'steam_listing_unavailable':
                        unavailable[package] = {'evidence':'steam_listing_unavailable','success':issue['source_result'],'appid':appid}
                    else:
                        excluded[package] = {'evidence':'steam_store_ineligible','success':1,'appid':appid,
                                             **{key:issue[key] for key in ('type','windows') if key in issue}}
                    continue
                try:
                    row, detail = listing_record(appid, item, at, self.tag_names)
                    rows[package], details[package] = row, detail
                except (ValueError, TypeError, KeyError):
                    continue
            needed = [p for p in needed if p not in rows and p not in excluded]
            if needed and attempt < 2:
                self.worker.sleep(2**(attempt+1))
        for package in needed:
            if package in unavailable:
                excluded[package] = unavailable[package]
        needed = [package for package in needed if package not in excluded]
        if needed:
            raise PendingWork(f'{len(needed)} Steam discovery identities unresolved: '+', '.join(needed))
        budget = deadline-self.worker.clock()-15
        with (observe_followers(self.followers, rows.values(), budget),
              observe_developers(self.developers, rows.values(), budget)):
            if self.free_status is not None and rows and budget > 0:
                requested = [row['appid'] for row in rows.values()]
                flags = self.free_status.fetch(requested, timeout=min(10, budget))
                if set(flags)-set(requested):
                    raise ValueError('Invalid supplemental discovery free status')
                for package,row in rows.items():
                    appid = row['appid']
                    if appid in flags:
                        apply_listing_status(row, details[package], flags[appid])
        return rows, details, excluded, at

    def retry_pending(self, slot, deadline):
        total = 0
        while self.worker.clock() < deadline-65:
            packages = self.call('discovery-retry-current', deadline, slot=slot).get('packages')
            if (not isinstance(packages, list) or len(packages)>50 or
                    any(not isinstance(p, str) for p in packages) or len(set(packages))!=len(packages)):
                raise ValueError('Invalid Steam discovery retry identities')
            if not packages:
                return {'state':'drained','retried_discovery_identities':total}
            rows, details, excluded, at = self.resolve(packages, [], deadline)
            result = self.call('discovery-retry-submit', deadline, slot=slot, packages=packages,
                               records=list(rows.values()), details=list(details.values()), excluded=excluded, checked_at=at)
            if result.get('state') == 'superseded' and result.get('processed') == 0:
                continue  # Another discovery writer resolved/rechecked these IDs; claim fresh work.
            if result.get('state') not in ('committed', 'staged') or result.get('processed')!=len(packages):
                raise ValueError('Invalid Steam discovery retry receipt')
            total += len(packages)
        raise BudgetExhausted('Steam discovery retries retain unfinished work')
