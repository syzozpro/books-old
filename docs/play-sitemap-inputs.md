# Google Play catalog inputs

The host dispatches `catalog-artifact-google_play.yml`. All sitemap work runs on GitHub. The server receives the existing discovery manifest and collection results.

## Order and ownership

1. `google_index` verifies the Google indexes agree on the snapshot and contain every page number.
2. `google_files` assigns contiguous ranges to up to 60 jobs. Job i owns pages from floor(i × count / jobs) up to, excluding, floor((i + 1) × count / jobs). Each job uses up to 50 concurrent reads.
3. After every Google download succeeds, `extra_index` reads the supplemental indexes. The AppsXray reader uses three application indexes by default. Set the repository variable `APPSXRAY_SITEMAP_ROOTS` to a whitespace-separated list of HTTPS index URLs to replace them. Child URLs come from those indexes on each run.
4. `extra_files` splits the discovered URLs across up to 60 jobs with the same concurrency setting. A job with two URLs starts at most two reads. GitHub may queue jobs according to available runners.
5. `prepare` verifies and reads the encrypted intermediate files in source order. It keeps Google's page numbers, skips package IDs present in Google, and accepts each additional ID once across all sources. Each supplemental leaf produces separate Google-format gzip XML files with up to 50 IDs each. A leaf with zero additions produces no file.
6. Each of the 60 collectors reads only its encrypted partition. Page number modulo 60 determines the owner. Existing Google listing checks still decide which candidates qualify as games. The saved-game refresh, retries, host writes and indexing follow the existing workflow.

## Adding another website

In `catalog_pipeline/supplemental_sitemaps.py`, register a discovery function in `TASKS` and a reader under the same name in `SOURCES`. Registration order determines priority after Google. Use a unique source name other than `google_play`.

- The discovery function returns an ordered sequence of public, non-secret sitemap URLs. These travel in the Actions job outputs. Validate the protocol, origin and paths before fetching.
- The reader accepts a list of assigned URLs. Yield one pair of a safe log label and a list of valid Android package IDs per leaf. Preserve case and duplicates for accurate counts. Reject incomplete or invalid responses.
- Test overlaps with Google, earlier sources and repeated IDs from the same source. Run `python -m unittest test_play_inputs test_artifact_prepared_play test_google_sitemaps test_supplemental_sitemaps test_play_xml`.

## Counts and recovery

Google Play is required. AppsXray and other supplemental websites are optional. The first AppsXray application index doubles as the availability check, with a 10-second socket timeout. If any index is unavailable or invalid, the workflow warns and schedules no downloads for that source. When all optional indexes fail, a single no-op job preserves the workflow dependencies.

If a file fails later, the downloader records an explicit failure in its encrypted output. Preparation discards the entire affected source for that run, including earlier tentative additions. Other sources can still supply those IDs. The final plan reports `skipped: true` and `added: 0`. A new cycle checks the source again. The optional index step has a two-minute deadline and each optional download step has five minutes. Hitting a deadline skips the sources in that step.

Google failures, broken encryption and missing transfer artifacts remain errors. Only an explicit source skip can omit planned data.

`prepared_play` reports Google entries and unique IDs. For each additional source, `on_google` counts entries already in Google's snapshot, `duplicate` counts previously accepted supplemental IDs and `added` counts fresh candidates. A missing counter means zero. The added count includes apps and potentially unavailable listings.

The runner parses raw XML in memory. Compressed package lists are encrypted for transfer with two-day retention. The prepared partitions have the same 14-day retention as the collection journals. Host cleanup includes both sets after the stage retires. A missing or corrupt partition prevents collection. A published plan pins the original inputs for retries and repairs. Before publication, rerun failed jobs while the inputs exist. If the intermediate artifacts expire before a plan is published, rerun all jobs to build a fresh snapshot.
