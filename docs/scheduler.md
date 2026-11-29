# Durable scheduler (opt-in)

`app/scheduler.py` is the foundation for running more than one job safely. It is **off by default**. With it off, the supervisor behaves exactly as before: one legacy actor at a time, guarded by `agent.ACTIVE`.

Phase 1 delivered the durable queue, policies, a dispatcher and the legacy actor's exclusive PC lease. Phase 2 hosts the dispatcher in the supervisor and runs planner, worker and reviewer jobs on it when `scheduler.multi_agent.enabled` is also set. See [parallel runs](multi-agent.md).

## Enabling

Add an optional `scheduler` object to `data/config.json`. It is not part of `DEFAULT_SETTINGS`, so existing configurations and `config.example.json` stay as they are. Leaving it out, or setting `"enabled": false`, disables the scheduler.

```json
"scheduler": {
  "enabled": true,
  "max_parallel_jobs": 2,
  "lease_seconds": 120,
  "heartbeat_seconds": 30,
  "max_attempts": 5,
  "backoff_base_seconds": 5,
  "backoff_max_seconds": 900,
  "provider_cooldown_max_seconds": 3600,
  "max_idle_poll_seconds": 30,
  "resource_guard": {"min_free_memory_mb": 1024, "min_free_disk_mb": 2048, "max_cpu_percent": 95},
  "providers": {"lmstudio": {"max_concurrency": 1, "allowed": true}}
}
```

An optional `multi_agent` object enables parallel runs; see [parallel runs](multi-agent.md) for its keys. Unknown keys are rejected. Credential or account fields (`api_key`, `keys`, `accounts`, `token`, and similar) are also rejected. The scheduler never holds credentials. The configured `provider` is added automatically with `max_concurrency: 1`. `heartbeat_seconds` must be at most half of `lease_seconds`.

When enabled, the supervisor uses `data/State/scheduler.sqlite3`, an SQLite database in WAL mode with `synchronous=FULL`.

## Model

| Concept | Behavior |
| --- | --- |
| Job ID | Explicit (`[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}`) or a generated UUID. |
| Idempotency | `idempotency_key` is required and unique. Resubmitting the same request returns the original ID. A different payload, dependency set, claim set, workspace or provider under the same key raises `IdempotencyConflict`. The deadline and priority are not part of the request identity: the first submission's values apply. |
| Dependencies | Dependencies must already exist or be in the same `submit_many` batch. Cycles, including self-dependencies, raise `DependencyCycle` with the cycle path, and nothing in the batch is inserted. |
| States | `queued → running → succeeded / failed / cancelled / expired`. A running job can return to `queued` for a retry. A queued job can become `cancelled`, `expired` or `blocked` (a dependency did not succeed). Terminal states are final, which a database trigger enforces. |
| Priority | Highest priority first (−1000…1000), then oldest, then ID. |
| Deadline | Required and absolute; at most 30 days ahead. A database trigger makes it **immutable**, along with the payload, claims and identity. If work needs more time, `supersede()` creates a successor job atomically. |
| Claims/leases | `claim()` reconciles state, then leases the best eligible job in one `BEGIN IMMEDIATE` transaction. The lease is a random token with an expiry. `heartbeat()` extends it. `complete()`, `fail()` and `ack_cancel()` require the token, and a stale holder gets `LeaseLost`. |
| Attempts | Each claim inserts a durable row in `attempts` with worker, timestamps, outcome, error category and Retry-After. |
| Stale leases | An expired lease is requeued with backoff. If the retry ceiling has been reached, it becomes `failed`; if cancellation or the deadline was pending, it becomes `cancelled` or `expired`. Reconciliation runs at the start of every claim and cancel, and through `reconcile()`. A legacy lease whose owning supervisor PID verifiably no longer exists is revoked immediately. Otherwise the scheduler waits for the lease to expire. |
| Cancellation | A queued job is cancelled immediately and its dependents become `blocked`. For a running job, cancellation is a request: it is returned by `heartbeat()`, and the holder acknowledges with `ack_cancel()`. If the holder never acknowledges, the job finishes as `cancelled` when its lease expires. Claims stay held until then. |
| Deadline reached while running | The holder is asked to stop. Its claims stay held until it acknowledges or the lease expires. A late `complete()` records the result but the job ends as `expired`, not `succeeded`. |

