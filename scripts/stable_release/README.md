# Stable release tooling v2

Run `release.py` with Python 3.12+ from either Windows PowerShell 5.1 or pwsh 7.
The selected release environments provide Alembic and Health-Check; the operator
CLI itself uses the standard library. There are no network calls in preparation.
Git ancestry uses the already fetched `origin/main`; refresh/validate that ref and
inspect exact CI evidence before preparing a candidate.

```powershell
python scripts/stable_release/release.py prepare <full-sha> --config <private-config.json> --ci-run-id <run-id/attempts/N> --manifest <new-candidate-directory/manifest.json>
python scripts/stable_release/release.py activate <new-candidate-directory/manifest.json>
```

Preparation never switches services, edits consumers, creates a backup or migrates.
Use `--strict` to require the strict route. There is no force-code-only option.
Keep the candidate directory private: the manifest includes consumer text and local
paths. Use one new directory per attempt; existing manifests/attempts are refused.
Prepare creates the manifest's directory if its parent exists; a missing parent
refuses with `manifest_parent_missing`, existing `manifest.json` or `preflight.json`
with `candidate_dir_not_fresh`, and creation/write failures with `candidate_dir_unwritable`.
The tool does not install checkouts
or dependencies. Do not use an Owner profile for development/testing.

## Inputs

Copy `config.example.json` to an external private directory and replace every
placeholder. Paths must be absolute and canonical. Both old and new release trees
must be clean, detached at their exact SHA, with installed `.venv` environments.
The candidate directory is `releases_root/stable-code-<sha8>`. Keep the versioned
tooling location available: the new pointer's `ui_start_script` references its
`StartStable.ps1`. No per-release PowerShell or Python generator is needed.

Optionally set `autostart_dry_run_script` to the absolute path of the installed
local logon wrapper. Remove this example key to skip the check; both preparation
and successful activation record `SKIP` when it is absent. `powershell_executable`
selects the PowerShell executable (default: `powershell.exe` on Windows, `pwsh`
elsewhere). The wrapper must accept `-OpsRoot`, `-DryRun` and the integer array
`-DryRunOccupiedPorts 8120,8787`, and honor dry-run without starting services or
writing files. Execution policy is enforced; no policy override is supplied.

For this check, `active_pointer` must be at
`<OpsRoot>/maintenance/active-code.private.json`. Before publishing the manifest,
preparation creates a temporary OpsRoot containing the proposed pointer and the
configured weekly recipe at its relative Ops path. Legacy recipes use the proposed
rewritten text; pointer-reading recipes use their current text. Binding and code
references retain their actual, already validated paths. The temporary tree is
removed after success, failure or timeout; the live pointer and consumers stay
untouched. Nonzero exit, `FAIL` in either output stream, launch failure, timeout or
the wrapper's busy-mutex skip refuses preparation with `autostart_dry_run_failed`.
`preflight.json` beside the requested manifest records the result and captured
stdout/stderr even when no manifest is published. The successful manifest also
includes the result, and pins the wrapper's hash for activation preflight. Use a
fresh candidate directory after a refusal.

`migrate_timeout_seconds` defaults to **1800 seconds** and accepts numeric values
from **60 through 7200**, inclusive; other values refuse with
`invalid_migrate_timeout`. The manifest records this budget. Only the migrate child
uses it; short commands and read-only revision probes retain their 120 s limit.

After successful activation releases its locks, the same dry-run checks the live
OpsRoot. A failure records `WARN` with `autostart_dry_run_failed` and captured
output in `activation.json` and prints a warning; deployment remains `PASS` and
this check does not trigger rollback. Releasing the shared autostart mutex first
lets the wrapper validate rather than skip. `PASS` establishes the wrapper's
pointer/binding checks with both service ports treated as occupied; it does not
prove a future reboot, Scheduler execution or service launch. Inspect warnings
before relying on the next logon. Dry-run output is private receipt material;
the environment gateway token is redacted from both streams.

