"""Phase 2 multi-agent supervision: roles, policies, scope, stop/timeout, quotas, routes.

No test contacts a model provider. Runs use a scripted in-process client, and the
HTTP client is exercised only against loopback servers started by the test.
"""

import copy
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))
import common
import scheduler as s
import supervision as sv


def call(name, ident="c1", **arguments):
    return {"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


class ScriptedModel:
    """Deterministic stand-in for a model server; decides replies from the role prompt."""

    def __init__(self, plan=None, delay=0.0, target_file=None, block=False, verdicts=None, usage=None,
                 failures=None, block_repairs=False):
        self.plan = plan
        self.delay = delay
        self.target_file = target_file
        self.block = block  # worker requests wait until the job is stopped
        self.block_repairs = block_repairs  # only repair requests wait until stopped
        self.verdicts = list(verdicts or [])  # reviewer verdicts in order; then True
        self.usage = usage  # provider-reported usage attached to every reply
        self.failures = list(failures or [])  # raised by the first worker requests
        self.lock = threading.Lock()
        self.active = 0
        self.peak = 0
        self.calls = 0
        self.reviews = 0
        self.repairs = 0
        self.windows = {}  # worker sid -> [first request, finish reply]
        self.blocking = threading.Event()

    def resolve(self):
        return {"model": "scripted", "context": 16384}

    def complete(self, model, messages, tools, scope):
        with self.lock:
            self.calls += 1
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            reply = self._reply(messages, tools, scope)
            if self.usage is not None:
                reply["usage"] = dict(self.usage)
            return reply
        finally:
            with self.lock:
                self.active -= 1

    def _reply(self, messages, tools, scope):
        names = {tool["function"]["name"] for tool in tools or []}
        user = messages[1]["content"]
        match = re.search(r"SUBTASK (t\d+)", user)
        sid = match.group(1) if match else None
        worker = "write_file" in names and sid is not None
        repair = worker and "REPAIR CYCLE" in user
        steps = sum(1 for message in messages if message["role"] == "assistant")
        if worker:
            if self.failures:
                raise self.failures.pop(0)
            self.windows.setdefault(sid, [time.monotonic(), None])
            if repair and steps == 0:
                self.repairs += 1
            if self.block or (repair and self.block_repairs):
                self.blocking.set()
                while True:
                    scope.check()
                    time.sleep(0.02)
        end = time.monotonic() + self.delay
        while time.monotonic() < end:
            scope.check()
            time.sleep(0.01)
        if not tools:
            return {"content": "```json\n" + json.dumps(self.plan) + "\n```", "tool_calls": []}
        if worker:
            path = self.target_file or f"{sid}.md"
            text = f"output of {sid}\n" + ("repaired\n" if repair else "")
            if steps == 0:
                return {"content": "", "tool_calls": [call("write_file", path=path, text=text)]}
            if steps == 1:
                return {"content": "", "tool_calls": [call("read_file", "c2", path=path)]}
            self.windows[sid][1] = time.monotonic()
            return {"content": "", "tool_calls": [
                call("finish", "c3", status="completed", summary=f"wrote {sid}", files=[path])
            ]}
        files = re.findall(r"^- (.+\.(?:md|txt))$", user, re.M)
        if steps == 0 and files:
            return {"content": "", "tool_calls": [call("read_file", "r1", path=files[0])]}
        with self.lock:
            self.reviews += 1
            passed = self.verdicts.pop(0) if self.verdicts else True
        return {"content": "", "tool_calls": [
            call("submit_review", "r2", passed=passed, summary="Checked the file.",
                 findings=[] if passed else ["Add the missing detail."])
        ]}


class SupervisorCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.data = self.root / "data"
        self.data.mkdir()
        self.target = self.root / "project"
        self.target.mkdir()
        (self.target / "README.md").write_text("existing\n", encoding="utf-8")
        self.timeout = None

    def config(self, max_concurrency=2, scheduler=None, **agents):
        return s.validate_scheduler_config(
            {
                "enabled": True,
                "max_parallel_jobs": 4,
                "providers": {"lmstudio": {"max_concurrency": max_concurrency}},
                "multi_agent": {"enabled": True, **agents},
                **(scheduler or {}),
            },
            "lmstudio",
        )

    def make(self, model, *, start=True, max_concurrency=2, heartbeat=0.1, scheduler=None, **agents):
        cfg = self.config(max_concurrency, scheduler, **agents)
        store = s.JobStore(s.database_path(self.data), config=cfg)
        supervisor = sv.Supervisor(
            store, self.data, cfg, client=model, provider="lmstudio",
            heartbeat_seconds=heartbeat, min_idle_seconds=0.02, max_idle_seconds=0.2,
            job_timeout_seconds=self.timeout,
        )
        self.addCleanup(supervisor.shutdown, 5)
        if start:
            supervisor.start()
        return supervisor

    @staticmethod
    def provider_limit(supervisor, limit):
        # AIMD starts every provider at one request; tests start from a warmed limit.
        conn = sqlite3.connect(supervisor.store.path, isolation_level=None)
        try:
            conn.execute("UPDATE providers SET current_limit=? WHERE name='lmstudio'", (limit,))
        finally:
            conn.close()

    def wait_status(self, supervisor, run_id, timeout=30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            status = supervisor.run_status(supervisor._load_run(run_id))
            if status in sv.RUN_TERMINAL:
                return status
            time.sleep(0.05)
        self.fail(f"Run did not finish: {json.dumps(supervisor.run_detail(run_id), default=str)[:3000]}")

    def wait_state(self, supervisor, job_id, state, timeout=10):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if supervisor.store.state(job_id) == state:
                return
            time.sleep(0.02)
        self.fail(f"{job_id} is {supervisor.store.state(job_id)}, not {state}")

    @staticmethod
    def overlapped(a, b):
        return a[0] < b[1] and b[0] < a[1]

    def drive(self, supervisor, kind):
        """Run the next claimable job of ``kind`` synchronously (no dispatcher)."""
        lease = supervisor.store.claim("test-driver", kinds={kind})
        self.assertIsNotNone(lease, f"no claimable {kind} job")
        context = SimpleNamespace(lease=lease, should_stop=lambda: False)
        result = supervisor.dispatcher.executors[kind](lease.payload, context)
        self.assertEqual(supervisor.store.complete(lease, result), s.SUCCEEDED)
        return result


class RolesAndScheduling(SupervisorCase):
    def test_planned_run_runs_independent_workers_in_parallel_then_dependents_and_reviews(self):
        plan = {"subtasks": [
            {"id": "a", "title": "First part", "instructions": "Write part A."},
            {"id": "b", "title": "Second part", "instructions": "Write part B."},
            {"id": "c", "title": "Combine", "instructions": "Combine A and B.", "depends_on": ["a", "b"]},
        ]}
        model = ScriptedModel(plan, delay=0.25)
        supervisor = self.make(model, start=False)
        self.provider_limit(supervisor, 2)
        supervisor.start()
        run_id = supervisor.submit_run("Write a two-part note and combine it.", hours=1)["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")

        first, second, combined = (model.windows[sid] for sid in ("t01", "t02", "t03"))
        self.assertTrue(self.overlapped(first, second), model.windows)
        self.assertGreaterEqual(combined[0], max(first[1], second[1]))
        self.assertLessEqual(model.peak, 2)  # never above the provider ceiling

        detail = supervisor.run_detail(run_id)
        roles = [job["role"] for job in detail["jobs"]]
        self.assertEqual(
            (roles.count("planner"), roles.count("worker"), roles.count("reviewer"), roles.count("finalize")),
            (1, 3, 3, 1),
        )
        self.assertTrue(all(job["passed"] for job in detail["jobs"] if job["role"] == "reviewer"))
        third = next(job for job in detail["jobs"] if job["id"] == run_id + ".t03")
        self.assertEqual(third["depends_on"], sorted([run_id + ".plan", run_id + ".t01", run_id + ".t02"]))
        report = Path(detail["report"]).read_text(encoding="utf-8")
        for title in ("First part", "Second part", "Combine", "Status: **completed**"):
            self.assertIn(title, report)
        workers = self.data / "Supervisor" / "Runs" / run_id / "workers"
        self.assertEqual((workers / "t01" / "t01.md").read_text(encoding="utf-8"), "output of t01\n")
        owner = common.read_json(workers / "t01" / "owner.json")
        self.assertEqual((owner["job_id"], owner["attempt"]), (run_id + ".t01", 1))
        self.assertTrue((workers / "t01-review" / "review.json").is_file())
        self.assertEqual((self.target / "README.md").read_text(encoding="utf-8"), "existing\n")

    def test_one_permitted_provider_request_at_a_time_means_no_overlap(self):
        plan = {"subtasks": [
            {"id": "a", "instructions": "Write part A."},
            {"id": "b", "instructions": "Write part B."},
        ]}
        model = ScriptedModel(plan, delay=0.1)
        supervisor = self.make(model, max_concurrency=1)
        run_id = supervisor.submit_run("Write two parts.", review=False)["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")
        self.assertEqual(model.peak, 1)
        self.assertFalse(self.overlapped(model.windows["t01"], model.windows["t02"]))

    def test_exclusive_write_policy_serializes_writers_and_backs_up_overwritten_files(self):
        shared = self.target / "README.md"
        plan = {"subtasks": [
            {"id": "a", "instructions": "Update the README with part A.", "writes_target": True},
            {"id": "b", "instructions": "Update the README with part B.", "writes_target": True},
        ]}
        model = ScriptedModel(plan, delay=0.15, target_file=str(shared))
        supervisor = self.make(model, start=False)
        self.provider_limit(supervisor, 2)
        supervisor.start()
        run_id = supervisor.submit_run(
            "Update the README in two passes.", target=str(self.target),
            policy=sv.EXCLUSIVE_WRITE, review=False,
        )["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")
        self.assertFalse(self.overlapped(model.windows["t01"], model.windows["t02"]), model.windows)
        self.assertIn(shared.read_text(encoding="utf-8"), ("output of t01\n", "output of t02\n"))
        workers = self.data / "Supervisor" / "Runs" / run_id / "workers"
        backups = list(workers.glob("t0*/Backups/*README.md"))
        self.assertEqual(len(backups), 2)
        self.assertIn("existing\n", [path.read_text(encoding="utf-8") for path in backups])
        report = common.read_json(workers.parent / "final" / "report.json")
        self.assertEqual(sum(len(row["superseded_files"]) for row in report["subtasks"]), 1)

    def test_direct_mode_runs_a_single_worker_without_a_planner(self):
        model = ScriptedModel()
        supervisor = self.make(model)
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=True)["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")
        roles = sorted(job["role"] for job in supervisor.run_detail(run_id)["jobs"])
        self.assertEqual(roles, ["finalize", "reviewer", "worker"])

    def test_saved_plan_is_replayed_idempotently_without_asking_the_model_again(self):
        plan = {"subtasks": [{"id": "a", "instructions": "Write A."}, {"id": "b", "instructions": "Write B."}]}
        model = ScriptedModel(plan)
        supervisor = self.make(model, start=False)
        run_id = supervisor.submit_run("Write A and B.", review=False)["run_id"]
        lease = supervisor.store.claim("test-worker", kinds={sv.PLAN_KIND})
        context = SimpleNamespace(lease=lease, should_stop=lambda: False)
        first = supervisor._plan(lease.payload, context)
        calls = model.calls
        second = supervisor._plan(lease.payload, context)
        self.assertEqual((first["reused_plan"], second["reused_plan"]), (False, True))
        self.assertEqual(model.calls, calls)
        ids = [job["id"] for job in supervisor.store.job_summaries(run_id + ".")]
        self.assertEqual(sorted(ids), sorted([run_id + ".plan", run_id + ".t01", run_id + ".t02", run_id + ".final"]))


class ScopeAndPolicy(SupervisorCase):
    def test_plan_requesting_authority_outside_the_run_is_rejected_before_scheduling(self):
        model = ScriptedModel({"subtasks": [{"id": "a", "instructions": "Edit the project.", "writes_target": True}]})
        supervisor = self.make(model)
        run_id = supervisor.submit_run(
            "Review the project.", target=str(self.target), policy=sv.READ_ONLY,
        )["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "failed")
        jobs = supervisor.run_detail(run_id)["jobs"]
        self.assertEqual([job["role"] for job in jobs], ["planner"])
        self.assertIn("outside the run's authorized scope", jobs[0]["error"])
        self.assertEqual(model.calls, 1)  # scope violations get no "repair" round

    def test_plan_validation_rules(self):
        def check(raw, policy=sv.ISOLATED, limit=4):
            return sv.validate_plan(raw, policy=policy, max_subtasks=limit)

        for raw, policy in (
            ({"subtasks": [{"instructions": "x", "tools": ["shell"]}]}, sv.ISOLATED),
            ({"subtasks": [{"instructions": "x", "path": "C:/elsewhere"}]}, sv.ISOLATED),
            ({"subtasks": [{"instructions": "x"}], "provider": "other"}, sv.ISOLATED),
            ({"subtasks": [{"instructions": "x", "writes_target": True}]}, sv.READ_ONLY),
            ({"subtasks": [{"instructions": f"task {n}"} for n in range(5)]}, sv.ISOLATED),
        ):
            with self.subTest(raw=raw), self.assertRaises(sv.PlanRejected) as caught:
                check(raw, policy)
            self.assertTrue(caught.exception.scope)
        for raw in (
            {"subtasks": []},
            {"subtasks": [{"id": "a", "instructions": "x", "depends_on": ["missing"]}]},
            {"subtasks": [{"id": "a", "instructions": "x", "depends_on": ["b"]},
                          {"id": "b", "instructions": "y", "depends_on": ["a"]}]},
            {"subtasks": [{"id": "a", "instructions": ""}]},
            {"subtasks": [{"id": "bad id!", "instructions": "x"}]},
        ):
            with self.subTest(raw=raw), self.assertRaises(sv.PlanRejected) as caught:
                check(raw)
            self.assertFalse(caught.exception.scope)

        merged = check({"subtasks": [
            {"id": "a", "instructions": "Do X"},
            {"id": "b", "instructions": "  do   x "},
            {"id": "c", "title": "Use", "instructions": "Use X", "depends_on": ["b"]},
        ]})
        self.assertEqual([sub["sid"] for sub in merged], ["t01", "t02"])
        self.assertEqual(merged[0]["merged"], ["b"])
        self.assertEqual(merged[1]["depends_on"], ["t01"])
        writer = check({"subtasks": [{"instructions": "x", "writes_target": True}]}, sv.EXCLUSIVE_WRITE)
        self.assertTrue(writer[0]["writes_target"])
        self.assertEqual(
            sv.extract_json('<think>{"no": 1}</think>Plan:\n```json\n{"subtasks": []}\n```'),
            {"subtasks": []},
        )

    def test_file_authority_comes_from_granted_claims(self):
        workspace = self.data / "ws"
        workspace.mkdir()
        reader = sv.PathPolicy.from_claims(
            workspace, s.effective_claims(str(workspace), [s.path_read(str(self.target))], ["core"])
        )
        self.assertEqual(reader.writable("note.md"), (workspace / "note.md").resolve())
        self.assertEqual(reader.readable(str(self.target / "README.md")), (self.target / "README.md").resolve())
        for value in (str(self.target / "x.md"), "../escape.md", "owner.json", ".git/config",
                      "Backups/x.md", str(workspace), "line\nbreak.md"):
            with self.subTest(value=value), self.assertRaises(sv.ToolError):
                reader.writable(value)
        with self.assertRaises(sv.ToolError):
            reader.readable(str(self.root / "elsewhere.txt"))

        writer = sv.PathPolicy.from_claims(
            workspace,
            [{"key": s.GLOBAL, "mode": s.EXCLUSIVE},
             *s.effective_claims(str(workspace), [s.repository_write(str(self.target))], ["core"])],
        )
        self.assertEqual(writer.writable(str(self.target / "x.md")), (self.target / "x.md").resolve())
        with self.assertRaises(sv.ToolError):
            writer.writable(str(self.target / ".git" / "config"))
        with self.assertRaises(sv.ToolError):  # the global claim never widens authority
            writer.readable(str(self.root / "elsewhere.txt"))
        with self.assertRaises(ValueError):
            sv.PathPolicy.from_claims(workspace, [s.path_read(str(workspace))])

    def test_reviewer_tools_are_read_only_and_writes_stop_with_the_job(self):
        workspace = self.data / "review"
        workspace.mkdir()
        policy = sv.PathPolicy.from_claims(workspace, s.effective_claims(str(workspace), [], ["core"]))
        stopped = threading.Event()
        scope = sv.WorkerScope(SimpleNamespace(should_stop=stopped.is_set), 60)
        reviewer = sv.WorkerTools(policy, scope, role="reviewer")
        self.assertIn("not available", reviewer.run("write_file", json.dumps({"path": "x.md", "text": "x"}))["error"])
        self.assertNotIn("write_file", {tool["function"]["name"] for tool in reviewer.schemas})
        worker = sv.WorkerTools(policy, scope, role="worker")
        self.assertIsNone(worker.run("write_file", {"path": "x.md", "text": "ok"}).get("error"))
        self.assertIn("does not exist", worker.run("finish", {"status": "completed", "summary": "s", "files": ["y.md"]})["error"])
        self.assertIsNone(worker.finished)
        self.assertIn("JSON object", worker.run("read_file", "[1, 2]")["error"])
        stopped.set()
        with self.assertRaises(s.JobCancelled):
            worker.run("write_file", {"path": "late.md", "text": "too late"})
        self.assertFalse((workspace / "late.md").exists())

    def test_invalid_targets_and_policies_create_nothing(self):
        supervisor = self.make(ScriptedModel(), start=False)
        for options in (
            {"target": "relative/path", "policy": sv.READ_ONLY},
            {"target": str(self.root / "missing"), "policy": sv.READ_ONLY},
            {"target": str(self.data), "policy": sv.READ_ONLY},
            {"target": str(self.root), "policy": sv.READ_ONLY},  # contains the data folder
            {"target": self.root.anchor, "policy": sv.READ_ONLY},
            {"target": str(self.target), "policy": sv.ISOLATED},
            {"policy": sv.EXCLUSIVE_WRITE},
            {"policy": "everything"},
            {"mode": "swarm"},
            {"hours": 0},
            {"review": "yes"},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                supervisor.submit_run("Do it.", **options)
        with self.assertRaises(ValueError):
            supervisor.submit_run("   ")
        self.assertEqual(supervisor.list_runs(), [])
        self.assertEqual(supervisor.store.list_jobs(), [])


class StopTimeoutAndRecovery(SupervisorCase):
    def test_per_job_stop_is_immediate_holds_the_provider_slot_until_done_and_blocks_dependents(self):
        model = ScriptedModel({"subtasks": [{"id": "a", "instructions": "Long work."}]}, block=True)
        # A long heartbeat proves the stop is delivered directly, not on the next beat.
        supervisor = self.make(model, heartbeat=30)
        run_id = supervisor.submit_run("Do long work.")["run_id"]
        self.assertTrue(model.blocking.wait(15))
        job_id = run_id + ".t01"
        started = time.monotonic()
        self.assertEqual(supervisor.cancel_job(job_id)["state"], s.RUNNING)
        self.wait_state(supervisor, job_id, s.CANCELLED, timeout=5)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(model.active, 0)  # the request ended before the job was released
        self.assertEqual(supervisor.store.state(job_id + ".review"), s.BLOCKED)
        self.assertEqual(supervisor.store.state(run_id + ".final"), s.BLOCKED)
        self.assertEqual(self.wait_status(supervisor, run_id), "cancelled")
        with self.assertRaises(ValueError):
            supervisor.cancel_job("legacy-job")

    def test_per_job_timeout_fails_the_job_and_blocks_dependents(self):
        # Long enough for the planner on a slow disk; the blocked worker always exceeds it.
        self.timeout = 2.0
        model = ScriptedModel({"subtasks": [{"id": "a", "instructions": "Long work."}]}, block=True)
        supervisor = self.make(model)
        run_id = supervisor.submit_run("Do long work.")["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "failed")
        job = supervisor.store.get(run_id + ".t01")
        self.assertEqual(job["state"], s.FAILED)
        self.assertIn("time limit", job["last_error"])
        self.assertEqual(supervisor.store.state(run_id + ".t01.review"), s.BLOCKED)
        self.assertEqual(model.active, 0)

    def test_cancel_run_stops_queued_and_running_work(self):
        model = ScriptedModel({"subtasks": [
            {"id": "a", "instructions": "Long A."}, {"id": "b", "instructions": "Long B."},
        ]}, block=True)
        supervisor = self.make(model, max_concurrency=1)
        run_id = supervisor.submit_run("Long run.")["run_id"]
        self.assertTrue(model.blocking.wait(15))
        result = supervisor.cancel_run(run_id)
        self.assertIn(run_id + ".final", result["cancelled"])
        self.assertEqual(self.wait_status(supervisor, run_id), "cancelled")
        self.assertTrue((self.data / "Supervisor" / "Runs" / run_id / "cancelled.json").is_file())
        self.assertEqual(model.active, 0)

    def test_desktop_lease_excludes_parallel_jobs_until_released(self):
        model = ScriptedModel({"subtasks": [{"id": "a", "instructions": "Write A."}]})
        supervisor = self.make(model)
        legacy = s.LegacyActorLease(supervisor.store, "task-1", lambda: time.time() + 600, background=False)
        self.assertTrue(legacy.acquire(wait_seconds=0))
        run_id = supervisor.submit_run("Write A.", review=False)["run_id"]
        time.sleep(0.6)
        self.assertEqual(supervisor.store.state(run_id + ".plan"), s.QUEUED)
        self.assertEqual(model.calls, 0)
        self.assertTrue(supervisor.health()["desktop_lease_held"])
        legacy.release("completed")
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")

    def test_jobs_of_an_exited_supervisor_are_recovered_at_start(self):
        model = ScriptedModel({"subtasks": [{"id": "a", "instructions": "Write A."}]})
        supervisor = self.make(model, start=False)
        run_id = supervisor.submit_run("Write A.")["run_id"]
        dead = "supervisor-999999-abcdef12"
        self.assertIsNotNone(supervisor.store.claim(dead, kinds={sv.PLAN_KIND}))
        with patch.object(sv, "_owner_dead", lambda owner: owner == dead):
            supervisor.start()
        attempts = supervisor.store.attempts(run_id + ".plan")
        self.assertEqual(attempts[0]["outcome"], "lease_lost")
        self.assertIn(supervisor.store.state(run_id + ".plan"), (s.QUEUED, s.RUNNING, s.SUCCEEDED))
        self.assertFalse(sv._owner_dead(f"supervisor-{os.getpid()}-abcdef12"))
        self.assertFalse(sv._owner_dead("legacy-supervisor-1"))


class Deduplication(SupervisorCase):
    def test_identical_active_runs_are_deduplicated_and_active_runs_are_bounded(self):
        supervisor = self.make(ScriptedModel(), start=False, max_active_runs=2)
        first = supervisor.submit_run("Summarize the project.", target=str(self.target), policy=sv.READ_ONLY)
        again = supervisor.submit_run("Summarize   the project. ", target=str(self.target), policy=sv.READ_ONLY)
        self.assertEqual(again, {"run_id": first["run_id"], "deduplicated": True, "status": "queued"})
        other = supervisor.submit_run(
            "Summarize the project.", target=str(self.target), policy=sv.READ_ONLY, review=False
        )
        self.assertNotEqual(other["run_id"], first["run_id"])
        with self.assertRaisesRegex(ValueError, "already active"):
            supervisor.submit_run("A third objective.")
        supervisor.cancel_run(first["run_id"])
        rerun = supervisor.submit_run("Summarize the project.", target=str(self.target), policy=sv.READ_ONLY)
        self.assertFalse(rerun["deduplicated"])
        self.assertNotEqual(rerun["run_id"], first["run_id"])


class ReviewRepairAndReceipts(SupervisorCase):
    def runs(self, run_id):
        return self.data / "Supervisor" / "Runs" / run_id

    def test_failed_review_gets_one_repair_and_a_fresh_review_then_later_cycles_skip(self):
        model = ScriptedModel(verdicts=[False, True])
        supervisor = self.make(model, max_repair_cycles=2)
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=True)["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")
        jobs = {job["id"]: job for job in supervisor.run_detail(run_id)["jobs"]}
        base = run_id + ".t01"
        self.assertEqual(sorted(jobs), sorted([base, base + ".review", base + ".fix1", base + ".fix1.review",
                                               base + ".fix2", base + ".fix2.review", run_id + ".final"]))
        self.assertEqual((jobs[base + ".review"]["passed"], jobs[base + ".fix1.review"]["passed"]), (False, True))
        self.assertFalse(jobs[base + ".fix1"]["skipped"])
        self.assertTrue(jobs[base + ".fix2"]["skipped"] and jobs[base + ".fix2.review"]["skipped"])
        self.assertEqual((model.reviews, model.repairs), (2, 1))  # skipped cycles send no request
        self.assertEqual(jobs[base + ".fix1"]["role"], "repairer")

        workers = self.runs(run_id) / "workers"
        self.assertEqual((workers / "t01" / "t01.md").read_text(encoding="utf-8"), "output of t01\nrepaired\n")
        receipt = common.read_json(workers / "t01-fix1-review" / "receipt.json")
        self.assertEqual(receipt["receipt_sha256"], sv.receipt_digest(receipt))
        self.assertEqual(receipt["subject_job"], base + ".fix1")
        self.assertEqual(receipt["work_jobs"], [base, base + ".fix1"])
        self.assertEqual([row["status"] for row in receipt["files"]], ["match"])
        self.assertEqual(receipt["files"][0]["sha256"], common.file_sha256(workers / "t01" / "t01.md"))

        report = common.read_json(self.runs(run_id) / "final" / "report.json")
        row = report["subtasks"][0]
        self.assertEqual((row["accepted"], row["repairs_used"], row["stale_review"]), (True, 1, False))
        self.assertEqual(row["receipt_sha256"], receipt["receipt_sha256"])
        self.assertEqual((report["metrics"]["accepted"], report["metrics"]["repairs_used"]), (1, 1))
        self.assertIn("Repair cycles: 1", (self.runs(run_id) / "final" / "report.md").read_text(encoding="utf-8"))

    def test_repair_cycles_are_bounded_and_an_unrepaired_subtask_needs_attention(self):
        model = ScriptedModel(verdicts=[False] * 10)
        supervisor = self.make(model, max_repair_cycles=1)
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=True)["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "needs_attention")
        self.assertEqual((model.reviews, model.repairs), (2, 1))
        self.assertEqual(supervisor.run_detail(run_id)["progress"]["rejected"], 1)
        with self.assertRaises(ValueError):
            s.validate_scheduler_config({"enabled": True, "multi_agent": {"max_repair_cycles": 4}})

    def test_repair_cycles_are_fixed_per_run_and_dependents_wait_for_the_repaired_output(self):
        plan = {"subtasks": [{"id": "a", "instructions": "Write A."},
                             {"id": "b", "instructions": "Use A.", "depends_on": ["a"]}]}
        supervisor = self.make(ScriptedModel(plan), start=False, max_repair_cycles=1)
        run_id = supervisor.submit_run("Write and use A.")["run_id"]
        lease = supervisor.store.claim("test-worker", kinds={sv.PLAN_KIND})
        supervisor._plan(lease.payload, SimpleNamespace(lease=lease, should_stop=lambda: False))
        second = supervisor.store.get(run_id + ".t02")
        self.assertEqual(second["depends_on"], sorted([run_id + ".plan", run_id + ".t01.fix1.review"]))
        supervisor.max_repairs = 3  # a config change must not alter a replayed plan
        supervisor._plan(lease.payload, SimpleNamespace(lease=lease, should_stop=lambda: False))
        self.assertIsNone(supervisor.store.get(run_id + ".t01.fix2"))

    def test_files_changed_after_the_worker_reported_them_fail_review_without_a_model_request(self):
        model = ScriptedModel()
        supervisor = self.make(model, start=False)
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=True)["run_id"]
        self.drive(supervisor, sv.EXECUTE_KIND)
        note = self.runs(run_id) / "workers" / "t01" / "t01.md"
        note.write_text("edited elsewhere\n", encoding="utf-8")
        calls = model.calls
        review = self.drive(supervisor, sv.REVIEW_KIND)
        self.assertEqual(model.calls, calls)
        self.assertEqual((review["passed"], review["deterministic"], review["provider_idle"]), (False, True, True))
        self.assertIn("changed since it was reported", review["findings"][0])
        self.assertEqual(review["receipt"]["files"][0]["status"], "changed")
        self.drive(supervisor, sv.FINALIZE_KIND)
        self.assertEqual(supervisor.run_status(supervisor._load_run(run_id)), "needs_attention")

    def test_a_review_of_files_that_changed_afterwards_is_stale_and_not_accepted(self):
        supervisor = self.make(ScriptedModel(), start=False)
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=True)["run_id"]
        self.drive(supervisor, sv.EXECUTE_KIND)
        self.assertTrue(self.drive(supervisor, sv.REVIEW_KIND)["passed"])
        (self.runs(run_id) / "workers" / "t01" / "t01.md").write_text("changed after review\n", encoding="utf-8")
        result = self.drive(supervisor, sv.FINALIZE_KIND)
        self.assertEqual((result["status"], result["stale_reviews"], result["accepted"]), ("needs_attention", 1, 0))
        row = common.read_json(self.runs(run_id) / "final" / "report.json")["subtasks"][0]
        self.assertTrue(row["stale_review"])
        self.assertIn("changed since it was reported", row["stale_files"][0])
        self.assertIn("Stale review", (self.runs(run_id) / "final" / "report.md").read_text(encoding="utf-8"))

    def test_unreviewed_output_changed_before_finalization_is_rejected(self):
        supervisor = self.make(ScriptedModel(), start=False)
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=False)["run_id"]
        self.drive(supervisor, sv.EXECUTE_KIND)
        (self.runs(run_id) / "workers" / "t01" / "t01.md").write_text("changed", encoding="utf-8")
        result = self.drive(supervisor, sv.FINALIZE_KIND)
        self.assertEqual((result["status"], result["accepted"]), ("needs_attention", 0))

    def test_artifact_verification_limit_is_not_silent(self):
        records = [{"path": "missing", "sha256": "x"}] * (sv.MAX_VERIFIED_FILES + 1)
        rows, problems = sv.verify_artifacts(records)
        self.assertEqual(len(rows), sv.MAX_VERIFIED_FILES)
        self.assertIn("Artifact verification limit exceeded", problems[0])

    def test_cancelling_a_run_during_a_repair_stops_the_request_and_blocks_the_chain(self):
        model = ScriptedModel(verdicts=[False], block_repairs=True)
        supervisor = self.make(model, max_repair_cycles=1)
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=True)["run_id"]
        self.assertTrue(model.blocking.wait(20))
        supervisor.cancel_run(run_id)
        self.assertEqual(self.wait_status(supervisor, run_id), "cancelled")
        self.assertEqual(supervisor.store.state(run_id + ".t01.fix1"), s.CANCELLED)
        self.assertIn(supervisor.store.state(run_id + ".t01.fix1.review"), (s.CANCELLED, s.BLOCKED))
        self.assertEqual(model.active, 0)


