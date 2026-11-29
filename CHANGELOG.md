# Changelog

## 2.0.0-rc.1 — 2026-11-28 (release candidate)

- Add an opt-in durable scheduler foundation (`app/scheduler.py`). It is an SQLite registry with idempotency keys, a validated dependency graph, priority, atomic leases with heartbeats, stale-lease recovery, durable attempt records, cooperative cancellation, and database-enforced immutable deadlines.
- Classify failures as transient, rate-limited, authentication, credit or permanent. Honor Retry-After, back off exponentially with jitter, and apply retry ceilings. Store provider cooldowns and blocks persistently, and adapt each provider's concurrency within its configured ceiling. Credential and account-pool settings are rejected.
- Add resource-claim policy. Shared PC input, the browser profile and the live Blender bridge are always exclusive. Unconfined jobs run alone. Repository and file write conflicts are hierarchical. A bounded dispatcher uses a fail-closed resource guard and timer-driven waiting.
- When `scheduler.enabled` is true, the supervisor holds an exclusive PC lease for each legacy actor session. It is disabled by default, and the single-agent behavior is unchanged. Parallel model work is not wired in yet; see `docs/scheduler.md`.
- Add `tests/test_scheduler.py`.
- Phase 2: add opt-in parallel runs (`app/supervision.py`, `scheduler.multi_agent.enabled`).
  - Planner, worker, independent reviewer and finalize roles run as dependency-ordered scheduler jobs.
  - Workers have file tools only, never desktop, browser, web, Blender, command or extra-server access.
  - File authority is derived from each lease's granted claims under the `isolated`, `read_only` or `exclusive_write` workspace policy. Target folders cannot overlap the agent, its data or Windows. `.git` is never writable, and overwritten target files are backed up first.
  - Model plans that request tools, paths, providers, limits or other authority are rejected. Duplicate subtasks are merged, saved plans replay idempotently, and identical active runs are deduplicated.
  - Each job can be stopped on its own, immediately, and has its own timeout. In-flight model requests are aborted, and the provider slot is held until the request ends.
  - Restarted supervisors recover jobs whose owner exited.
- Add a working **Parallel runs** panel (start, health, provider status and blocks, per-run and per-job stop) and authenticated `/api/supervisor` routes.
- Keep exclusive desktop control. A waiting desktop lease now reserves the PC against kind-filtered dispatchers, which prevents starvation. Stale queued desktop leases are cleared at startup, and the desktop wait covers the longest parallel job. `ACTIVE` is unchanged.
- Add `tests/test_supervision.py` and interface checks for the panel.
- Phase 3: add explicit bounded backlogs, optional repair and fresh review rounds, deterministic artifact receipts with stale-output rejection, provider-reported usage with unknown-field handling, and progress/acceptance metrics in reports and the interface.
- Fix Windows cancellation of stalled HTTP headers and body reads without shortening valid slow model responses. Keep provider concurrency accounting from increasing on skipped model jobs.
- Add regression coverage for backlog fairness, outage recovery, repair limits, restart and cancellation, duplicate submissions, stale artifacts, and partial token reports.

## 1.0.3 — 2026-11-08

- Preserve final instructions when presenting a long task to the model; keep the complete brief available on disk.
- Require an exact model selection when a partial name matches multiple models, preventing unintended selection after a restart or connection change.
- Fix a Windows test cleanup race by waiting for the owned runner to close its logs before removing its temporary folder.
- Make the README more direct, with recovery behavior, setup and verification evidence upfront.
- Add three regression tests, bringing coverage to 193 Python tests and 23 interface checks.

## 1.0.2 — 2026-11-07

- Add a double-click launcher with Python discovery, per-user Python installation through WinGet when needed, dependency installation, validation, configuration, and a Desktop shortcut.
- Offer per-user LM Studio installation on first launch. Model choice and download remain inside LM Studio.
- Reuse healthy installations, preserve existing settings/tasks, serialize setup, and keep setup logs. Failed installs are not marked complete and never trigger an administrator fallback.
- Add guided model setup and editable server/model settings in the app. Save-and-check is authenticated, rejects invalid settings, and cannot change a running task's connection.
- Rewrite the README in a more direct personal voice and put ZIP extraction and the double-click launcher first.
- Add first-run and connection regressions; the suite now has 190 Python tests and 23 interface checks.

## 1.0.1 — 2026-11-07