`ci_receipt` is a local, operator-supplied normalization of inspected exact-candidate
CI results, not a tool-issued attestation. Do not synthesize green status without
inspecting the run. All four jobs must belong to that SHA and run attempt:

```json
{
  "status": "PASS",
  "sha": "<40-character-lowercase-target-sha>",
  "run_id": "<run-id/attempts/N>",
  "jobs": {"quality": "success", "test": "success", "windows-smoke": "success", "checks": "success"}
}
```

For a code-only switch whose installed-to-target diff touches root `pyproject.toml`
or `uv.lock`, add `dependency_review` to that same target-bound CI receipt:

```json
{
  "installed_sha": "<full currently installed SHA>",
  "reason": "<one line explaining runtime and rollback compatibility>",
  "audit_url": "https://github.com/LTstripes/Health-Check/actions/runs/<audit-run-id>"
}
```

The example shows the value of `dependency_review`. Inspect the successful
Dependency audit for the dependency inputs being shipped. The offline CLI records
the operator's assessment and run link in the manifest and checks them again
during activation. A run link alone does not prove the audit passed. Existing
receipts remain valid for other code-only changes and the strict route.

`recovery_receipt` is the existing verified weekly recovery-point record, normalized
to the following fields if its original wrapper uses other names. The tool trusts
the prior verification receipt and checks archive accessibility, profile/schema,
timestamp and declared SHA-256; it does not reread/hash the full archive:

```json
{
  "status": "PASS", "verified": true,
  "profile": "<canonical-profile-path>",
  "path": "<existing-verified-backup-path>",
  "utc": "<backup-snapshot-time-in-UTC>",
  "sha256": "<64-character-lowercase-archive-sha256>",
  "schema": "<installed-revision>"
}
```

Code-only permits an age up to **8 days**, inclusive. Future timestamps fail.
Strict requires a recovery point no older than **24 hours**, additionally bound by
`candidate_sha`, and a `rehearsal_receipt` no older than 24 hours:

```json
{
  "status": "PASS", "candidate_sha": "<target-sha>",
  "profile": "<original-profile-path>",
  "from_schema": "<installed-revision>", "to_schema": "<target-head>",
  "recovery_sha256": "<same-backup-sha256>", "utc": "<UTC-rehearsal-time>",
  "migrate_seconds": 117.0
}
```

Rehearsal PASS represents the separately completed supported backup/restore,
clone migration, integrity, foreign-key and applicable UAT gates; this tool does
not perform a rehearsal or infer it from a schema number. The 24-hour strict
freshness bound is the v1 implementation's conservative definition of "fresh".
Strict preparation requires a finite numeric `migrate_seconds` greater than zero
(`rehearsal_duration_missing` otherwise), and no greater than **50%** of the migrate
budget (`rehearsal_duration_exceeds_budget` otherwise). This leaves headroom for
activation. Code-only preparation does not require a rehearsal duration.

`old_ui_binding` and its receipt must identify the **currently loaded run**, using
the actual binding in that process's command line. Autostart creates a fresh run
binding; the pointer's `ui_binding` remains its reusable template and is not proof
of the current PID/run. If `old_ui_binding` is omitted, it defaults to the pointer
template, which only works when that template is the actual loaded binding.
Rollback restores the original pointer template and records its fresh actual run
binding in the activation receipt; use that observation for a later preparation.
The new UI binding
uses the existing binding fields plus `schema` and `runner_version: 1`:

```json
{
  "code": "<candidate-checkout>", "sha": "<target-sha>",
  "profile": "<same-profile>", "schema": "<target-head>", "port": 8120,
  "head_file": "<candidate-checkout>/.git/HEAD",
  "runner_version": 1, "run_id": "<unique-run-id>",
  "receipt": "<unique-run-id>.json", "stop_file": "<unique-run-id>.stop"
}
```

Receipt/stop names must be local filenames. New receipt/stop files must not exist.
`mcp_binding` and `old_mcp_binding` are supported assistant operator bindings,
including their exact code/runtime/database identities and schema heads. Preparation
validates those identities with each release's interpreter, without opening the
profile for writes. Existing helpers for enrolling a binding remain unchanged.