class BacklogUsageAndOutages(SupervisorCase):
    def test_backlog_runs_only_explicit_items_in_a_bounded_window_without_starving_other_runs(self):
        model = ScriptedModel(delay=0.15)
        supervisor = self.make(model, start=False, backlog_window=1, max_backlog_items=3)
        self.provider_limit(supervisor, 2)
        for bad in ([], ["a", "b", "c", "d"], [{"instructions": "x", "tools": ["shell"]}], "text",
                    [{"id": "a", "instructions": "x", "depends_on": ["zz"]}]):
            with self.subTest(backlog=bad), self.assertRaises(ValueError):
                supervisor.submit_run("Do the backlog.", mode="backlog", backlog=bad, review=False)
        with self.assertRaises(ValueError):
            supervisor.submit_run("Do it.", mode="plan", backlog=["x"])
        self.assertEqual(supervisor.store.list_jobs(), [])

        backlog = supervisor.submit_run(
            "Do the backlog.", mode="backlog", review=False,
            backlog=["Write item one.", "Write item two.", {"id": "c", "instructions": "Write item three."}],
        )["run_id"]
        other = supervisor.submit_run("Write a separate note.", mode="direct", review=False)["run_id"]
        supervisor.start()
        self.assertEqual(self.wait_status(supervisor, backlog), "completed")
        self.assertEqual(self.wait_status(supervisor, other), "completed")

        roles = [job["role"] for job in supervisor.run_detail(backlog)["jobs"]]
        self.assertEqual(sorted(roles), ["finalize", "worker", "worker", "worker"])  # no planner, nothing invented
        spans = []
        for sid in ("t01", "t02", "t03"):
            attempt = supervisor.store.attempts(f"{backlog}.{sid}")[-1]
            spans.append((attempt["claimed_at"], attempt["finished_at"]))
        for first, second in zip(spans, spans[1:], strict=False):
            self.assertFalse(self.overlapped(first, second), spans)  # window of one
        other_start = supervisor.store.attempts(other + ".t01")[0]["claimed_at"]
        self.assertLess(other_start, spans[-1][0])  # the later run did not wait for the whole backlog

    def test_usage_is_summed_only_from_provider_reports(self):
        reported = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        supervisor = self.make(ScriptedModel(usage=reported))
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=False)["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")
        worker = supervisor.store.get(run_id + ".t01")["result"]["usage"]
        self.assertEqual(worker, {"requests": 3, "requests_with_usage": 3, "prompt_tokens": 30,
                                  "completion_tokens": 15, "total_tokens": 45,
                                  "field_requests": dict.fromkeys(sv.USAGE_FIELDS, 3)})
        detail = supervisor.run_detail(run_id)
        self.assertEqual((detail["usage"]["total_tokens"], detail["usage"]["complete"]), (45, True))
        dashboard = supervisor.status()["dashboard"]
        self.assertEqual((dashboard["usage"]["total_tokens"], dashboard["accepted"]), (45, 1))

        meter = sv.UsageMeter()
        meter.add(None)
        meter.add({"prompt_tokens": "9", "completion_tokens": True})
        self.assertEqual(meter.as_dict()["total_tokens"], None)  # never estimated
        meter.add({"prompt_tokens": 2, "completion_tokens": 3})
        merged = sv.merge_usage([meter.as_dict(), None, {"requests": 1, "requests_with_usage": 0}])
        self.assertEqual((merged["requests"], merged["total_tokens"], merged["complete"]), (4, 5, False))

    def test_rate_limited_requests_cool_the_provider_down_and_the_job_retries_after_retry_after(self):
        limit = sv.ProviderHTTPError(429, {"Retry-After": "1"}, '{"error": "Rate limit reached"}')
        supervisor = self.make(ScriptedModel(failures=[limit]),
                               scheduler={"backoff_base_seconds": 1, "backoff_max_seconds": 2})
        run_id = supervisor.submit_run("Write a note.", mode="direct", review=False)["run_id"]
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")
        attempts = supervisor.store.attempts(run_id + ".t01")
        self.assertEqual([a["error_category"] for a in attempts], [s.RATE_LIMITED, None])
        self.assertGreaterEqual(attempts[1]["claimed_at"] - attempts[0]["finished_at"], 0.9)
        provider = supervisor.store.provider_status("lmstudio")
        self.assertGreater(provider["cooldown_until"], 0)
        self.assertIsNone(provider["blocked_reason"])

    def test_jobs_that_send_no_request_do_not_raise_the_provider_limit(self):
        folder = self.root / "ws"
        folder.mkdir()
        cfg = s.validate_scheduler_config({"enabled": True, "providers": {"p": {"max_concurrency": 4}}})
        store = s.JobStore(self.root / "idle.sqlite3", config=cfg)
        limits = []
        for key, result in (("idle", {"provider_idle": True}), ("used", {})):
            store.submit("work", {}, idempotency_key=key, deadline=time.time() + 60,
                         workspace=str(folder), provider="p")
            store.complete(store.claim("w"), result)
            limits.append(store.provider_status("p")["current_limit"])
        self.assertEqual(limits, [1, 2])