## Failures, retries and providers

`classify_failure(status, message, headers)` and `classify_exception(error)` sort failures into categories. They make no network calls.

| Category | Examples | Job | Provider |
| --- | --- | --- | --- |
| `transient` | 5xx, 408, 425, timeouts, connection errors, unknown errors | Retry with backoff | After 3 consecutive failures: cooldown, limit −1 |
| `rate_limited` | 429, "rate limit", "too many requests" | Retry no earlier than Retry-After or the provider cooldown | Persistent cooldown (at least Retry-After), limit halved |
| `auth` | 401, 403, "invalid api key" | Requeued; it waits | **Blocked** until a person calls `clear_provider_block()` |
| `credit` | 402, `insufficient_quota` (including on a 429), "credit balance" | Requeued; it waits | **Blocked** until cleared |
| `permanent` | Other 4xx, context-length errors, `ValueError`/`TypeError` from executor code | `failed` | No change |

- Retry-After accepts delta-seconds, an HTTP date, `retry-after-ms`, or a "try again in N s" hint in the message. It is capped at 6 hours.
- Backoff is exponential with equal jitter. It is never zero and never exceeds `backoff_max_seconds`.
- Every attempt counts toward `max_attempts`. A retry that would land after the deadline makes the job `expired` instead.
- A job's provider concurrency starts at 1, rises by one after `limit` consecutive successes, and never exceeds the configured `max_concurrency` (at most 8). This is AIMD: additive increase, multiplicative decrease.
- The limit, cooldown and block are stored in the `providers` table and survive restarts.
- Only configured, `allowed` providers can be used. Removing a provider from the configuration disallows it.
- There is one identity per provider name. The scheduler never rotates keys or accounts to get around a limit or a refusal.

## Resource policy

Each job's claims are derived by `effective_claims(workspace, resources, capabilities)`:

1. **No workspace** means the job is unconfined. It gets the global exclusive claim `*` and runs alone. The legacy actor is in this category because it runs arbitrary shell commands.
2. **A workspace** is an absolute path that is not a drive root. The job gets an exclusive `path:` claim on it. Path claims are hierarchical: a claim on a parent conflicts with claims on its children.
3. **Capabilities** add claims for shared state:
   - `desktop` → `pc:input`
   - `web`/`browser` → `pc:input` and `app:browser-profile`
   - `blender` (the interactive bridge) → `pc:input` and `app:blender-bridge`
   - `extra` (MCP servers with unknown authority) → `*`
   - `media` and `core` add nothing.
4. **Explicit resources** are added as listed. `repository_write(path)` is an exclusive claim; use it for git, build or file writes in a shared repository. `path_read(path)` is shared, so several readers can run together. Other keys use the `name:value` form, for example `gpu:0`, and conflict only on an exact match.

Two claims conflict when their keys overlap and either one is exclusive. If the highest-priority waiting job needs `*` and is blocked only by conflicts, lower-priority work is not admitted (drain), so an unconfined job cannot be starved.

The same applies when such a job could start now but belongs to another worker. A dispatcher that filters by kind stops at it rather than taking lower-priority work. Otherwise the dispatcher, which is woken as soon as a job finishes, could always beat the legacy actor, which polls for its own job every 2 seconds. A worker that names its own jobs (`job_ids`) is not held back this way. Queued legacy jobs left by an exited supervisor are cancelled when the supervisor starts (`cancel_queued`), and a failed `acquire()` cancels its own queued job.

**Confinement is a declaration, not a sandbox.** An executor must keep its writes inside its workspace and declared resources.

## Dispatcher and resource guard

`Dispatcher(store, {kind: executor})` runs claimable jobs on at most `max_parallel_jobs` threads.