Seven consumers are required by role. Default `mode: "legacy-rewrite"` preserves
compatibility. After the one-time migration, set each migrated nonpointer entry
to `"mode": "pointer-reading"` and remove its `replacements`. Such entries are
excluded from manifest text snapshots, drift checks, writes and rollback. The
active-pointer role must remain legacy-rewrite: it is always published structurally.
Unknown modes or replacements on skipped entries fail closed. In legacy mode,
code path (including JSON-escaped paths),
SHA and changed schema are rewritten in memory; the pointer is updated structurally.
Per-consumer `replacements` cover old ops-folder names, old rollback-directory
references and the weekly binding filename when needed. Put literal escaped text
in replacements for JSON consumers. The prepared weekly recipe must select the
new MCP binding; the binding is checked structurally, including code identity and
schema heads. Review the manifest's exact before/after texts before activation.

## Activation and failures

The tool rechecks all preparation evidence, hashes, installed pointer and revision
under the autostart mutex (`Local\HealthCheckAutostart`) and the profile's existing
external-runtime operation lock. Active refresh/backup/migration processes cause
refusal. It never changes Task Scheduler. Tests may select a different mutex via
`autostart_mutex` and override UI/MCP ports; real autostart uses the default mutex.

UI and MCP must both be identifiable by listener PID, creation time, executable,
exact binding argument and (UI) loaded-run receipt. Unavailable CIM/listener identity
fails closed. Legacy nonpointer files are written in place to retain ACLs.
Windows `ReplaceFileW` publishes the validated pointer atomically and preserves
its ACL and original file in `active-code.previous.json`.

Code-only never invokes migrate. On failure after stopping, the tool stops candidate
processes, restores the pointer and rewritten legacy consumers, restarts both old services using a fresh
UI run binding, and verifies both. The previous pointer bytes are restored exactly;
the fresh rollback UI binding is recorded in `activation.json`. Strict invokes the
supported CLI migrate; once migration is attempted, even a partial failure leaves
services stopped with diagnostics for the Owner. No DB restore/downgrade runs.
Before a migration attempt, strict failures use the same safe code rollback.

A migrate child that exceeds its budget is terminated, given 10 s to exit, then
killed if necessary, with a further bounded 10 s wait. After nonzero exit or timeout,
the new release's existing read-only revision probe observes the database.
`activation.json` records `migrate_outcome` with `status`, elapsed child/stop
`seconds`, `returncode` (or null), `observed_revision` (or null), and `target_head`.
Status is `completed` for a zero exit within budget, `failed_not_at_target` for a
failed child with another revision, `timeout_not_at_target` for timeout with another
revision, `exited_or_timed_out_at_target` for either failure at target, or `unknown`
when the revision probe fails. Successful migration leaves `observed_revision` null;
the existing later smoke check verifies revision. Subprocess output bodies are
discarded and never enter this receipt.

Only `completed` continues activation. Every other outcome leaves services stopped
and the pointer unchanged, refusing with
`migration_attempted_services_stopped_owner_recovery_required`. A target revision
alone does not prove complete migration. For `exited_or_timed_out_at_target`,
`recovery_hint` is `revision_at_target_verify_integrity_then_roll_forward`: the Owner
must verify integrity and applicable migration/UAT evidence before a separately
authorized manual roll-forward. Otherwise it is
`restore_recovery_point_or_rerun_migrate`: the Owner must assess the stopped profile
and recovery point before a separately authorized restore or migration rerun.
These are diagnostic hints; this tool automates neither recovery route.

Smoke uses a 2 s timeout for `/healthz` and MCP initialize. The known page
defaults to `/labs`, with `known_page_timeout_seconds` defaulting to 20 s.
Known-page redirects fail without being followed. The overall deadline retry
loop remains; failures report bounded step codes: `ui_health_unavailable`,
`known_page_unavailable`, `known_page_redirect`, `known_page_timeout`, or
`mcp_unavailable`, without response bodies. Identity/revision checks retain
their specific refusal codes.