class RestartAndDuplicates(SupervisorCase):
    def test_restart_resumes_an_interrupted_cancellation_and_runs_durable_queued_work(self):
        first = self.make(ScriptedModel(), start=False)
        doomed = first.submit_run("Write note one.", mode="direct", review=False)["run_id"]
        kept = first.submit_run("Write note two.", mode="direct", review=False)["run_id"]
        # The process exited inside cancel_run: marker written, jobs untouched.
        common.atomic_json(self.data / "Supervisor" / "Runs" / doomed / "cancelled.json",
                           {"at": time.time(), "reason": "Run cancelled by request."})
        first.shutdown(2)

        second = self.make(ScriptedModel())
        self.assertEqual(self.wait_status(second, kept), "completed")
        self.assertEqual(second.run_status(second._load_run(doomed)), "cancelled")
        self.assertEqual(second.store.state(doomed + ".t01"), s.CANCELLED)
        self.assertGreaterEqual(second.health()["reconciled_at_start"]["cancellations_resumed"], 1)

    def test_duplicate_submissions_and_merged_plan_items_are_counted(self):
        plan = {"subtasks": [{"id": "a", "instructions": "Write A."}, {"id": "b", "instructions": " write  a. "}]}
        supervisor = self.make(ScriptedModel(plan), start=False)
        run_id = supervisor.submit_run("Write A.", review=False)["run_id"]
        self.assertTrue(supervisor.submit_run("Write   A.", review=False)["deduplicated"])
        supervisor.start()
        self.assertEqual(self.wait_status(supervisor, run_id), "completed")
        progress = supervisor.run_detail(run_id)["progress"]
        self.assertEqual((progress["duplicate_submissions"], progress["duplicates_merged"]), (1, 1))
        metrics = common.read_json(self.data / "Supervisor" / "Runs" / run_id / "final" / "report.json")["metrics"]
        self.assertEqual((metrics["duplicate_submissions"], metrics["duplicates_merged"], metrics["accepted"]),
                         (1, 1, 1))


