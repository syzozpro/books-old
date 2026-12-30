"""Steam refresh adapter for the shared leased-batch worker."""
import json
import re
import time
from .worker import Worker
from .steam import fetch_items, listing_record, neutral_listing_issue
from .steam_enrichment import BUILD_FIELDS, apply_listing_status
from .steam_followers import observe_followers
from .steam_developers import observe_developers


class SteamWorker(Worker):
    provider = 'steam'
    wait_for_leases = True

    def __init__(self, cycle, rpc, tag_names=None, fetch_items_fn=fetch_items, builds=None,
                 engines_fn=None, free_status=None, followers=None, developers=None, **kwargs):
        self.tag_names = tag_names or {}
        self.fetch_items = fetch_items_fn
        self.builds = builds
        self.engines_fn = engines_fn
        self.free_status = free_status
        self.followers = followers
        self.developers = developers
        super().__init__(cycle, rpc, fetch=self.fetch_steam, **kwargs)

    def validate_packages(self, packages):
        if not packages or len(packages) > 50 or len(set(packages)) != len(packages):
            raise ValueError('Invalid Steam claim size')
        if any(not isinstance(p, str) or not re.fullmatch(r'steam:[1-9][0-9]{0,9}', p) or int(p[6:]) > 2**32-1 for p in packages):
            raise ValueError('Invalid Steam identity')

    def begin_batch(self):
        self.observed_at = int(time.time())

    def fetch_steam(self, packages, timeout):
        by_id = self.fetch_items([int(p[6:]) for p in packages], timeout=timeout)
        records, errors = {}, {}
        for package in packages:
            appid = int(package[6:])
            issue = neutral_listing_issue(appid, by_id.get(appid))
            if issue is not None:
                errors[package] = issue
                continue
            try:
                row, detail = listing_record(appid, by_id.get(appid), self.observed_at, self.tag_names)
                records[package] = {'row': row, 'detail': detail}
            except (ValueError, TypeError, KeyError):
                errors[package] = 'Steam listing could not be verified'
        return records, errors

    def enrich_records(self, records, deadline):
        if not records or deadline-self.clock() < 35:
            return records
        rows = [item['row'] for item in records.values()]
        budget = deadline-self.clock()-15
        with (observe_followers(self.followers, rows, budget),
              observe_developers(self.developers, rows, budget)):
            return self._enrich_listings(records, deadline)

    def _enrich_listings(self, records, deadline):
        if self.free_status is not None:
            requested = [item['row']['appid'] for item in records.values()]
            if requested:
                flags = self.free_status.fetch(requested, timeout=min(10, deadline-self.clock()-15))
                if set(flags)-set(requested):
                    raise ValueError('Invalid supplemental free-status observation')
                for item in records.values():
                    appid = item['row']['appid']
                    if appid in flags:
                        apply_listing_status(item['row'], item['detail'], flags[appid])
                print(json.dumps({'phase':'free_status','requested':len(requested),'observed':len(flags),'missing_values':'preserved'}), flush=True)
        if self.builds is None or deadline-self.clock()<35:
            return records
        ids = [item['row']['appid'] for item in records.values()]
        fields, failure = self.builds.fetch(ids, timeout=min(20, deadline-self.clock()-15))
        if set(fields)-set(ids) or any(not isinstance(v, dict) or set(v)-set(BUILD_FIELDS) for v in fields.values()):
            raise ValueError('Unexpected build enrichment identity or fields')
        for item in records.values():
            item['row'].update(fields.get(item['row']['appid'], {}))
        if self.engines_fn is not None and deadline-self.clock() > 35:
            candidates = [dict(item['row']) for item in records.values()]
            try:
                self.engines_fn(candidates, min(deadline-15, self.clock()+20), allow_fallbacks=False)
            except (OSError, ValueError, RuntimeError):
                candidates = []
                print(json.dumps({'phase':'engines','status':'temporarily_unavailable','missing_values':'preserved'}), flush=True)
            engines = {row['appid']: row['architectures'] for row in candidates if row.get('architectures')}
            for item in records.values():
                if item['row']['appid'] in engines:
                    item['row']['architectures'] = engines[item['row']['appid']]
            print(json.dumps({'phase':'engines','checked':len(candidates),'observed':len(engines),
                              'missing_values':'preserved'}), flush=True)
        print(json.dumps({'phase':'public_builds','requested':len(ids),'updated':len(fields),
                          'status':failure or 'checked','missing_values':'preserved'}), flush=True)
        return records

    def submission_fields(self, records):
        ordered = [records[p] for p in sorted(records)]
        return {'checked_at': self.observed_at, 'records': [r['row'] for r in ordered],
                'details': [r['detail'] for r in ordered]}
