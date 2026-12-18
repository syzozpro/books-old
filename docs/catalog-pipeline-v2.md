# Database catalog pipeline

Status: audit complete; implementation and verification in progress. Production loop stays paused until tested cutover. Trends remains disabled.

## Scope and sequence

Exactly two production workflows: Google Play, then Steam. The host owns one cycle ID and dispatches only its current stage. A workflow success alone is insufficient: the host must also verify all claimed work has acknowledged database receipts. Once both providers complete, one host indexing job drains the active catalog search/growth work. No page request launches indexing. The next cycle starts only after indexing reports completion for this cycle.

Discovery and refresh share each provider workflow. Existing games must not be excluded merely because discovery already knows their IDs. New records and refreshed existing records go through the same validated writers.

## Coverage and parallelism

User confirmed 60 workers per provider, matching the existing worker count. Workers claim disjoint bounded batches; they must not independently scan the whole database. Existing Steam has 60 slots but max-parallel 8; distinguish worker count from actual concurrency and verify the final setting with load tests.

Each provider cycle covers a bounded snapshot of all existing provider game IDs, including live and removed games, alongside discovery. Existing live games are re-fetched to detect metadata changes and verified removals; removed games are re-fetched to detect relisting. New IDs beyond the snapshot boundary are handled by discovery or the following cycle, so a moving catalog cannot prevent completion. Discovery absence never establishes removal. Explicit provider not-found evidence changes availability only; transient failures remain retryable and do not erase saved values. Provider/region-specific failure must not be presented as proof of global removal.

## Field ownership

| Fields | Google Play workflow | Steam workflow |
|---|---|---|
| Stable identity | Package; never rename identity | AppID; never rename identity |
| Name/developer/category | Verified current listing | Verified current app metadata |
| Icons/header/screenshots/video | Replace a complete returned collection; preserve on fetch failure | Same; preserve media order |
| Ratings/count | Current Play score and rating count; consistent source and scope | Review score and total review count; preserve source semantics |
| Installs/history | Cumulative count plus dated sample | Ownership estimate/range plus dated sample, explicitly estimated |
| Daily growth | Host derives from observed cumulative samples; missing is not zero | Host derives only when meaningful and labels estimates |
| Release/update dates | Original release and update date remain separate from first-seen date | Original release, upcoming/released state and update date remain separate |
| Price/free/ads/IAP | Verified published values only | Published price/free and supported flags only |
| Version/size/requirements | Update only fields actually provided; no invented APK values | Update available version/size/platform metadata |
| Tags/engine/achievements | Preserve unsupported fields | Update supported tags, engine metadata and achievements |
| Description | Full text from field 73 when available. Missing text preserves saved content and allows website refresh. | Current store details, preserving description if unavailable |
| Availability | Explicit verified not-found; transient fetch failure never removes a game | Explicit availability observations; discovery absence alone never removes a game |
| Rankings | Not applicable | Complete wishlists/new releases/sales snapshots, retaining previous list on incomplete collection |

All nullable fields distinguish missing (preserve) from explicit clear. Complete arrays replace old arrays; an absent array is not an empty array. Late observations cannot overwrite newer data. Equal-revision conflicting payloads are rejected; identical receipts are replayable.

## Audited defects and constraints

- Old four-stage scheduler order: discovery, Steam catalog, Play history, Steam rankings. Scheduler is paused.
- All four user-linked runs report success; discovery annotations include pending work after host browser challenges. Completion must be based on acknowledged host state, not green UI alone.
- Old Play metrics parser reads rating but omits rating_count.
- Existing Play database adapter requires full description observations. Introduce a worker patch path that cannot erase the description or falsify its freshness.
- Existing Steam host receiver still targets retired SQLite storage; do not reuse it as the new write backend.
- Existing host finalizer invokes disabled Trends source/niche rebuilding. Do not call it unchanged from the new cycle.
- Existing forced-command SSH transport is pinned and catalog-only. Reuse its security boundary and add an explicitly versioned database request protocol; do not grant shell access to workers.
- Main source commit audited: 20bf4c404608a79b95a8f635ccc1c9470818ea12.

## Implementation order

1. Shared provider observation contracts and parser regression tests.
2. Database batch writes, lease/receipt records and bounded claims using IDs, not copied game documents.
3. Versioned catalog-only transport and provider worker integration.
4. Merge workflow phases into two workflow files; retire obsolete production/diagnostic workflows as requested.
5. Cycle coordinator and one finite indexing gate; preserve pause controls and prevent overlaps.
6. Unit, database rollback, authenticated transport and bounded GitHub smoke tests.
7. Production cycle verification: Play completion -> Steam completion -> indexing completion -> next cycle, with stage IDs and failure/retry evidence.

## Acceptance checks

- Changed title/developer/icon/media/metrics/price/release fields visible through normal site readers.
- Description preserved when absent from a Play worker update.
- Removed/relisted transitions preserve historical metrics; unavailable upstream requests preserve data.
- Duplicate submit after a lost response creates no duplicate games or history observations.
- Expired claim can be retried without losing work; permanent validation errors remain visible.
- Failed/partial ranking fetch cannot erase an existing complete ranking list.
- At most one cycle stage active; indexing cannot run before both providers complete and next discovery cannot start during indexing.
- No legacy catalog files recreated; no public request triggers a full rebuild; no Trends processing.
- Performance measured at realistic batch sizes and concurrency, not inferred from tiny examples.

## Added requirement: Steam daily review chart

User requested the same chart UI/controls as mobile, driven by Steam review counts. Save one verified cumulative review count per UTC day; daily growth comes from differences over actual elapsed observation time. Explicit zero must display as0; missing responses preserve saved history. First observation is a baseline, gaps are not fabricated zeros, and downward revisions are not negative installs. Keep reviews separate from install/owner data in storage and label the chart Reviews. Reuse the existing chart series/rendering with a metric label and generic total field rather than introducing a duplicate chart implementation. Add canonical writer recording, database reader, site wiring and regression checks before completion.
