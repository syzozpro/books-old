# Board discovery experiment

The model ranks a candidate plan, defined by a catalog topic, a growth metric and a lookback window. It estimates next-day relative performance among games in the same store, metric and order of magnitude of initial size. Tied outcomes receive half credit. The outcome is the mean of the candidate games' peer percentiles. It does not measure causality or probability of virality.

The job fits one histogram gradient-boosted regressor on each of five disjoint shards. Model selection compares ensemble performance on the top 1% of validation rows. Later test dates stay local. The time-aware trial freezes the first experiment's winning settings. Its replay is exploratory because the dates have already been inspected.

## Inputs and limits

Catalog and game identities remain outside the repository. Training requires private local count panels and aligned UTC capture times. Missing counts remain unknown. Features use only measurements through the prediction origin. Cross-store context uses a prior closed UTC day. Store tags and publisher grouping come from a present-day snapshot and may differ from their historical values. Missing future observations exclude incomplete groups from evaluation. A short history can still cause bias.

On a prepared local snapshot, topics.py derives catalog terms, clocks.py aligns capture times, plans.py computes cohort examples with pool.c, and partition.py encrypts anonymous training and validation shards with a per-experiment key. The workflow is an isolated experiment. Its temporary data and secret are retired after a run. Provision a new test dataset and ephemeral key before another workflow run.

select_plans.py checks the returned encrypted artifacts against the shard digests and evaluates the portable models with score.c. confirm.py checks observed movement over each actual candidate window. The local generator automatic.py compiles the ranked choices into one Board. With no references it searches all eligible plans. Optional references constrain the topic set. Use the research preview only for manual review when the model has mixed replay results.

The search space includes observed one-, three- and seven-day movement and requires four distinct studios. Current dates can be displayed in the prepared catalog but are not training labels or historical release features. Scores are precomputed. Generated Boards check current growth on their saved IDs, and new candidate IDs require an updated snapshot.
