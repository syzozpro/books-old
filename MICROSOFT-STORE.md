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
Extended IDs use individual Store listings. The snapshot can include applications, bundles
and incomplete products. Only confirmed game listings enter search.

## Recovery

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
