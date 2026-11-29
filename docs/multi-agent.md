# Parallel runs (2.0 preview, opt-in)

`app/supervision.py` runs role-aware workers on the [durable scheduler](scheduler.md). It is **off by default**. With it off, nothing in this document applies, and tasks behave as before: one desktop actor at a time.

A *parallel run* is one objective handled by separate scheduler jobs:

| Role | What it does | Tools | Provider slot |
| --- | --- | --- | --- |
| planner | One model call that proposes subtasks as JSON. Skipped in `direct` mode. | none | yes |
| worker | Bounded model/tool loop for one subtask. | `list_files`, `read_file`, `write_file`, `finish` | yes |
| reviewer | Separate context; checks the worker's actual files and records a verdict. | `list_files`, `read_file`, `submit_review` | yes |
| repair | Repairs an unaccepted subtask with bounded cycles and file access only. | Worker file tools | yes (unless skipped) |
| finalize | Writes `final/report.md` and `report.json`. No model. | none | no |

Workers **cannot** run commands or use the desktop, browser, web, Blender, network or extra MCP servers. Work that needs those belongs in a normal task, which keeps exclusive control of the PC.

## Enabling

Both opt-ins are required in `data/config.json`, followed by a restart:

```json
"scheduler": {
  "enabled": true,
  "max_parallel_jobs": 2,
  "providers": {"lmstudio": {"max_concurrency": 1}},
  "multi_agent": {
    "enabled": true,
    "max_subtasks": 6,
    "max_steps": 24,
    "job_timeout_seconds": 1800,
    "review": true,
    "max_active_runs": 4
  }
}
```

| Setting | Range | Meaning |
| --- | --- | --- |
| `max_subtasks` | 1–12 | Largest plan accepted. A bigger plan is rejected, not truncated. |
| `max_steps` | 4–200 | Model steps per worker or reviewer attempt. |
| `job_timeout_seconds` | 60–86400 | Wall-clock limit per job attempt. The run deadline also applies. |
| `review` | bool | Default for the form's review checkbox. |
| `max_active_runs` | 1–32 | Runs that may be starting, queued or running at once. |

Unknown or credential-like keys are rejected. When the configuration is invalid, the app still starts and the **Parallel runs** panel shows nothing; `GET /api/supervisor` reports the error.

With a single local model, `max_concurrency: 1` is the safe ceiling. Then model-driven jobs take turns, and runs still gain dependency ordering, isolation and independent review. Raise the ceiling only if the server really serves concurrent requests. The scheduler starts each provider at one request and adds one after a run of successes, up to the ceiling. Rate limits halve it.

## Workspace policies

Each job gets a private folder under `data/Supervisor/Runs/<run>/workers/<job>`. The policy decides what else it may touch:

| Policy | Target folder | Claims |
| --- | --- | --- |
| `isolated` | none | Private folder only. |
| `read_only` | read by every job; never written | Shared read claim, so readers run in parallel. |
| `exclusive_write` | written only by subtasks marked `writes_target` | Exclusive claim for writers, so only one job writes at a time. Readers are shared but never overlap a writer. |

The target must be an existing absolute folder. It cannot be a drive root, and it cannot be inside or contain the agent installation, its `data` folder or Windows. Workers can never write `.git` metadata. Before a worker overwrites a target file, it is copied to that worker's `Backups` folder.

**File authority comes from the lease, not the plan.** A job may write only under paths its scheduler lease holds exclusively, and read only paths it holds. These are its private folder, the target according to the policy, and the folders of subtasks it depends on, read-only. Relative paths resolve inside the private folder. Symbolic links are resolved before the check.

## Scope of model-suggested subtasks

The plan is untrusted model output. It is validated before anything is scheduled:

- Fields that would grant authority, such as `tools`, `path`, `provider`, `deadline`, `priority`, `command` or `policy`, reject the whole plan. So do `writes_target` outside `exclusive_write` and more than `max_subtasks` subtasks. Scope violations get no correction round.
- Structural problems get one correction request. These include invalid JSON, a missing `instructions`, unknown dependencies and cycles.
- Subtasks whose instructions are identical after whitespace and case normalization, with the same write mode, are merged (deduplication). Their dependencies are combined.
- Every worker and reviewer prompt starts with the user's original objective as the authoritative scope. The subtask is labelled as a model-generated part of it.

## Scheduling and lifecycle

- **Dependencies.** Workers depend on the planner and on the subtasks named in `depends_on`. Reviewers depend on their worker, and finalize depends on everything. A failed, cancelled or expired job blocks its dependents.
- **Deduplication.** Submitting an objective identical to an active run returns that run. The comparison covers whitespace-normalized text, target, policy, mode and review. Job IDs and idempotency keys are deterministic (`<run>.plan`, `<run>.t01`, `<run>.t01.review`, `<run>.final`). The plan is saved to `plan.json` before its jobs are submitted. A retried planner replays the saved plan, so it never asks the model again or creates duplicates.
- **Stop.** **Stop** on one job, or **Cancel run**, records the cancellation durably and delivers it straight to the running job. It does not wait for a heartbeat. An in-flight model request is aborted by closing its socket. The job keeps its claims and provider slot until the request has ended, so a stop cannot be used to exceed the provider ceiling.
- **Timeout.** A job that exceeds `job_timeout_seconds` fails with "Job exceeded its time limit". Partial files stay in its folder. Reaching the run deadline ends jobs as `expired`.
- **Retries.** Transient, rate-limit and lease-loss failures retry with backoff, up to `max_attempts`, using the Phase 1 rules. Authentication and credit failures block the provider until you press **Clear block** in the panel. Workers send no API keys and hold no credentials. Each attempt is recorded, and `owner.json` in the job folder names the job, attempt and supervisor that own it.
- **Restart.** On startup, a job whose owning supervisor process no longer exists is requeued immediately. Other jobs wait for their lease to expire. Shutting down the app interrupts running jobs and requeues them; it never marks them as cancelled by the user.

