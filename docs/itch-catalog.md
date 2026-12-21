# Measuring the itch.io catalog

For recent listings run **itch.io newest games feed**. It reads the official
[RSS feed](https://itch.io/docs/api/overview) sequentially, deduplicates by
project URL, and indexes summaries. It never fetches individual projects.
Use `gh workflow run catalog-itch-feed.yml --ref main -f pages=10`.
The feed stops on repeated pages or persistent HTTP errors and marks partial
runs incomplete. A creator slug is a URL component, not a verified display name.
Publication and creation dates are distinct from a release date.
The tested browse window ends at page 200. This source cannot backfill the entire catalog.

## Full project sampling

Run **itch.io catalog measurement** manually from Actions in the default branch.
The workflow has no cron, server calls, or upload to the production database.
It reads the public sitemap index and downloads project HTML only.

```sh
gh workflow run catalog-itch.yml --ref main -f sample=180 -f part=-1 -f slots=60 -f workers=50
```

With these inputs each collector gets three distinct project URLs. The thread pool
allows up to 50 workers per job. One network lane per job spreads starts across
the matrix at about three requests per second overall with every job active.
An HTTP 429 pauses the entire job, respecting Retry-After. Persistent throttling
stops requests in that job and records deferred rows.

The plan uses a fixed seed and a sorted list of unique URLs. An identical list
produces identical assignments. Project classification uses the top breadcrumb
and, when absent, the game category links on the information panel. The generic
itch project ID alone is insufficient to identify games. Missing dates, prices
and rating counts stay unknown. Images are URL references only.

## Results

Open the last job's summary or download the `itch-measurement` artifact within
two days. The report contains per-field coverage, separate counts for non-games
and errors, and sizes in bytes for distinct game IDs. The job fails on missing
or mismatched assignments, no games, or less than 80% classified. Check the
error counts even on a passing run.

- JSONL and gzip represent the same records in two formats.
- SQLite total includes the game rows and a contentless FTS5 index covering
  title, developer, tags and description. The database is built on the runner.
- To estimate GiB, multiply bytes per game by the target game count and divide
  by 1,073,741,824. Small SQLite samples include page rounding. Production
  MariaDB tables, similarity pairs, temporary rebuilds and histories need
  separate estimates.

`games.enc` contains gzip-compressed JSON lines protected by the existing
artifact envelope with context `itch/<run_id>/games`. Each encrypted worker
shard also contains its source URLs and outcomes, with context
`itch/<run_id>/<slot>`. The public plan contains only sitemap URLs and counts.

## Larger runs

Within the two-day artifact window, supply the previous run ID to retry only
unresolved URLs. This reuses the exact plan, ignoring new sample, slot and part
settings. The previous run must have uploaded every shard.

```sh
gh workflow run catalog-itch.yml --ref main -f previous_run=RUN_ID
```

A sample uses `part=-1`. For a complete partition, select a number 0 through 255.
This ignores the sample count. Each URL is assigned by the first SHA-256 byte
modulo 256. Every partition is a separate manual dispatch and scans the current
sitemaps. Running all partitions over changing sitemaps does not give an atomic
snapshot. Keep each plan and encrypted result before artifact expiry and
reconcile changes, deferred requests and duplicate game IDs before any import.

## Local tests

```sh
python -m pip install -r requirements-itch.txt
python -m unittest -v test_itch
```
