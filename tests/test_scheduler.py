"""Durable scheduler: state machine, leases, recovery, providers, claims, adapter."""

import copy
import email.utils
import os
import random
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import common
import scheduler as s


class Clock:
    def __init__(self, start=1_800_000_000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class StoreCase(unittest.TestCase):
    config = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.clock = Clock()
        self.store = self.open()

    def open(self, **overrides):
        cfg = s.validate_scheduler_config({"enabled": True, **copy.deepcopy(self.config), **overrides})
        return s.JobStore(self.root / "scheduler.sqlite3", config=cfg, clock=self.clock, rng=random.Random(7))

    def ws(self, name):
        path = self.root / "ws" / name
        path.mkdir(parents=True, exist_ok=True)
        return str(path)

    def job(self, key, kind="work", payload=None, **options):
        options.setdefault("deadline", self.clock() + 3600)
        return self.store.submit(kind, payload or {}, idempotency_key=key, **options)


class StateMachine(StoreCase):
    def test_transition_table(self):
        s.check_transition(s.QUEUED, s.RUNNING)
        s.check_transition(s.RUNNING, s.QUEUED)
        for old, new in ((s.SUCCEEDED, s.QUEUED), (s.QUEUED, s.SUCCEEDED), (s.BLOCKED, s.RUNNING)):
            with self.subTest(old=old, new=new), self.assertRaises(s.InvalidTransition):
                s.check_transition(old, new)

    def test_database_enforces_immutable_deadline_and_final_states(self):
        job = self.job("a", workspace=self.ws("a"))
        # Autocommit: a failed statement must not leave a write transaction open.
        conn = sqlite3.connect(self.store.path, isolation_level=None)
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE jobs SET deadline=deadline+60 WHERE id=?", (job,))
            self.assertEqual(self.store.cancel(job), s.CANCELLED)
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE jobs SET state='queued' WHERE id=?", (job,))
        finally:
            conn.close()
        self.assertEqual(self.store.state(job), s.CANCELLED)

    def test_successful_lifecycle_records_durable_attempt(self):
        job = self.job("a", payload={"n": 1}, workspace=self.ws("a"))
        lease = self.store.claim("w1")
        self.assertEqual((lease.job_id, lease.attempt_no, lease.payload), (job, 1, {"n": 1}))
        self.assertEqual(self.store.state(job), s.RUNNING)
        self.clock.advance(10)
        beat = self.store.heartbeat(lease)
        self.assertTrue(beat.ok)
        self.assertFalse(beat.cancel_requested)
        self.assertEqual(self.store.complete(lease, {"out": "x"}), s.SUCCEEDED)
        record = self.store.get(job)
        self.assertEqual(record["result"], {"out": "x"})
        attempts = self.store.attempts(job)
        self.assertEqual([a["outcome"] for a in attempts], [s.SUCCEEDED])
        with self.assertRaises(s.LeaseLost):
            self.store.complete(lease, {})


class Idempotency(StoreCase):
    def test_replay_returns_original_job_even_after_restart(self):
        first = self.job("same", payload={"x": 1}, workspace=self.ws("a"))
        self.assertEqual(self.job("same", payload={"x": 1}, workspace=self.ws("a")), first)
        reopened = self.open()
        self.assertEqual(
            reopened.submit("work", {"x": 1}, idempotency_key="same",
                            deadline=self.clock() + 50, workspace=self.ws("a")),
            first,
        )
        self.assertEqual(len(self.store.list_jobs()), 1)

    def test_conflicting_reuse_is_rejected(self):
        self.job("same", payload={"x": 1}, job_id="explicit-1", workspace=self.ws("a"))
        with self.assertRaises(s.IdempotencyConflict):
            self.job("same", payload={"x": 2}, workspace=self.ws("a"))
        with self.assertRaises(s.IdempotencyConflict):
            self.job("other", payload={"x": 1}, job_id="explicit-1", workspace=self.ws("a"))

    def test_invalid_requests_create_nothing(self):
        for options in (
            {"deadline": self.clock() - 1},
            {"deadline": self.clock() + 40 * 86400},
            {"workspace": "relative/path"},
            {"workspace": str(Path(self.tmp.name).anchor)},
            {"capabilities": ["teleport"]},
            {"job_id": "bad id"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.job("bad", **options)
        self.assertEqual(self.store.list_jobs(), [])


class Dependencies(StoreCase):
    def test_cycles_and_unknown_dependencies_are_rejected_atomically(self):
        deadline = self.clock() + 100
        with self.assertRaises(s.DependencyCycle) as caught:
            self.store.submit_many([
                {"kind": "work", "idempotency_key": "a", "job_id": "a", "depends_on": ["b"], "deadline": deadline},
                {"kind": "work", "idempotency_key": "b", "job_id": "b", "depends_on": ["c"], "deadline": deadline},
                {"kind": "work", "idempotency_key": "c", "job_id": "c", "depends_on": ["a"], "deadline": deadline},
            ])
        self.assertEqual(caught.exception.cycle[0], caught.exception.cycle[-1])
        with self.assertRaises(s.DependencyCycle):
            self.job("self", job_id="self", depends_on=["self"])
        with self.assertRaises(s.DependencyError):
            self.job("orphan", depends_on=["missing"])
        self.assertEqual(self.store.list_jobs(), [])

    def test_batch_may_list_dependents_before_dependencies(self):
        deadline = self.clock() + 100
        ids = self.store.submit_many([
            {"kind": "work", "idempotency_key": "c", "job_id": "c", "depends_on": ["b"], "deadline": deadline},
            {"kind": "work", "idempotency_key": "b", "job_id": "b", "depends_on": ["a"], "deadline": deadline},
            {"kind": "work", "idempotency_key": "a", "job_id": "a", "deadline": deadline},
        ])
        self.assertEqual(ids, ["c", "b", "a"])
        self.assertEqual(self.store.get("c")["depends_on"], ["b"])

    def test_dependents_wait_for_success_and_block_after_failure(self):
        a = self.job("a", job_id="a", workspace=self.ws("a"))
        b = self.job("b", job_id="b", depends_on=[a], workspace=self.ws("b"))
        lease = self.store.claim("w")
        self.assertEqual(lease.job_id, a)
        self.assertIsNone(self.store.claim("w"))
        self.store.complete(lease, {})
        self.assertEqual(self.store.claim("w").job_id, b)

    def test_failure_cascades_blocked_through_chain(self):
        a = self.job("a", job_id="a", workspace=self.ws("a"))
        self.job("b", job_id="b", depends_on=["a"], workspace=self.ws("b"))
        self.job("c", job_id="c", depends_on=["b"], workspace=self.ws("c"))
        lease = self.store.claim("w")
        self.assertEqual(self.store.fail(lease, s.Failure(s.PERMANENT, "bad input")), s.FAILED)
        self.assertEqual([self.store.state(j) for j in (a, "b", "c")], [s.FAILED, s.BLOCKED, s.BLOCKED])
        # A new job depending on failed work is blocked immediately.
        self.job("d", job_id="d", depends_on=["a"], workspace=self.ws("d"))
        self.assertEqual(self.store.state("d"), s.BLOCKED)


class Priority(StoreCase):
    def test_priority_then_age_order(self):
        low = self.job("low", priority=-5, workspace=self.ws("low"))
        self.clock.advance(1)
        first = self.job("first", priority=10, workspace=self.ws("first"))
        self.clock.advance(1)
        second = self.job("second", priority=10, workspace=self.ws("second"))
        order = [self.store.claim("w", max_parallel=10).job_id for _ in range(3)]
        self.assertEqual(order, [first, second, low])


class LeaseRecovery(StoreCase):
    def test_stale_lease_is_requeued_with_backoff_after_restart(self):
        job = self.job("a", workspace=self.ws("a"))
        lease = self.store.claim("crashed-worker")
        self.clock.advance(self.store.lease_seconds + 1)
        restarted = self.open()
        counts = restarted.reconcile()
        self.assertEqual(counts["stale_leases"], 1)
        record = restarted.get(job)
        self.assertEqual(record["state"], s.QUEUED)
        self.assertGreater(record["not_before"], self.clock())
        self.assertEqual(restarted.attempts(job)[0]["outcome"], "lease_lost")
        self.assertIsNone(restarted.claim("w2"))
        self.clock.advance(restarted.backoff_max)
        retry = restarted.claim("w2")
        self.assertEqual((retry.job_id, retry.attempt_no), (job, 2))
        self.assertFalse(restarted.heartbeat(lease).ok)
        with self.assertRaises(s.LeaseLost):
            restarted.complete(lease, {})

    def test_lease_loss_respects_retry_ceiling(self):
        job = self.job("a", workspace=self.ws("a"), max_attempts=1)
        self.store.claim("w")
        self.clock.advance(self.store.lease_seconds + 1)
        self.store.reconcile()
        self.assertEqual(self.store.state(job), s.FAILED)

    def test_late_heartbeat_before_reconciliation_keeps_lease(self):
        job = self.job("a", workspace=self.ws("a"))
        lease = self.store.claim("w")
        self.clock.advance(self.store.lease_seconds + 5)
        beat = self.store.heartbeat(lease)
        self.assertTrue(beat.ok)
        self.assertEqual(self.store.reconcile().get("stale_leases", 0), 0)
        self.assertEqual(self.store.state(job), s.RUNNING)

    def test_dead_owner_revocation_requeues(self):
        job = self.job("a", workspace=self.ws("a"))
        self.store.claim("w")
        self.assertEqual(self.store.revoke_lease(job), s.QUEUED)
        self.assertEqual(self.store.running_leases(), [])


class Cancellation(StoreCase):
    def test_queued_cancel_blocks_dependents(self):
        a = self.job("a", job_id="a", workspace=self.ws("a"))
        self.job("b", job_id="b", depends_on=[a], workspace=self.ws("b"))
        self.assertEqual(self.store.cancel(a), s.CANCELLED)
        self.assertEqual(self.store.state("b"), s.BLOCKED)
        self.assertEqual(self.store.cancel(a), s.CANCELLED)  # idempotent

    def test_running_cancel_is_cooperative_then_final(self):
        job = self.job("a", workspace=self.ws("a"))
        lease = self.store.claim("w")
        self.assertEqual(self.store.cancel(job, "user stop"), s.RUNNING)
        beat = self.store.heartbeat(lease)
        self.assertTrue(beat.cancel_requested)
        self.assertEqual(beat.reason, "user stop")
        self.assertEqual(self.store.ack_cancel(lease), s.CANCELLED)

    def test_unacknowledged_cancel_finishes_when_lease_expires(self):
        job = self.job("a", workspace=self.ws("a"))
        self.store.claim("w")
        self.store.cancel(job)
        self.assertEqual(self.store.state(job), s.RUNNING)  # claims still held
        self.clock.advance(self.store.lease_seconds + 1)
        self.store.reconcile()
        self.assertEqual(self.store.state(job), s.CANCELLED)


class Deadlines(StoreCase):
    def test_queued_job_expires(self):
        job = self.job("a", workspace=self.ws("a"), deadline=self.clock() + 10)
        self.clock.advance(11)
        self.assertIsNone(self.store.claim("w"))
        self.assertEqual(self.store.state(job), s.EXPIRED)

    def test_running_job_is_asked_to_stop_and_late_success_is_not_accepted(self):
        job = self.job("a", workspace=self.ws("a"), deadline=self.clock() + 10)
        lease = self.store.claim("w")
        self.clock.advance(11)
        beat = self.store.heartbeat(lease)
        self.assertTrue(beat.ok)
        self.assertTrue(beat.cancel_requested)
        self.assertEqual(beat.reason, "deadline reached")
        self.assertEqual(self.store.complete(lease, {"late": True}), s.EXPIRED)
        self.assertEqual(self.store.get(job)["result"], {"late": True})

    def test_retry_beyond_deadline_expires_instead_of_queuing(self):
        job = self.job("a", workspace=self.ws("a"), deadline=self.clock() + 30)
        lease = self.store.claim("w")
        state = self.store.fail(lease, s.Failure(s.TRANSIENT, "busy", retry_after=120))
        self.assertEqual(state, s.EXPIRED)
        self.assertEqual(self.store.state(job), s.EXPIRED)


class Classification(unittest.TestCase):
    def test_status_and_text_classification(self):
        now = 1_800_000_000.0
        cases = [
            ((429, "", {"Retry-After": "30"}), s.RATE_LIMITED, 30.0),
            ((429, '{"error":{"code":"insufficient_quota"}}', None), s.CREDIT, None),
            ((401, "", None), s.AUTH, None),
            ((403, "Forbidden", None), s.AUTH, None),
            ((402, "", None), s.CREDIT, None),
            ((400, "Your credit balance is too low", None), s.CREDIT, None),
            ((500, "", None), s.TRANSIENT, None),
            ((503, "", {"retry-after-ms": "1500"}), s.TRANSIENT, 1.5),
            ((400, "bad schema", None), s.PERMANENT, None),
            ((404, "", None), s.PERMANENT, None),
            ((None, "Local model HTTP 429: slow down", None), s.RATE_LIMITED, None),
            ((None, "Local model HTTP 503: loading", None), s.TRANSIENT, None),
            ((None, "Read timed out", None), s.TRANSIENT, None),
            ((None, "Rate limit reached. Please try again in 20s.", None), s.RATE_LIMITED, 20.0),
            ((None, "Invalid API key provided", None), s.AUTH, None),
            ((None, "context length exceeded", None), s.PERMANENT, None),
            ((429, "", {"Retry-After": "99999999"}), s.RATE_LIMITED, float(s.MAX_RETRY_AFTER_SECONDS)),
        ]
        for (status, message, headers), category, retry in cases:
            with self.subTest(status=status, message=message):
                failure = s.classify_failure(status, message, headers, now)
                self.assertEqual(failure.category, category)
                if retry is None:
                    self.assertIsNone(failure.retry_after)
                else:
                    self.assertAlmostEqual(failure.retry_after, retry, places=3)

    def test_http_date_retry_after(self):
        now = 1_800_000_000.0
        header = email.utils.formatdate(now + 120, usegmt=True)
        self.assertAlmostEqual(s.parse_retry_after(header, now), 120, delta=1)
        self.assertEqual(s.parse_retry_after(email.utils.formatdate(now - 60, usegmt=True), now), 0)
        self.assertIsNone(s.parse_retry_after("soon", now))

    def test_exception_classification(self):
        self.assertEqual(s.classify_exception(ValueError("bad value")).category, s.PERMANENT)
        self.assertEqual(s.classify_exception(ConnectionError("reset")).category, s.TRANSIENT)
        self.assertEqual(s.classify_exception(RuntimeError("Local model HTTP 401: nope")).category, s.AUTH)
        response = SimpleNamespace(status_code=429, headers={"Retry-After": "7"})
        error = RuntimeError("too many")
        error.response = response
        failure = s.classify_exception(error)
        self.assertEqual((failure.category, failure.retry_after), (s.RATE_LIMITED, 7.0))
        custom = s.Failure(s.CREDIT, "x")
        self.assertIs(s.classify_exception(s.JobFailure(custom)), custom)

    def test_backoff_is_bounded_jittered_and_growing(self):
        rng = random.Random(3)
        for failures in range(1, 15):
            ceiling = min(300.0, 5.0 * 2 ** (failures - 1))
            delay = s.backoff_delay(failures, 5, 300, rng)
            self.assertGreaterEqual(delay, ceiling / 2)
            self.assertLessEqual(delay, ceiling)


class Providers(StoreCase):
    config = {"providers": {"remote": {"max_concurrency": 3}}, "max_parallel_jobs": 8}

    def provider_job(self, key, **options):
        return self.job(key, provider="remote", workspace=self.ws(key), **options)

    def test_configuration_rejects_credentials_and_account_pools(self):
        for raw in (
            {"providers": {"remote": {"api_key": "x"}}},
            {"providers": {"remote": {"accounts": ["a", "b"]}}},
            {"api_keys": ["a"]},
            {"providers": {"remote": {"max_concurrency": 99}}},
            {"heartbeat_seconds": 100, "lease_seconds": 120},
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                s.validate_scheduler_config(raw)

    def test_only_configured_and_allowed_providers_are_usable(self):
        with self.assertRaisesRegex(ValueError, "not configured"):
            self.job("x", provider="elsewhere", workspace=self.ws("x"))
        denied = self.open(providers={"remote": {"allowed": False}})
        with self.assertRaisesRegex(ValueError, "not permitted"):
            denied.submit("work", {}, idempotency_key="y", deadline=self.clock() + 60,
                          provider="remote", workspace=self.ws("y"))

    def test_adaptive_limit_starts_low_grows_additively_and_is_bounded(self):
        for key in "abcdef":
            self.provider_job(key)
        first = self.store.claim("w")
        self.assertIsNone(self.store.claim("w"))  # slow start: limit 1
        self.store.complete(first, {})
        self.assertEqual(self.store.provider_status("remote")["current_limit"], 2)
        leases = [self.store.claim("w"), self.store.claim("w")]
        self.assertTrue(all(leases))
        self.assertIsNone(self.store.claim("w"))
        for lease in leases:
            self.store.complete(lease, {})
        for _ in range(3):
            for lease in [self.store.claim("w") for _ in range(3)]:
                if lease:
                    self.store.complete(lease, {})
        self.assertLessEqual(self.store.provider_status("remote")["current_limit"], 3)

    def test_rate_limit_halves_limit_and_persists_cooldown(self):
        self.provider_job("a")
        self.provider_job("b")
        self.store.complete(self.store.claim("w"), {})  # limit -> 2
        lease = self.store.claim("w")
        state = self.store.fail(lease, s.classify_failure(429, "", {"Retry-After": "120"}, self.clock()))
        self.assertEqual(state, s.QUEUED)
        status = self.store.provider_status("remote")
        self.assertEqual(status["current_limit"], 1)
        self.assertGreaterEqual(status["cooldown_until"], self.clock() + 120)
        restarted = self.open()
        self.clock.advance(60)
        self.assertIsNone(restarted.claim("w"))
        self.assertGreater(restarted.seconds_until_next_event(), 0)
        self.clock.advance(61)
        self.assertEqual(restarted.claim("w").job_id, lease.job_id)

    def test_auth_failure_blocks_provider_until_human_clears_it(self):
        job = self.provider_job("a", deadline=self.clock() + 4 * 3600)
        lease = self.store.claim("w")
        self.assertEqual(self.store.fail(lease, s.classify_failure(401, "invalid api key")), s.QUEUED)
        self.assertIn("auth", self.store.provider_status("remote")["blocked_reason"])
        self.clock.advance(3600)
        self.assertIsNone(self.open().claim("w"))
        self.assertTrue(self.store.clear_provider_block("remote"))
        self.assertEqual(self.store.claim("w").job_id, job)

    def test_credit_failure_without_provider_is_permanent(self):
        job = self.job("a", workspace=self.ws("a"))
        lease = self.store.claim("w")
        self.assertEqual(self.store.fail(lease, s.classify_failure(402, "")), s.FAILED)
        self.assertEqual(self.store.get(job)["last_error_category"], s.CREDIT)

    def test_removed_provider_is_no_longer_permitted(self):
        self.provider_job("a")
        restarted = self.open(providers={})
        self.assertIsNone(restarted.claim("w"))
        self.assertEqual(restarted.provider_status("remote")["allowed"], 0)

    def test_repeated_transient_failures_cool_provider_down(self):
        # Advance a worst-case retry interval on each iteration, while
        # keeping this provider-cooldown test inside its job deadline.
        interval = self.store.backoff_max + self.store.cooldown_max
        self.provider_job("a", max_attempts=10, deadline=self.clock() + 4 * interval)
        for _ in range(3):
            self.clock.advance(interval)
            lease = self.store.claim("w")
            self.assertIsNotNone(lease, "Retry should be claimable before the job deadline")
            self.assertEqual(self.store.fail(lease, s.Failure(s.TRANSIENT, "502")), s.QUEUED)
        self.assertGreater(self.store.provider_status("remote")["cooldown_until"], self.clock())


class ResourceClaims(StoreCase):
    config = {"max_parallel_jobs": 8}

    def test_overlap_rules(self):
        base = self.ws("repo")
        sub = str(Path(base) / "src" / "a.py")
        self.assertTrue(s.claims_conflict(s.repository_write(base), s.path_read(sub)))
        self.assertFalse(s.claims_conflict(s.path_read(base), s.path_read(sub)))
        self.assertFalse(s.claims_conflict(s.repository_write(base), s.repository_write(self.ws("repo2"))))
        self.assertTrue(s.claims_conflict(s.resource_claim(s.GLOBAL), s.resource_claim("gpu:0", s.SHARED)))
        self.assertFalse(s.claims_conflict(s.resource_claim("gpu:0"), s.resource_claim("gpu:1")))
        with self.assertRaises(ValueError):
            s.resource_claim(s.GLOBAL, s.SHARED)

    def test_unconfined_job_runs_alone(self):
        unconfined = self.job("u")
        self.clock.advance(1)
        self.job("c", workspace=self.ws("c"))
        lease = self.store.claim("w")
        self.assertEqual(lease.job_id, unconfined)
        self.assertIn({"key": s.GLOBAL, "mode": s.EXCLUSIVE}, list(lease.claims))
        self.assertIsNone(self.store.claim("w"))
        self.store.complete(lease, {})
        self.assertIsNotNone(self.store.claim("w"))

    def test_confined_jobs_run_in_parallel_unless_they_share_writes(self):
        self.job("a", workspace=self.ws("a"))
        self.job("b", workspace=self.ws("b"))
        self.assertIsNotNone(self.store.claim("w"))
        self.assertIsNotNone(self.store.claim("w"))
        repo = self.ws("shared-repo")
        self.job("c", workspace=self.ws("c"), resources=[s.repository_write(repo)])
        self.job("d", workspace=self.ws("d"), resources=[s.repository_write(repo)])
        self.assertIsNotNone(self.store.claim("w"))
        self.assertIsNone(self.store.claim("w"))

    def test_shared_reads_and_nested_workspaces(self):
        data = self.ws("data")
        self.job("r1", workspace=self.ws("r1"), resources=[s.path_read(data)])
        self.job("r2", workspace=self.ws("r2"), resources=[s.path_read(data)])
        self.assertIsNotNone(self.store.claim("w"))
        self.assertIsNotNone(self.store.claim("w"))
        outer = self.ws("outer")
        self.job("outer", workspace=outer)
        self.job("inner", workspace=str(Path(outer) / "inner"))
        self.assertIsNotNone(self.store.claim("w"))
        self.assertIsNone(self.store.claim("w"))

    def test_shared_pc_input_is_exclusive_even_for_confined_jobs(self):
        for key in ("desk1", "desk2"):
            self.job(key, workspace=self.ws(key), capabilities=["desktop"])
        lease = self.store.claim("w")
        self.assertIn({"key": s.PC_INPUT, "mode": s.EXCLUSIVE}, list(lease.claims))
        self.assertIsNone(self.store.claim("w"))
        browser = self.open()
        browser.submit("work", {}, idempotency_key="web", deadline=self.clock() + 60,
                       workspace=self.ws("web"), capabilities=["web"])
        self.assertIsNone(browser.claim("w"))

    def test_waiting_unconfined_job_drains_lower_priority_work(self):
        self.job("a", workspace=self.ws("a"))
        first = self.store.claim("w")
        unconfined = self.job("u", priority=5)
        self.job("b", workspace=self.ws("b"))
        self.assertIsNone(self.store.claim("w"))
        self.store.complete(first, {})
        self.assertEqual(self.store.claim("w").job_id, unconfined)


class GuardAndWaiting(StoreCase):
    def test_resource_guard_fails_closed(self):
        ok = {"memory_available_mb": 8000, "disk_free_mb": 90000, "cpu_percent": 10}
        self.assertEqual(s.ResourceGuard(probe=lambda: ok).check(), (True, ""))
        low = dict(ok, memory_available_mb=10)
        self.assertFalse(s.ResourceGuard(probe=lambda: low).check()[0])
        busy = dict(ok, cpu_percent=99)
        self.assertFalse(s.ResourceGuard(probe=lambda: busy).check()[0])

        def broken():
            raise OSError("probe failed")

        admitted, reason = s.ResourceGuard(probe=broken).check()
        self.assertFalse(admitted)
        self.assertIn("probe failed", reason)

    def test_denied_admission_leaves_work_queued(self):
        job = self.job("a", workspace=self.ws("a"))
        self.assertIsNone(self.store.claim("w", admit=False))
        self.assertEqual(self.store.state(job), s.QUEUED)

    def test_next_event_drives_sleep_instead_of_polling(self):
        self.assertIsNone(self.store.seconds_until_next_event())
        self.job("later", workspace=self.ws("a"), not_before=self.clock() + 42)
        self.assertAlmostEqual(self.store.seconds_until_next_event(), 42)
        dispatcher = s.Dispatcher(self.store, {"work": lambda p, c: {}}, max_idle_seconds=30,
                                  guard_retry_seconds=10)
        self.assertEqual(dispatcher._idle_timeout(True), 30)
        self.store.submit("work", {}, idempotency_key="soon", deadline=self.clock() + 60,
                          workspace=self.ws("b"), not_before=self.clock() + 0.01)
        self.assertEqual(dispatcher._idle_timeout(True), dispatcher.min_idle)
        self.assertEqual(dispatcher._idle_timeout(False), 10)


class DispatcherRuns(unittest.TestCase):
    def test_bounded_parallel_execution_and_failure_recording(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)
            cfg = s.validate_scheduler_config({"enabled": True, "max_parallel_jobs": 2})
            store = s.JobStore(root / "db.sqlite3", config=cfg)
            lock = threading.Lock()
            active, peak = [0], [0]

            def work(payload, context):
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                try:
                    if payload.get("fail"):
                        raise s.JobFailure(s.Failure(s.PERMANENT, "bad input"))
                    context.wait(0.2)
                    return {"done": payload["n"]}
                finally:
                    with lock:
                        active[0] -= 1

            ids = []
            for n in range(5):
                folder = root / f"ws{n}"
                folder.mkdir()
                ids.append(store.submit("work", {"n": n, "fail": n == 4}, idempotency_key=f"j{n}",
                                        deadline=time.time() + 120, workspace=str(folder)))
            dispatcher = s.Dispatcher(store, {"work": work}, heartbeat_seconds=0.1,
                                      max_idle_seconds=0.2, min_idle_seconds=0.05)
            stop = threading.Event()
            runner = threading.Thread(target=dispatcher.run, args=(stop,), daemon=True)
            runner.start()
            try:
                end = time.monotonic() + 20
                while time.monotonic() < end:
                    if all(store.state(j) in s.TERMINAL for j in ids):
                        break
                    time.sleep(0.05)
            finally:
                stop.set()
                dispatcher.wake()
                runner.join(5)
                self.assertTrue(dispatcher.shutdown(5))
            self.assertEqual([store.state(j) for j in ids], [s.SUCCEEDED] * 4 + [s.FAILED])
            self.assertLessEqual(peak[0], 2)
            self.assertEqual(store.get(ids[0])["result"], {"done": 0})


class LegacyAdapter(StoreCase):
    config = {"max_parallel_jobs": 4}

    def setUp(self):
        super().setUp()
        self.deadline = [self.clock() + 1000]

    def legacy(self, task="task-1"):
        return s.LegacyActorLease(self.store, task, lambda: self.deadline[0], background=False)

    def test_legacy_lease_excludes_all_scheduler_work_until_release(self):
        legacy = self.legacy()
        self.assertTrue(legacy.acquire(wait_seconds=0))
        keys = {item["key"] for item in legacy.lease.claims}
        self.assertTrue({s.GLOBAL, s.PC_INPUT, s.BROWSER_PROFILE, s.BLENDER_BRIDGE} <= keys)
        self.job("confined", workspace=self.ws("c"))
        self.assertIsNone(self.store.claim("w"))
        job_id = legacy.job_id
        legacy.release("completed")
        self.assertEqual(self.store.get(job_id)["result"], {"task_status": "completed"})
        self.assertIsNotNone(self.store.claim("w"))

    def test_legacy_waits_for_pc_holder_and_does_not_leave_a_queued_claim(self):
        self.job("desk", workspace=self.ws("d"), capabilities=["desktop"])
        holder = self.store.claim("w")
        legacy = self.legacy()
        self.assertFalse(legacy.acquire(wait_seconds=0))
        self.assertEqual([j["id"] for j in legacy.holder()], [holder.job_id])
        self.assertEqual(self.store.list_jobs([s.QUEUED]), [])

    def test_resumed_deadline_supersedes_atomically(self):
        self.deadline[0] = self.clock() + 100
        legacy = self.legacy()
        legacy.acquire(wait_seconds=0)
        original = legacy.job_id
        self.job("confined", workspace=self.ws("c"))
        self.deadline[0] = self.clock() + 5000
        self.clock.advance(101)
        legacy.tick()
        self.assertNotEqual(legacy.job_id, original)
        self.assertEqual(self.store.state(original), s.EXPIRED)
        self.assertEqual(self.store.get(legacy.job_id)["deadline"], self.deadline[0])
        self.assertEqual(len(self.store.running_leases(s.LEGACY_KIND)), 1)
        self.assertIsNone(self.store.claim("w"))
        legacy.release("completed")

    def test_lost_lease_is_reacquired(self):
        legacy = self.legacy()
        legacy.acquire(wait_seconds=0)
        original = legacy.job_id
        self.clock.advance(self.store.lease_seconds + 1)
        self.store.reconcile()
        self.assertEqual(self.store.state(original), s.FAILED)
        legacy.tick()
        self.assertIsNotNone(legacy.lease)
        self.assertNotEqual(legacy.job_id, original)
        legacy.release("stopped")

    def test_exited_supervisor_lease_is_recovered_without_waiting(self):
        crashed = self.legacy("old-task")
        crashed.worker_id = "legacy-supervisor-999999"
        crashed.acquire(wait_seconds=0)
        replacement = self.legacy("new-task")
        with patch.object(s.LegacyActorLease, "_owner_dead", staticmethod(lambda owner: False)):
            self.assertFalse(replacement.acquire(wait_seconds=0))
        with patch.object(
            s.LegacyActorLease, "_owner_dead",
            staticmethod(lambda owner: owner == "legacy-supervisor-999999"),
        ):
            self.assertTrue(replacement.acquire(wait_seconds=0))
        self.assertEqual(self.store.state(crashed.job_id), s.FAILED)
        self.assertFalse(s.LegacyActorLease._owner_dead(f"legacy-supervisor-{os.getpid()}"))
        self.assertFalse(s.LegacyActorLease._owner_dead("someone-else"))
        replacement.release("completed")

    def test_expired_task_needs_no_lease(self):
        self.deadline[0] = self.clock() - 1
        legacy = self.legacy()
        self.assertTrue(legacy.acquire(wait_seconds=0))
        self.assertIsNone(legacy.lease)
        legacy.release("time_limit")
        self.assertEqual(self.store.list_jobs(), [])


class OptInIntegration(unittest.TestCase):
    def test_scheduler_is_disabled_by_default(self):
        defaults = copy.deepcopy(common.DEFAULT_SETTINGS)
        self.assertIsNone(s.scheduler_config(defaults))
        self.assertIsNone(s.scheduler_config({**defaults, "scheduler": {"enabled": False}}))
        with self.assertRaises(ValueError):
            s.scheduler_config({**defaults, "scheduler": "yes"})
        enabled = s.scheduler_config({**defaults, "scheduler": {"enabled": True}})
        self.assertEqual(enabled["providers"], {"lmstudio": {"max_concurrency": 1, "allowed": True}})
        # The opt-in key does not have to be in DEFAULT_SETTINGS and survives validation.
        validated = common.validate_settings({**defaults, "scheduler": {"enabled": True}})
        self.assertEqual(validated["scheduler"], {"enabled": True})
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            self.assertIsNone(s.legacy_lease_from_settings(defaults, td, "t", lambda: 0))
            self.assertFalse(s.database_path(td).exists())

    def test_supervisor_acquires_and_releases_pc_lease_when_enabled(self):
        import agent

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            data = Path(td)
            task = data / "Tasks" / "abc"
            task.mkdir(parents=True)
            common.atomic_json(task / "task.json", {"id": "abc", "deadline": time.time() + 600})
            cfg = {**copy.deepcopy(common.DEFAULT_SETTINGS), "scheduler": {"enabled": True}}
            with (
                patch.object(agent, "settings", return_value=cfg),
                patch.object(agent, "DATA_ROOT", data),
                patch.object(agent, "STOP", threading.Event()),
                patch.object(agent, "log"),
            ):
                lease = agent.acquire_pc_lease(task)
                try:
                    self.assertIsNotNone(lease.lease)
                    running = lease.store.running_leases(s.LEGACY_KIND)
                    self.assertEqual(len(running), 1)
                finally:
                    lease.release("completed")
                self.assertEqual(lease.store.running_leases(), [])
                self.assertTrue(s.database_path(data).is_file())
            with patch.object(agent, "settings", return_value=copy.deepcopy(common.DEFAULT_SETTINGS)):
                self.assertIsNone(agent.acquire_pc_lease(task))


if __name__ == "__main__":
    unittest.main()