## Exclusive desktop control

`agent.ACTIVE` remains the single desktop actor. The legacy stop, pause and steer signals (`STOP`, `WAKE`, `STEER`, `PROC`) are process globals tied to it. Scoping them per task would change every control path, so it is deliberately not done here. Parallel runs do not use those globals: each job has its own scheduler context, stop signal and workspace.

When the scheduler is enabled, a desktop task holds the global lease, so no parallel job runs beside it.

- While a desktop task waits for that lease, the dispatcher admits no new jobs. This is the drain rule, extended in phase 2 so that a dispatcher woken first cannot jump ahead of a lease the desktop task is about to take.
- The desktop task waits up to `job_timeout_seconds + 2 × lease_seconds + 5` seconds, which covers the longest running job.
- Queued desktop leases left behind by an exited supervisor are cancelled at startup.
- The model connection cannot be changed while a parallel run is active.

## Interface and API

The **Parallel runs** panel appears only when parallel runs are enabled. It starts runs, and it shows dispatcher health, admission pauses from the resource guard, whether a desktop task holds the PC, and each provider's limit, cooldown and block. For each job it shows its state, attempts and errors, and a Stop button.

All routes are loopback-only. POST routes require the page token.

| Route | Purpose |
| --- | --- |
| `GET /api/supervisor` | `{enabled, health, providers, runs}`, or `{enabled: false, error}` |
| `GET /api/supervisor/run/<id>` | One run with its plan and report data |
| `POST /api/supervisor/start` | `{objective, target?, policy, mode, review, hours}` |
| `POST /api/supervisor/cancel` | `{run_id}` or `{job_id}` (parallel-run jobs only) |
| `POST /api/supervisor/clear-provider` | `{provider}`; a deliberate human action |

## Limits

- **Tool restrictions are enforced; the OS is not sandboxed.** Workers only have the file tools above, and every path is checked against the lease. No worker tool starts a process or touches the screen, so these checks are the enforcement. There is no OS-level sandbox behind them.
- Reviewers use the same model as workers. They are independent in context and permissions, not in model.
- Workers cannot run tests or builds. Use a normal task for work that needs execution evidence.
- The model client connects to `api_base` directly and ignores proxy environment variables. It sends non-streaming requests. A stop takes effect within one socket operation. A provider may keep generating briefly after the client disconnects.
- Retention follows the scheduler: run folders and job rows are kept until you delete them.

## Phase 3: bounded backlog, repair and verification

The new settings live inside the existing scheduler.multi_agent object (restart after editing):

| Setting | Default | Allowed | Purpose |
| --- | ---: | --- | --- |
| max_repair_cycles | 0 | 0–3 | Number of worker repair / fresh review rounds when review fails. |
| max_backlog_items | 24 | 1–100 | Maximum explicit user-authored backlog entries. |
| backlog_window | 2 | 1–8 | Bounded groups of backlog work; other runs can obtain slots between groups. |

Repairs are optional and fixed per run. Jobs that do not need a repair or a second review skip the model and do not raise the provider's adaptive concurrency limit. Each fresh review rechecks file hashes before and after reviewing; the deterministic receipt records its subject job, actual SHA-256 hashes, verdict and digest. Finalization rechecks the accepted receipt against current files. Changed or missing outputs are rejected, including when review is disabled. In an unreviewed exclusive-write run, an explicitly authorized later writer may supersede an earlier shared target-file record; the final reported hash must still match. Reviewed receipts are never silently superseded. More than 50 artifacts in one effective subtask is a verification error; split larger work. A model verdict and a file hash are not substitutes for a real build or execution test.

The authenticated local POST /api/supervisor/start route additionally accepts mode "backlog" and a nonempty backlog list. The list may contain instruction strings or objects with id, instructions, optional title, depends_on and writes_target. The policy and plan validator enforce the same authority rules. Example request body:

    {"objective":"Review these modules","mode":"backlog","policy":"isolated","review":true,"hours":2,
     "backlog":[{"id":"a","instructions":"Write a review checklist"},
                {"id":"b","instructions":"Write a follow-up report","depends_on":["a"]}]}

The backlog is persisted and all jobs are dependency-ordered; it replenishes eligible work from that explicit list only. It does not invent more work after the finite backlog is exhausted. The current browser form creates plan/direct runs; explicit backlog submission uses the authenticated API.

The dashboard and final reports show accepted/rejected results, repair counts, stale reviews, deduplicated items/submissions, requests and provider-reported tokens. Missing token fields remain unknown; totals with incomplete field coverage are labelled partial. Failed provider requests may not return usage, so these are recorded response totals, not a billing statement.

The cancellation transport now checks for stop while receiving headers and response data on Windows, while retaining the configured idle timeout. Connect/send and DNS resolution may still be bounded by network behavior rather than the short read-poll interval. A remote server can continue generation after the client disconnects.

No automatic command execution, arbitrary Git integration, or publishing is performed by parallel workers. A human or separately authorized normal task can stage reviewed files in a disposable Git worktree, inspect the diff, run the applicable tests, then explicitly approve integration. Do not treat a review receipt as authorization to run generated code.
