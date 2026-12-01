"""Independent steps inside one run run concurrently (ready-set scheduler). Offline: fake tools and local.wait only."""

import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import engine as engine_mod
from proteinrouter.flow.catalog import Catalog, Param, Result, StepError, Tool
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import local


def spec(*steps, **extra):
    return {"spec_version": "0.1", "name": "par", "steps": list(steps), **extra}


class Probe:
    """Records what the fake handlers did, thread-safely."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.events: list[tuple[str, str]] = []  # (kind, label) in the order they happened
        self.active = 0
        self.peak = 0
        self.release = threading.Event()
        self.barrier = None

    def log(self, kind: str, label: str) -> None:
        with self.lock:
            self.events.append((kind, label))

    def enter(self, label: str) -> None:
        with self.lock:
            self.events.append(("start", label))
            self.active += 1
            self.peak = max(self.peak, self.active)

    def leave(self, label: str) -> None:
        with self.lock:
            self.events.append(("end", label))
            self.active -= 1

    def started(self) -> list[str]:
        return [lbl for kind, lbl in self.events if kind == "start"]

    def index(self, kind: str, label: str) -> int:
        return self.events.index((kind, label))


PROBE = Probe()


def _sleep(args, ctx):
    label = args["label"]
    PROBE.enter(label)
    try:
        end = time.monotonic() + float(args.get("seconds", 0.05))
        while time.monotonic() < end:
            if ctx.cancelled():
                raise StepError("cancelled")
            time.sleep(0.01)
        return Result({"label": label, "x": label})
    finally:
        PROBE.leave(label)


def _meet(args, ctx):
    """Only returns when `parties` handlers are inside at the same time: proves true concurrency without timing."""
    label = args["label"]
    PROBE.enter(label)
    try:
        PROBE.barrier.wait(timeout=5)
    except threading.BrokenBarrierError:
        raise StepError("did not run concurrently") from None
    finally:
        PROBE.leave(label)
    return Result({"label": label, "x": label})


def _fail(args, ctx):
    label = args["label"]
    PROBE.enter(label)
    try:
        time.sleep(float(args.get("seconds", 0.05)))
        raise StepError(f"boom {label}")
    finally:
        PROBE.leave(label)


def _block(args, ctx):
    """Runs until released or cancelled."""
    label = args["label"]
    PROBE.enter(label)
    try:
        while not PROBE.release.is_set():
            if ctx.cancelled():
                raise StepError("cancelled")
            time.sleep(0.01)
        return Result({"label": label, "x": label})
    finally:
        PROBE.leave(label)


def _cost(args, ctx):
    PROBE.log("call", args["label"])
    return Result({"label": args["label"], "x": args["label"]})


def _ids(spec_steps):
    return [s["id"] for s in spec_steps]


def fake_catalog() -> Catalog:
    lab = Param("label", "string", "label", required=True)
    sec = Param("seconds", "number", "seconds", default=0.05)
    ret = {"label": "l", "x": "x"}
    return Catalog(
        [
            Tool("t.sleep", "sleep", "ok", (lab, sec), ret, handler=_sleep),
            Tool("t.meet", "meet", "ok", (lab,), ret, handler=_meet),
            Tool("t.fail", "fail", "ok", (lab, sec), ret, handler=_fail),
            Tool("t.block", "block", "ok", (lab,), ret, handler=_block),
            Tool("t.cost", "cost", "ok", (lab,), ret, cost_usd=0.4, handler=_cost),
            Tool("t.approve", "approval", "ok", (lab, sec), ret, handler=_sleep, requires_approval=True),
            local.TOOLS[0],  # local.wait
        ]
    )


def step(sid, tool="t.sleep", needs=None, **args):
    args.setdefault("label", sid)
    s = {"id": sid, "tool": tool, "args": args}
    if needs:
        s["needs"] = needs
    return s


class Base(unittest.TestCase):
    def setUp(self):
        PROBE.reset()
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RunStore(self.tmp.name, fake_catalog(), 5.0)
        self.ex = Executor(self.store)

    def tearDown(self):
        PROBE.release.set()
        self.tmp.cleanup()

    def create(self, s, inputs=None):
        run_id, _ = self.store.create(s, inputs or {})
        return run_id

    def run_spec(self, s, inputs=None):
        run_id = self.create(s, inputs)
        return run_id, self.ex.execute(run_id)

    def events(self, run_id):
        return self.store.bus.read(0, run_id, limit=5000)[0]


class ConcurrencyTest(Base):
    def test_independent_steps_run_concurrently(self):
        PROBE.barrier = threading.Barrier(3)
        run_id, state = self.run_spec(spec(step("a", "t.meet"), step("b", "t.meet"), step("c", "t.meet")))
        self.assertEqual(state["status"], "succeeded", state)
        self.assertEqual(PROBE.peak, 3)

    def test_three_one_second_waits_take_about_one_second(self):
        s = spec(*[{"id": f"w{i}", "tool": "local.wait", "args": {"seconds": 1}} for i in range(3)])
        t0 = time.monotonic()
        _, state = self.run_spec(s)
        wall = time.monotonic() - t0
        self.assertEqual(state["status"], "succeeded", state)
        self.assertLess(wall, 2.2, f"three independent 1s waits took {wall:.2f}s (serial would be ~3s)")

    def test_parallel_cap_is_respected(self):
        self.ex.max_parallel_steps = 2
        s = spec(*[step(f"s{i}", seconds=0.15) for i in range(6)])
        _, state = self.run_spec(s)
        self.assertEqual(state["status"], "succeeded", state)
        self.assertEqual(PROBE.peak, 2)

    def test_default_cap_is_four(self):
        self.assertEqual(engine_mod.DEFAULT_PARALLEL_STEPS, 4)
        self.assertEqual(Executor(self.store).max_parallel_steps, 4)
        s = spec(*[step(f"s{i}", seconds=0.15) for i in range(8)])
        _, state = self.run_spec(s)
        self.assertEqual(state["status"], "succeeded", state)
        self.assertEqual(PROBE.peak, 4)

    def test_env_override_and_clamp(self):
        with mock.patch.dict(os.environ, {"FLOW_MAX_PARALLEL_STEPS": "1"}):
            ex = Executor(self.store)
            self.assertEqual(ex.max_parallel_steps, 1)
            _, state = (lambda rid: (rid, ex.execute(rid)))(self.create(spec(*[step(f"s{i}", seconds=0.05) for i in range(3)])))
            self.assertEqual(state["status"], "succeeded")
            self.assertEqual(PROBE.peak, 1)
        for raw, want in (("0", 1), ("-3", 1), ("junk", 4), ("999", engine_mod.MAX_PARALLEL_STEPS_CEILING), ("", 4)):
            with mock.patch.dict(os.environ, {"FLOW_MAX_PARALLEL_STEPS": raw}):
                self.assertEqual(Executor(self.store).max_parallel_steps, want, raw)


class DependencyTest(Base):
    def test_needs_and_implicit_refs_are_respected(self):
        s = spec(
            step("a", seconds=0.1),
            step("b", needs=["a"], seconds=0.1),  # explicit needs
            step("c", seconds=0.1),  # independent, runs beside a
            {"id": "d", "tool": "t.sleep", "args": {"label": "${steps.b.x}", "seconds": 0.05}},  # implicit dependency on b
            {"id": "e", "tool": "t.sleep", "args": {"label": "e", "seconds": 0.05}, "needs": ["c", "d"]},
        )
        _, state = self.run_spec(s)
        self.assertEqual(state["status"], "succeeded", state)
        ev = PROBE.events
        i = PROBE.index
        self.assertLess(i("end", "a"), i("start", "b"))
        self.assertEqual(state["steps"]["d"]["status"], "done")
        starts = [lbl for kind, lbl in ev if kind == "start"]
        ends = [lbl for kind, lbl in ev if kind == "end"]
        # a and c overlap (both start before either ends)
        self.assertLess(i("start", "c"), i("end", "a"))
        self.assertLess(i("start", "a"), i("end", "c"))
        # d (labelled "b" because of ${steps.b.x}) starts only after the first b has ended
        b_ends = [n for n, e in enumerate(ev) if e == ("end", "b")]
        b_starts = [n for n, e in enumerate(ev) if e == ("start", "b")]
        self.assertEqual(len(b_starts), 2)
        self.assertLess(b_ends[0], b_starts[1])
        # e starts after c and d ended
        self.assertLess(max(b_ends[-1], i("end", "c")), i("start", "e"))
        self.assertEqual(sorted(starts), sorted(ends))

    def test_plan_needs_is_what_the_scheduler_uses(self):
        s = spec(step("a"), {"id": "b", "tool": "t.sleep", "args": {"label": "${steps.a.x}"}})
        from proteinrouter.flow import spec as specmod

        rep = specmod.validate(s, self.store.catalog, {}, 5.0, self.store.limits)
        self.assertEqual({p["id"]: p["needs"] for p in rep["plan"]["steps"]}, {"a": [], "b": ["a"]})


class FailureTest(Base):
    def test_failure_stops_new_dispatch_and_reports_first_error(self):
        self.ex.max_parallel_steps = 3
        s = spec(
            step("f1", "t.fail", seconds=0.1),
            step("slow", seconds=0.6),
            step("f2", "t.fail", seconds=0.3),  # fails later, while f1's failure is already known
            step("later1", seconds=0.05),
            step("later2", seconds=0.05),
            step("child", needs=["slow"]),
        )
        _, state = self.run_spec(s)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["error"], "step f1: boom f1")
        self.assertEqual(sorted(PROBE.started()), ["f1", "f2", "slow"])  # nothing new was dispatched after f1 failed
        self.assertEqual(PROBE.active, 0)
        st = {k: v["status"] for k, v in state["steps"].items()}
        self.assertEqual(st["f1"], "failed")
        self.assertEqual(st["f2"], "failed")  # let finish, and its own failure is recorded
        self.assertEqual(st["slow"], "done")  # in-flight steps finish
        self.assertEqual((st["later1"], st["later2"], st["child"]), ("skipped", "skipped", "skipped"))
        self.assertEqual(state["steps"]["f1"]["error"], "boom f1")

    def test_failing_a_dependency_skips_dependents(self):
        s = spec(step("a", "t.fail"), step("b", needs=["a"]), step("c"))
        _, state = self.run_spec(s)
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["error"], "step a: boom a")
        self.assertNotIn("b", PROBE.started())

    def test_gate_failure_uses_the_same_message(self):
        cat = fake_catalog()
        cat = Catalog(list(cat.tools.values()) + [Tool("t.gated", "g", "ok", (), {"x": "x"}, handler=lambda a, c: Result({"x": 1}), gate="never")])
        store = RunStore(self.tmp.name + "/g", cat, 5.0)
        run_id, _ = store.create(spec(step("a"), {"id": "g", "tool": "t.gated"}), {})
        state = Executor(store).execute(run_id)
        self.assertEqual(state["status"], "failed")
        self.assertTrue(state["error"].startswith("step g: gate never"), state["error"])


class CancelTest(Base):
    def test_cancel_before_any_dispatch(self):
        run_id = self.create(spec(step("a"), step("b")))
        self.store.cancel(run_id)
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(PROBE.started(), [])

    def test_cancel_mid_run_stops_in_flight_steps_and_dispatch(self):
        s = spec(step("a", "t.block"), step("b", "t.block"), step("c", needs=["a"]), step("d", needs=["b"]))
        run_id = self.create(s)
        box = {}
        th = threading.Thread(target=lambda: box.update(state=self.ex.execute(run_id)))
        th.start()
        deadline = time.monotonic() + 5
        while len(PROBE.started()) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(sorted(PROBE.started()), ["a", "b"])
        t0 = time.monotonic()
        self.store.cancel(run_id)
        th.join(10)
        self.assertFalse(th.is_alive(), "execute did not return after cancel")
        self.assertLess(time.monotonic() - t0, 5)
        state = box["state"]
        self.assertEqual(state["status"], "cancelled", state)
        self.assertEqual(state["error"], "cancelled by request")
        self.assertEqual(sorted(PROBE.started()), ["a", "b"])  # c and d never started
        self.assertEqual(PROBE.active, 0)


class ApprovalTest(Base):
    def test_approval_drains_in_flight_then_waits_and_resumes(self):
        s = spec(
            step("a", seconds=0.05),
            step("ap", "t.approve", needs=["a"], seconds=0.05),
            step("w", seconds=0.4),  # independent, still running when ap becomes ready
            step("z", needs=["ap"]),
        )
        run_id = self.create(s)
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "waiting_approval", state)
        self.assertEqual(state["steps"]["ap"]["status"], "waiting_approval")
        self.assertEqual(state["steps"]["a"]["status"], "done")
        self.assertEqual(state["steps"]["w"]["status"], "done")  # drained, not abandoned
        self.assertEqual(PROBE.active, 0)  # nothing is still running when waiting_approval is returned
        self.assertNotIn("ap", PROBE.started())
        self.assertNotIn("z", PROBE.started())
        self.assertEqual(json.loads((self.store.path(run_id) / "state.json").read_text())["status"], "waiting_approval")
        self.assertTrue(self.store.approve(run_id, "ap"))
        PROBE.events.clear()
        final = self.ex.execute(run_id)
        self.assertEqual(final["status"], "succeeded", final)
        self.assertEqual(sorted(PROBE.started()), ["ap", "z"])  # a and w are not repeated
        self.assertLess(PROBE.index("end", "ap"), PROBE.index("start", "z"))

    def test_nothing_after_an_unapproved_ready_step_is_dispatched(self):
        # ap is ready at once and sits before x in the plan order: today's serial order would stop at ap, so x must not start.
        s = spec(step("ap", "t.approve"), step("x"), step("y", needs=["ap"]))
        run_id = self.create(s)
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "waiting_approval")
        self.assertEqual(PROBE.started(), [])
        self.assertTrue(self.store.approve(run_id, "ap"))
        final = self.ex.execute(run_id)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(sorted(PROBE.started()), ["ap", "x", "y"])

    def test_steps_before_the_approval_still_run_in_parallel(self):
        PROBE.barrier = threading.Barrier(2)
        s = spec(step("m1", "t.meet"), step("m2", "t.meet"), step("ap", "t.approve", needs=["m1", "m2"]))
        run_id = self.create(s)
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "waiting_approval", state)
        self.assertEqual(PROBE.peak, 2)

    def test_failure_beats_waiting_for_approval(self):
        s = spec(step("a", "t.fail", seconds=0.2), step("ap", "t.approve"), step("b", "t.sleep"))
        # ap is ready at once: the run waits, but a is drained first and its failure is reported instead
        run_id = self.create(s)
        state = self.ex.execute(run_id)
        self.assertEqual(state["status"], "failed", state)
        self.assertEqual(state["error"], "step a: boom a")


class BudgetTest(Base):
    def test_usd_max_holds_with_concurrent_steps(self):
        s = spec(
            {"id": "m1", "tool": "t.cost", "map_over": ["a", "b", "c"], "args": {"label": "${item}"}, "concurrency": 3},
            {"id": "m2", "tool": "t.cost", "map_over": ["d", "e", "f"], "args": {"label": "${item}"}, "concurrency": 3},
            budget={"usd_max": 2.4},
        )
        run_id = self.create(s)
        run_dir = self.store.path(run_id)
        state = json.loads((run_dir / "state.json").read_text())
        state["budget_usd"] = 1.0  # only two $0.40 calls fit; shrunk after validation, like test_flow
        (run_dir / "state.json").write_text(json.dumps(state))
        final = self.ex.execute(run_id)
        self.assertEqual(final["status"], "failed", final)
        self.assertIn("budget exhausted", final["error"])
        self.assertLessEqual(final["spent_usd"], 1.0 + 1e-9)
        self.assertEqual(len([e for e in PROBE.events if e[0] == "call"]), 2)
        self.assertEqual(final["calls"], 2)
        on_disk = json.loads((run_dir / "state.json").read_text())
        self.assertEqual(on_disk["spent_usd"], final["spent_usd"])

    def test_charge_is_atomic_under_threads(self):
        tool = fake_catalog().get("t.cost")
        state = {"id": "r-000000000000", "spent_usd": 0.0, "calls": 0, "budget_usd": 4.0, "steps": {f"s{i}": {} for i in range(16)}}
        wins, lock = [], threading.Lock()
        start = threading.Barrier(16)

        def worker(i):
            start.wait()
            for _ in range(10):
                try:
                    self.ex._charge(state, tool, lambda: None, f"s{i}")
                except engine_mod.BudgetExhausted:
                    return
                with lock:
                    wins.append(i)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(wins), 10)  # 4.0 / 0.4
        self.assertEqual(state["calls"], 10)
        self.assertAlmostEqual(state["spent_usd"], 4.0)
        self.assertAlmostEqual(sum(s.get("cost_usd", 0) for s in state["steps"].values()), 4.0)


class LinearChainTest(Base):
    def test_linear_chain_logs_and_events_as_before(self):
        s = spec(step("a"), step("b", needs=["a"]), step("c", needs=["b"]))
        run_id, state = self.run_spec(s)
        self.assertEqual(state["status"], "succeeded", state)
        self.assertEqual(PROBE.peak, 1)
        self.assertEqual(PROBE.started(), ["a", "b", "c"])
        lines = [re.sub(r"^\S+ ", "", ln) for ln in (self.store.path(run_id) / "run.log").read_text().splitlines()]
        self.assertEqual(
            lines,
            [
                "run started",
                "step a (t.sleep) started",
                "step a done",
                "step b (t.sleep) started",
                "step b done",
                "step c (t.sleep) started",
                "step c done",
                "run succeeded",
            ],
        )
        seq = [(e["type"], e["step"]) for e in self.events(run_id) if e["type"] != "log"]
        self.assertEqual(
            seq,
            [
                ("run.queued", None),
                ("run.started", None),
                ("step.started", "a"),
                ("step.finished", "a"),
                ("step.started", "b"),
                ("step.finished", "b"),
                ("step.started", "c"),
                ("step.finished", "c"),
                ("run.finished", None),
            ],
        )

    def test_linear_failure_as_before(self):
        run_id, state = self.run_spec(spec(step("a"), step("b", "t.fail", needs=["a"]), step("c", needs=["b"])))
        self.assertEqual(state["status"], "failed")
        self.assertEqual(state["error"], "step b: boom b")
        self.assertEqual(state["steps"]["c"]["status"], "skipped")
        lines = [re.sub(r"^\S+ ", "", ln) for ln in (self.store.path(run_id) / "run.log").read_text().splitlines()]
        self.assertEqual(lines[-3:], ["step b (t.fail) started", "step b failed: boom b", "run failed: step b: boom b"])


class EventsAndLogTest(Base):
    def test_events_and_log_stay_valid_under_parallel_steps(self):
        s = spec(*[step(f"p{i}", seconds=0.05) for i in range(4)], {"id": "m", "tool": "t.sleep", "map_over": ["1", "2", "3"], "args": {"label": "${item}", "seconds": 0.02}, "concurrency": 3}, step("end", needs=["p0", "p1", "p2", "p3", "m"]))
        run_id, state = self.run_spec(s)
        self.assertEqual(state["status"], "succeeded", state)
        evs = self.events(run_id)
        seqs = [e["seq"] for e in evs]
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(len(seqs), len(set(seqs)))
        for sid in ["p0", "p1", "p2", "p3", "m", "end"]:
            kinds = [e["type"] for e in evs if e["step"] == sid and e["type"] in ("step.started", "step.finished")]
            self.assertEqual(kinds, ["step.started", "step.finished"], sid)
        self.assertEqual([e["type"] for e in evs if e["type"] != "log"][-1], "run.finished")
        text = (self.store.path(run_id) / "run.log").read_text()
        for line in text.splitlines():
            self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\S+ \S")
        self.assertEqual(text.count("run started"), 1)
        self.assertEqual(text.count("run succeeded"), 1)
        on_disk = json.loads((self.store.path(run_id) / "state.json").read_text())
        self.assertEqual({k: v["status"] for k, v in on_disk["steps"].items()}, {k: "done" for k in ["p0", "p1", "p2", "p3", "m", "end"]})

    def test_state_json_stays_consistent_under_heavy_parallel_saves(self):
        steps = [{"id": f"m{i}", "tool": "t.sleep", "map_over": [str(n) for n in range(12)], "args": {"label": "${item}", "seconds": 0.001}, "concurrency": 4, "on_error": "continue"} for i in range(4)]
        run_id, state = self.run_spec(spec(*steps))
        self.assertEqual(state["status"], "succeeded", state)
        on_disk = json.loads((self.store.path(run_id) / "state.json").read_text())
        for i in range(4):
            self.assertEqual(on_disk["steps"][f"m{i}"]["items_done"], 12)


class ResumeTest(Base):
    def test_resume_does_not_repeat_finished_steps(self):
        s = spec(step("a"), step("b"), step("c", needs=["a", "b"]), step("d"))
        run_id = self.create(s)
        run_dir = self.store.path(run_id)
        state = json.loads((run_dir / "state.json").read_text())
        state["status"] = "running"
        for sid in ("a", "b"):  # a crash after a and b finished; d was running
            state["steps"][sid]["status"] = "done"
            (run_dir / "steps" / sid).mkdir(parents=True)
            (run_dir / "steps" / sid / "output.json").write_text(json.dumps({"label": sid, "x": sid}))
        state["steps"]["d"]["status"] = "running"
        (run_dir / "state.json").write_text(json.dumps(state))
        final = self.ex.execute(run_id)
        self.assertEqual(final["status"], "succeeded", final)
        self.assertEqual(sorted(PROBE.started()), ["c", "d"])

    def test_resume_after_waiting_approval_with_parallel_arms(self):
        s = spec(step("a"), step("b"), step("ap", "t.approve", needs=["a", "b"]))
        run_id = self.create(s)
        self.assertEqual(self.ex.execute(run_id)["status"], "waiting_approval")
        self.assertEqual(sorted(PROBE.started()), ["a", "b"])
        self.store.approve(run_id, "ap")
        # a new Executor, as after a server restart
        final = Executor(self.store).execute(run_id)
        self.assertEqual(final["status"], "succeeded")
        self.assertEqual(sorted(PROBE.started()), ["a", "ap", "b"])


if __name__ == "__main__":
    unittest.main()