class StoreAdditions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        cfg = s.validate_scheduler_config({"enabled": True, "max_parallel_jobs": 4})
        self.store = s.JobStore(self.root / "db.sqlite3", config=cfg)

    def test_waiting_desktop_job_is_reserved_against_kind_filtered_dispatchers(self):
        folder = self.root / "ws"
        folder.mkdir()
        self.store.submit("agent_execute", {}, idempotency_key="work", deadline=time.time() + 600,
                          workspace=str(folder))
        legacy = self.store.submit(s.LEGACY_KIND, {}, idempotency_key="desk", deadline=time.time() + 600,
                                   priority=1000, capabilities=s.LEGACY_CAPABILITIES)
        self.assertIsNone(self.store.claim("dispatcher", kinds={"agent_execute"}))
        lease = self.store.claim("legacy", job_ids={legacy}, max_parallel=10**6)
        self.assertEqual(lease.job_id, legacy)
        self.store.complete(lease, {})
        self.assertIsNotNone(self.store.claim("dispatcher", kinds={"agent_execute"}))

    def test_stale_queued_desktop_jobs_can_be_cleared_and_summaries_filter_by_prefix(self):
        stale = self.store.submit(s.LEGACY_KIND, {}, idempotency_key="stale", deadline=time.time() + 600,
                                  capabilities=s.LEGACY_CAPABILITIES)
        self.assertEqual(self.store.cancel_queued(s.LEGACY_KIND, "old"), 1)
        self.assertEqual(self.store.state(stale), s.CANCELLED)
        folder = self.root / "ws"
        folder.mkdir()
        self.store.submit("work", {"n": 1}, idempotency_key="a", job_id="run_1.a",
                          deadline=time.time() + 60, workspace=str(folder))
        self.store.submit("work", {"n": 2}, idempotency_key="b", job_id="runX1.b",
                          deadline=time.time() + 60, workspace=str(folder), depends_on=["run_1.a"])
        # "_" is a LIKE wildcard; the prefix must still match literally.
        self.assertEqual([job["id"] for job in self.store.job_summaries("run_1.")], ["run_1.a"])
        self.assertEqual(self.store.job_summaries("runX1.")[0]["depends_on"], ["run_1.a"])
        self.assertEqual(self.store.state_counts(), {s.CANCELLED: 1, s.QUEUED: 2})
        with self.assertRaises(ValueError):
            self.store.job_summaries("bad prefix%")

    def test_multi_agent_settings_are_opt_in_and_validated(self):
        defaults = s.validate_scheduler_config({"enabled": True})
        self.assertFalse(defaults["multi_agent"]["enabled"])
        for agents in ({"unknown": 1}, {"api_key": "x"}, {"max_subtasks": 99}, {"enabled": "yes"},
                       {"job_timeout_seconds": 5}, "on"):
            with self.subTest(agents=agents), self.assertRaises(ValueError):
                s.validate_scheduler_config({"enabled": True, "multi_agent": agents})
        cfg = {**copy.deepcopy(common.DEFAULT_SETTINGS), "scheduler": {"enabled": True}}
        self.assertIsNone(sv.supervisor_from_settings(cfg, self.root, settings_fn=dict, model_fn=dict))


