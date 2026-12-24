# Board discovery experiment

The model ranks a candidate plan, defined by a catalog topic, a growth metric and a lookback window. It estimates next-day relative performance among games in the same store, metric and order of magnitude of initial size. Tied outcomes receive half credit. The outcome is the mean of the candidate games' peer percentiles. It does not measure causality or probability of virality.

The workflow compares twelve gradient-boosting configurations on five disjoint training shards. The top 1% of predictions on a validation date determines which ensemble to keep. Two later dates are replayed locally. Earlier experiments used those dates, so these are exploratory checks.

## Inputs and limits

Game identities and catalog text stay local. Missing counts remain unknown. Timing features use observations through the prediction date and cross-store context uses a prior closed UTC day. Current tags and publisher identities can differ from historical ones. Groups with missing next-day readings are excluded from evaluation. These constraints can bias results.

Use prepare.py and clocks.py on approved private count panels. rules.py builds native predicates for store categories, tags, tag intersections and title phrases. plans.py computes historical examples with pool.c. partition.py encrypts anonymous numeric training and validation shards under a temporary key. The workflow is an isolated experiment. Its release and secret are retired after each trial. Provision fresh shards and a new temporary secret for the next run.

select_plans.py checks the returned encrypted artifacts against the shard digests and evaluates the portable models with score.c. confirm.py checks observed movement over each actual candidate window. The local generator automatic.py compiles the ranked choices into one Board. With no references it searches all eligible plans. Optional references constrain the topic set. Use the research preview only for manual review when the model has mixed replay results.

The search space covers one-, three- and seven-day windows with evidence from four or more studios. Current launch dates are reference context. The model ranks rules, including the metric and window. A deterministic compiler handles native node wiring. Reference topics use inverse frequency, shared evidence and coverage to focus the ranking. Results may include the reference if it qualifies.

Each refresh reads the catalog, checks filters and ranks positive momentum again. Rules have no candidate lists or custom scripts. For automatic discovery the local scoring step favors expected gains on games not covered by earlier rules in the snapshot. Only the rule order is saved. Very broad non-wishlist branches have a visible 5,000-game history budget. The Board keeps up to ten different developers per branch and merges branches fairly. The final limit is a ceiling. The generator uses the saved model snapshot to pick rules, so new rules require regeneration. The model does not run in the website.

Title training uses word spans and Board Keywords uses substring matching. Training requires full observation windows while Board Momentum can use partial windows. A publisher name may group studios differently across stores. Replay scores are estimates for the training rules, not measured accuracy of the final Board. Run `python3 test_rules.py /path/to/catalog-migration` to test native filters against changing sample data.