- Distinguish clearly identified input files from required outputs and check directly requested output filenames individually.
- Require recorded successful execution covering the current outputs for numerical data tasks; a live audit caught incorrect totals previously accepted on a manual-verification claim.
- Add `run_python` for tracked Python jobs with literal paths and arguments, avoiding shell quoting failures.
- Preserve completed task status when Stop is requested; ignore corrupt task timestamps and reject non-text instructions before creating work.
- Show model connection problems on mobile, render readable checkpoints, add Open task folder, and support opening reported external outputs without allowing arbitrary external paths. Script outputs open their folder rather than execute.
- Update Pillow to 13.0.0, certifi to 2026.10.23, and OpenTelemetry API to 1.45.2 following the dependency audit. Add dependency-advisory checks to CI.
- Expand regression coverage to 181 Python tests and 20 interface checks. See [audit evidence and remaining limits](docs/audit-2026-11.md).

## Earlier 1.0.0 refinement

- Keep the newest pre-edit backups by their creation timestamps rather than inherited source modification times, including when edits share a timestamp.

## 1.0.0 — refined 2026-10-27

First standalone Windows source release for long tasks using tool-capable local models. Supports LM Studio and local OpenAI-compatible streaming backends, core file/job tools, web and desktop capability groups, media verification, and optional background or live Blender control.

- Retain the original objective, checkpoints, tool receipts, uncertain-action records, and task history across restarts.
- Validate configuration, preserve locked state in bounded pending snapshots, and rotate logs and file backups.
- Track independent jobs with command/input identity, cancellation, deadlines, bounded output, and owned Windows process trees. Inspect uncertain work instead of replaying it.
- Add streaming and execution timeouts, reject malformed tool calls, load optional integrations lazily, and enforce active tool groups.
- Separate provider recovery from actor failures, preserve pinned models and instance identifiers, and bound recovery and no-progress retries.
- Verify actual deliverables and current visual evidence before completion; recognize external-project output changes and verified system actions.
- Make the watchdog the normal launch path, detect conflicting ports, and validate installation without requiring Administrator privileges.
- Simplify the local interface, show real task paths, recover missing task selections, and add practical starter briefs and setup guidance.
- Build a reproducible source-only archive with exact inventory, content hashes, checksums, and privacy checks. Add Windows CI and focused regression coverage.

- Detach noninteractive helper input from the tool protocol; fix headless Blender completion hanging on the MCP input pipe.
- Harden browser transfers with monitored limits, cancellation, unique atomic output commits, hashes, and driver/scratch cleanup.
- Prevent late task responses from replacing a new selection or draft. Reject invalid time budgets without partial task changes.
- Honor pause during model discovery/verification and retain follow-ups received at completion or shutdown. Archive result recovery sidecars.
- Bound malformed model streams, map advertised reasoning settings for the chat API, protect shared runtime files, and keep logs bounded when rotation is locked.
- Verify a fresh Python 3.12 environment, real browser download/UI races, and repeated noisy job cleanup alongside Python 3.14 validation.
- Keep each task's first selected model across recovery unless explicitly overridden; honor disabled automatic LM Studio startup/reload settings.
- Support 50-hour work within the 72-hour task, shell-job, and frame-render limits; finish verified work before the budget expires.
- Resolve job input identity against its working directory, reject delayed launches after the deadline, and publish terminal results after owned-process and pipe cleanup.
- Preserve completed job receipts on Stop, reject cancellation races that could report success, and discard exited descendants during long runs.
- Refuse frame resume without matching scene/settings evidence and prevent camera fitting from overwriting an existing Blender project.
- Replace the interface and local guide with a simpler monochrome workspace and document model compatibility, recovery, and storage limits.
- Enforce total model-response deadlines across stalled headers and bodies, and release completed SSE connections before another request.
- Preserve external tool argument names during schema compaction, recover from oversized optional schemas, and archive large tool responses with explicit notices.
- Gate image inputs and visual review on the selected model's capabilities; preserve text-only file and DOM workflows.
- Keep drafts with their task, bound displayed conversation entries, and ship dependency-free interface regression tests.
- Bound persistent live Blender diagnostics, tolerate transient diagnostic locks, and reclaim only confirmed-dead browser scratch owned by the same task.
- Pin CI actions, run hosted Windows builds with reduced privileges, and attach verified source packages to passing workflow runs.
- Add a shared first-file walkthrough, direct setup links, clearer controls and troubleshooting, and a starter example that preserves drafts and remembers the chosen time limit.
- Replace the first-file onboarding with direct installation and usage documentation, practical project presets, and a concise technical overview. Presets leave the selected time limit unchanged.
- Build and test as a restricted Windows user in CI, with owned desktop and process wrappers, explicit output capture, and regressions for token permissions and hosted process cleanup. Keep the normal-user guard and host policy intact.

Local validation includes a live model write/read/follow-up, supervisor crash recovery, responsive interface checks, a deterministic Blender/render/resume/video pipeline, and a small model-driven Blender scene resumed through verified completion. This is experimental software; see [release status](RELEASE-STATUS.md) for tested scope and remaining limitations.
