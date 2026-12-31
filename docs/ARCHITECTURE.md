# Architecture and Data Contracts

This book describes current data, runtime, calculation and access contracts.
[Product Vision](PRODUCT_VISION.md) owns purpose; [Development](DEVELOPMENT_PROCESS.md) owns
delivery/verification; [Owner Operations](OWNER_OPERATIONS.md) owns procedures;
[Project Wiki](PROJECT_WIKI.md) is dated status. Release-numbered versions remain meaningful wherever
code still reads them.

## Contents

- [3.1 Core invariants and value states](#core-invariants)
- [3.2 System, runtime and access boundaries](#runtime)
- [3.3 Evidence model, originals and revisions](#evidence-model)
- [3.4 Time, coverage and consistent reads](#time-and-coverage)
- [3.5 Acquisition, synchronization and reprocessing](#acquisition)
- [3.6 Source identity, eligibility and selection](#source-selection)
- [3.7 Weight, body composition and image intake](#weight)
- [3.8 Garmin records, capability and native metrics](#garmin)
- [3.9 Google records and acquisition contracts](#google)
- [3.10 Sleep eligibility, quality and historical reports](#sleep)
- [3.11 Steps: observed, completed and all-time](#steps)
- [3.12 Deterministic analytics and saved-data analyses](#analytics)
- [3.13 Context and laboratory documents](#context-and-labs)
- [3.14 UI, routes and presentation](#presentation)
- [3.15 Evidence packets, reports and AI access](#evidence-and-ai)

<a id="core-invariants"></a>
## 3.1 Core invariants and value states

Preserve original evidence, competing values and revisions. Physical device, provider/input application
and measurement algorithm are distinct identities. Canonical selection references eligible evidence
without erasing alternatives. Parsers, rules and derived algorithms are versioned; equal inputs/rules
produce reproducible ordered results and hashes.

Every result identifies source, observation date or actual window, unit and coverage. Provider-native
scores and Health-Check-derived metrics have distinct names. Consumer BIA, wearable associations and
assistant interpretation establish neither diagnosis nor causation. No universal Health-Check Recovery
Score is implemented; a new score requires a separate validated contract.

| Leaf state | Meaning |
| --- | --- |
| `missing` | Owning source field is absent. |
| `null` | Explicit JSON null. |
| `value` | Supported value, including genuine permissible zero. |
| `invalid` | Unsupported type, shape, unit or field-specific value. |

Availability (`unavailable`, `unknown`, `confirmed_empty`, `failed`, `partial`, `not_requested`)
describes another layer, never replacement zero. `confirmed_empty` requires successful semantically
complete acquisition. Request loading/error and explicit no-change comparison are separate states.
Quality labels do not replace counts/exclusions.

One deterministic Python layer serves UI, reports and AI. Framework objects do not enter pure
calculations. An LLM explains evidence rather than calculating raw time series. Read capability never
implies sync/import/confirmation/admin access. Original comments/documents are untrusted data, not tool
instructions.

<a id="runtime"></a>
## 3.2 System, runtime and access boundaries

Windows-first runtime: Python 3.12+, FastAPI/Uvicorn, SQLAlchemy/Alembic, SQLite WAL. Routes call
services, repositories transact, pure analytics consumes typed input. One codebase/database supports CLI
acquisition and dashboard. No required Redis/Celery/Kafka/Postgres/container or multi-tenant
infrastructure.

```text
provider / image / document
  -> immutable artifacts and acquisition observations
  -> provider-specific typed current records
  -> canonical references and deterministic analytics
  -> dashboard / frozen evidence / configured read adapters
```

Runtime data/artifacts/logs/secrets live outside Git/checkout. `%LOCALAPPDATA%\Health-Check` is the
generic default; actual roles belong in [machine layout](OWNER_OPERATIONS.md#machine-layout). Startup
can create/migrate its selected profile and is not a read-only diagnostic. Code updates do not refresh
restored copies. Copied real data remains real, excluded from fixtures/CI.

UI/read/import defaults to `127.0.0.1` with Host/Origin protections. `GET /healthz` reports UI
liveness. Public exposure is unsupported. Neither UI mode accepts openScale requests.
The separate ingest listener, its credentials and its bind options are retired.

<a id="home-server"></a>
### Optional single-owner home server

`ui_mode=home-server` mounts the same services behind direct Uvicorn TLS/global authentication. Bind is
one explicit RFC1918 IPv4; `127.0.0.1` is also allowed for verification.
Wildcard/public/hostname/link-local/overlay binds are rejected. Externally supplied certificate/key must
be currently valid and match the IP. Client trust is an operator gate; proxy-header trust/access logs
are disabled.

Interactive passphrase setup stores a salted scrypt verifier: N=131072, r=8, p=1, 16-byte salt.
Verifier/TLS files are outside checkout and profile; profile backup does not transfer browser access. No
automatic credentials or password argument/environment input exists.

Only exact `/login` and nonsensitive `/healthz` are public. Authentication precedes
pages/APIs/exports/documents/errors/static files. Login rejects queries/return URLs. Unsafe methods
including login/logout require exact HTTPS Origin; Referer/Fetch Metadata, when present, must be
same-origin. Duplicate authority, Origin/session-cookie ambiguity is rejected. Loopback exceptions do
not apply.

Login replaces the cookie with a fresh 256-bit opaque token; the bounded 16-session process store
retains SHA256 keys/timestamps. Cookie: `__Host-healthcheck`, Secure, HttpOnly, SameSite=Strict, Path=/,
no Domain. Idle expiry 30 minutes; absolute expiry 12 hours. POST logout/restart revoke sessions.
Verifier replacement/unreadability fails closed until restart. Five login attempts/minute precede KDF;
form cap 4096 bytes, arrival deadline ten seconds. Responses are no-store with framing/referrer
protection. Passwords/cookies/bodies/URLs are not application log fields. This code does not establish
an installed home-server setup.

Read, ingest, Context/import write and admin are distinct capabilities. OS/user controls protect local
files. MIT core retains donor attribution/license obligations. openScale/openScale-sync are external GPL
programs referenced by historical records. AGPL VitaSync and unlicensed
`garmin_ai` are reference-only.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `healthcheck-offsite-v1` | Offsite backup | Versioned encrypted envelope | [Operations](OWNER_OPERATIONS.md) owns backup/recovery; not read access. |
| `multidomain-synthetic-v2` | Fixed demo seed | Synthetic reset certificate | Never authorizes real-profile reset. |
| `r01-six-month-synthetic-v1` | Legacy demo | Recognized seed identity | Strict reset allowlist. |
| `synthetic-demo-v1` | Demo extractor | Invented deterministic extraction | No real provider evidence. |

<a id="evidence-model"></a>
## 3.3 Evidence model, originals and revisions

Generic spine: `providers`, `physical_devices`, `acquisition_sources`, `measurement_algorithms`,
`raw_artifacts`, `ingest_batches`, `ingest_events`, `sync_runs`, `sync_stream_state`,
`coverage_intervals`. Algorithm identity belongs to each measurement, not merely its session.
Unattributed account data never acquires a physical device by inference.

| Layer | Identity and responsibility |
| --- | --- |
| Original | Immutable content-addressed bytes, SHA-256, size, media type and safe relative reference; filenames are metadata. |
| Acquisition | Source/window/run receipt with independent chronology even for repeated bytes; exact retries converge. |
| Typed evidence | Separate scalar/session, sleep/stage, activity/intraday, Context and lab entities, not universal EAV. |
| Current projection | Provider-specific revision/recency interpretation, not immutable history or automatically canonical. |
| Canonical selection | Versioned references retaining losing evidence. |
| Derived/frozen output | Input IDs/content hashes, rule/algorithm, time and frozen selected values; corrections do not rewrite it. |

Garmin originals use `garmin_raw_payloads`/shared artifacts under
`artifacts/payloads/<aa>/<sha256>.<ext>`. Immutable `garmin_payload_observations` retain
event/run/window/received time/filename/interpretation/diagnostics. `garmin_source_records` parents have
daily/sleep/activity/intraday/FIT children, `garmin_record_metrics` and `garmin_sleep_stage_intervals`.
ORIGINAL FIT retains raw evidence with a typed marker.

Google has dedicated `google_sources`, `google_raw_payloads`, `google_payload_observations`,
normalization attempts, source records and typed children/metrics. Artifacts use
`artifacts/google/payloads/<aa>/<sha256>.<ext>`. It reuses the generic spine, never Garmin tables. Query
context and device evidence remain separate.

Google normalization attempt bodies use `zlib-1` (zlib level 1), with the original
UTF-8 byte length and SHA-256 stored alongside the BLOB. That SHA must equal the
normalization DTO's `projection_fingerprint`. `google.projection_storage.read_projection`
is the single body accessor: it verifies codec, stream, length, SHA and UTF-8 before
returning text, and fails with `Google projection verification failed` on corruption.
New attempts store no text body. Migration 0023 copies and verifies bounded batches
into a resumable shadow table before atomically replacing the immutable attempt
table; attempt identities, metadata, constraints, indexes and triggers are retained.
Downgrade restores exact text. Compaction via VACUUM is separate Owner maintenance;
this representation change requires backup/restore rehearsal before deployment.

Photo confirmation uses `measurement_sessions`/`scalar_measurements`; corrections supersede, never
erase. Derived measurements record input IDs/hash. Canonical rules store serialized rule/hash. Runs
retain scope, rule/input-revision hash, build, times, status/counts/sanitized failure; selections
require a run. Successful `(scope, rule_hash, input_snapshot_hash)` replay converges. Changed
inputs/rules create a new run; failed runs cannot become active.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `r02-garmin-persistence-contract-v1` | Garmin repository | Original/observation/current spine | Caller-owned transaction; no acquisition. |
| `garmin-observation-v1` | Observation key | Source/run/window/interpretation | Hash alone is not acquisition identity. |
| `r04-google-persistence-contract-v1` | Google repository | Dedicated evidence spine | No context pooling. |
| `r04-google-persistence-shell-v2` | Typed shell | Shell interpretation | Not full normalization. |
| `google-observation-v1` | Acquisition key | Query provenance | Replay cannot advance chronology. |
| `google-normalization-attempt-v1` | Attempt key | Original interpretation | Separate from fetch success. |
| `google-record-v1` | Legacy current key | Context/path identity | Compatibility retained. |
| `google-record-v2` | Current key | Path-free instant/interval scope | Not device identity. |
| `google-instant-sample-v1` | Samples | Source/stream/context/UTC instant | No response-position identity. |
| `google-no-instant-identity-v1` | Unidentified evidence | Missing instant identity | No invented chronology. |
| `google-hr-interval-v1` | HR rollups | Path-free interval identity | Distinct from samples. |
| `google-unidentified-sleep-occurrence-v1` | Id-less sleep | Occurrence fingerprint | Not external session proof. |
| `google-sleep-logical-session-v1` | Sleep revisions | Logical grouping | Acquisitions stay separate. |
| `google-steps-unidentified-v1` | Invalid Steps | Audit identity | No valid projection without endpoints. |

<a id="time-and-coverage"></a>
## 3.4 Time, coverage and consistent reads

Date-only stays civil date/null UTC. Local-only naive time has no invented zone. UTC instant, original
local timestamp, numeric offset, IANA zone and field paths retain separate roles. Explicit GMT/UTC
fields establish UTC by semantics; paired Local fields preserve wall time. Garmin offsets accept
-1439..1439 minutes (-23:59 through +23:59). Conflicts give diagnostics, not clock repair.

Sleep aligns to local **wake date**; activity to persisted `source_local_date`.
Receipt/filename/requested day/UTC date cannot supply missing source date. `lag 0` means same analytic
date; `lag +1` pairs next date; direction is explicit. Travel policy does not rewrite saved clocks.

### Owner calendar and completed days

`Settings.owner_timezone` is a `ZoneInfo`-validated IANA zone, default `Europe/Moscow`, env
`HEALTHCHECK_OWNER_TIMEZONE`. `owner_time.owner_now/owner_today` convert current UTC; host/browser zones
do not choose Owner today. This includes initial editable Context date. Explicit Context “Сейчас” still
proposes browser-local clock/zone for review.

Owner calendar does not reinterpret saved dates, fixed analysis/completion policies, Weekly Digest
schedule or Google Steps catch-up cursor binding. Completed Garmin Steps and Overview
Sleep/Steps/Stress/Body Battery use explicit `Europe/Moscow`: rolling windows end yesterday retaining
day count; custom Overview retains start and caps end at yesterday. Empty intersection yields no number.
Weight/Activity retain requested windows. This is not provider finality.

Overview Sleep/Stress use one eligible daily value per source date, never intraday averaging to resolve
collisions. Means weight eligible days equally; missing days are excluded, valid zero participates.
Incomplete reads withhold means. Sleep/Stress retain 400-day/2000-point bounds; Garmin Steps 1–366 days;
Google Steps exact 7/30. Unsupported spans stay unavailable without clipping. Selected-day Stress
baseline is separate.

### Overview additions from saved Garmin summaries (#702)

The completed-day Overview alone can fill dates missing a dedicated current
record for the selected Garmin source. Any such record reserves its date,
including a null, invalid or ambiguous measurement. This does not change the
scalar query, source projections, Brief packets, statistics or exports.

The paired Garmin Steps reader also extracts four optional numeric fields from
the originals it already verifies. The window must complete within its existing
1–366 day and resource limits. Only a proven latest acquisition after the Moscow
day boundary with a single distinct original can supply a value. The step count
itself is irrelevant. Dated `averageStressLevel` (0–100) contributes to Overview
stress with one equal-weight value per day in both comparison periods. Its dates
are marked in the disclosure. Existing eligible stress stays visible when no
supplement can be proved. A failed base series cannot be replaced by summaries.

The expandable list shows only added observations, with dates and units:
`maxStressLevel` (0–100), `averageSpo2` (daily, positive through 100 percent),
and `dailySleepDTO.averageRespirationValue` (positive breaths per minute during
sleep). The latter requires a unique eligible sleep duration for the same wake
date and a matching verified sleep original. Check the selected record, source,
observation, digest, date and duration as for Sleep Need. Read only nights
without a respiration record in the current window, at most 400 originals,
1 MiB each and 32 MiB total. Omit the optional sleep list on budget overflow.
An ordinary respiration snapshot is never relabelled as a nightly average.

Body Battery at wake (`bodyBatteryAtWakeTime`, 0–100 points) is an independent
daily observation. Keep all verified mornings within the selected completed
period, including dates with intraday samples. Display the latest available
morning and its actual date, with a dated list in the same card. Morning values
never supply a missing daily maximum or affect the graph, mean or comparison.

### Coverage, freshness and physical snapshots

Acquisition completeness, usable dates, wear coverage, local-search completeness, refresh success,
evidence age and restored-copy age are distinct. Watermark is not contiguous history. Return
requested/actual bounds, observed/expected counts where meaningful, gaps/freshness, source/algorithm
breakdown, exclusions/versions. Sparse Weight cadence defaults to seven days, not daily expectation.

Atomic coverage precedence: evidence gives `present`; otherwise capability block gives `unavailable`;
complete successful empty fetch gives `confirmed_empty`; required failed attempt without later success
gives `failed`; otherwise `unknown`. Contradictions remain visible to domain readers.

`source-freshness-v1`: `fresh | quiet | stale | unavailable | unknown | not_requested`. Daily cadence
24h, due 36h, grace 72h, refresh overdue 48h; activity inventory seven civil days/refresh overdue 48h.
Voluntary Weight is non-alert by default. Required/optional scopes differ; unavailable optional metrics
do not alone fail provider health. Unresolved/future chronology is not fresh; read success is not
recovery.

During one owner-facing freshness evaluation, each Garmin or Google provider is looked up once
and its terminal sync history is shared across that provider's streams. Each stream still reads
its own evidence, failures and recovery. A clean session uses one physical SQLite snapshot.
A session with pending edits keeps the existing per-stream reads with autoflush disabled.
The next evaluation reads the provider history again.

Compound reads pin one physical SQLite transaction including queue/freshness.
Pre-BEGIN/prior-transaction ORM caches must align: reject pending new/dirty/ deleted state before cache
actions, retain flushed writes, expire clean caches for new/reused physical transactions, preserve
caller transaction/close. `expire_on_commit=False` is insufficient alone. Export guards:
[3.15](#evidence-and-ai).

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `coverage-v1` | Weight | Cadence bins/counts/states | Not imputation. |
| `garmin-coverage-v1` | Garmin repository | Shared coverage/sync facts | Static capability is not availability. |
| `source-freshness-v1` | Diagnostics | Scoped chronology | No provider call/recovery. |

<a id="acquisition"></a>
## 3.5 Acquisition, synchronization and reprocessing

Raw transport is stored before/atomically with normalization. Stable identity converges retries; receive
order never defines event order. Failures retain replayable evidence/sanitized codes. Only complete
authoritative collections retire absences; partial/unknown/failed/truncated reads preserve prior
members. Complete empty can retire all; retired rows/originals/observations remain.

Garmin `garmin:v1:record:<sha256>` binds source/stream/stable ID. Semantic fallback binds
source/stream/time/sorted present non-null typed metrics, including zero, excluding receive
time/order/unknown fields. Identical id-less events may stay indistinguishable. Production
`garmin:v1:reconcile:` binds source/stream/surface/ time/sample token; provider token precedes array
index. Index-only identity retains reorder ambiguity. Changed timestamp creates new identity; complete
authority may retire old identity.

Newer observation `received_at` updates current state; older replay cannot roll back/insert
vanished/un-retire members. Ordinary sync/backfill uses whole-collection stale guard; per-row handling
is reserved for offline overlapping replay. Singleton/intraday need complete day response; activities
require all pages plus terminal short/empty page. Full last page/budget stop stays partial/unknown
without successful checkpoint. Resume refetches page zero.

Historical/incremental/refresh namespaces are separate. Ordinary backfill skips present/confirmed-empty;
`--reprocess` refetches version-stale present, still skips confirmed-empty. Offline `garmin-reprocess`
reads originals without providers or historical/incremental checkpoint writes. Newest eligible windows
replay in receipt order; requested dates hard-bound effects; clipped/incomplete collections cannot
retire absences. Empty currentness uses versions, not invented rows.

| Entry | Exact bounds |
| --- | --- |
| Garmin incremental | Trailing default 7 days, maximum 14; 140 provider requests; activities page size 20, maximum 5 pages. |
| Garmin history | Chunk default 7 days, maximum 14; span 3660 days, 140 provider requests. |
| Garmin offline replay | Span 3660 days, 140 observations; HRV original 1 MiB, duplicate-key rejection. |
| Training sync | At most 14 Readiness days and one Status response requested at end date. |
| Google sync | 80 data requests, 40 pages/fetch, page size 500 (Sleep 25 records/page), 3 attempts/page; backoff 0.25/0.5/1.0 seconds; first-run lookback 1 day, HR rollup maximum 14 days/default window 60s. |
| Google history | Chunk default 7/maximum 14 days, span maximum 3660 days, 80 data requests. |

HRV replay uses verified `hrvSummary.calendarDate`, not window equality. Old v1/v2 undated singleton
retirement requires its own source/surface/version/ integrity/chronology to prove the same in-range day
as the dated replacement, atomically. Other days/clipped/unknown coverage remain intact. Resume cannot
let unrelated restored days/impossible legacy transitions starve newer evidence.

A profile operation lock spans supported sync/backfill/refresh/reprocess. Non-reentrant stale-SyncRun
recovery cutoff-terminalizes only provably orphaned running rows as failed, without deleting
evidence/resetting checkpoints/inferring success. Owner policy disables only `google:heart_rate` or
`google:steps`, JSON cap 64 KiB/nesting 32. Disabled is intentionally uncollected, not provider-empty.
Refresh Steps/catch-up are opt-in, separate from bare CLI defaults. Procedures:
[Operations](OWNER_OPERATIONS.md).

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `r02-garmin-incremental-sync-v1` | Sync | Trailing reconciliation | Not contiguous history. |
| `r02-garmin-historical-backfill-v1` | History | Resumable chunks | Separate namespace. |
| `r02-garmin-collection-reconciliation-v1` | Current collections | Identity/authority/recency | Partial cannot retire absences. |
| `r02-garmin-collection-reprocess-v1` | Offline replay | Version-aware updates | Explicit, never read-triggered. |
| `r04-google-sync-coverage-v1` | Google sync/refresh | Pagination/coverage/cursors | Context-specific completion. |
| `r04-google-historical-backfill-v1` | Google history | Resumable namespace | No assumed ordering. |
| `healthcheck-collection-policy-v1` | Owner policy | Explicit disabled scopes | Does not alter evidence. |
| `healthcheck-owner-refresh-v1` | Base refresh | Operation result | No optional Steps. |
| `healthcheck-owner-refresh-v2` | Steps refresh | Selected Steps result | Optional consent. |
| `healthcheck-owner-refresh-v3` | Catch-up refresh | Bound cursor/result | Not unlimited recovery. |
| `healthcheck-sync-run-recovery-v1` | Maintenance | Orphan/cutoff diagnostics | Not acquisition. |

<a id="source-selection"></a>
## 3.6 Source identity, eligibility and selection

Friendly Garmin/Google labels retain exact account/source/device/algorithm identity per metric/window.
Family is not device proof; overlapping observations are not additive. Display, numerical comparison and
canonical switching differ. Delta requires compatible definitions/units/windows/denominators. Garmin
remains canonical Sleep default under [3.10](#sleep).

`select_metric_source` chooses only after complete metric-specific search proves one eligible source.
Equal values/latest date/UUID/history length never break ties. Ambiguous-only sources compete; two
eligible sources conflict even on disjoint dates. Incomplete blocks selection/prefix mean. Exact
overrides bypass unrelated identities without fallback when empty. No pooling/persisted preference.

| Consumer | Search scope |
| --- | --- |
| Overview Google RHR | 32 sources, 400 days, 4096 records/source, 256/day; selected packet/rational mean reused. |
| Overview Garmin values | 16384 metric rows for the selected window, cap+1; exceeding withholds all five Garmin cells, Google/training unaffected. |
| Data latest RHR | Opt-in `google_auto_select=True`; 32 sources, 32 date groups, 256 candidates. |
| Data latest Sleep | 32 sources, 32 date groups, 256 candidates, 200/night; complete same-date groups. |
| Statistics Sleep | Five summary windows, shared metric source-cell decision. |
| Sleep evidence | Opt-in `google_auto_select`; combined `sleep_google_auto_select`; exact ID wins; 400/provider range cap remains. |

On the initial Overview page, when the main cards already establish that the page has data,
the extra Garmin read loads only the visible HRV cell. A bounded probe still checks the shared
limit across all five Garmin metric codes. For a single Garmin source, the compact read favors
the metric-code index. With several sources, it uses the selected source, all supported record
streams and the date range. Both paths count the same rows toward the limit and use the same
ordering and ambiguity rules for the visible value. When the main cards have no evidence, the page
checks all five Garmin cells, then Google daily vitals and then Garmin training, stopping as
soon as one establishes that the Overview has data. These reads share the page's snapshot.

Overview HRV (#541) can enrich the single usable current Garmin weekly cell, only after the
same source, date, ambiguity and row limits above. For the selected `daily_health/hrv_status`
record and `payload.hrvSummary.weeklyAvg` metric, read at most its one linked JSON original
(same source and stream, canonical profile path, ≤1 MiB, exact size and SHA-256, unique keys).
Require `hrvSummary.calendarDate` to match the record and all supplied calendar dates, and
`weeklyAvg` to match the stored value. These HRV numbers must be nonnegative JSON int32
values, including zero. Show `lastNightAvg` in ms with the actual summary date. Independently,
show `baseline.balancedLow`–`balancedUpper` in ms only as an ordered pair (low ≤ high)
for the **weekly mean**, never as a nightly classification. Unproven details stay absent
without changing the weekly cell, searching other dates, replaying or expanding exports.

Latest search is not exhaustive older history. Newer exclusions, real date/age/ historical status stay
visible; explicit dates never fall back. Automatic requests keep exact requested ID null, disclose
resolved `source_identity`/`source_selection`. Conflict/incomplete/no-eligible Sleep gives
`source_range=null`, not omitted section.

On the Data card only, an automatic Google latest-Sleep `search_work_cap` keeps
`search_incomplete`, no selected source and no latest observation. An optional
`evaluation_night` is a separate complete query for the evaluation wake date in the
same snapshot. It checks the full inventory and the whole night (200 records
across sources), using the existing source and role rules. Only a unique eligible
source yields a dated observation. No older-date fallback, persisted choice,
change to explicit reads, Statistics, exports or canonical Sleep.

Cycling discovery evaluates only `cycling_distance_meters` across exact Garmin sources in 7/30,
trailing365, YTD/calendar-year windows (maximum 366 days). Packet retains `contract_version`,
`reader_contract`, `evaluated_at`, `requested_window`, `metric`, `freshness`, `read_limits`,
providers/options/ eligibility/summary. `selection_policy=caller_owned_no_automatic_selection`; ID order
is enumeration only. Exact `cycling` counts, not `road_biking`; zero is eligible, duplicate-current
ambiguity conflicts.

Provider state precedence: `search_incomplete`, `ambiguous_records`, `multiple_eligible_sources`,
`unique_eligible_source`, `no_eligible_values`, `source_missing`. Incomplete suppresses all Garmin
options/counts (null, not zero). Statistics selects only the completed unique option without ambiguity;
explicit choice never falls back. Automatic return navigation preserves that mode, not provider-wide
override. Other metrics do not inherit this choice.

Google `not_collected`/`typed_activity_stream_not_collected` here is a cycling-reader limitation: counts
null, `options=[]`, `search.scope=persisted_stream_contract`. It does not describe the separate
implemented [exercise import](GOOGLE_EXERCISE_IMPORT.md).

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `sleep-window-selection-v1` | Sleep source choice | Complete eligible-source decision | Not global preference. |
| `cycling-distance-source-discovery-v1` | Cycling discovery | Exact-type reducer/provenance | No persisted choice. |

<a id="weight"></a>
## 3.7 Weight, body composition and image intake

Routine Xiaomi Home/S400 intake retains immutable image, extraction set, editable candidates and
confirmation separately. `ImageMeasurementExtractor` takes artifact reference/locale-zone hints/schema,
not arbitrary paths. Output retains extractor/ provider/model/prompt/schema, group, metric/source text,
proposed value/unit/time, nullable model confidence and optional region evidence. Invented constant
confidence is forbidden; failed extraction leaves replayable evidence.

Exact bytes deduplicate by hash; changed interpretations create candidate sets. Confirmation is
transactional/idempotent; rejection retains audit without measurements. Changed sidecars stage pending
corrections linked to original event even with reused extraction identity. Exact correction replay
converges; confirmed replay is `DUPLICATE`. Rejection leaves current/canonical state unchanged. Equal
date/value across images is not event proof; no fuzzy merge. Photo service accepts at most 100
files/batch, 10 MiB/image; storage names are generated.

### Auto-confirm and metadata origins

Owner adapter commits image/candidates first. Auto-confirm requires one image, one extraction set, one
plausible group, exactly one evidenced weight, no repeated/ unsupported metric, finite values/supported
units, consistent source date/precision, no warnings, all pending Xiaomi Home/S400/photo provenance and
accepted algorithm identity/group/producer. Conflicts give `NEEDS_REVIEW` without confirmation. New
extraction for handled bytes is never auto-confirmed; confidence is not policy.

Post-0015 `metadata_origins_json` has exactly `provider_code`, `physical_device_code`,
`source_application`, `source_local_date`, each in
`visible | owner_attested | workflow_profile | unknown`. Legacy NULL means unrecorded, without backfill.
Workflow defaults are not visual evidence. Date is never workflow-profiled: sidecar gives visible;
explicit current-request `--owner-attested-date` gives owner_attested; otherwise unknown. No clock/EXIF/
filename/prior-chat inference. Vision permits visible/unknown only. Terminal history is immutable. Equal
evidence/origins replay duplicates; unchanged legacy NULL uses read-time wildcard without rewrite;
changed origins stage identity-bearing `correction:` sets.

### Metrics and calculations

Weight is kg; BIA is algorithm-dependent. Xiaomi-app and openScale S400 composition are non-equivalent
without versioned calibration. Unknown app/formula/version does not mean equivalent. Weight can share a
series with proven device/unit/no calibration break. Identity belongs to each value; `muscle_mass` is
not `lean_mass`. `r01-canonical-v1` selects confirmed/non-superseded evidence, latest revision per
semantic weigh-in, composition only within explicit compatibility group. Derived inputs must remain
eligible with requested derivation version.

| Calculation | Exact method/gate |
| --- | --- |
| `weight_trend_taewma_v1` | Daily medians; first initializes; `alpha_i = 1 - 2^(-delta_days / 21)`; `trend_i = alpha_i * value_i + (1 - alpha_i) * trend_(i-1)`. |
| `weight_rate_theil_sen_90d_v1` | Median pairwise slope over trailing 90 calendar days, kg/week; at least 6 observations spanning at least 42 days. |
| `body_composition_decomposition_v1` | Same confirmed session/compatible inputs: `estimated_fat_mass_kg = weight_kg * body_fat_pct / 100`; `estimated_lean_mass_kg = weight_kg - estimated_fat_mass_kg`; both input IDs. |
| Similar weight | Same algorithm, at least 28 days apart, `abs(second.weight_kg-first.weight_kg)/first.weight_kg <= 0.01` (1%); compatible body-fat/fat-mass evidence on both sides, no classifier/causality. |

Coverage retains unique dates, cadence bins, oldest/latest/freshness/longest gap, source/algorithm
breakdown/states. Trend/slope gates are independent. No interpolated measurement date or manufactured
confidence interval.

### Historical openScale records

[#671](https://github.com/LTstripes/Health-Check/issues/671) retires the openScale-sync receiver.
New S400 measurements use the Xiaomi Home screenshot confirmation flow. Stored `webhook` evidence
retains the original source instance, events, raw payloads, revisions, quarantine states and
tombstones. Reads and profile backup/restore preserve measurement identity, provenance and
composition compatibility groups. No migration, replay or conversion to photo evidence is required.
The [former contract](https://github.com/LTstripes/Health-Check/blob/8565f5a87386f378a87f5d5a633c7dd797a3bf23/docs/ARCHITECTURE.md#optional-openscale-webhook)
documents the original sender and event semantics.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `r01-canonical-v1` | Rule set, integer version 1 | Confirmed revision/group choice | No algorithm bridge. |
| `r01-photo-v1` | Extraction schema | Groups/candidates | Not confirmation. |
| `r01-xiaomi-s400-v1` | Vision prompt | Xiaomi instructions | No invented confidence/time. |
| `owner-weight-screenshot-import-v1` | Owner adapter | Sidecar/replay/confirmation | Review outside narrow gate. |
| `r01-openscale-contract-v1` | Historical records | Sender/item field semantics | Receiver retired. |

<a id="garmin"></a>
## 3.8 Garmin records, capability and native metrics

Pinned `python-garminconnect` 0.3.20 uses reviewed 0.3.12 capability surface. Interactive sign-in/MFA
and Windows-current-user DPAPI/SID protect external `garmin_tokens.json`; no plaintext temp token file.
Protection failure is closed, malformed state reauth-required, outage failure. Method existence is not
device production. `GARMIN_CAPABILITY_INVENTORY` separates static support, Connect/client surface and
account/device proof.

Sleep/score/stages, HR/RHR/HRV, Stress/Body Battery/activities are reviewed supported;
naps/SpO2/respiration/cycling conditional. VO2/max and activity effect/load producer are unverified. VA5
Readiness unavailable, Status not-device-produced, Unified Status participant-only; Recovery Time
watch-only/FIT not evaluated by probe. Probe accepts one/two adjacent dates and at most one activity;
discovery `start=0, limit=1`; 27 provider requests maximum, retries disabled. Optional detail
`maxchart=1, maxpoly=0`; no GPS/polyline/ORIGINAL FIT. Reauth stops remaining calls. Reports/redactor
retain bounded shapes/paths/counts/presence/attribution, not raw values/private IDs/tokens. Reviewed
leaf plus exact attribution is required; mixed markers/nonempty containers are not proof.

Normalization returns typed records/metrics/time, shape metadata/diagnostics for sleep/daily
health/activity/intraday/FIT. Valid siblings survive malformed activities.
`ok | partial | empty | invalid` results are deterministic/sorted. Numeric
strings/booleans/nonfinite/wrong shapes are invalid numbers; first-present alias never falls through
null/invalid/zero.

| Metric | Exact mapping/quality |
| --- | --- |
| Average / maximum HR | Separate `heart_rate_bpm` / `max_heart_rate_bpm` (`maxHR`), positive bpm; reviewed same-parent `averageHR > maxHR` conflicts. |
| Duration/distance/speed | Nonnegative; positive distance/zero duration conflicts only for same-parent `distance/duration` or `distanceMeters/durationSeconds` in meters/seconds. |
| Effects | `training_effect`: first-present `aerobicTrainingEffect`, then `trainingEffect`; `anaerobic_training_effect`: only `anaerobicTrainingEffect`; each 0–5 points including zero, no sum/substitution. |
| Readiness | 1–100, zero invalid; producer/availability separate. |
| Load / Recovery Time | Nonnegative including zero; `recoveryTime` unit unknown, no hours conversion/universal maximum. |
| `session_total_calories` | Exact activity-list `calories`; nonnegative finite native number, `unit=None`; total including resting, not active kcal; no alias/BMR subtraction/daily substitution. |
| Daily Garmin energy estimates | `daily_total_kcal` ← `$.totalKilocalories`, `daily_active_kcal` ← `$.activeKilocalories`, `daily_bmr_kcal` ← `$.bmrKilocalories`, daily_health only, unit `kcal`. Independent finite nonnegative numbers including zero; absent/null/invalid remain unavailable. Exact path and raw-payload provenance retained. No filling from siblings. |
| Garmin Intensity Minutes (#541) | `daily_moderate_intensity_min` ← `$.moderateIntensityMinutes`, `daily_vigorous_intensity_min` ← `$.vigorousIntensityMinutes`, `intensity_minutes_goal` ← `$.intensityMinutesGoal`; daily_health only, unit `min`. Independent finite nonnegative numbers including zero; absent/null/invalid unavailable. The goal is Garmin's weekly goal reported on that date, not a daily target. No filling or derived stored metrics. |
| HRV | Strict agreeing `hrvSummary.calendarDate`; `hrv_weekly_average_ms` is weekly/trailing snapshot, not daily HRV. |

For one saved session on `/garmin/session` (#319), the page reads the selected Garmin Connect
provider's current activity and its linked activity-list JSON in one database snapshot.
It checks the original's size (up to 5 MiB), SHA-256, activity ID, local start, sport and
agreement with the saved total. Identical repeats count once. A conflicting version or
unverified original withholds the breakdown. A correction follows the current record only.
For the list fields checked against Garmin Connect and Personal, display active kcal as
`calories - bmrCalories` and resting kcal as `bmrCalories` only for finite numbers with
`0 ≤ bmrCalories ≤ calories`. Subtract before rounding, without adjusting pauses or daily totals.
Independently display each nonnegative finite `hrTimeInZone_1` through `hrTimeInZone_5`
in minutes and seconds, retaining fractional seconds until display. Preserve zero, missing and
invalid values separately. Infer no residual time or thresholds.
For the same verified list item, display «VO₂ max за занятие» (#541) as Garmin's estimate
in ml/kg/min only when `vO2MaxValue` is a finite positive JSON number. Omit the card for
zero, missing or invalid values. Missing energy or pulse zones do not hide the estimate.
Never substitute a daily, profile or other session value. Use no additional read.
These page-only values stay outside the typed session, its hash, comparisons and exports.
No replay or network read.

Daily-health shape eligibility omits absent energy/Intensity Minutes placeholders when
`hrvSummary` is present, and absent HRV placeholders otherwise. Explicit leaves in mixed or
legacy alias payloads retain their value/null/invalid state and provenance; shared daily
specs are unchanged. Normal record-status rules still apply: omitting an unrelated missing
HRV placeholder can make an otherwise complete summary `ok`. Semantic and production
reconciliation identities are unchanged; bounded offline replay updates the existing
projection under the new general/HRV versions without a schema migration.

No daily energy alias, subtraction, proration or fallback is permitted. Owner decision 2026-11-10 (#319):
accept Garmin's `*Kilocalories` naming as kcal and present these daily values as
«оценка Garmin», «по данным Garmin». This is a product decision, not independently proven units.
`wellness*`, `burned*`, `restingCaloriesFromActivity`, consumed/remaining/goal fields and Google
energy are excluded. Session energy retains native `unit=None` in storage and comparisons.
Overview averages each metric only across its own days with values, over the page's completed
window. Statistics uses the same 7/30-day selection as Steps (independent of all-history Steps).
Readers use one selected Garmin source, current daily-summary projections and provider calendar
dates; date collisions withhold the day, never average snapshots or blend sources. They do not
certify complete acquisition, physical expenditure or full-day finality. Missing days are empty
slots; components are stacked only when all three values exist, otherwise only total is drawn.
No normalization/replay occurs on page reads; history uses the existing bounded offline operation.
Intensity Minutes uses Monday–Sunday record-local calendar weeks, one selected Garmin source
and current daily-summary records; collisions withhold the date. The displayed rule is attributed:
«по правилу Garmin: активные минуты + 2 × интенсивные» (moderate + 2 × vigorous), computed
only for days with both components. An incomplete week is a lower bound with paired-day coverage;
no paired days means unavailable, never zero. Component sums retain their own coverage. The goal
is the latest usable report within that week, with its date; no cross-week carry or summation.
Overview shows the current local week through today, independently of its completed-day averages.
Statistics shows weeks overlapping the selected 7/30-day window, extending the first week to Monday
and ending the final week at the selected end date. Saved dates do not certify full-day acquisition.
The general v4 bump leaves intraday stress mapping/time/coverage unchanged. Existing stress
readers explicitly accept v3/v4 under those same evidence checks; historical HRV recovery remains
limited to actual v1/v2 undated originals, with specialized HRV normalization unchanged.

Quality overlays exclude older invalid projections without rewriting metrics/raw/ frozen outputs. No
universal HR/speed ceiling. `bmrCalories` is outside registry; optional absent fields do not downgrade
complete activities. Recorder/device association is not metric-producer proof; max HR needs reviewed
field evidence. Training uses the immutable spine. Status `mostRecent` is not history: provider dates
label records, requested dates stay acquisition metadata, undated structures stay undated. Readiness
timestamps remain separate. Routine refresh includes bounded Training with same client/auth; activity
effect/load retains list path.

For #667/#319, `python -m healthcheck.garmin.personal_activities [--profile PATH] compare [--source-id ID]`
checks one source’s current activities and linked originals read-only for the last seven completed
Moscow dates. Use local starts and activity IDs within that source. After the existing key exchange,
read only the [Personal activity list](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/)
(up to five pages of 20, no FIT). Count exact repeats once. Overlap or a full fifth page blocks
absence claims. Undated rows prevent a Personal-only count. Compare type, local and GMT start,
duration, distance, average speed and power, average and maximum HR, both effects, effect label,
session load, `calories`, `bmrCalories`, session `vO2MaxValue`, seconds in each `hrTimeInZone_1…5`,
and native `averageBikingCadenceInRevPerMinute` (never running cadence). Compare `deviceId` and
`timeZoneId` without inferring either. A saved load or effect supplied by an analytical alias
also reports missing `native.*` evidence. Preserve zero, missing, null and invalid states. Two
unavailable readings are not a field match. No active calorie estimates,
IDs or measurement values in output. Matches remain preliminary. Errors, identity conflicts,
ambiguous versions and incomplete pagination return 1. A complete comparison returns 0 even
with differences.

Body Battery accepts current typed `intraday/body_battery` samples at
`payload.bodyBatteryValuesArray[index]`, metric path `payload.bodyBatteryValuesArray`, usable finite
points. Synthesized last-sample alias is not another measurement; legacy `bodyBattery/bodyBatteryLevel`
eligibility stays unknown. Future UTC/unknown time is excluded. Indistinguishable/conflicting
coordinates exclude day even for equal numbers; date-only cannot resolve multi-sample collision. Daily
saved maximum contributes once; mean weights days equally with exact rational arithmetic. Caps
100000/window, 10000/day; incomplete yields no maxima/mean/partial denominator. Not full-day
peaks/morning values/wear coverage.

**Local charge comparison (#740–742)**

`/statistics/charge` is an independent, no-store, loopback-only read. Use one
SQLite snapshot and a single Garmin Connect identity. With multiple registered
accounts require explicit selection even if one appears empty. A missing override
never falls back. Automatic inventory is capped at 32. No new stored metrics,
provider calls, account preference, export or MCP surface.

For the selected date and previous 180 calendar dates use the verified completed
daily-summary field at wake. Only today may use a provisional current singleton
with matching original date. Reuse the exact-source Sleep duration decision and
saved analysis endpoints, requiring one clock regime and UTC+3 at both ends.
Never infer a clock from device family. Both target and comparison mornings
require all three fields and a wake time before 15:45.
Maximum absolute differences are 12 points, 90 minutes asleep and 120 wall-clock
minutes at wake. Rank by the sum of these absolute differences divided by 5,
60 and 90 respectively, breaking ties by recency. Retain subminute precision
for eligibility and ranking. Use at most 12 dates. This
uses current saved versions, including any later corrections, without claiming
to reconstruct what had been synced at a historical instant.

Only then read the selected and matched dates' typed Body Battery samples.
Keep the record caps above. Require a current parent, matching source, JSON
artifact path, digest and size (at most 1 MiB each), explicit timestamp and
level columns, matching index, UTC instant, value, unit and confirmed local
window. Check the stored index against both the path and original. Require
explicit clocks, compatible zone and offset evidence, and UTC+3 from midnight
to the following midnight for prior dates.
Today can have a shorter window. Check repeated original samples against the
adapter's first identical occurrence. Conflicting coordinates exclude the day.
The closest verified sample within 15 minutes of 16:00 wins. Ties and missing
typed counterparts inside the interval yield no result. Do not interpolate or
replace a missing outcome with another date. Publish inclusive quartiles only
for five or more results covering a strict majority of the matches. Incomplete
search withholds the comparison. These rules leave the maxima reader unchanged.

For #743 use the **same** selected mornings at 12:00, 20:00 and 22:00. These
three exact hours have a separate evidence path. Read at most one current
`intraday/stress` parent per date (ambiguity withholds the day), with the
same identity, original byte checks and clock bounds. Read named timestamp,
status and Body Battery level columns from the saved JSON. Only exact
`MEASURED` instants at or before evaluation qualify. Reject duplicate times
and incompatible clocks. Never use estimated values or substitute this series
for the 16:00 comparison. No new projection, export, saved result or access.
Compare each slot after waking with its own available denominator, retaining
the same minimum count and majority. Level deviation is actual minus median
level. Net change is the signed level minus that day's wake charge. The usual
change is the median of paired changes. A missing wake keeps both the actual
reading and the uncertainty about change.

**Past evening check (#745)**. «Вчера» selects the previous UTC+3 calendar
date for the same source. Only a date before today enables this second
comparison. The morning median remains the #743 value at 20:00. The independent
afternoon comparison uses the exact 16:00 and 20:00 MEASURED slots from the
same verified detailed series. Never feed this 16:00 slot to the #740 nearest
sample calculation, or use that calculation to fill this exact slot.

Read the selected date and 180 earlier dates in the same snapshot. Bound
the parent search to twice the number of dates plus one overflow sentinel,
batch the artifact metadata and check original bytes individually. An
overflow withholds the new comparison. The smaller morning selection may
still be read under its own cap. An ambiguous parent or unverified original
withholds that day's detailed slots. Today keeps the original short read.

Rank earlier days solely by absolute difference from the selected 16:00
level (at most 10 points), then recency. Freeze at most 12 matches before
reading their outcomes for the calculation. Keep missing outcomes in the
list. The 20:00 median needs at least five outcomes and a strict majority.
It does not depend on morning availability or the target's 20:00 reading.
Compare each available median to the actual 20:00 level by absolute distance
in points. Use decimal levels for distance, level medians and errors. Decide
ties and exact matches before rounding for display. Without both medians and
the fact, do not name a closer estimate.
This is a retrospective recalculation on current saved versions. It adds
no acquisition, scheduling, persistence or access.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `r02-garmin-auth-spike-v1` | Auth report | Session/protection | Not device proof. |
| `healthcheck-garmin-dpapi-v1` | Auth envelope | User/SID protection | No plaintext fallback. |
| `r02-garmin-capability-contract-v1` | Inventory | Client/device separation | Account needs evidence. |
| `r02-garmin-capability-fixture-v1` | Synthetic envelope | Synthetic attribution | Not live evidence. |
| `r02-garmin-capability-spike-v1` | Probe | Structural report | No ingestion. |
| `r02-garmin-redaction-v1` | Redactor | Shape/count evidence | Not raw export. |
| `r02-garmin-normalization-contract-v1` | Compatibility gates | Legacy interpretation | No universal equivalence. |
| `r02-garmin-normalization-contract-v3` | General normalizer | Daily Garmin energy estimates | Specialized versions retained; explicit offline replay for saved daily summaries. |
| `r02-garmin-normalization-contract-v4` | General normalizer | Daily Garmin energy and Intensity Minutes | Specialized HRV/sleep/activity versions retained; explicit offline daily-summary replay. |
| `r02-garmin-normalization-contract-v5` | General normalizer | Payload-shape metric eligibility | Absent HRV-only placeholders omitted from summaries; explicit fields and intraday semantics unchanged. |
| `garmin-activity-normalization-v2` | Activity | Session-total calories | No active-kcal proof. |
| `garmin-activity-quality-v1` | Quality overlay | Field conflicts/ranges | No physiology ceiling. |
| `garmin-training-phase-a-probe-v1` | Training probe | Structural evidence | Association not producer. |
| `garmin-training-evidence-v2` | Training read | Quality/provenance | Recovery unit unknown. |
| `garmin-training-owner-view-v2` | Training UI | Saved evidence | No new calculation. |
| `garmin-activity-session-owner-view-v2` | Activity UI | Exact saved session | No inferred end. |
| `r02-garmin-hrv-calendar-normalization-v3` | HRV | Explicit civil date | No requested-day fallback. |
| `r02-garmin-hrv-calendar-normalization-v4` | HRV | Same civil-date/current identity | Absent daily energy/intensity placeholders omitted; explicit mixed-payload fields retained. |
| `r394-saved-body-battery-maxima-v1` | Body Battery | Saved maxima/mean | Not full-day peak. |
| `r340-garmin-overview-rhr-v1` | Garmin RHR | Existing eligibility | No substitution. |
| `r376-saved-rhr-read-v1` | Latest RHR | Date/age/exclusions | No relabelled date. |
| `r393-saved-rhr-period-v1` | Period RHR | Eligible-day rational mean | Missing excluded. |

### Garmin Personal API steps comparison (#667, R1)

Only an explicit `python -m healthcheck.garmin.personal_steps [--profile PATH] compare`
starts a comparison. The default profile follows `HEALTHCHECK_DATA_DIR`. Without an action the
module prints help. With more than one eligible saved source, specify `compare --source-id ID`.
The local JSON report contains private dates and counts. Keep it out of published logs.
No scheduled task, import, migrations, checkpoints or freshness updates run here.

The separate `set-key` action prompts without echo and saves a Windows current-user DPAPI/SID
envelope at `garmin/auth/personal_key.json` with the protected purpose `garmin-personal-api-key-v1`.
Replacement requires `set-key --replace`. Temporary files contain only encrypted envelopes.
The existing Garmin session stays independent. Use the [documented exchange](https://developer.garmin.com/gc-developer-program/personal/personal-api/)
directly. The [pinned reference client](https://github.com/garmin/connect-personal-api-python/tree/958ef5883ba3b74f1b27a5c00dafc4e96351e723)
is a protocol reference only. The adapter checks the returned JWT shape and expiration and
rejects reflected key text before any GET. It keeps the bearer token in memory for one invocation.

Only HTTPS to `personal.connectapi.garmin.com` with certificate verification is permitted.
Reject a different `GARMIN_PERSONAL_API_BASE_URL`. No proxy discovery, redirects or retries.
At most three requests with a 15-second socket timeout and cooperative per-request deadline.
Only HTTP 200 qualifies. An error stops further requests and exposes a fixed stage/category.

| Request | Limit | Returned fields |
| --- | --- | --- |
| POST `/personalapitoken-service/personal-api/personal-api-key/token` | 16 KiB | ApiKey header, text bearer response |
| GET `/usersummary-service/stats/steps/daily/{startDate}/{endDate}` | 1 MiB | Array of `calendarDate`, `totalSteps` |
| GET `/usersummary-service/v2/dailysummaries?startDate=…&endDate=…` | 1 MiB | `data[].calendarDate`, `movement.steps.value`, optional `source` and `userProfilePk` |

Freeze the seven completed Moscow days once before network access. Both [saved readers](#steps)
share a read-only SQLite snapshot and one exact source. Each Personal method contributes a
separate current observation per returned date with its own local UTC receipt time. Never
infer a date from array order, HTTP Date, request date or device timezone. Compare observed
and completed cells separately. A fresh response cannot reconstruct past observations.
No synthetic `daily_summary.json` or acquisition proof is created.

Only nonnegative JSON integers count. Keep absent fields, nulls, invalid types, uncovered dates
and conflicting duplicates distinct. Duplicate JSON keys invalidate a response. Reject foreign
sources such as Fitbit and inconsistent profiles before collapsing equal values.
Saved `userProfileId` and Personal `userProfilePk` lack a verified mapping. Conflicting hints
block comparison. An observed original outside the completed read has `unverified_origin` and
no numerical comparison. Even equal eligible counts remain `preliminary_match`. Exit 0 indicates both
Personal responses supplied usable fields for the window, independently of numerical agreement.
Exit 1 indicates a failed or partial retrieval or local error.

### Garmin Personal Steps in Test (#667, stage 3a)

Use a restored Test profile directly under the Windows [UAT root](OWNER_OPERATIONS.md#machine-layout).
The commands require its absolute path. They never select a profile from the environment.
The profile must have its own database and the [Personal key](#garmin-personal-api-steps-comparison-667-r1)
for import. Set `$TestProfile` to that directory, `$SourceId` to the chosen local
`GarminSource.id` and `$Day` to a completed Moscow date in `YYYY-MM-DD` format.
Run with the candidate Python environment. Keep JSON output and the state file private.

```powershell
$pilot = 'healthcheck.garmin.personal_steps_pilot'
python -m $pilot --profile $TestProfile enable --source-id $SourceId
python -m $pilot --profile $TestProfile import
python -m $pilot --profile $TestProfile read --date $Day
python -m $pilot --profile $TestProfile disable
python -m $pilot --profile $TestProfile read --date $Day
```

The first offline `enable` checks the selected source in the seven preceding Moscow days.
At least one [completed](#steps) day must have a proven value. Every available completed
original in that window must indicate the same positive integer `userProfileId` and no
foreign origin. The original dates stay fixed for subsequent binding checks. To resume,
repeat `enable` with the same source, even after the import window has moved beyond all
saved legacy days. Another source or a conflicting account fails closed.

Only an enabled `import` exchanges the profile key and calls the Personal
`v2/dailysummaries` endpoint once. Freeze the last seven completed Moscow dates before
network access. Each row requires explicit Garmin origin, a positive integer
`userProfilePk` equal to the saved ID, the returned calendar date and a nonnegative
integer `movement.steps.value`. This ID comparison is a local Test assumption.
Ignore `userDailySummaryId`. Equal duplicates collapse. A missing or extra date,
conflict, invalid field, network failure or older receipt leaves the entire previous
window and last successful receipt unchanged.

All commands share the nonblocking profile operation lock. One atomic replacement of
`personal_steps_pilot.json` stores the binding, mode, origin, UTC receipt and day histories.
Each source and date has one current total. An equal repeat updates its confirmation
time. A change, including a decrease, zero or return to a previous value, adds a version.
No token or other summary data is persisted. The main database stays read-only.
The pilot does not change observed Steps, ordinary imports, scheduling or the UI.

Offline `read` reports the selected channel, state, value and receipt. Personal reads
include the version count and overall `last_success_at`. A missing day is unavailable.
Offline `disable` retains history and switches reads to the selected legacy completed
source. Further `import` calls return `disabled` without a request. Exit 0 includes a
disabled skip or a saved gap. Exit 1 indicates an operational error, including invalid
state, an unconfigured pilot or lock contention. Exit 2 indicates a usage error.

### Garmin Personal HRV, heart rate and Body Battery in Test (#667, stage 3b)

Use the same restored Windows Test profile and first establish the
[Steps binding](#garmin-personal-steps-in-test-667-stage-3a). Its display mode can be off.
The new CLI rechecks the fixed original dates, source and positive profile ID offline.
All commands share the nonblocking profile lock. Only an enabled import uses the key.

```powershell
$vitals = 'healthcheck.garmin.personal_vitals_pilot'
python -m $vitals --profile $TestProfile enable
python -m $vitals --profile $TestProfile import
python -m $vitals --profile $TestProfile read --date $Day
python -m $vitals --profile $TestProfile disable
```

Freeze seven completed Moscow days before one exchange. Use the
[daily comparison endpoints](#garmin-personal-api-daily-comparison-667-stage-2a)
with the same transport limits and no retries. Check the returned dates explicitly.
One HRV GET requires the parent's matching `userProfilePk` and both `weeklyAvg` and
`lastNightAvg` (ms). Seven daily heart-rate GETs each require a matching
`userProfilePK`, `restingHeartRate` and `heartRateValues` (bpm). Preserve nulls.
Detailed series use named descriptors and explicit GMT bounds, inclusive start and
exclusive end. Keep one ordered pair of epoch milliseconds and value per instant.

Body Battery requests the range with `chunks=480`. It has no own profile key.
Require a successful bound stream under the same token, or verify the profile on
all seven Garmin rows via one v2 daily summaries GET. A conflicting account in
either stream blocks Body Battery. Validate both samples of every pair on all
seven dates. Require numeric levels 0–100 with one exception. Two `null` levels
at distinct valid timestamps make the pair disputed regardless of the offset.
A single `null` or two at the same timestamp fail the stream. Collapse only
identical adjacent min/max pairs. A repeated timestamp across days or between two
collapsible pairs fails the stream with `conflicting_sample`, even when other pairs
are disputed.
If two valid samples in a pair differ, reject the entire date without rounding or
filling points. This includes same-day overlaps involving a disputed pair in either
order. For a mix of accepted and disputed dates, report Body Battery as
`partial` with `error=ambiguous_pair` and list `rejected_days` in the private output.
This alone can advance the pilot with exit 1. Seven disputed dates fail the stream
without changing it. All other validation and identity failures still block the stream.
For private UAT compare `bodyBatteryValuesArray` by time and level with the saved
stress detail separately. Leave that source intact. Full-day coverage remains unknown.

One atomic replacement of private `personal_vitals_pilot.json` records the binding,
mode and each stream's origin, UTC confirmation and versions per day. Repeats update
confirmation. Corrections add a version, including an explicit day with no values.
A missing date, missing required field, inconsistent coordinates, failed request or
stale receipt preserves that stream's entire previous window. Other valid streams
can advance. Per stream, `last_success_at` is the latest UTC confirmation of at
least one day. Only `status=ok` confirms the full window. Exit 1 includes partial
success and errors, 0 includes a disabled skip, and 2 indicates invalid arguments.

Offline read exposes the latest version, counts, times and detailed points.
`no_data` retains explicit nulls or empty arrays. `unavailable` means no saved day
or an unresolved Body Battery pair. In the latter case read returns `value=null`,
`error=ambiguous_pair` and the prior version count and receipt times. An optional
`rejected_days` map stores UTC rejection times until the date passes validation,
even across moving windows. Old files without the map have no disputed dates.
Disable keeps all versions, prevents exchange and directs reads back to the saved
application. Enable resumes the same binding. No Steps results, main database, UI,
regular collection or scheduling changes occur here. Keep the output private.

#### Separate SpO2 pilot in Test (#667)

Use the same CLI with `--spo2` before each action. For example,
`python -m $vitals --profile $TestProfile --spo2 enable` enables only SpO2.
The same flag selects its `import`, `read --date $Day` and `disable` actions.
The flag selects a separate file `personal_spo2_pilot.json` with its own mode,
versions and last success. Existing commands continue to operate on the three
original streams. Neither disable action deletes history or changes the other file.

One exchange and seven GETs to
`/wellness-service/wellness/daily/spo2acclimation/{calendarDate}` must confirm
the requested dates and bound profile. Preserve `averageSpO2` and
`lastSevenDaysAvgSpO2` independently, including explicit nulls. Read timestamp and
`spo2Level` from the hourly descriptors, ignoring the environment column.
Require a complete hourly grid from local midnight to the next midnight under
the supplied GMT bounds. A null slot is a gap. A missing slot rejects the window.
Percentages must be within 0–100. Single readings and sleep series stay outside
this pilot. No scheduled jobs are added.

### Combined Garmin Personal Test run (#667)

`python -m healthcheck.garmin.personal_refresh --profile $TestProfile import`
requires all three enabled Test files above. Validate them under one nonblocking
profile lock. Check their shared source, profile and anchor against saved originals
before exchanging the key. Freeze seven completed Moscow dates. Fetch Steps, HRV,
heart rate, Body Battery and SpO₂ in sequence with one token. A confirmed Steps
window can also prove the account for Body Battery within this session. An account
conflict in Steps stops the run. The existing per-stream validation and per-file
atomic saves apply. A later failure does not undo earlier confirmations.

A normal run uses 18 requests including exchange. If Steps, HRV and heart rate all
fail without an identity conflict, Body Battery can require one additional identity
GET. One more request total is allowed after a one-second pause on a network error,
timeout or HTTP 5xx, including exchange. Refusal or HTTP 429 stops further requests.
Standalone comparisons and imports keep their existing transport behavior.

`status` instead of `import` reads the same window offline. `saved_days` excludes
unresolved dates. `with_data` counts saved dates with a value, including zero.
`confirmed_days` counts saved dates carrying the latest successful receipt for
that stream, which may precede the last attempt. Read the attempt status and
receipt times together. Exit 1 covers partial runs, disabled groups and failures.
The command installs no task and changes neither Stable nor the main database.

#### Optional daily summaries (#748)

With `--daily`, only the verified rows of a committed Steps window can feed
`personal_daily_pilot.json` in the same Test profile. No extra GET or token exchange.
An account conflict anywhere in the session prevents a daily update. The fourth file
retains the Steps binding, origin, UTC receipt and versioned dates. A repeated observation
updates the receipt. A later correction appends a version. The latest version can
contain a gap even when an earlier version had a number.

Keep only the following v2 fields, in source units.

| Group | Fields |
| --- | --- |
| calories | burnedTotal, burnedActive, burnedResting (kcal) |
| intensityMinutes | moderate, vigorous, goal (weekly goal, minutes) |
| stress | avgLevel, maxLevel and the total, rest, activity, uncategorized, lowStress, mediumStress and highStress durations in milliseconds |
| bodyBattery | chargedValue, drainedValue, maxValue, minValue, latestValue |

Use nonnegative int32 values, with levels limited to 100. Keep explicit null, missing,
invalid and conflicting duplicate fields distinct. Count zero as data. A daily summary
does not resolve an ambiguous Body Battery series or supply a wake-up value.
The top-level status and exit code still describe the five original streams.
`daily.status` independently reports import, offline read or failure. `complete_days`
counts saved dates with all 20 numbers. `gaps` counts nonnumeric states per field
on saved dates. Inspect the receipt and `saved_days` for missing dates or a skipped run.

### Garmin Personal API daily comparison (#667, stage 2a)

Run `python -m healthcheck.garmin.personal_daily [--profile PATH] compare [--source-id ID]`
explicitly. It shares the Personal key, exchange and transport limits above. The saved side
uses one read-only SQLite snapshot and one Garmin source. Multiple sources require an exact
ID before any exchange. The command never imports data or changes the profile. Keep its
JSON report private. Seven completed Moscow days are fixed before the first request.

After one successful exchange, issue up to ten GETs against the
[Personal API schema](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/).
Record receipt time locally after each successful GET. A transport error stops further
requests. A failed exchange leaves all ten `not_requested`. A malformed response is
reported separately and cannot supply values.

| Request | Personal field | Saved reader |
| --- | --- | --- |
| `/sleep-service/sleep/dailySleepSummariesByDate?startDate=…&endDate=…` | Flat array, `calendarDate`, `sleepTimeSeconds` excluding naps | Source sleep duration by wake date |
| `/hrv-service/hrv/daily/{fromDate}/{toDate}` | `hrvSummaries[].calendarDate`, `weeklyAvg` in ms | Weekly snapshot via combined vitals |
| `/wellness-service/wellness/bodyBattery/reports/daily?startDate=…&endDate=…` | `date`, maximum eligible `bodyBatteryValuesArray` level, no `chunks` | Body Battery daily maximum |
| `/wellness-service/wellness/dailyHeartRate?date=…` × 7 | `calendarDate` or `calendarDate.localDate` must match the requested day as `YYYY-MM-DD`, `restingHeartRate` in bpm | Saved RHR period via combined vitals |

Only returned calendar dates identify days. Retain missing, null, invalid, zero, excluded
and ambiguous states. Count identical duplicate rows. Reject conflicting rows, foreign
sources, invalid profile keys and reused sleep IDs. The Personal scalar fields require
nonnegative int32 values. Incompatible saved weekly averages remain visible without comparison.
Check sleep duration against available GMT bounds and local wake date against the returned
day. A reused ID on an undated or out-of-window row also blocks sleep comparison.
Report saved exclusions by reason. Count missing wake dates only for records with a
source-local date in the saved window. Missing bounds stay unverified. No device zone,
sleep stages or intervals are inferred.
For #541 only report availability of `lastNightAvg`, `baseline.balancedLow/balancedUpper`,
`napTimeSeconds` and `dailyNapDTOS[].napTimeSec` on those responses.

Body Battery needs unique named `timestamp` and `bodyBatteryLevel` columns with explicit,
in-range integer indices. Epoch milliseconds and offset-aware ISO instants are provisional
interpretations. Only Body Battery `startTimestampGMT` and `endTimestampGMT` also accept
`YYYY-MM-DDTHH:MM:SS` with a decimal point and 1–6 fractional digits as UTC without an
explicit offset. Local limits retain wall time, including next midnight as an exclusive
end. Never infer a zone for sample timestamps. Validate both limits as [start, end). Inconsistent
bounds, out-of-window samples or reused instants across days block comparison. Without
explicit limits, reject instants that cannot fall on the stated date at any civil offset
from UTC−12 to UTC+14. Compare the observed maximum, usable sample
count and UTC times of all maxima separately. One usable point is flagged. Coverage remains
unknown even when maxima agree. The observed maximum need not be the full-day peak.

Sleep and heart rate expose `userProfilePK`, HRV exposes `userProfilePk` on the envelope,
and Body Battery has no declared profile field. Conflicting account hints anywhere in
the replies block every comparison. Saved readers provide no cross-API account mapping.
Even matching values stay preliminary. Exit 0 means the Personal window supplied usable
values without a detected account conflict. Exit 1 indicates a failed, incomplete or
conflicting read. No account or device equivalence has been established.

### Garmin Personal nightly summary comparison (#667)

Run `python -m healthcheck.garmin.personal_sleep [--profile PATH] compare [--source-id ID]`
manually. One read-only snapshot selects a single Garmin source and seven completed
Moscow dates by wake date. Select the source explicitly when there are several.
Use the same unambiguous main sleep and verified original as the Garmin sleep card.
An invalid linked original stops the read before key exchange. After the usual
[Personal key exchange](#garmin-personal-api-steps-comparison-667-r1), request only
`/sleep-service/sleep/dailySleepSummariesByDate` for that fixed range. The command
does not refresh, write or reprocess any records.

Count identical repeats once. Reject inconsistent account hints, foreign sources,
unexpected dates, conflicting rows on a date and night IDs reused across dates.
Only a shared positive night ID, matching calendar date and valid primary summary
on both sides permit field comparisons. Apply the daily sleep time checks above.
Compare GMT instants and local wall times separately, duration, stage totals, nap
seconds, overall numeric score, mean/minimum/maximum respiration and disruption
severity. Compare positive `sleepNeed.actual` and `nextSleepNeed.actual` minutes
only for their respective nested calendar dates (wake date and following date).
Never infer stage intervals, a score from a label or one recommendation from the other.

The private JSON contains dates, counts and statuses only. Distinguish missing,
null, invalid, zero and present fields. A field can show `preliminary_match`,
`different`, `coverage_difference` or `unavailable`. Exit 0 (`compared`) means
every date was paired and no saved wake date was missing in the bounded scan.
Check the individual fields for discrepancies and optional gaps. Exit 1 indicates
an incomplete comparison, identity conflict or failed read. Account binding stays
unverified even when all fields agree.

### Garmin Personal Fitness Age (#541, #667)

With a Personal key configured, `owner-refresh` makes one best-effort update of the
display cache after the regular streams, optional Steps and freshness evaluation.
This includes scheduled runs with Steps catch-up, regardless of the number of dates.
Use today's Moscow date even if the default collection window ends on a different
local day. Skip the update without network access if the key is absent or an explicit
`--date` differs from today in Moscow. No historical imports or automatic comparisons.

The optional `garmin_fitness_age.status` in reports v1–v3 is `updated`, `unchanged`
or `failed`. Omit the field on skip. The result never changes other streams, freshness,
overall status or exit code. Failures preserve the previous snapshot.

For a standalone update, run the installed Python executable with the profile directory
explicitly selected. In PowerShell replace both paths with those of the installation.

```powershell
& 'C:\Health-Check\.venv\Scripts\python.exe' -m healthcheck.garmin.personal_fitness_age --profile 'C:\Health-Check-Data' refresh
```

Without an action the module prints help. Both `refresh` and the owner step exchange the
protected key and send one GET to `/fitnessage-service/fitnessage/v2/{calendarDate}?fullHistoryScan=false`
using the Personal transport above. Freeze today's Moscow date before the exchange. Accept
either the observed object or the [documented array](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/).
Validate every row before choosing the latest. Reject duplicate JSON keys, missing estimates,
non-null `invalidReason`, absent or empty components, any component without explicit
`stale: false`, and nonempty or malformed `staleInputs`. Only the numeric `fitnessAge` in
years is eligible (positive, below 2³¹ for bounded display). Never substitute a target age.
Keep the original local `lastUpdated` timestamp with seconds and optional 1–6 fractional
digits. No assumed timezone or date conversion. Accept only the 28 calendar dates ending
on the request day. Equal repeats converge. Conflicting estimates at one wall time or
any invalid row block the response, even when an older usable estimate exists.

This optional display cache is separate from the evidence store in 3.3 and acquisition in
3.5. One replaceable profile file `garmin/personal_fitness_age.json` (≤1 KiB) contains
`garmin-personal-fitness-age-v1`, the as-of date, source timestamp, unrounded years and
the SHA-256 of the **protected key file**. No original response, token, daily series,
account mapping to Garmin Connect, primary source changes or exports.
The fingerprint binds a key installation only. Check it around the exchange and again
under the external runtime lock before atomic replacement. The owner step reuses the
held profile lock. Standalone refresh acquires it for publication. For the same key only a newer
source timestamp may replace a snapshot. Missing or replaced keys hide the previous
value. A successful fetch with the new key starts independently.

Standalone exit 0 reports `updated` or `unchanged`. Network failures, older or conflicting replies and
invalid cache contents exit 1 with a fixed error and preserve the file. An invalid snapshot
is hidden and requires separate local repair. Ordinary profile backup and restore include
both files without a format change. Finish the update before starting a backup.

`/brief` reads only the local cache and protected-file fingerprint. Show the last saved
[Garmin estimate of fitness](https://support.garmin.com/en-GB/?faq=CM1YJmMrrNAbEpM9PapJ07)
with its source date and one decimal place, independently of the interval and activity
source. It is never interpreted as biological age or used as interval evidence.

<a id="google"></a>
## 3.9 Google records and acquisition contracts

Google Health API v4 (`health.googleapis.com`) is implemented; no legacy Fitbit Web API path. LIST
records retain `dataSource` platform/device/recording method; `list`, `reconcile`, `rollUp`,
`dailyRollUp` and `dataSourceFamily` are acquisition context, not stable device identity.
`google-wearables`, `google-sources`, `all-sources` differ; even wearables includes Fitbit/Pixel Watch
and is family-level without explicit physical metadata. Broad aggregates may contain manual/third-party
data and cannot become Fitbit-device evidence.

Sample HR supports list/reconcile/rollUp/dailyRollUp. HRV/daily HRV, daily resting HR, SpO2/daily SpO2
and sleep-summary/daily respiration use their list/reconcile surfaces; sleep has session operations. No
generic rollup support is inferred. Follow `nextPageToken`, inclusive lower/exclusive upper bounds;
Sleep page size 25 (not a 25-page cap), with maximum 40 pages/fetch in the sync adapter; HTTP
success/nonempty response is not completion or ordering proof. LIST/RECONCILE missing collection without
usable token is terminal empty; usable token continues; null/object/string/number/boolean collection
stays invalid. Rollup is not broadened.

[Google wrist skin temperature](https://developers.google.com/health/data-types/skin-temperature)
uses v4 LIST only. `google-refresh --stream daily_sleep_temperature_derivations --start YYYY-MM-DD
--end YYYY-MM-DD` takes 1–14 inclusive civil dates, no family filter, existing metrics consent,
and 25 points/page. The date filter ends exclusively on the following day. Routine owner-refresh
also attempts it last after successful normal and wearables Google refreshes, with no stream
override or the complete scheduled Steps catch-up set (HR optional). Its separate status does
not advance any existing cursor, certify coverage or change required refresh results.

`google-skin-temperature-v1` keeps original pages in the Google artifact store via RawArtifact,
IngestBatch and IngestEvent, linked to the unattributed Google LIST query source and dedicated
SyncRun. Point-level dataSource stays in each original. No other typed stream stands in for it.
Overview checks page receipts and hashes (256 KiB/page, 512 pages, 8 MiB total) and selects
the most recent recorded civil date in the selected period. Only complete successful acquisitions
participate. Later runs can correct that date, empty responses do not erase records, and conflicting
same-time records or missing inputs withhold the result. Display nightlyTemperatureCelsius minus
baselineTemperatureCelsius from the same point in °C. Neither 30-day variability nor core body
temperature enters the calculation.

One-account Web Application OAuth uses fixed exactly registered callback
`http://127.0.0.1:8765/oauth2/callback`, one-use persisted state, browser code flow, offline refresh
token and explicit reauthorization for scope changes. Testing refresh tokens have seven-day limitation;
personal production/unverified setup and Restricted-scope policy are operator prerequisites, not
service-account access. Default scopes: `googlehealth.sleep.readonly` and
`googlehealth.health_metrics_and_measurements.readonly`; optional Steps/exercise uses
`googlehealth.activity_and_fitness.readonly`. Partial consent is stream-level. Configured quota
assumptions (300 requests/minute/user; unverified aggregate 250 QPS/100-user cap) never override tighter
implementation request/retry bounds.

One logical sync permits at most one startup refresh and one GET-401 recovery refresh. Only successful
protected refresh without fallback permits identical GET replay, consuming data budget/per-page
attempts. Repeated 401/invalid_grant or failed/malformed/protection/storage recovery aborts later
streams as not_run. 403/POST rollup retain terminal behavior. No recovery if replay cannot fit. OAuth
bodies never enter raw health ingestion; unauthorized attempts cannot complete pages/checkpoints. Cached
access remains unverified, not refresh proof.

Windows protection retains DPAPI/SID. Non-Windows writes use AES-256-GCM: 32-byte key via HKDF-SHA256
(length 32, salt version constant, info `aes-256-gcm`), random 12-byte nonce, 16-byte tag; canonical
JSON exactly `format,purpose,nonce,ciphertext`. AAD is version ASCII + NUL + trusted
`google-client-credentials` or `google-tokens`. Plaintext 1–65536 UTF-8 bytes, envelope 96 KiB, purpose
`[a-z0-9-]{1,64}`; strict base64/types/fields/authentication fail closed. Legacy HMAC/XOR v1 is
authenticated read-only (16-byte nonce, 32-byte MAC, 1..65536 ciphertext). Reads never create
keys/rewrite envelopes; normal writes migrate individually. Envelope protection does not protect theft
of the whole profile/key/backup.

Instant identity is source/stream/context/canonical UTC, not response position/ field path.
Same-epoch/unorderable divergent revisions invalidate current state; strictly later orderable correction
may replace it. Old replay never restores stale value. Provider-native Fitbit Sleep Score/Readiness is
not established by these health records; derived scores must retain separate names.

[Google Steps acquisition](GOOGLE_STEPS_ACQUISITION.md) owns the single-day wearables
rollup, consent and catch-up rules. Manual history uses the same daily intervals in
up to two requests of at most 90 days each. Each saved response retains its exact
civil range. Offline verification reads the original batches and checks their
individual days against the Statistics reader. History does not advance catch-up.
[Google exercise import](GOOGLE_EXERCISE_IMPORT.md) owns exact
resource/revision/pagination fields. Exercise is explicit `exercise/list/ google-wearables` over 1–14
civil start dates, maximum four pages/twelve data attempts. Resource names identify sessions; updateTime
orders corrections; active versus elapsed duration stays distinct. It does not pool with Garmin or
automatically extend cycling statistics/default streams.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `r04-google-source-contract-v1` | Source identity | Provider/device metadata | Family is not device. |
| `r04-google-web-oauth-v1` | Auth | Fixed callback/protected tokens | No implied optional consent. |
| `r04-google-capability-spike-v1` | Probe | Bounded structure | Not collection coverage. |
| `r04-google-terminal-envelope-diagnostic-v1` | Diagnostic | Sanitized terminal shape | Not raw export. |
| `healthcheck-google-dpapi-v1` | Windows secrets | User/SID protection | No plaintext fallback. |
| `healthcheck-google-local-key-v1` | Legacy local secrets | Authenticated old reads | No new v1 writes/purpose binding. |
| `healthcheck-google-local-key-v2` | Local secrets | Purpose-bound AEAD | Key/profile theft out of boundary. |
| `r04-google-normalization-contract-v1` | Explicit legacy replay | Original shape | Frozen retries retained. |
| `r04-google-normalization-contract-v2` | General normalization/demo | Typed vital interpretation | Sleep v3 separate. |
| `r04-google-normalization-contract-v3` | Sleep | `metadata.mainSleep` state/path | Existing originals need explicit replay. |
| `r297-google-daily-vitals-read-v1` | Saved daily vitals | Source/date/state/units | Not within-sleep measurements; UI clips long custom requests to trailing 400 inclusive dates with visible scope, not full Brief/Garmin period. |
| `google-steps-countsum-v1` | Typed Steps | Exact interval/int64 | [Steps semantics](#steps). |
| `google-steps-acquisition-v1` | Explicit acquisition | Request/raw context | Detailed contract linked above. |
| `google-steps-acquisition-history-v1` | Explicit history | Batch request, originals, per-day intervals | No retries or inferred coverage. |
| `google-steps-acquisition-normalization-v1` | Acquisition replay | Immutable request context | No generic timezone proof. |
| `google-steps-owner-catchup-v1` | Owner catch-up | Bound cursor | Not pre-activation history proof. |
| `google-exercise-acquisition-v1` | Exercise fetch | Pages/window receipt | Explicit operation. |
| `google-exercise-session-v1` | Exercise normalization | Named session/revision | No cross-provider merge. |

<a id="sleep"></a>
## 3.10 Sleep eligibility, quality and historical reports

Saved night/range readers resolve exact source/local wake date, currentness, main/nap role, variant and
metric quality. They exclude explicit naps and ambiguous competing sessions without longest/latest
winner. Google saved-source policy accepts explicit `metadata.mainSleep=true` with nap
missing/null/false, retaining actual nap state. Invalid/conflicting main aliases exclude; false/null
remain unconfirmed. Absent mainSleep keeps legacy main-only policy. Multiple mains stay ambiguous; a
sole uncertain session is labelled, not promoted to overnight. Historical account attribution keeps its v1 identity.

`sleep_metadata_main_sleep` preserves its actual metadata path/state separately from legacy main.
`sleep_duration_asleep_seconds`, `sleep_time_in_bed_seconds`, WASO and `sleep_score` retain individual
units/eligibility; source `sleep_duration_seconds` never implies `sleep_stages`/`nap_duration_seconds`.
Reader methods are `read_source_sleep_night`, `resolve_source_sleep_point`, `read_source_sleep_range`;
`selected_source_id`/`wake_date` remain exact.

For Google wearable-family Sleep, the UI may annotate a session with
[`shortAwakenings`](https://developers.google.com/health/data-types/sleep) from its
saved `reconcile` page (#701). The timeline requests `awakenings_for` with the exact
source and record. The separate Google view enriches each matching card independently.
Require the current record, observation, raw payload and verified content-addressed
artifact to agree. Match one unique pair of UTC bounds and one matching
`dataPointName`, independent of page order. Limit enrichment to 25 target sessions,
25 points per page, 1 MiB per original and 512 short intervals per session.
Only distinct, positive, in-session `AWAKE` intervals produce markers. Ignore
surrounding sleep types such as LIGHT and REM. Missing, ambiguous or unusable
evidence omits the annotation. These markers never enter stage, WASO, duration
or other metric calculations.

Garmin Sleep v4 accepts integral epoch-ms paired `dailySleepDTO.sleepStartTimestampGMT/Local` and
`sleepEndTimestampGMT/Local`. GMT proves instant; Local is nominal wall-clock encoding. Exact
whole-minute difference establishes each endpoint offset, not IANA zone. Original Local/path and
explicit calendarDate survive. Local-only/date-only stay so; malformed or conflicting endpoints are not
eligible instants. Id-less reconciliation retains legacy v2 identity inputs to avoid duplicate
instant-keyed nights.

Independent valid summary endpoints are stored as text metric `sleep_summary_session_bounds`, schema
`garmin-sleep-summary-bounds-v1` with two TemporalDTOs. No synthetic missing metric is added when
unsupported/absent. This metadata does not depend on phase rows, supply phases or become a sleep
measurement itself. Retained v3 fallback requires saved endpoint provenance. Production
`sleepLevels[].startGMT/endGMT` are explicit boundaries; integral `activityLevel`: 0=DEEP, 1=LIGHT,
2=REM, 3=AWAKE. Unknown codes, gaps, overlaps, order/boundary conflicts and competing aliases make
stages incomplete. Summary end validates final stage, never replaces `complete_stage_boundary`. Endpoint
offsets remain independent, without intermediate DST/travel inference.

Complete stage-derived asleep/TIB or absent-stage zero requires recognized, ordered, nonoverlapping
contiguous stages covering independently confirmed session bounds. Legacy contiguous levels without end
cannot prove REM=0/TIB. Separately valid summaries remain usable despite incomplete phases. Google
summary integral minutes convert exactly to seconds without guessed slack. Negative duration or
contradiction with proven session/TIB bounds excludes it. Scalar-valid legacy summaries with unavailable
bounds remain eligible with `session_bound_validation=unverified`, reason/upper bound explicit; absence
alone does not remove a night. Proven bounds cannot be ignored under this exception. Quality snapshots
retain scalar/interval/summary dependencies; old frozen outputs are not reinterpreted. Missing
historical metadata never becomes checked.

Latest saved Sleep returns real wake date/age (evaluation civil date minus wake date), no age threshold
and no future dates. Refresh/copy age does not invalidate history. Preview accepts explicit observation
IDs (maximum 30), exact source, 1–30 dates and 1 MiB verified originals in an existing read-only
snapshot; it reports hypothetical timing/currentness/blockers without replay or persistence.

On `/sleep` the Garmin night card can show the recommendation beside eligible actual sleep.
The timeline opts in with `sleep_need_for=<record_id>` and the exact source on the existing
`/api/sleep/night` request. The default response and range stay unchanged. The Garmin source page
uses the same read in its snapshot. Only one unambiguous current session can supply
`sleep_need_minutes`, from its own verified JSON original (canonical path, ≤1 MiB, size and SHA-256).
Both `dailySleepDTO.calendarDate` and `dailySleepDTO.sleepNeed.calendarDate` must equal the wake date,
and the saved duration must agree. Only positive integer `sleepNeed.actual` minutes count, even when
`displayedForTheDay` is false. Missing or conflicting evidence omits just the recommendation.
Neither baseline nor next-night values fill gaps. No sleep debt is computed.

The same selected-original read can supply `garmin_stage_summary` with or without
a recommendation (#704). This card-only section is omitted if either original
stage array or any persisted stage intervals exist, including partial ones.
Read `dailySleepDTO` light, deep, REM and awake seconds independently as nonnegative
int32 values within any confirmed session bound. Legacy summaries may check
elapsed time against both original UTC endpoints. This does not establish new
time metrics or a chronology. Keep zero distinct from missing or invalid data.
Report discrepancies between light + deep + REM and original sleep seconds exactly,
without adjusting either total. Awake and positive unmeasured seconds stay separate.
No WASO, stage percentage, analysis, export, or database change follows from these totals.

### Independent sleep sources and R05 archive

Sleep, Overview, Statistics and assistant exports retain separate Garmin and Google observations.
A night uses the wake date in the source's own calendar. One source can supply usable duration
independently of the other. Duration, stage intervals, naps, timing and score keep separate gates.
The current timeline, independent source pages and assistant exports have no dependency on a run.

Period Brief v3 and its text renderer use the Statistics sleep reader for each source over the
requested period (at most 366 days, otherwise an explicit limit state). Each sleep coverage entry
retains the exact selected source ID, eligible night count, mean duration in seconds, exclusions
and latest eligible wake date. Selection options keep exclusions by source ID, including nap-only
nights. Without usable values, an unresolved selection or incomplete search keeps the overall sleep
state unknown even when Garmin has confirmed an empty period. Provider-wide sync remains separate.
The Garmin baseline keeps its own 180-day cap. A Google-only period can contain sleep evidence
without any Garmin baseline. The packet hash covers these per-source observations.
The former Agreement groups, thresholds, claims and notes have been retired.

R05 is historical only. The archive validates successful runs, including superseded ones, against
their frozen input, manifest hashes, child rows and coverage. A corrupt run stays unavailable
without hiding other entries. A stored difference is Google minus Garmin. Stored cohorts retain
their original attribution, manual edits and uncertainty. No pairing, statistics, replay, new
publication, live synchronization lookup or primary-source selection runs during archive reads.
See [Owner Operations](OWNER_OPERATIONS.md#sleep-archive) for access and recovery.

The former exploratory threshold was 14 eligible pairs. No active reader proposes or applies a
source switch. Any future change still requires a separately reviewed versioned rule, at least
42 eligible physical-device nights spanning at least 41 days, no known method break and passed
stability with coverage and gaps disclosed. Manual Google edits, family aggregates and uncertain
account observations never qualify. A count or correlation alone cannot change the existing
Garmin default. Historical stability required two observations per half, overlapping robust
intervals and both half biases inside the full robust limits.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `data-saved-sleep-v1` | Latest saved Sleep | Date/age/exclusions | Not current-day substitution. |
| `source-sleep-range-v1` | Exact night/range | Source/roles/metrics/provenance | 400/provider, 200/night. |
| `saved-google-main-sleep-v2` | Saved Google role | mainSleep/nap states | Not frozen account policy. |
| `r02-garmin-sleep-normalization-v3` | Retained Sleep interpretation | Production phase timing | Legacy quality compatibility. |
| `r02-garmin-sleep-normalization-v4` | Current Sleep normalization | Independent summary endpoints | Does not establish stage completeness. |
| `garmin-sleep-summary-bounds-v1` | Boundary metadata | Independent start/end DTOs | Not a scalar sleep result. |
| `sleep-duration-quality-v2` | Quality helper | Nonnegative/bound-compatible duration | Legacy unverified-boundary policy retained. |
| `r03-garmin-sleep-duration-quality-v2` | Legacy scalar overlay | Same quality exclusions | No raw rewrite. |
| `saved-garmin-sleep-normalization-preview-v1` | Read-only preview | Hypothetical interpretation | No write/recovery authority. |
| `r05-01-sleep-pairing-v1` | Legacy pairs | Device/family wake-date pairing | Not account cohort. |
| `r05-account-wearables-sleep-pairing-v1` | Account cohort | Role/source uncertainty | Never canonical evidence. |
| `r05-02-sleep-metric-projection-v3` | Metric projection | Typed quality dependencies | No stage gap filling. |
| `r05-02-sleep-metric-rules-v3` | Metric rules | Per-metric eligibility | Independent summary exception explicit. |
| `r05-03-sleep-agreement-run-v1` | Persisted run | Frozen pairing/projection | Not live recomputation. |
| `r05-03-sleep-agreement-rules-v1` | Run rules | Reproducible manifest | No implicit switch. |
| `r05-03-sleep-statistics-contract-v1` | Statistics boundary | Run/statistics compatibility | Source-specific eligibility. |
| `sleep-agreement-archive-v1` | Archived runs | Windows, versions, counts, supersession | Validated successful snapshots only. |
| `r05-05-sleep-agreement-report-v1` | Retained night detail | Stored observations, coverage, exclusions | No aggregate report. |

<a id="steps"></a>
<a id="garmin-steps"></a>
<a id="saved-google-steps-read-392"></a>
## 3.11 Steps: observed, completed and all-time

### Garmin observed and completed

Observed projection reads saved `daily_health` originals named exactly `daily_summary.json`. Only strict
top-level `calendarDate=YYYY-MM-DD` and nonnegative JSON-integer `totalSteps` qualify;
bool/float/string/negative invalid. Exact integers use canonical decimal `value_text`, never float;
explicit zero is valid. Source/account attribution, unknown device/timezone/coverage/finality remain.
Request bounds/receipt cannot reinterpret source day. Relevant originals include requested returned day
and every unproven day; SHA/size/link verification, duplicate-key rejection precede derivation. Routine
acquisition wires projection; GET never projects. Repeated bytes share derived identity, keep all
acquisitions. Different artifacts remain. One distinct valid count wins; multiple distinct counts are
ambiguous, never latest/largest/sum. Nonvalues remain visible without retracting a valid observed count.
No supported evidence means unavailable, not no collection or zero.

Read-only observed window reads materialized rows without original-byte reads, automatic source choice
or aggregation. It retains independently complete earlier cells; truncated day/later unexamined dates
are `search_incomplete`. No projection gives `projection_unavailable/not_evidenced`, not proof
projection never ran. Unsupported contracts/provenance fail the affected day closed.

Completed reader selects exact source and latest proved **observation** receipt at/after next Moscow
midnight, excluding current/future days. Later lower correction wins; latest
missing/null/invalid/unproven never reveals older number. Equal-time divergent states/values are
ambiguous. Original first-seen time is not selection clock. Require exact
source/run/event/batch/artifact/hash links; reprocess/failed/running evidence cannot prove acquisition.
Successful legacy runs retain their predicate; terminal partial requires valid immutable receipt below.
Moscow completion does not establish Garmin timezone, wear or irrevocable finality.

| Entry | Dates | Candidate/provenance bounds | Original/work policy |
| --- | --- | --- | --- |
| Observed projector | Explicit day | 1000 originals/4096 observations, cap+1 | 1 MiB/original; verified retained/unproven groups. |
| Observed window v1 | 1–366 inclusive | Independent 4096/4096, cap+1 | No bytes; complete earlier cells survive. |
| Completed window v2 | 1–366 inclusive | Source-wide 4096/4096 | 1000 originals, 1 MiB each, 16 MiB total, cooperative 5 seconds; complete search. |
| Completed all-time v1 | Sparse through explicit end/yesterday | Global 4096/4096, cap+1 | Global 4096 unique originals, 1 MiB each, 16 MiB total, cooperative 5 seconds; never reset per year/day. |

Completed window and all-time readers drop rows whose `SyncRun.stream_code` is `garmin_reprocess`
in the evidence query, before candidates/provenance are counted: saved-byte replay can neither prove
acquisition nor spend the 4096 bounds ([#627](https://github.com/LTstripes/Health-Check/pull/627)).
Rows without a `SyncRun` stay in the query and still count. In all-time mode a source whose only
evidence is replay keeps `no_completed_days`, not `source_not_evidenced`. A real bound overflow is still
`search_incomplete` without a truncated-prefix aggregate. The frozen reference evaluator
(`scripts/steps_read_reference.py`) applies the same filter.

All-time requires explicit exact source, no auto-selection/pooling. Start is earliest verified completed
returned day, not account-history start. Effective end caps at Moscow yesterday. Sparse span arithmetic
avoids dense expansion over huge gaps. Any exhausted bound/integrity-unknown original/unproved grain
means `search_incomplete` with no aggregate/winning prefix. Eligible unique dates contribute once: exact
integer sum, mean=sum/eligible days (zero included). Counts strictly `>10000`/`>20000` exclude equality;
streak is `>=10000` on adjacent dates. Gaps/invalid/null/missing/ambiguous/unavailable break streaks.
Retain all record ties/all equally longest ranges. No eligible values means unavailable aggregates;
eligible values with no threshold hits mean true zero threshold count. No Google all-time or
full-provider-history claim.

### Immutable acquisition/date proof

`garmin-daily-summary-acquisition-v1` is append-only one-to-one observation FK. Only complete new
`daily_summary/get_user_summary` acquisition mints it, after optional Steps callback, before
checkpoint/commit in the same transaction. Strict returned day must equal request day, UTC request-day
window and run bounds must bind exactly. Same-key replay cannot add missing proof/advance receipt; new
acquisition may reuse bytes. Invalid/unsupported receipt fails closed. An original is excluded from
completed byte budget only when every observation has valid agreeing receipts proving an outside day.
Legacy/conflicting/unreceipted groups remain relevant; decoded date is checked again for retained
originals. Trusted writer/index is not authentication against internally forged database rows.

`garmin-daily-summary-saved-date-v1` separately certifies strict original day, not
success/Steps/coverage. Ordinary projection shares cooperative SQL budget across
selection/observations/flush, rolling back derivation savepoint on failure. Explicit
`index_saved_summary_dates` bootstrap: default 64, max 1000 originals, 4096 observations, 1
MiB/original, 16 MiB physical reads including sentinel, 5 seconds/20-million SQL steps. Guard restores
busy_timeout/clears its callback, not arbitrary unknown caller callbacks. Malformed rows stay unproven;
cursor can pass them without proof. Cursor reuse requires commit; fatal rollback resumes input cursor.
New sweeps catch low-ID arrivals; no unlimited-history guarantee.

Explicit `--reacquire-unproven-daily-summary` accepts only exact stored source, daily_summary, completed
dates, at most 14 days, incompatible with --reprocess. One unchanged reader snapshot preflights whole
range before auth; no per-chunk budget reset. Proven nonnumeric/zero acquisitions skip.
Corrupt/incomplete/ ambiguous/disputed existing receipts block repair. Per-day error stops, prior
commits remain; all-proven resume makes no provider call. Offline replay cannot mint missing historical
success.

### Google saved intervals

`steps_count_sum`, unit `count`, accepts only canonical string integers 0 through 9223372036854775807.
Signs/whitespace/leading zeros/fractions/exponents/bools/JSON numeric tokens are invalid. Decoder
verifies metric/state/unit/decimal/range and null `value_number`/`collection_json`. Interval identity
retains exact raw `civilStartTime/civilEndTime`, family/daily mode, not response position/name/count.
Different endpoint encodings conservatively differ; no UTC/24-hour inference. Same-epoch conflicts
invalidate, later correction can lower/null/remove value; maximum conflict receipt remains barrier to
stale replay.

Saved reader uses exact 7/30 civil dates and one known family aggregate. Auto-choice requires sole saved
Steps source. Current dailyRollUp exact midnight-to-next-midnight intervals supply dates. Multiple
encodings on a day are ambiguous even at equal count. Partial/multiday intervals exclude every
intersecting date, never split/sum; unlocatable interval withholds whole result. Retired excluded; as-of
uses projection_observed_at. Coverage/pagination/timezone/finality always unknown. Bounds: discovery 128
sources; 4096 current records source-wide; 4096 per child collection; 16 MiB text; cooperative five
seconds. Incomplete withholds all values. Presentation summary sums exact eligible unique integer days
and divides by observed count, not requested count. No eligible days gives no total/mean.
Statistics default rolling 7/30 Steps windows use the same completed days (Owner display zone, ending yesterday) for Garmin and Google; explicit end dates stay exact.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `garmin-observed-daily-steps-v1` | Projection | Distinct-count ambiguity | Not correction authority. |
| `garmin-observed-daily-steps-window-v1` | Materialized window | Complete-cell evidence | No original reverification. |
| `garmin-completed-day-steps-moscow-v2` | Completed window | Latest proved post-boundary acquisition | Not provider finality. |
| `garmin-completed-day-steps-moscow-all-time-v1` | All-time | Sparse exact-source statistics | No partial prefix. |
| `garmin-completed-steps-all-time-budget-v1` | All-time work | Global budgets | Cooperative, not hard I/O deadline. |
| `garmin-daily-summary-acquisition-v1` | Acquisition receipt | Exact new fetch proof | No retroactive certification. |
| `garmin-daily-summary-saved-date-v1` | Saved-date proof | Strict returned day | No acquisition-success claim. |
| `google-saved-steps-window-v1` | Google saved read | Exact source/interval/currentness | No complete-day certification. |
| `google-observed-steps-summary-v1` | Google summary | Observed-day sum/mean | Coverage stays unknown. |
| `garmin-completed-steps-summary-v1` | Garmin presentation | Existing completed statistics | Display-only rounding in 3.14. |

<a id="analytics"></a>
## 3.12 Deterministic analytics and saved-data analyses

`AnalyticInputDTO` freezes code/unit/aggregate/window, selected state/value/path, analytic time,
source/algorithm, metric coverage and immutable raw/hash/observation/
record/metric/normalization/reconciliation references. `manifest_hash` covers canonical JSON excluding
itself. Storage assembly joins/validates provenance; collection metrics freeze selected interval
dependencies, not just locators. Operational present does not prove metric usability; analytic
availability is `available | missing | null | zero | invalid | not_computable | partial` with
counts/exclusions. Sleep duration does not imply score/stages/naps.

Average/maximum/sample Stress and daily/trailing-seven-day/sample SpO2 are distinct:
`stress_daily_average=avgStressLevel`, `stress_daily_maximum=maxStressLevel`, `stress_sample`.
The scalar series accepts [Garmin stress samples](https://www.garmin.com/en-US/garmin-technology/health-science/stress-tracking/)
in 0–100 inclusive. Values outside this range remain in frozen evidence but are not
computable readings (`stress_sample_out_of_range`). This applies at read time to prior
samples too. Daily aggregates retain their own rules.

SpO2 mappings are
`spo2_daily_average=averageSpO2`, `spo2_trailing_7d_average=lastSevenDaysAvgSpO2`, `spo2_sample`. No
substitution. Scalar series bounds: 400 calendar days/2000 candidates before selection. Type-7
interpolation uses `h=1+(n-1)*p`; personal midrank is `100*(less+0.5*equal)/n` (minimum 5 usable). Trend
is median finite pairwise slope per day (minimum 3 usable on 3 dates). Modified robust z is
`0.67448975*(value-median)/MAD` (minimum 5 usable), deviation at `abs(z)>=3.5`; zero MAD stays
noncomputable rather than division by zero.

Activity comparison accepts 2–20 distinct selected records/reference in that set, one source, compatible
metric definitions. Delta B−A; percentage `(B-A)/A*100`, zero A gives `zero_reference_percent`,
nonfinite result withheld. Default order: `session_total_calories`, `duration_seconds`,
`distance_meters`, `speed_mps`, `heart_rate_bpm`, `power_watts`, `cadence_rpm`, `training_effect`,
`acute_training_load`, `max_heart_rate_bpm`, `anaerobic_training_effect`. Cadence requires unambiguous
RPM leaf (`cadenceRpm`, `averageBikeCadence`, `avgBikeCadence`, `bikeCadence`), not
RunningCadence/StepsPerMinute aliases. Older frozen v1 eight-code/v2 added-HR-effect/v3 quality results
keep their hashes; current rule v4 adds total calories without inventing kcal.

Lagged association uses Spearman midranks, `x_at_d_pairs_y_at_d_plus_k`, minimum 5 pairs/2 distinct
values, |lag| at most 14 days and at most 15 requested lags. No missing-day fill, best-lag causal
ranking or activity-session scalar coercion. Period summaries support 7/30, trailing365, YTD/calendar
year. Shared bounds: 32 sources, 4096 records, 16384 metric rows, 8192 metadata rows/table, 131072 sleep
intervals, 2048 coverage rows, cooperative two seconds, batch size 256. Incomplete cells withhold
official values/counts. Counts/types include valid saved sessions; tennis exactly `tennis|tennis_v2`,
duration independently eligible; cycling exactly `cycling`, distance independently eligible. Proven
complete empty coverage can yield count 0/types {}, not missing duration/distance zero. Observed records
on confirmed-empty days retain contradictory coverage.

The loopback-only Statistics view at `/statistics/patterns` reads a separate, optional
Owner-generated report from `reports/patterns/YYYY-MM-DD.md` in the current profile.
The date is the inclusive cutoff. One snapshot per date, latest by date unless a
specific `through` date was requested. Never substitute another report on error.
UTF-8 up to 128 KiB, first line `<!-- healthcheck-patterns-v1 YYYY-MM-DD -->`,
final line `<!-- /healthcheck-patterns-v1 -->`. Supported presentation includes
headings, bold text, bullets and simple pipe tables with a separator row.
Render text escaped. No embedded content, remote reads, writes or recomputation.
The report is an exploratory summary outside the measurement and evidence contracts.
Profile backup includes the regular files. An older application can ignore them.

### Stress adapters

Daily Stress uses `r03-01-v2`/applicability v1: only proven normalizer-created missing daily-mean
placeholders from heart_rate/body_battery/spo2/respiration may be non-candidates. Require exact
surface/day/path/unit/version plus committed raw/observation/event/batch identity recomputation;
filename/missing alone is not proof. Audit/input hashes retain excluded placeholders. Genuine
duplicates, missing/null/invalid and conflicting provenance remain candidates/fail closed. Explicit
`selection_version=r03-01-v1` retains legacy body/hash.

`stress_baseline` reads D and `[D-28,D-1]` in one physical snapshot with aware evaluation; at least 21
eligible distinct historical days, no subset recomputation. v2 copies frozen median/Type-7 P25/P75 and
current-minus-median. Participant source/method/unit/attribution must agree; only reviewed stress v1/v2
normalizer equivalence is allowed. Metric-specific partial/incompatible evidence withholds comparison.
Successful ordinary incremental/historical stress.json acquisition must bind exact provenance and
post-boundary receipt; at most 29 originals, 1 MiB each. Strict v2 requires original
calendarDate/mean/unambiguous IANA zone and compatible clocks. Optional malformed clock normalized away
need not override independent valid date/zone. Skipped midnight unproven; ambiguous midnight uses later
valid boundary. Saved current may remain with unavailable comparison.

Explicit `analysis_day_policy=owner-selected-europe-moscow-analysis-day-v1` selects v3 median mode.
Source dates/means are not recalculated as Moscow days. Absent source zone or confirmed Moscow is
allowed, not null/invalid/conflicting/ other zone. All supplied clocks/alternate dates/offsets must
validate; DST gaps fail, folds require uniquely supported instant. Receipt chain satisfies
`started <= received <= completed <= evaluated`, `received >= next Moscow midnight`.
Settings/host/evaluation/replay cannot turn pre-boundary receipt into completion.

Explicit `comparison_method=arithmetic-mean-v1` selects v4, independently of day policy. It copies
frozen `statistics.fmean` baseline, equal eligible-day weights; delta is unrounded current-minus-mean,
direction above/below/equal. Nonfinite mean/delta/R03 overflow withholds comparison
(`frozen_baseline_mean_nonfinite`, `comparison_delta_nonfinite`, `r03_statistics_nonfinite`), not a
smaller sample. Median/P25/P75 remain named. Omitted method/policy retains v2/v3 shape/hash.

### Saved Context-to-sleep and regularity

Analyses consume allowlisted Sleep/current Context in the same snapshot. One resolved source night needs
eligible ordered instant endpoints, explicit zone/ offset, accepted role (Google uncertain excluded).
Garmin start is `explicit_record_boundary`, end `complete_stage_boundary`; no duration-made end.
Partition by provider/exact source/variant/endpoint methods/normalization/zone or fixed offset. IANA DST
uses real offsets; changed fixed offsets/travel separate.

Timed Context anchors use instant or interval end, never date-only/created_at midnight. Pair first
eligible sleep start in inclusive `[anchor, anchor+hours]`, default 24, configurable 1–48. Many events
may pair one night; unique nights count once. Compare accepted duration/TIB/WASO/score with matching
unit/method/variant, minimum 3 unique nights/group. Reference is other compatible snapshot nights with
exposure unknown, never event-free controls. No HRV/Body Battery recovery or workout pair (activity end
is not persisted).

Explicit `context_event_revisions=((event_id,revision_id),...)` selects 1–100 distinct current pairs
from already-read Context, no extra read/expanded window. Malformed/duplicate/stale/missing/capped-out
pair fails whole export. Date-only selected event still gets timing exclusion.
`observed_context_by_night` retains selected/other observed paired revisions; `other_event_exclusions`
discloses unpaired others. Empty lists do not prove no confounders/exposure.

Regularity is circular local-clock population variability for start/end and elapsed-UTC midpoint
converted to evidenced zone. For minutes t: `theta=2*pi*t/1440`, `R=abs(mean(exp(i*theta)))`,
`SD=sqrt(-2*ln(R))*1440/(2*pi)` minutes. Minimum 3 unique nights/partition; `R<1e-12` undefined/null.
Social jetlag is uncorrected circular free-minus-work shortest signed minutes `[-720,720)` plus absolute
value, minimum 3/group. Only explicit `sleep_day_types` work/free/unknown classifies wake dates;
duplicates/ out-of-window labels fail. No weekday inference, sleep-debt/shift correction or persisted
classification. Timeline shows source-separated start/end regularity.

The #464 slice-2 Owner decision (2026-11-10) adds an explicitly declared schedule
on `/sleep`: profile `config.toml` table `[sleep_schedule]`, `work_weekdays` (Monday
= 0 through Sunday = 6, default `[0,1,2,3,4]`) and `overrides` (ISO wake date to
`work|free`). Overrides take precedence; removing one restores the weekday rule.
Missing table uses the declared default; invalid/unreadable configuration yields
unknown day types, never a silent default. Writes are profile-lock serialized,
revision checked and atomically replace config while preserving unrelated settings.
Context text/tags are not an authoritative day-type field and are never interpreted
as classifications. No schema migration or canonical sleep record change.

This UI comparison uses the same elapsed-UTC midpoint and circular mean, with
**minimum 2 eligible nights per work/free group**, shortest signed free-minus-work
minutes, no sleep-debt correction. The saved export/CLI retains its minimum 3 and
explicit caller labels. Exact source, method, variant, normalization and local-zone
partitions remain separate. A zone change and the following saved night are unknown
for this comparison and excluded with reasons/counts; a DST offset change inside
the same IANA zone is not travel. A bounded preceding 30-day source range in the
same read transaction supplies travel context at the selected period boundary,
never group denominators. Missing/unreadable/older history remains disclosed as
unknown; it does not prove absence of travel. Nap/ambiguous/invalid timing exclusions
are inherited from the accepted reader and counted. No result is a diagnosis or
an explanation of wellbeing.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `r03-garmin-analytic-input-v1` | Input DTO | Frozen provenance/value | Not current-record lookup alone. |
| `r03-garmin-analytic-coverage-v1` | Metric coverage | Availability/counts | Acquisition is separate. |
| `r03-garmin-analytic-rules-v1` | Legacy gates | Original interpretation | No blanket compatibility. |
| `r03-garmin-analytic-rules-v2` | Current registry | Distinct activity metrics | Activity adds `:activity-quality-v1`. |
| `r03-01-garmin-scalar-baselines-v1` | Scalar algorithm | Quantiles/trend/deviation | Bounded inputs. |
| `r03-01-v1` | Legacy scalar rule | Strict daily selection/hash | Explicit compatibility. |
| `r03-01-v2` | Stress rule | Proven applicability | Other metrics retain v1. |
| `r03-01-stress-daily-mean-applicability-v1` | Stress selection | Placeholder audit | No value-based winner. |
| `garmin-daily-stress-personal-baseline-v2` | Strict adapter | Source-zone/median proof | No implicit Moscow. |
| `garmin-daily-stress-personal-baseline-v3` | Moscow adapter | Explicit analysis policy | Source zone not inferred. |
| `garmin-daily-stress-personal-baseline-v4` | Mean adapter | Frozen arithmetic mean | No participant filtering. |
| `confirmed-source-timezone-day-v1` | Strict completion | Named source-day boundary | Not host clock. |
| `owner-selected-europe-moscow-analysis-day-v1` | Opt-in completion | Moscow analysis boundary | Saved means/dates unchanged. |
| `arithmetic-mean-v1` | Comparison method | Current-minus-frozen-mean | Independent of zone policy. |
| `r03-02-garmin-activity-comparison-v1` | Comparison algorithm | Source-bound deltas | No self-comparison. |
| `r03-02-v4` | Current comparison rule | Total-calories/quality semantics | Unknown native energy unit. |
| `r03-02-garmin-activity-session-detail-v2` | Session detail | Reviewed metric definitions | No inferred end. |
| `r03-03-garmin-lagged-associations-v1` | Lag algorithm | Explicit directional pairs | Association only. |
| `r03-03-v1` | Lag rules | Pair/sample gates | No best-lag causal claim. |
| `source-period-summary-v1` | 7/30 summary | Source-specific reducers | Sleep selection is an optional metric override. |
| `source-period-summary-v2` | Annual summary | trailing365/YTD/calendar_year, period_type/read_limits | Same reducers, at most 366 days; not arbitrary all-history. |
| `period-brief-v3` | Period Brief | Independent sleep source dates and coverage | Baseline capped to trailing 180 days with explicit reason. |
| `saved-sleep-analysis-inputs-v1` | Analysis input | Partitioned night evidence | Not full history. |
| `saved-context-next-sleep-v1` | Pooled timed Context | First-night descriptive comparison | Reference exposure unknown. |
| `saved-context-next-sleep-v2` | Selected revisions | Explicit chosen set/other context | Not inferred complete category. |
| `saved-sleep-circular-local-clock-v1` | Regularity | Circular variability/jetlag | Explicit work/free labels only. |

Summary cells retain `canonical_metric_code`, `unit`, `aggregation` with `kind`, `value`, `numerator`,
`denominator`, `eligible_count`, `excluded_count`, `observed_count`, `observed_day_count`,
`observed_calendar_dates`, `eligible_dates`, `effective_dates`, `observed_dates`, `availability_counts`
and exclusions (`reason_code`, `count`). Coverage/snapshot facts are not replaced by local search
success. Cycling metadata uses `source_count`, `eligible_source_count`, `ambiguous_source_count`,
`ambiguous_record_count`, `reason_codes`, `search.complete`/reason. Scalar manifests retain
`reader_result_hash`; Stress comparisons expose `delta_points` and method.

<a id="context-and-labs"></a>
## 3.13 Context and laboratory documents

Context storage has stable event UUID/current pointer and append-only numbered revisions/tags. Original
text is untrimmed/unparaphrased, no NUL, maximum 4000 Unicode code points. Capture sources:
cli/manual/dashboard; telegram is reserved, rejected. Tags normalize Unicode/case/separators,
deduplicate, maximum 64 code points. Explicit tags are confirmed; omitted tags retain original
status/provenance. Suggested/rejected states are representable, not automatic AI interpretation.

Explicit date, offset-bearing timestamp, equal-precision date range or timestamp interval is required;
no parsing today/yesterday/last night. Date-only rejects timezone. Optional IANA validates timestamp
wall clock/offset. Reversed/mixed intervals fail. `operation_id` binds operation and explicit normalized
request; identical retry converges even after head advances, changed input conflicts. Expected-revision
CAS/serialized write prevents stale overwrite. Prior versions remain queryable. Service list default
50/max 200; UI current/history each 50 with overflow notice. UI filters inclusive date overlap/newest
first; history is explicit. Forms are 64 KiB with duplicate/foreign fields rejected, escaped drafts,
POST/303/GET committed readback, no-store and generic error messages.

City/IANA input resolves event-date offsets, explicitly chooses each repeated DST endpoint, rejects gaps
and invalidates stale fold choice after changes. Unchanged edits retain original Z/offset spelling,
seconds/fractions, zone absence and tags. Date-only submits no zone/time; legacy offset-only gets no
invented city. Storage does not infer events, negative exposure or associations. Implemented descriptive
comparisons are in [3.12](#analytics); broader experiments, medication/ supplement histories and causal
analysis require separate scope.

Laboratory intake accepts original PDF plus structured transcription, stages review/correction and
explicit selected-result confirmation/full-snapshot revision. One PDF is one report/one patient;
unresolved linkage blocks confirmation. Accepted transcription is separate from
`source_match=unverified|owner_verified`. Exact decimals/raw strings, nullable units/ranges, distinct
result/printed/specimen dates and provenance survive without invented conversion/range/confidence. No
automatic OCR/interpretation/export or generic chat transport is implied.
[Laboratory intake v1](LAB_INTAKE_V1.md) owns the full bounded schema, artifact, revision, confirmation
and original-download contract; it is not duplicated here.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `context-capture-v0` | Context/evidence projection | Original revisions/explicit time/tags | No inferred dates/negative exposure. |
| `lab-draft-v1` | Lab transcription | Exact strings/provenance/linkage | Full schema/limits in linked contract. |

<a id="presentation"></a>
<a id="ui-evidence-states"></a>
## 3.14 UI, routes and presentation

Display and disclosure rules are defined in [Product Vision](PRODUCT_VISION.md#owner-interface--visible-evidence-and-request-states).

`owner_ui.html` shares `present`, `partial`, `confirmed_empty`, `unknown`,
`unavailable`, `insufficient`, `not_requested`, `loading`, `error`, `no_change`;
unrecognized states display unknown. Native info/technical details start closed
and remain keyboard accessible without JS.

| Route | Surface / compatibility |
| --- | --- |
| `/` | 307 to `/brief`; any root query goes to `/weight` preserving exact query string. |
| `/brief` | Overview; Weight/Activity requested dates versus disclosed completed Moscow window. |
| `/weight` | Weight/composition table/chart with method separation. |
| `/sleep` | Source-separated 7/30 timeline and selected night. Legacy comparison links show the timeline. |
| `/api/agreement/archive`, `/api/agreement/report/{run_id}/nights` | Read-only local historical runs and saved nights. The former aggregate endpoint returns 410. |
| `/statistics` | 7/30, trailing365, YTD/calendar year; Garmin Steps-only `steps_period=all_time`; Google Steps 7/30. |
| `/statistics/charge` | Local saved Body Battery samples and similar mornings. Optional `day` and exact `garmin_source_id`. |
| `/statistics/sessions`, `/garmin/session` | Exact source/window sessions and saved session detail. |
| `/garmin#activity-journal`, `/garmin#training-recovery` | Five recent sessions/history/A-B and native Training/series/lag views. |
| `/google/exercise` | Separate saved Google exercise surface. |
| `/imports`, `/imports/{batch_id}` | Data/export/source status/photo queue/review; bounded recent inventory. |
| `/context`, `/context/{event_id}` | Comments/current revisions/history/edit. |
| `/labs`, `/labs/schema` | Lab intake and draft schema; detailed routes in lab contract. |
| `/api/weight/series`, `/api/weight/summary` | Canonical/raw/filter/provenance and deterministic summary. |
| `/api/imports/photos`, `/api/imports`, `/api/imports/{batch_id}` | Photo POST and status GET; candidate edit/confirm/reject at `/api/import-candidates/{action}`. |
| `/api/import-events/{event_id}/reprocess` | Explicit retained-photo reprocessing POST. |
| `/api/imports/saved-sleep`, `/api/imports/saved-rhr` | Bounded saved latest observations. |
| `/api/analysis-export/sources`, `/api/analysis-export` | Source GET, explicit bounded download POST. |
| `/healthz`, `/login`, `/logout` | UI liveness and home-server authentication (3.2). |

Overview detail `period_at` pins an aware selected instant: original civil date anchors rolling
controls, Moscow date completed days, while evaluation stays current. Source changes/Back/Reload
preserve window; new period resets selection. Sleep drilldown retains exact source/completed 7/30
bounds; unsupported spans explain limitation. Activity/Statistics preserve separate list/detail return
context. Data owns `/imports#analysis-export`; prefill accepts only canonical `export_end_date` and
`export_days=7|30`, rejects duplicates/unsupported bounds. GET never generates evidence. Download begins
only after capped JSON/text both succeed; edits invalidate prior result. Source ambiguity needs explicit
choice.

### Formatting and visual system

Presentation never rounds stored values, calculations or export measurements. Current
formatters/templates differ by value; there is no universal two-decimal rule. Exact native
units/seconds/ratios remain accessible.

Numeric preprocessing retains Overview Sleep final-mean half-up to a whole second;
Overview Stress/Body Battery and period RHR retain daily graph/input precision.
The underlying Google/summary one-decimal HALF_EVEN ratio remains, with positive
rounded-zero `<0.1`. Display rounding is specified in [Product Vision](PRODUCT_VISION.md#date-and-session-values).

Steps browser data keeps counts/ratios as decimal strings, only bounded SVG geometry numeric. Missing
dates break lines, zero stays a point; keyboard/mouse selection uses same values, no arbitrary initially
selected date. Native table is no-JS fallback. Empty Weight/Body Battery plots disappear only without
any eligible non-None value. `tennis_v2` is a display alias for Теннис, not type reclassification.
Unknown Recovery Time unit stays adjacent to actual value/zero.

Desktop scope and theme behavior are defined in [Product Vision](PRODUCT_VISION.md#owner-interface--observatory-visual-system).

`dashboard.css` defines the Observatory tokens; `--owner-focus` references `--accent`.

| Роль | Токен | Тёмная | Светлая |
| --- | --- | --- | --- |
| Фон / навигация / поверхность / вложенная поверхность | `--bg` / `--rail` / `--card` / `--sunken` | `#0d1520` / `#0a111a` / `#131e2c` / `#182638` | `#f2f4f8` / `#e8ecf2` / `#ffffff` / `#eef1f6` |
| Основной / вторичный текст | `--ink` / `--muted` | `#e8eef6` / `#9aa8bb` | `#142031` / `#556275` |
| Разделители / усиленные линии | `--line` / `--line-strong` | `#22324a` / `#3a4d66` | `#dbe1ea` / `#b5c0cf` |
| Действие и фокус / текст на акценте / подложка выбора | `--accent` / `--on-accent` / `--accent-soft` | `#f0bf5a` / `#1a1405` / `#2e2715` | `#8a5a00` / `#ffffff` / `#f7ecd6` |
| Внимание: текст / фон | `--attention-ink` / `--attention-bg` | `#f3cf86` / `#33280f` | `#6b4510` / `#f8eedc` |
| Недоступно: текст / фон | `--unavailable-ink` / `--unavailable-bg` | `#f4b48a` / `#3a2216` | `#6b320c` / `#f6e3d3` |
| Ошибка: текст / фон | `--error-ink` / `--error-bg` | `#ffb3b3` / `#3d1b20` | `#7a2424` / `#f9e9e8` |
| Наблюдение / тренд / ориентир / второй источник | `--series-1` / `--series-2` / `--series-3` / `--series-4` | `#79b0ff` / `#d79bf5` / `#c4cbd6` / `#5ec4b6` | `#2456a6` / `#8a3fb0` / `#5b6577` / `#1f7a70` |

`--raw`, `--trend`, `--goal` ссылаются на первые три ряда. Для текста и заголовков используются локальные семейства `--owner-sans` и `--owner-heading-font`. Переключатель темы управляет `data-theme`; правила навигации, фокуса и локальной прокрутки — в [Product Vision](PRODUCT_VISION.md#owner-interface--desktop-scope-and-request-behavior).

The footer in `base.html` uses `request.state.home_server` set by middleware after Owner authentication; wording and its limits are defined in [Product Vision](PRODUCT_VISION.md#owner-interface--observatory-visual-system).

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `sleep-timeline-ui-v1` | Timeline | Source-separated 7/30 values/regularity | No wider-reader promise. |

<a id="evidence-and-ai"></a>
## 3.15 Evidence packets, reports and AI access

### Shared read and disclosure boundary

Evidence requires explicit existing profile and trusted operator classification
`synthetic | disposable_owner_clone | durable_owner_runtime`; Owner kinds are private. Classification is
assertion, not authentication or verified Stable/copy identity. Readers do not
prepare/migrate/refresh/discover profiles, call providers or models, write application data or
automatically upload. Missing/outdated schema fails without repair. One WAL-aware SQLite `mode=ro`
transaction uses query_only, deny-write authorizer, current-schema check, 20-million SQL steps/20-second
progress deadline. No immutable=1/normal writer factory. WAL/SHM coordination may occur. Nested readers
retain the outer guard, not replacing callback/busy_timeout. Cooperative budgets are not hard
SQL/lock/I/O/whole-response latency guarantees.

Recursive allowlists retain source/time/metric/role/quality/provenance/version/ exclusion facts, drop
unknown fields and containers in scalar positions. No raw provider
body/GPS/path/credential/config/SQL/queue/debug dump crosses them. Original authorized Context text is
literal untrusted data, JSON-escaped in text, not scrubbed into synthetic text or interpreted as
instructions. Context uses current revisions/date overlap, 1–100 rows (default 50), cap+1,
`has_more/truncated` and unknown total on truncation. Overlap may start before window. Missing note
never proves absence of exposure.

JSON/text serialize one frozen result; canonical compact UTF-8 JSON SHA-256 excludes the envelope's own
hash. Both have independent 2 MiB UTF-8 limits, including text headers. Oversize gives no winning
prefix. Export destinations must be new/outside profile and Git/linked worktrees, including ancestor
`.git` files/directories/resolved directory links; explicit agent roots also excluded. Both serializers
validate before file creation/stdout; files never overwrite. See
[export procedures](OWNER_OPERATIONS.md#analysis-export).

| Version | Where used | Preserves | Limits/semantics |
| --- | --- | --- | --- |
| `health-chat-evidence-v1` | Weight/Garmin scalar/Context export | Source/coverage/algorithms/current revisions | 1–90 dates, at most 8 selected Garmin scalars, series/list 100 rows default 50; Weight input 2000, Garmin candidates 2000. |
| `health-chat-sleep-evidence-v1` | Exact-source Sleep | Unchanged source-range cells/roles | Exact 7/30; at least one provider; 400/provider and 200/night. |
| `health-chat-sleep-provenance-v1` | Sleep provenance | Recursive timing/quality references | No arbitrary source-evidence body. |
| `health-chat-activity-evidence-v1` | Activity + optional Context | Five accepted summary cells | Exact 7/30/explicit Garmin source; shared summary budgets in 3.12. |
| `health-chat-activity-provenance-v1` | Activity provenance | Source/reducer/coverage identity | No per-workout detail in standalone aggregate. |
| `health-chat-activity-temporal-evidence-v1` | Combined Activity timing | Saved date/proven start | 4096 candidates/200 sessions; incomplete gives null sessions/counts without affecting five cells. |

Sleep/Activity requests use `end_date`, integer days 7/30 (not bool), start end−(days−1), reject
underflow/date.max; requested/effective equal, no clipping. IDs must be nonblank within 36 chars, exist
in correct provider before domain read. Existing source with empty period is valid. All exact IDs
validate in the shared snapshot first. Sleep allows optional explicit Google auto-selection; omission
omits provider. Equal windows do not prove shared timezone/causal alignment. Activity timing start
states: absent/date_only/local/instant/ambiguous; proven leaves
startTimeGMT/startTimeLocal/startTimeUTC/startTime, not generic timestamp. End always
`not_persisted_in_activity_contract`; no duration-made endpoint.

<a id="combined-versions"></a>
### Combined versions and selected metrics

`CombinedEvidenceRequest`: end_date/days/activity_garmin_source_id; optional
sleep_garmin_source_id/sleep_google_source_id/sleep_google_auto_select;
include_context=True/context_limit=50; projection=detailed|compact;
stress_garmin_source_id/body_battery_garmin_source_id;
hrv_garmin_source_id/hrv_google_source_id/rhr_garmin_source_id/rhr_google_source_id/
rhr_google_auto_select; steps_garmin_source_id/steps_google_source_id; include_weight=False;
steps_view=observed|completed (default observed);
include_context_recovery/include_sleep_regularity=False; context_pairing_hours=24; sleep_day_types=();
context_event_revisions=None. Metric sources are independent, no Sleep/Activity fallback. Context reads
once. Exact override wins over auto. Domain _assemble hooks share one physical snapshot. Top level
retains version/provenance/clocks/profile/privacy/request/sources/
snapshot/limits/sections/interpretation/envelope_hash.

| Version (detailed / compact) | Selected boundary | Preserves | Limitations |
| --- | --- | --- | --- |
| `health-chat-combined-evidence-v1` / `health-chat-combined-compact-evidence-v1` | Sleep/Activity/current Context | Base shapes/hashes/defaults | Exact 7/30 and shared 2 MiB caps. |
| `health-chat-combined-evidence-v2` / `health-chat-combined-compact-evidence-v2` | Stress and/or Body Battery | Existing daily means/saved maxima | No baseline export or full-day peak proof. |
| `health-chat-combined-evidence-v3` / `health-chat-combined-compact-evidence-v3` | HRV and/or RHR | Source-specific vitals | Weekly Garmin HRV is not Google daily HRV. |
| `health-chat-combined-evidence-v4` / `health-chat-combined-compact-evidence-v4` | Observed Garmin Steps and/or Weight | Saved observations/confirmed overlay | Not all overlay points canonical; no Steps aggregate. |
| `health-chat-combined-evidence-v5` / `health-chat-combined-compact-evidence-v5` | Explicit completed Steps | Latest proved completed acquisition | Exact Steps source required; no requested-window shift. |
| `health-chat-combined-evidence-v6` / `health-chat-combined-compact-evidence-v6` | Context recovery/regularity | Existing partitioned analyses | 3.12 timing/sample gates unchanged. |
| `health-chat-combined-evidence-v7` / `health-chat-combined-compact-evidence-v7` | Saved Google Steps | Closed exact-family reader projection | Incomplete search rejects packet; no aggregate. |
| `health-chat-combined-evidence-v8` / `health-chat-combined-compact-evidence-v8` | Selected Context revisions | Chosen set/other observed context | Requires context recovery; stale/missing pair fails whole packet. |
| `compact-sleep-evidence-v3` | Nested compact Sleep schema | Lossless quality/session registries | Stage segment detail summarized, not reconstructable. |

Selection precedence follows ascending table version: later selected boundaries win, while including
earlier requested sections. Omitted options retain previous shapes/hashes. Source versions and optional
section projections remain explicit:

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `health-chat-combined-provenance-v1` | Combined provenance | Nested reader/source versions | No separate acquisition proof. |
| `health-chat-combined-selected-metrics-v1` | Stress/Body Battery | Accepted reader facts | No new calculation. |
| `health-chat-combined-vitals-v1` | HRV/RHR | Source-specific dates/states | No daily/weekly equivalence. |
| `health-chat-combined-weight-v1` | Weight | Overlay/canonical/coverage facts | No inferred measurements. |

Stress cap 2000 candidates rejects `stress_selected_points_exceed_max`. Body Battery retains
100000/window/10000/day and exact `mean_exact`/decimal-string `mean_value`; incomplete daily
counts/missing dates stay null. Missing day means no eligible value, not collection failure; excluded
days are a subset. Garmin HRV caps 4096 metrics/256 per date, no mean; Google daily HRV 4096 before
projection. RHR retains 32-source/4096-source/256-date bounds/rational mean. Weight input 2000/series
100; overfull rejects `weight_selected_points_exceed_max`, no prefix. Export Weight cadence fixed 7
days, independent of runtime settings. Observed/completed Steps incomplete rejects
`steps_search_incomplete`; v5 discloses
requested_day_count/completed_day_count/excluded_uncompleted_day_count/ effective_completed_range;
completion is calendar count, not acquisition coverage.

<a id="compact-projection"></a>

Compact changes only Sleep representation. summary_record_id replaces duplicate summary. Overlay
per-cell evidence on evidence_common; field_paths_index resolves session-local field_path_sets.
interval_summary keeps counts/groups and SHA-256 of `{interval_ids,interval_snapshots}`, omitting
detailed stage segments. session_intervals_index resolves session_interval_sets; quality_inputs_index
resolves quality_input_sets after overlay. Registries intern exact canonical JSON including numeric
types, never cross sessions/sources. Native endpoints/quality validation survive losslessly. Older
compact v2 has endpoint registry/inline quality; undiscriminated packets retain original inline form.
Hash binds all indices. All other domains remain identical to detailed, not truncated to fit.

<a id="assistant-mcp"></a>
### Assistant, MCP and report delivery

Local assistant requests accept only `end_date` and integer `days` (1, 7 or 30). For 1, the end
date must equal the previous civil date in the operator's evaluation zone at the single read
clock. Reject other dates before profile access. Both bounds equal that date, even across
daylight saving changes. The internal single-day path shares the same snapshot and reducers.
Sleep uses each source's wake date, Activity uses its persisted local date and current Context
uses local interval overlap. Original endpoints can cross midnight. Missing dates stay empty.
Bound Garmin Steps use the completed-day reader (#712), including its original proof,
latest correction and Moscow boundary. Unfinished dates stay in the request with no value.
Google Steps are separate observed values with unknown finality. Ordinary exports are unchanged. The daily digest includes
available RHR stream refresh chronology separately from observation age and snapshot provenance.
Public Sleep, Activity, combined and Google Steps export windows remain 7/30.

Trusted operator binding fixes physical
profile/classification/code/dependency/interpreter/schema/evaluation zone/ exact sources. Preflight
rechecks compatibility, not authentication. It fixes compact semantics without auto-choice or retry. Freeze the full packet before
producing the sampled observations (at most 3) and the separate assistant-daily-v1 arrays (#713).
Each array uses the requested calendar with explicit state, units and count. Garmin HRV retains
its weekly points and may add last-night ms only from the selected verified HRV original.
Morning Body Battery requires identical explicit Garmin Steps and Body Battery bindings plus
one proven latest daily original. Keep it separate from the maximum among saved samples.
Neither field permits automatic source extension. Keep detailed data in the full packet.
Limits include request cap 256 bytes, binding 16 KiB, digest 64 KiB, Context 50. Consumers must validate
entire output frame/byte length/hash/request agreement via validate_complete_output; prefix/truncated
stdout is refusal, not evidence.

| Version | Where used | Preserves | Limitations |
| --- | --- | --- | --- |
| `health-assistant-period-read-v1` | Bound local reader | Fixed-profile yesterday or 7/30 snapshot | No transport/startup/provider call. |
| `health-assistant-period-output-v1` | Framed output | Complete packet/digest integrity | Complete serialization is not complete collection. |
| `health-assistant-period-mcp-v1` | Bound MCP result | Complete packet plus validated frame | Entire wire cap includes duplicated text/structure. |
| `health-weekly-digest-v2` | Weekly adapter | Compact packet including Weight/text/hash | Explicit Sunday seven-date read; no scheduler in adapter. |

| MCP mode | Tool | Data | Period | Access |
| --- | --- | --- | --- | --- |
| Default | get_period_evidence(start,end,domains) | Weight/current Context only | 1–90 dates | Trusted startup profile/kind/zone/rows/cadence; Owner gateway required. |
| Optional weekly config | get_weekly_digest_evidence(week_end) | Configured compact combined/Weight | Seven dates ending explicit Sunday | Python config exact sources/view; same authenticated gateway. |
| assistant_period / --assistant-binding | read_assistant_period(end_date,days) | Bound source domains/full packet/frame | Yesterday or 7/30 | Exclusive of legacy/weekly tools. Requests and startup profile flags cannot override the binding. |

MCP loopback `/mcp` is stateless Streamable HTTP JSON initialize/ping/notifications/ tools/list/call,
protocol 2025-06-18. First initialize may omit header; subsequent POST requires MCP-Protocol-Version.
GET/DELETE 405, no batches/SSE/session store. Request body cap 8 KiB. One read at a time, overlap 429
evidence_busy. The serialized UTF-8 HTTP response body is limited to 2 MiB by default, including
legacy and weekly results and tool errors. Only a successful bound `read_assistant_period` call
allows up to 7 MiB. Its packet stays within 2 MiB and its digest within 64 KiB. The complete payload
appears once in `structuredContent` and once as JSON in `content[0].text`. Compact JSON already escapes
control characters and preserves UTF-8, so quoting it for text adds at most one byte per byte of
payload. Three times the packet and digest budgets leaves room for the frame, version, JSON-RPC
wrapper and request id. The final check measures the actual body and rejects overflow in full.
Host localhost/127.0.0.1. Origin absent for server
clients or exact configured allowlist. No access/content logs/forwarded trust; no-store responses.

Both Owner kinds require HEALTHCHECK_MCP_GATEWAY_TOKEN, at least 32 non-whitespace ASCII characters,
checked before protocol/discovery/read. Internal bearer is not a ChatGPT API key. Existing OAuth gateway
must authenticate only Owner, validate issuer/signature/resource-audience/expiry/health.evidence:read
every request, publish OAuth metadata/challenges, support authorization-code/PKCE, replace external
Authorization with internal bearer, forward only MCP/required metadata and permit revocation without
content logging. Loopback/tunnel/profile label does not replace authorization. Facade supplies no OAuth
issuer/gateway/tunnel/live connection.
[Connection procedure](OWNER_OPERATIONS.md#assistant-period-mcp-setup) owns setup.

<a id="weekly-digest"></a>

Weekly adapter fixes exact source/view config, compact, seven dates ending explicit Sunday; no
Context/previous-period comparison. It includes Weight latest saved daily median/date or unavailable, no
new weekly rate. Envelope retains intended Sunday 20:00 Europe/Moscow target, actual as-of,
unfinished-Sunday/late-read flags, unknown collection freshness and digest_hash. Schedule is external,
not embedded automation. Delayed reads may include later acquisitions, not time travel. Steps report
observed dates/latest usable value, not total/mean; Sleep uses eligible durations without new mean. New
reads require new revision; retries render the same frozen packet without reading/recalculating.
Ordinary Overview has no preview trigger. Implemented adapters do not prove authenticated ChatGPT
connectivity. Monthly/annual delivery is future scope; report revisions/renderers/delivery attempts must
remain distinct, with no silent recomputation on failed send.
