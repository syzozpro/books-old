# Google Play mutable-field coverage audit

## Deployment follow-up — 2026-12-03

The initial audit below is historical; its contacts/IAP/regional-rating gaps have since been implemented. Current `catalog_pipeline/play.py` requests field 70 and writes website, support/developer email, phone and address through the shared canonical contact writer. These fields live in `play_details` with their independent observation clock. Malformed optional contacts preserve previous values without rejecting core listing updates. The account badge remains explicitly inferred.

IAP range now writes to `game_commerce.iap_range`; the old `apk_details.iap_range` column was migrated, parity-checked and removed. Due, already-saved non-US rating markets are attached to bounded claims and refreshed through `market_ratings.py`; missing readings preserve saved scores. US remains the canonical listing rating. No unused privacy/content-rating/target-SDK columns were added. Description and APK-version-only attributes retain their documented site/source ownership.

Live `play-contacts.php` and `play-catalog-write.php` SHA-256 hashes match the current repository (`676eb1172739…`, `d2a068004753…`). Run 47190228917 uses the updated worker and preserved cycle 47 checkpoints. Its full cycle is still incomplete; this confirms deployed field coverage, not successful refresh of every catalog row.

## Initial audit

Read-only source/schema/provider inspection on 2026-12-03. No schema edits, data changes, deployment, or control actions by this audit.

## Current worker coverage

The worker requests fields `1,11,14,20,49,52,58,69,79,80,96,97,101,119,141,146`. Every successful listing is identity-checked before parsing.

| Mutable value | Current behavior | Authoritative destination |
|---|---|---|
| Game name | Field 1 current title | `games.title` |
| Developer name | Field 69 display name | `games.developer` |
| Developer listing URL | Field 69 publisher link | `play_details.publisher_url` |
| Categories | Fields 80/119; verified `GAME_*` categories | `games.category`, `game_categories`, displayed label in `play_details.category` |
| Icon / feature image | Fields 96/97 | `game_details.icon`, `game_details.card_image` |
| Screenshots / trailer | Fields 79/101, complete collection replacement | `game_media` source `play` |
| Exact installs / public bucket label | Field 14; valid zero retained, missing measurements preserved | `game_metrics.installs`, `play_details.install_display` |
| Daily installs | One observed cumulative sample; host derives growth | `install_samples` plus derived growth tables |
| US rating and rating count | Field 52, canonical count/score rules | `game_metrics` with `google_play`/`US` provenance |
| Free/paid price | Field 58 | `game_commerce.is_free`, `price` |
| Ads / IAP flag | Fields 49/20 | `game_commerce.ads_supported`, `iap` |
| Current version string | Field 141 version slot | `game_details.version` |
| Update date | Field 146 | `game_details.updated_date`, `updated_source` |
| Original release or marked update fallback | Field 11, else verified field 146 under approved fallback policy | `games.store_release_ts`, canonical `release_ts`/`release_basis` |
| Live/removed status | Verified listing vs explicit RPC not-found; not inference from discovery absence | `games.availability` and observation clocks/source |
| Description | Full text from field 73 when available | Workers and site refresh share `game_details.description` and the Play detail timestamp |

## Displayed fields still owned by site refresh

The current developer panel calls `developer-info.php` → `developer-info-lib.php` on opening a developer. That helper requests RPC fields **69 and 70**, verifies the package, and uses `ads_cached('developer-info-v2:'+package, 86400, ...)`. `ads_cached` delegates to the database-backed `catalog-migration/provider-cache.php`. These are **not refreshed by the new GitHub worker**:

- Website: field 70 `[0][5][2]`.
- Support email: field 70 `[1][0]`.
- Developer email: field 70 `[4][1][0]`.
- Phone: field 70 `[4][3]`.
- Address/country text: field 70 `[4][2][0]`; country is derived for display.
- Account type badge: inferred from presence/absence of a phone, explicitly labelled inferred. It is **not a verified Google account-type field** and should not become an independently authoritative stored fact.

The worker already requests field 69 for name/link, but does not request field 70. `play_details` has no contact columns; adding extraction alone would not update the existing panel unless the shared provider-cache/read path is also wired.

Regional ratings remain site-driven: the canonical dispatcher’s `ratings` route invokes `market-refresh.php`; GitHub currently sends the US listing score/count only. The worker does not refresh every stored `game_market_ratings` country row.

Legacy APK/available-version details remain site-driven through `detail-refresh.php` and the `versions` route. These include APK size/architectures, individual version codes, per-version minimum SDK, temporary download links, and the legacy IAP price-range text. The ordinary Google Play listing does not establish APK download URLs or architecture-specific sizes; these must not be guessed or overwritten with a generic listing value.

## Additional published fields available but not currently stored/read by the worker

A bounded live projection for Minecraft confirmed:

| Source | Verified response shape | Current gap |
|---|---|---|
| Field 10 | Content-rating label, descriptors, rating-system imagery; sample `Everyone 10+` / `Fantasy Violence` | Not requested, parsed, or stored; current schema has no canonical content-rating column |
| Field 70 | Developer/support contact structure | Site-only as above |
| Field 100 `[0][5][2]` | Privacy-policy URL | Not requested or stored |
| Field 141 `[1][0][0][0]` | Target Android SDK; sample 36 | Already fetched, ignored by parser; no canonical current-app target-SDK column |
| Field 141 `[1][1][0][0]` | Minimum SDK + Android version label; sample `[26,"8.0"]` | Already fetched, ignored; `game_versions.min_sdk` is per-version APK data and is not the same ownership scope |
| Field 20 | IAP price-range label | Requested but only converted to boolean; `apk_details.iap_range` can remain an older APK-derived label |

Current `game_details.size`, `architectures`, `tags`, and `artwork_fallback` are not populated by the new Play parser. They are preserved from other sources. `create_date`, first-seen/import timestamps, and historical version timestamps are historical facts, not mutable listing fields that should be refreshed each loop.

## Scope decision needed at integration

The implementation covers the core catalog fields but does **not** yet justify saying every displayed mutable field is updated by GitHub. Contacts, IAP range, and regional ratings require an explicit shared update/read contract if the worker is to own them. Extra unused fields such as content-rating/privacy/target-SDK should not be added merely because they exist; the user's earlier instruction was to avoid unused database fields. Keep description site-owned as explicitly requested. Keep account type marked inferred, and do not fabricate unsupported APK attributes.

No further host probes were made after SSH reported `fork: retry: Resource temporarily unavailable`; the root was notified of possible shared-host process pressure.