Smoke checks verify UI `/healthz` (new SHA and run ID), one configured page, actual
MCP process/binding plus authenticated MCP initialize, and the database revision.
The gateway token comes exclusively from `HEALTHCHECK_MCP_GATEWAY_TOKEN`. HTTP
bodies, authorization headers and other subprocess output are never written to receipts
or logs. Only the optional autostart dry-run captures output as described above.
MCP smoke records only stage status and elapsed seconds. Launches are
hidden on Windows with stdout/stderr discarded. No credential is a config field.

`activation-started.json` prevents automatic retries after a crash; `activation.json`
records PASS/FAIL, stages, durations and bounded diagnostic codes. A lock refusal
happens before an attempt starts and does not overwrite another attempt's receipt.
Power loss/process termination cannot guarantee in-process rollback; preserve all
evidence and reconcile the pointer/services before any manually authorized retry.
This tool does not disable scheduled writers: after a strict failure, the Owner
must keep automation stopped while diagnosing/recovering the profile.

## Stable pointer entry points

Install `consumers.py`, `release.py` and `probe.py` together at a stable Ops path.
Use a separately installed Python 3.12+ as bootstrap, not a release-specific venv.
Copy `consumers.example.json` to a private config and select explicit paths:

```powershell
& $BootstrapPython -I -B D:\HealthCheck\ops\stable-release\consumers.py resolve-active --config D:\HealthCheck\ops\stable-release\consumers.private.json
& $BootstrapPython -I -B D:\HealthCheck\ops\stable-release\consumers.py run-owner-refresh --config D:\HealthCheck\ops\stable-release\consumers.private.json
& $BootstrapPython -I -B D:\HealthCheck\ops\stable-release\consumers.py run-weekly-backup --config D:\HealthCheck\ops\stable-release\consumers.private.json
```

Each command reads the pointer once. Canonical checkout and venv paths must be
inside `releases_root`; UI/MCP bindings intentionally live outside it in Ops.
Resolution validates the full SHA against Git HEAD, existing venv, configured
profile, UI code/SHA/profile/schema/port/head, and MCP code/runtime/database/schema
identities with that release's interpreter. No profile is created or migrated.
The pointer now includes `mcp_binding`; preparation writes it into both pointer
and manifest, and checks any existing old pointer value against `old_mcp_binding`.
Initial legacy pointers may omit it until their one-time enrollment.

Resolution failure always prints `active_pointer_invalid` and exits **2**, without
starting work or selecting a fallback. `--check-only` prints the resolved snapshot
without refresh/backup. Later launch/output failures print `active_work_failed`
and exit **3**; ordinary child exit codes are preserved. Output is checked for the
environment gateway token before either stream or a refresh log is written.
JSON is BOM-tolerant on read and UTF-8 without BOM on publication; rollback retains
the exact original bytes, including any historical BOM.

Refresh preserves the seven-day window, Google Steps catch-up, eight streams,
optional `google-hr.enabled` toggle, profile logs and the CLI's operation lock.
Weekly preserves the nonblocking `Global\HONORHealthDataOnlyBackup` mutex, waits
for its exact child without a timeout and passes `--no-restore-rehearsal`.
Its one-time migrated local backup reads `HEALTHCHECK_RELEASE_CODE`,
`HEALTHCHECK_RELEASE_SHA`, and `HEALTHCHECK_DATA_DIR` from the pinned parent snapshot;
it never rereads the pointer. No archive, retention or backup semantics change.

Scheduled tasks execute the stable bootstrap/entry/config with an explicit stable
Ops WorkingDirectory. The child WorkingDirectory is the resolved release checkout.
See [the exact one-time migration and rollback plan](../../docs/OWNER_OPERATIONS.md#stable-pointer-migration).
Do not change local files or Task Scheduler as part of code implementation.