class ToolLoop(unittest.TestCase):
    def test_replies_without_tools_end_the_job_instead_of_looping(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            workspace = Path(td)
            policy = sv.PathPolicy.from_claims(workspace, s.effective_claims(td, [], ["core"]))
            scope = sv.WorkerScope(SimpleNamespace(should_stop=lambda: False), 60)
            tools = sv.WorkerTools(policy, scope, role="worker")
            client = Mock()
            client.complete.return_value = {"content": "I will do it later.", "tool_calls": []}
            messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
            with self.assertRaises(s.JobFailure) as caught:
                sv.tool_loop(client, {"model": "m", "context": 8192}, messages, tools, scope, max_steps=10)
            self.assertEqual(caught.exception.failure.category, s.PERMANENT)
            self.assertEqual(client.complete.call_count, 3)

    def test_trimming_keeps_task_and_whole_tool_steps(self):
        head = [{"role": "system", "content": "s"}, {"role": "user", "content": "task"}]
        steps = []
        for n in range(30):
            steps += [{"role": "assistant", "content": "", "tool_calls": [call("read_file", f"c{n}", path="x")]},
                      {"role": "tool", "tool_call_id": f"c{n}", "content": "y" * 500}]
        trimmed = sv.trim_messages(head + steps, 4000)
        self.assertEqual(trimmed[0], head[0])
        self.assertIn("trimmed", trimmed[1]["content"])
        self.assertEqual(trimmed[2]["role"], "assistant")
        self.assertEqual(trimmed[-1]["tool_call_id"], "c29")
        self.assertLess(len(trimmed), len(head) + len(steps))
        again = sv.trim_messages(trimmed + steps[:2], 4000)  # the loop trims every step
        self.assertEqual(again[1]["content"].count("trimmed to fit"), 1)


class ClientTransport(unittest.TestCase):
    def serve(self, handler):
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def close():
            server.shutdown()
            server.server_close()
            thread.join(3)

        self.addCleanup(close)
        return f"http://127.0.0.1:{server.server_port}/v1"

    @staticmethod
    def client(base, **changes):
        cfg = {**copy.deepcopy(common.DEFAULT_SETTINGS), "api_base": base, **changes}
        return sv.OpenAICompatibleClient(lambda: cfg, lambda: {"model": "m", "context": 8192})

    @staticmethod
    def scope(stop=None):
        stop = stop or threading.Event()
        return sv.WorkerScope(SimpleNamespace(should_stop=stop.is_set), 60)

    def test_tool_calls_parse_and_rate_limits_keep_retry_after(self):
        received = []

        class Replies(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append((self.path, body, self.headers.get("Authorization")))
                if body["messages"][0]["content"] == "limit":
                    data, status = b'{"error": {"message": "Rate limit reached"}}', 429
                else:
                    status = 200
                    data = json.dumps({"choices": [{"finish_reason": "tool_calls", "message": {
                        "content": None,
                        "tool_calls": [{"id": "x", "type": "function", "function": {
                            "name": "finish", "arguments": {"status": "completed", "summary": "ok"}}}],
                    }}], "usage": {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15}}).encode()
                self.send_response(status)
                if status == 429:
                    self.send_header("Retry-After", "7")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_):
                pass

        client = self.client(self.serve(Replies), request_overrides={"stream": True, "seed": 3})
        reply = client.complete("m", [{"role": "system", "content": "hi"}], [sv.FINISH_TOOL], self.scope())
        self.assertEqual(reply["tool_calls"][0]["function"]["name"], "finish")
        self.assertEqual(json.loads(reply["tool_calls"][0]["function"]["arguments"])["summary"], "ok")
        self.assertEqual(reply["usage"], {"prompt_tokens": 11, "completion_tokens": 4, "total_tokens": 15})
        path, body, auth = received[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual((body["stream"], body["seed"], body["tool_choice"]), (False, 3, "auto"))
        self.assertIsNone(auth)  # workers hold and send no credentials
        with self.assertRaises(sv.ProviderHTTPError) as caught:
            client.complete("m", [{"role": "system", "content": "limit"}], None, self.scope())
        failure = s.classify_exception(caught.exception)
        self.assertEqual((failure.category, failure.retry_after), (s.RATE_LIMITED, 7.0))

    def test_stop_and_wall_limit_abort_an_in_flight_request(self):
        release = threading.Event()

        class Slow(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                release.wait(15)
                with_body = b'{"choices": []}'
                try:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(with_body)))
                    self.end_headers()
                    self.wfile.write(with_body)
                except OSError:
                    pass

            def log_message(self, *_):
                pass

        base = self.serve(Slow)
        self.addCleanup(release.set)
        stop = threading.Event()
        timer = threading.Timer(0.3, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with self.assertRaises(s.JobCancelled):
            self.client(base).complete("m", [{"role": "user", "content": "x"}], None, self.scope(stop))
        self.assertLess(time.monotonic() - started, 4)

        started = time.monotonic()
        with self.assertRaises(TimeoutError) as caught:
            self.client(base, prediction_timeout_seconds=1.5).complete(
                "m", [{"role": "user", "content": "x"}], None, self.scope()
            )
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(s.classify_exception(caught.exception).category, s.TRANSIENT)
        self.assertEqual(self.request_threads(), [])

    @staticmethod
    def request_threads():
        return [t for t in threading.enumerate() if t.name == "model-request" and t.is_alive()]

    COMPLETION = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "done"}}]}).encode()

    def test_stalled_body_after_headers_is_abortable_and_bounded_by_the_read_timeout(self):
        # HTTP/1.0: http.client hands the socket to the response once headers
        # arrive, so the stop must work without connection.sock.
        release = threading.Event()
        body = self.COMPLETION

        class Stalled(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body[:10])
                    self.wfile.flush()
                    release.wait(15)
                    self.wfile.write(body[10:])
                except OSError:
                    pass

            def log_message(self, *_):
                pass

        base = self.serve(Stalled)
        self.addCleanup(release.set)
        stop = threading.Event()
        timer = threading.Timer(0.5, stop.set)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with self.assertRaises(s.JobCancelled):
            self.client(base).complete("m", [{"role": "user", "content": "x"}], None, self.scope(stop))
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(self.request_threads(), [])  # the request ended before the slot was released

        started = time.monotonic()
        with self.assertRaises(TimeoutError) as caught:  # server silence beyond the read timeout
            self.client(base, stream_read_timeout_seconds=1).complete(
                "m", [{"role": "user", "content": "x"}], None, self.scope()
            )
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("sent nothing", str(caught.exception))
        self.assertEqual(s.classify_exception(caught.exception).category, s.TRANSIENT)

    def test_slow_but_steady_responses_are_not_cut_off_by_the_stop_poll(self):
        body = self.COMPLETION

        class Trickle(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                time.sleep(0.6)  # headers later than several poll slices
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                third = len(body) // 3 + 1
                for start in range(0, len(body), third):
                    self.wfile.write(body[start:start + third])
                    self.wfile.flush()
                    time.sleep(0.6)

            def log_message(self, *_):
                pass

        base = self.serve(Trickle)
        # Each silence (0.6 s) is longer than a poll slice but shorter than the
        # 1 s read timeout, so the response must complete.
        reply = self.client(base, stream_read_timeout_seconds=1).complete(
            "m", [{"role": "user", "content": "x"}], None, self.scope()
        )
        self.assertEqual(reply["content"], "done")
        self.assertIsNone(reply["usage"])  # not reported, not guessed
        self.assertLess(sv.READ_POLL_SECONDS, 0.6)


class AgentIntegration(SupervisorCase):
    def handler(self, path, data=None):
        import agent

        request = agent.Handler.__new__(agent.Handler)
        body = json.dumps(data if data is not None else {}).encode()
        request.rfile = io.BytesIO(body)
        request.headers = {"Content-Length": str(len(body)), "Host": f"127.0.0.1:{agent.PORT}"}
        request.path = path
        request.send = Mock()
        return request

    def test_routes_report_disabled_parallel_runs(self):
        import agent

        with patch.object(agent, "SUPERVISOR", None), patch.object(agent, "SUPERVISOR_ERROR", ""):
            status = self.handler("/api/supervisor")
            status.do_GET()
            self.assertEqual(status.send.call_args.args, (200, {"enabled": False, "error": None}))
            start = self.handler("/api/supervisor/start", {"objective": "x"})
            start.post_action()
            self.assertEqual(start.send.call_args.args[0], 400)
            self.assertIn("not enabled", start.send.call_args.args[1]["error"])

    def test_start_status_detail_guard_and_cancel_routes(self):
        import agent

        supervisor = self.make(ScriptedModel(), start=False)
        with patch.object(agent, "SUPERVISOR", supervisor):
            start = self.handler("/api/supervisor/start", {
                "objective": "Write notes.", "policy": "isolated", "mode": "direct",
                "review": False, "hours": 1,
            })
            start.post_action()
            self.assertEqual(start.send.call_args.args[0], 200, start.send.call_args)
            run_id = start.send.call_args.args[1]["run_id"]

            status = self.handler("/api/supervisor")
            status.do_GET()
            state = status.send.call_args.args[1]
            self.assertTrue(state["enabled"])
            self.assertEqual((state["runs"][0]["id"], state["runs"][0]["status"]), (run_id, "queued"))
            self.assertEqual(sorted(job["role"] for job in state["runs"][0]["jobs"]), ["finalize", "worker"])
            self.assertEqual(state["providers"][0]["name"], "lmstudio")

            detail = self.handler(f"/api/supervisor/run/{run_id}")
            detail.do_GET()
            self.assertEqual(detail.send.call_args.args[0], 200)
            missing = self.handler("/api/supervisor/run/" + "0" * 32)
            missing.do_GET()
            self.assertEqual(missing.send.call_args.args[0], 404)

            for body in ({"objective": "x", "provider": "other"}, {"objective": 5},
                         {"objective": "x", "review": "yes"}):
                bad = self.handler("/api/supervisor/start", body)
                bad.post_action()
                self.assertEqual(bad.send.call_args.args[0], 400, body)
            bad_cancel = self.handler("/api/supervisor/cancel", {"job_id": "nope.job"})
            bad_cancel.post_action()
            self.assertEqual(bad_cancel.send.call_args.args[0], 400)

            with patch.object(agent, "ACTIVE", None), self.assertRaisesRegex(ValueError, "parallel runs"):
                agent.save_connection({"provider": "lmstudio", "api_base": "http://127.0.0.1:1234/v1",
                                       "preferred_model": ""})

            cancel = self.handler("/api/supervisor/cancel", {"run_id": run_id})
            cancel.post_action()
            self.assertEqual(cancel.send.call_args.args[0], 200)
            self.assertEqual(supervisor.run_status(supervisor._load_run(run_id)), "cancelled")

    def test_supervisor_host_is_opt_in_and_clears_stale_desktop_reservations(self):
        import agent

        cfg = {**copy.deepcopy(common.DEFAULT_SETTINGS),
               "scheduler": {"enabled": True, "multi_agent": {"enabled": True}}}
        store = s.JobStore(s.database_path(self.data), config=s.scheduler_config(cfg))
        stale = store.submit(s.LEGACY_KIND, {"task_id": "old"}, idempotency_key="stale",
                             deadline=time.time() + 600, priority=1000, capabilities=s.LEGACY_CAPABILITIES)
        with (
            patch.object(agent, "settings", return_value=cfg),
            patch.object(agent, "DATA_ROOT", self.data),
            patch.object(agent, "SUPERVISOR", None),
            patch.object(agent, "SUPERVISOR_ERROR", ""),
        ):
            host = agent.start_supervisor()
            try:
                self.assertIsNotNone(host)
                self.assertTrue(host.alive)
                self.assertEqual(store.state(stale), s.CANCELLED)
                self.assertTrue(agent.supervisor_status()["enabled"])
            finally:
                host.shutdown(5)
        for settings_value in (
            copy.deepcopy(common.DEFAULT_SETTINGS),
            {**copy.deepcopy(common.DEFAULT_SETTINGS), "scheduler": {"enabled": True}},
        ):
            with (
                patch.object(agent, "settings", return_value=settings_value),
                patch.object(agent, "DATA_ROOT", self.data),
                patch.object(agent, "SUPERVISOR", None),
            ):
                self.assertIsNone(agent.start_supervisor())
                self.assertIsNone(agent.SUPERVISOR)
        broken = {**copy.deepcopy(common.DEFAULT_SETTINGS),
                  "scheduler": {"enabled": True, "multi_agent": {"enabled": True, "api_key": "x"}}}
        with (
            patch.object(agent, "settings", return_value=broken),
            patch.object(agent, "DATA_ROOT", self.data),
            patch.object(agent, "SUPERVISOR", None),
            patch.object(agent, "SUPERVISOR_ERROR", ""),
        ):
            self.assertIsNone(agent.start_supervisor())
            self.assertIn("unavailable", agent.SUPERVISOR_ERROR)
            self.assertEqual(agent.supervisor_status()["enabled"], False)

    def test_desktop_task_waits_long_enough_for_bounded_parallel_jobs(self):
        import agent

        task = self.data / "Tasks" / "abc"
        task.mkdir(parents=True)
        common.atomic_json(task / "task.json", {"id": "abc", "deadline": time.time() + 600})
        cfg = {**copy.deepcopy(common.DEFAULT_SETTINGS),
               "scheduler": {"enabled": True, "multi_agent": {"enabled": True, "job_timeout_seconds": 600}}}
        with (
            patch.object(agent, "settings", return_value=cfg),
            patch.object(agent, "DATA_ROOT", self.data),
            patch.object(agent, "STOP", threading.Event()),
            patch.object(agent, "log"),
            patch.object(s.LegacyActorLease, "acquire", autospec=True, return_value=True) as acquire,
        ):
            agent.acquire_pc_lease(task)
        self.assertEqual(acquire.call_args.kwargs["wait_seconds"], 600 + 2 * 120 + 5)


if __name__ == "__main__":
    unittest.main()
