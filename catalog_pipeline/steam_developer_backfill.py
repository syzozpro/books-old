"""Collect Steam developer counts or fill game follower gaps from an isolated assignment."""
import argparse
import gzip
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import tempfile
import time
from urllib.error import HTTPError

from .artifact_crypto import transform
from .artifact_jobs import digest, pack
from .artifact_rpc import wire
from .jobs import provenance
from .steam import fetch_items, verified_game_name
from .steam_developers import GameDevelopers, developer_rows
from .steam_followers import GameFollowers, observe_followers


def assigned_ids(assignment, cycle, slot):
    def matches(row):
        return row['cycle'] == cycle and row['provider'] == 'steam'

    if not matches(assignment) or assignment['slot'] != slot:
        raise ValueError('Wrong Steam assignment')
    appids = []
    batches = set()
    for claim in assignment['claims']:
        batch = claim['batch']
        if (not matches(claim) or claim['state'] != 'claimed' or type(batch) is not int
                or batch < 1 or batch % 60 != slot or batch in batches
                or not 1 <= len(claim['games']) <= 50):
            raise ValueError('Invalid Steam batch')
        batches.add(batch)
        for game in claim['games']:
            package = game['package']
            if not re.fullmatch(r'steam:[1-9][0-9]{0,9}', package) or int(package[6:]) >= 2**32:
                raise ValueError('Invalid Steam app')
            appids.append(int(package[6:]))
    if not appids or len(set(appids)) != len(appids):
        raise ValueError('Empty or duplicate Steam assignment')
    return appids


def read_credits(batch, stats):
    pending = batch
    found = {}
    for attempt in range(3):
        if attempt:
            time.sleep(2**attempt)
        try:
            items = fetch_items(pending, timeout=25, data_request={
                'include_basic_info': True, 'include_platforms': True})
        except (OSError, HTTPException, ValueError) as exc:
            stats['request_errors'] += 1
            if isinstance(exc, HTTPError):
                exc.close()
                if exc.code in (403, 429, 503):
                    raise RuntimeError('Steam listing service paused this worker') from exc
            continue
        found.update(items)
        pending = [appid for appid in pending if appid not in items]
        if not pending:
            break
    stats['missing_listings'] += len(pending)
    for appid in batch:
        developers = []
        credit = {}
        if appid in found:
            item = found[appid]
            try:
                verified_game_name(appid, item, int(time.time()))
            except ValueError:
                stats['unverified'] += 1
            else:
                stats['listed'] += 1
                developers = developer_rows(item)
                if developers:
                    stats['linked_games'] += 1
                    entries = item['basic_info']['developers']
                    if all(isinstance(d, dict) and isinstance(d.get('name'), str) for d in entries):
                        credit['developer'] = ', '.join(d['name'].strip() for d in entries if d['name'].strip())[:500]
        yield {'appid': appid, 'developers': developers, **credit}


def collect(appids, source):
    stats = dict(assigned=len(appids), listed=0, linked_games=0, unverified=0,
                 missing_listings=0, request_errors=0)
    rows = [row for start in range(0, len(appids), 50)
            for row in read_credits(appids[start:start + 50], stats)]
    if stats['missing_listings'] == len(appids):
        raise RuntimeError('No Steam listings delivered')
    print(wire({'phase': 'steam_credits', **stats}), flush=True)
    # A developer may be credited on many games in this worker's assignment.
    clans = sorted({dev['clan_id'] for row in rows for dev in row['developers']})
    samples = {}
    requested = 0
    # The helper has two connections and a 15-second wall-clock limit per batch.
    for start in range(0, len(clans), 20):
        if source.paused():
            break
        batch = clans[start:start + 20]
        result = source.fetch(batch, timeout=15)
        if set(result) - set(batch):
            raise ValueError('Unexpected Steam creator')
        requested += len(batch)
        samples.update(result)
    for row in rows:
        for dev in row['developers']:
            sample = samples.get(dev['clan_id'])
            if sample is not None:
                dev.update(followers=sample['followers'], checked_at=sample['checked_at'])
    stats.update(developers=len(clans), observed=len(samples), requested=requested,
                 skipped_cooldown=len(clans) - requested)
    return rows, stats


def collect_missing(appids, source):
    rows = [{'appid': appid} for appid in appids]
    for start in range(0, len(rows), 25):
        if source.paused():
            break
        with observe_followers(source, rows[start:start + 25], 15):
            pass
    return rows, dict(assigned=len(rows), observed=sum('followers' in r for r in rows))


def run(cycle, slot, target='developers'):
    if cycle < 1 or not 0 <= slot < 60:
        raise ValueError('Invalid Steam cycle or slot')
    github = provenance()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        transform(f'slot-{slot}.enc', root/'slot.gz', os.environ['STEAM_SYNC_TOKEN'],
                  f'input/{cycle}/steam/slot-{slot}', decrypt=True)
        assignment = root/'assignment.json'
        with gzip.open(root/'slot.gz', 'rb') as stream:
            assignment.write_bytes(stream.read(32 * 1024 * 1024 + 1))
        if assignment.stat().st_size > 32 * 1024 * 1024:
            raise ValueError('Oversize Steam assignment')
        appids = assigned_ids(json.loads(assignment.read_bytes()), cycle, slot)
        if target == 'games':
            with GameFollowers() as source:
                rows, stats = collect_missing(appids, source)
        else:
            with GameDevelopers() as source:
                rows, stats = collect(appids, source)
        output = root/f'{target}.jsonl'
        with output.open('w', encoding='utf8') as stream:
            for row in rows:
                stream.write(wire(row) + '\n')
        meta = dict(cycle=cycle, slot=slot, provider='steam', state='collected',
                    input_sha256=digest(assignment), github=github, sha256=digest(output), **stats)
        manifest = root/'manifest.json'
        manifest.write_text(wire(meta), encoding='utf8')
        pack({'manifest.json': manifest, output.name: output},
             'result.enc', f'{target}/{cycle}/steam/{slot}')
        print(wire({'phase': 'steam_' + target, 'slot': slot, **stats}), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--cycle', type=int, required=True)
    parser.add_argument('--slot', type=int, required=True)
    parser.add_argument('--target', choices=['developers','games'], default='developers')
    args = parser.parse_args(argv)
    run(args.cycle, args.slot, args.target)


if __name__ == '__main__':
    main()
