# Board discovery and graph search

The generator writes one editable Board for each selection. Press Return for automatic trends or enter one or more saved IDs, packages or store links. Separate inputs with spaces or commas. Import the file in Board through Flow menu → Import → From file. Repeating a request replaces its generated file. Keep a separate copy of hand edits.

## What is learned

The first predictor ranks native catalog rules using the saved snapshot. Seed relevance uses shared attributes and inverse document frequency. The second predictor scores candidate graphs by expected next-day utility. Input membership, game titles and publisher identities remain local. Each exported graph queries live games and can include the reference itself.

A deterministic sampler explores supported combinations of momentum, acceleration, breakout, sort order, positive filters, developer deduplication, list intersections, branch order, optional merging, and optional result limits. It compares alternatives with and without final refinements. A compiler enforces the Board schema, including the required Trend results endpoint. The default view shows individual games. Refreshing a Board reruns its rules. New strategy selection requires running the local generator again.

## What is configured

Search is bounded. The local shortlist normally admits four topics per metric and expands for uncovered references. Non-wishlist topics above 5,000 catalog occurrences are skipped to limit history costs. The default search uses 320 trials plus comparisons of intermediate results. Use --budget to change the trial count and --limit for an explicit final ceiling. No game IDs are embedded in the result. Data limitations can leave a seed without a usable rule.

Titles are tokenized in training while Board uses substring search. The generator avoids known collisions and can build exclusion filters if no unambiguous reference topic is available. New titles, changed tags, differing studio spellings, partial time windows, and changing availability can cause live results to differ from replay. Topic relevance can be broad.

## Evaluation and limits

The training target is next-day peer percentile within a metric and initial order of magnitude. An improving wishlist rank counts as growth. Missing readings remain unknown. A logarithmic position discount favors earlier results and each studio contributes once. A neutral prior reduces the influence of short lists. The graph scorer uses a total of 63 inputs, including history summaries and structural features. The model is trained for relative movement, not virality or semantic similarity.

See replay.json for the graph comparison and evaluation.json for the earlier topic experiment. We chose among 12 ensembles on a validation day and evaluated on a later day. The replay used sampled topics and up to 160 games per topic. Current metadata, prior experiments on the same dates, and the short wishlist history can bias results. Evaluation measures the scorer on simulated candidate sets, not the complete live retrieval pipeline. Launch dates are context for references. Signals cover Google Play installs, Steam reviews and Steam wishlists.

## Reproduction

The local data preparation uses prepare.py and rules.py on approved historical snapshots. The topic model uses plans.py and select_plans.py. For the graph scorer, panel.py prepares the local history index, sample_graphs.py creates dated examples, and partition.py seals five numeric shards. GitHub trains 12 variants on each shard. select_graphs.py checks encrypted outputs, selects the ensemble and replays held-out queries. Each trial requires new temporary data and credentials. The server collection loop is independent.
