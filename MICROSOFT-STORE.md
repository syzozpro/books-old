# Microsoft Store discovery

The Store has a private SQLite snapshot. The chart scheduler and its pause flag are independent.
Keep the host scripts together in a private directory beside the existing catalog migration directory.
Use the same Python environment as the host artifact scheduler.

Run one end-to-end smoke test from that directory with `python microsoft_sync.py sample`.
Use `python microsoft_sync.py discover` for a full discovery pass with bounded enrichment.
The host starts GitHub Actions, monitors its own ticket, downloads the sealed result,
checks its integrity and imports it. No manual artifact copying is needed.
The separate size measurement workflow retains the Google Play matrix of 60 jobs and 50 lanes.

Each discovery pass reads the public Microsoft sitemaps, US Store game collections
and the Xbox PC listing. It also selects up to 2,900 pending regular IDs and 100 extended IDs
from the private snapshot. The smoke test samples one PC page, two collections, up to
50 regular IDs and two extended IDs. The regular catalog accepts batches of 50 IDs.
The base job uses the public Microsoft Store product service for extended IDs.
The snapshot can include applications, bundles and incomplete products. Only confirmed
game listings enter the game table. Product IDs come from discovery and never from a fixed list.

## Initial import into a paused server

Install the private native Store loader and schema before using the apply option.
From the private Store directory, use the host scheduler's Python interpreter.

```sh
python microsoft_sync.py discover
python microsoft_base_sync.py --apply
python microsoft_base_sync.py --deferred --apply
python microsoft_base_sync.py --new --apply
```

The first base pass assigns the pending inventory across 60 workers with 50 lanes each.
The deferred pass handles items left unattempted and any newly discovered pending items.
It skips known HTTP 403 and 410 outcomes. Use the new-items pass after additional discovery
to collect newly pending IDs and recheck unknown outcomes such as timeouts once per pass.
This pass skips HTTP 403, HTTP 410 and unreturned products. Empty assignments do not start a workflow.
Omit the apply flag to retain the results in the job directory for inspection.

The host validates the run, assignment identities, receipts and stored record counts.
The apply step reconciles the discovery snapshot under a lock and runs a rollback probe
before writing the catalog in small transactions. The loader checks the pause flag and
active cycle on every transaction. Existing games survive missing or conflicting evidence.
An interrupted apply can be repeated. Completed assignments retain their local receipts
after the temporary encrypted GitHub input is retired. Nothing here resumes the production
loop or starts a production index build.

## Recovery

The daily US chart refresh runs independently from catalog publication.
Use `python microsoft_base_sync.py --ratings` to stage only. The private host
needs the Microsoft history schema and loader before the initial paused
`--ratings --apply` run. The regular cron command adds `--scheduled`, checks
the pause flag and defers writes during indexing. Repeated calls attach
to the same daily ticket. A new UTC day starts a fresh observation.

The five US lists cover only positions exposed on each public page.
Absent or malformed pages leave that chart's last valid day intact.
Weekly and monthly counts are rolling Microsoft values where provided.
They cannot reconstruct past daily values. Only the current game snapshot
is refreshed, so discovery of new product IDs remains a separate task.

- Retry the same command after an interrupted delivery. The private ticket tracks the active run.
  One host job can run at a time. A failed GitHub job or three failed delivery attempts
  archive the ticket. An unconfirmed dispatch is recorded separately.
- A missing segment, malformed listing or incomplete PC page leaves the other sources usable.
  Time limits and repeated failures defer outstanding requests. Throttling stops the affected
  fetches. Missing data never implies removal or zero installs.
- Read `last-success.json` for the latest imported run, source gaps, per-run results and
  cumulative staged counts. Success means a validated import. It cannot establish global coverage.
  Failed or incomplete reads can leave records pending across multiple passes.
- A bad envelope, assignment mismatch, duplicate input IDs or failed database check rejects
  the replacement. The existing database remains available. Keep scripts and snapshots outside
  the document root. The PHP reader is read-only and has no public route.