- Each job gets a `JobContext` that heartbeats in the background.
- An executor calls `context.should_stop()` or `context.wait(seconds)`, and raises `JobCancelled` once it has stopped. It can raise `JobFailure(Failure(...))` to report a classified error.
- After a lost lease, the dispatcher writes nothing, so another holder's result is never overwritten.
- Between rounds it sleeps until the next timer: `seconds_until_next_event()` covers `not_before`, lease expiry, deadlines and provider cooldowns. A job completion wakes it immediately. The wait is bounded below (`min_idle_seconds`) and above (`max_idle_poll_seconds`), so there is no busy loop.
- `ResourceGuard` admits new work only above the memory/disk/CPU thresholds. If its probe fails, it denies admission (fail closed). While the guard denies, the dispatcher waits at least `guard_retry_seconds`.

## Legacy integration (the part that is live)

When the scheduler is enabled, `agent.worker()` calls `agent.acquire_pc_lease(task)` before the first actor pass:

- It submits a `legacy_actor` job (unconfined, with `desktop`/`web`/`blender` claims, priority 1000, `max_attempts=1`, deadline taken from `task.json`) and leases it.
- If another scheduler job holds the PC, it waits up to `2 × lease_seconds + 5` seconds; Stop ends the wait. With parallel runs enabled, the wait is `job_timeout_seconds + 2 × lease_seconds + 5`, because a waiting lease drains the dispatcher and each running job is bounded by its timeout. If the lease still isn't free, the task is marked `blocked` with a message naming the holder.
- A background heartbeat keeps the lease. After a lost lease (for example after sleep), the heartbeat re-acquires it. When a resume extends the task deadline, it supersedes the job atomically.
- The lease is released in the worker's `finally` block, before `ACTIVE` is cleared. The job's result records the final task status.

## Phase 2 integration

These are implemented in `supervision.py` and `agent.py`. See [parallel runs](multi-agent.md) for details.

- **Executor registration**: planner, worker, reviewer and finalize executors (`agent_plan`, `agent_execute`, `agent_review`, `agent_finalize`). They check stop signals before every model step and file write. Executors with shell or command access were deliberately not added, because a command cannot be confined to a workspace.
- **Failure reporting**: worker HTTP errors carry `response.status_code` and `headers`, so Retry-After and auth/credit blocks are classified exactly.
- **Supervisor hosting**: `agent.main()` starts one dispatcher thread with `ResourceGuard.from_config(cfg, disk_path=DATA_ROOT)` when both opt-ins are set. It shuts the dispatcher down on exit.
- **Per-job stop**: `Dispatcher.interrupt(job_id)` delivers a cancellation to a running job at once instead of on the next heartbeat.
- **Admin surface**: authenticated routes and the **Parallel runs** panel use `job_summaries`, `cancel`, `provider_statuses`, `state_counts` and `clear_provider_block`.
- **Retention**: terminal rows are kept indefinitely. Pruning old jobs, `job_deps` and `attempts` together is future work.

## Not done yet

- There is still one legacy desktop actor (`ACTIVE`). Parallel runs never overlap it, and their workers have no command or desktop tools.
- A lost lease cannot stop a legacy actor mid-action. The adapter re-acquires the lease and logs the loss. Parallel jobs never claim `pc:input`, so nothing can take over the PC in that window.
- Python threads cannot be killed safely. An executor that does not cooperate keeps running after cancellation or lease loss.
- Lease expiry uses wall-clock time, so a large system clock jump can make leases expire early or late.
- The resource guard samples the whole machine, not per-job usage.

## Phase 3 supervision

Parallel runs can now use an explicit bounded backlog, deterministic review receipts, optional bounded repair cycles, and provider-reported response metrics. Backlog dependencies admit work in windows so other runs can use slots; there is no invented replenishment. Skipped or deterministic jobs do not increase the provider concurrency limit. See [parallel runs](multi-agent.md) for configuration, supported APIs and limitations. Code execution, committing and publishing are not performed by worker jobs.
