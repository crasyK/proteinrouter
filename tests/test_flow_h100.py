"""Offline tests for the H100 tools. The ssh layer (h100.run_ssh) is replaced by a fake box; nothing here touches a network."""

import hashlib
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Ctx, StepError, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import h100

FIX = Path(__file__).parent / "fixtures" / "h100"
FINAL = (FIX / "final_design_stats.csv").read_text()
TRAJ = (FIX / "trajectory_stats.csv").read_text()
PDB = (FIX / "ranked_head.pdb").read_text()
RANKED = ["1_smoke2_7DJN_l69_s554551_mpnn1_model2.pdb", "2_smoke2_7DJN_l69_s554551_mpnn2_model2.pdb"]

GOOD = {"target": "pdb:7DJN", "chain": "A", "residues": "4-60", "hotspots": ["A30", "A40-44"], "min_length": 40, "max_length": 50,
        "n_designs": 2, "max_trajectories": 2, "reduced": True, "filters": "none"}


class FakeBox:
    """Stands in for run_ssh: understands the flow_ctl.sh command set and records every call."""

    def __init__(self, running_polls=1, rc="0", final=FINAL, ctl_hash=None):
        self.calls: list[str] = []
        self.runs: dict[str, dict] = {}
        self.running_polls = running_polls
        self.rc = rc
        self.final = final
        self.age = 5
        self.hash = ctl_hash
        self.lock = threading.Lock()
        self.max_running = 0
        self.fail_status = 0  # number of upcoming status calls that fail (ssh down)
        self.installed = 0

    def _busy(self, rid):
        return any(r["launched"] and r["polls"] < self.running_polls for k, r in self.runs.items() if k != rid)

    def __call__(self, remote, stdin=None, timeout=60.0):
        assert h100._remote_ok(remote), remote  # the handler must only ever build allowed commands
        with self.lock:
            self.calls.append(remote)
            if remote == h100.CMD_HASH:
                return (0, f"{self.hash}  x\n".encode(), b"") if self.hash else (1, b"", b"missing")
            if remote == h100.CMD_INSTALL:
                self.installed += 1
                self.hash = hashlib.sha256(stdin).hexdigest()
                return 0, b"", b""
            parts = remote.split(" ")
            cmd, rid = parts[1], (parts[2] if len(parts) > 2 else None)
            if cmd == "box":
                busy = [k for k, r in self.runs.items() if r["launched"] and r["polls"] < self.running_polls]
                return 0, (f"gpu=40,2000,81559\ndisk_free_gb=900\ntmux={','.join(busy)},\nbindcraft_procs={len(busy)}\n"
                           f"bindcraft_runs={','.join(busy)},\nflow_dirs={''.join(k + ':3m,' for k in self.runs)}\n").encode(), b""
            if cmd == "gc":
                return 0, b"gc done\n", b""
            r = self.runs.get(rid)
            if cmd == "put":
                r = self.runs.setdefault(rid, {"launched": False, "polls": 0, "files": {}, "cleaned": False})
                r["files"][parts[3]] = stdin
                return 0, b"stored\n", b""
            if cmd == "launch":
                if r["launched"]:
                    return 0, b"already\n", b""
                if self._busy(rid):
                    return 0, b"busy\n", b""
                r["launched"] = True
                return 0, b"launched\n", b""
            if cmd == "status":
                if self.fail_status:
                    self.fail_status -= 1
                    return 255, b"", b"ssh: connect refused"
                if r is None:
                    return 0, b"state=missing\n", b""
                if not r["launched"]:
                    return 0, b"state=staged\n", b""
                r["polls"] += 1
                running = sum(1 for x in self.runs.values() if x["launched"] and x["polls"] < self.running_polls)
                self.max_running = max(self.max_running, running)
                if r["polls"] <= self.running_polls:
                    return 0, f"state=running\nage_s={self.age}\naccepted={getattr(self, 'running_accepted', 0)}\nstarted=1\npassed_af2=0\n".encode(), b""
                return 0, f"state=exited\nrc={self.rc}\nage_s={self.age}\naccepted=2\nstarted=3\npassed_af2=1\n".encode(), b""
            if cmd in ("kill", "cleanup"):
                if r is not None and cmd == "cleanup":
                    r["cleaned"] = True
                    self.runs.pop(rid)
                    self.cleaned = getattr(self, "cleaned", []) + [rid]
                return 0, b"cleaned\n", b""
            if cmd == "logtail":
                return 0, b"Starting trajectory: fl_l45\nsomething broke\n", b""
            if cmd == "ranked":
                return 0, ("\n".join(RANKED) + "\n").encode(), b""
            if cmd == "get":
                return 0, (self.final if parts[3] == "final_stats" else TRAJ).encode(), b""
            if cmd == "getpdb":
                return 0, PDB.encode(), b""
        raise AssertionError(remote)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, v in (("POLL_S", 0.01), ("BUSY_RETRY_S", 0.01), ("LOG_EVERY_S", 0.05), ("QUEUE_WAIT_MAX_S", 5.0)):
            p = mock.patch.object(h100, name, v)
            p.start()
            self.addCleanup(p.stop)
        self.box = FakeBox(ctl_hash=hashlib.sha256(h100.LOCAL_CTL.read_bytes()).hexdigest())
        p = mock.patch.object(h100, "run_ssh", self.box)
        p.start()
        self.addCleanup(p.stop)

    def ctx(self, key="r-1:bc:0", cancelled=lambda: False, logs=None):
        root = Path(self.tmp.name)
        step = root / "steps" / "bc"
        step.mkdir(parents=True, exist_ok=True)
        lines = logs if logs is not None else []
        return Ctx(run_dir=root, step_dir=step, repo=Path("/x"), idempotency_key=key, log=lines.append, cancelled=cancelled)


class ValidationTest(Base):
    def run_bad(self, **patch):
        args = {**GOOD, **patch}
        with self.assertRaises(StepError):
            h100._bindcraft(args, self.ctx())
        self.assertEqual([c for c in self.box.calls if " put " in c or " launch " in c], [], "nothing may reach the box")

    def test_injection_in_every_parameter(self):
        evil = ["A; rm -rf /", "A\nB", "$(id)", "`id`", "../../etc/passwd", "A" * 5000, "", "A'B", "A|B", "A&&B", "\x00", "a b"]
        for e in evil:
            self.run_bad(chain=e)
            self.run_bad(residues=e)
            self.run_bad(hotspots=[e])
            self.run_bad(filters=e)
        for h in ("A30; id", "A30\n", "B30", "a30", "A99999", "A30-", "A-30", "A1000", "A30,A31", "A30 A31", "../A30", "AA30"):
            self.run_bad(hotspots=[h])
        self.run_bad(hotspots=["A30"] * 41)
        self.run_bad(hotspots="A30")
        self.run_bad(hotspots=[30])
        self.run_bad(hotspots=["A60-4"])  # reversed range

    def test_number_and_type_limits(self):
        for k, bad in (("min_length", [7, 251, True, 40.0, "40", -1, 10**9]), ("max_length", [7, 251, True, "50"]),
                       ("n_designs", [0, 31, True, "2", 2.5]), ("max_trajectories", [0, 501, True, "2"]),
                       ("max_wall_s", [59, 14401, True, "60", 10**12]), ("reduced", ["true", 1, None and 0, "yes"]),
                       ("target", [None, "", 5, ["x"], "x" * (h100.MAX_INLINE_BYTES + 1)])):
            for v in bad:
                self.run_bad(**{k: v})
        self.run_bad(min_length=100, max_length=50)

    def test_target_must_be_a_structure_and_in_range(self):
        self.run_bad(target="pdb:ZZZZ")
        self.run_bad(target="file:../../../etc/passwd")
        self.run_bad(target="/etc/passwd")
        self.run_bad(chain="Z")  # no such chain
        self.run_bad(residues="900-999")  # empty slice
        self.run_bad(hotspots=["A500"])  # not in the slice

    def test_target_rebuilt_from_valid_atom_lines_only(self):
        evil = (
            "HEADER $(touch /tmp/pwn)\nREMARK `id`\n"
            + "ATOM      1  N   MET A   1      10.000  10.000  10.000  1.00 20.00           N\n"
            + "ATOM      2  CA  MET A   1      11.000  10.000  10.000  1.00 20.00           C\n"
            + "ATOM  ; rm -rf / ; this is not a valid atom line at all......................... end\n"
            + "ATOM      3  CA  GLY A   2      xx.xxx  10.000  10.000  1.00 20.00           C\n"
            + "ATOM      4  CA  GLY A   2      12.000  10.000  10.000  1.00 20.00           C\x07\n"
            + "ATOM      5  CA  GLY B   3      12.000  10.000  10.000  1.00 20.00           C\n"
            + "ATOM      6  CA  ALA A   3      13.000  10.000  10.000  1.00 20.00           C\n"
            + "HETATM    7  ZN   ZN A   9      13.000  10.000  10.000  1.00 20.00          ZN\n"
        )
        text = h100.build_target_pdb(evil, "A", None, self.ctx())
        lines = text.splitlines()
        self.assertEqual(len(lines), 4)  # 2 MET atoms, ALA, END
        self.assertTrue(all(ln.startswith("ATOM") for ln in lines[:-1]))
        self.assertEqual(lines[-1], "END")
        for bad in ("touch", "rm -rf", "xx.xxx", "HETATM", "id`"):
            self.assertNotIn(bad, text)

    def test_size_caps(self):
        big = "".join(f"ATOM  {i % 99999:5d}  CA  GLY A{i % 9999:4d}      1.000   1.000   1.000  1.00 20.00           C\n" for i in range(1, 9000))
        with self.assertRaises(StepError):
            h100.build_target_pdb(big, "A", None, self.ctx())


class RunIdTest(Base):
    def test_deterministic_and_distinct(self):
        s, t = h100.validate_args(GOOD, self.ctx())
        a = h100.derive_run_id("r-1:bc:0", s, t)
        self.assertRegex(a, r"^fl-[0-9a-f]{12}$")
        self.assertEqual(a, h100.derive_run_id("r-1:bc:0", dict(s), t))
        self.assertNotEqual(a, h100.derive_run_id("r-1:bc:1", s, t))  # another map item
        self.assertNotEqual(a, h100.derive_run_id("r-2:bc:0", s, t))  # another run
        self.assertNotEqual(a, h100.derive_run_id("r-1:bc:0", {**s, "n_designs": 3}, t))
        self.assertNotEqual(a, h100.derive_run_id("r-1:bc:0", s, t + "x"))
        self.assertEqual(a, h100.derive_run_id("r-1:bc:0", {**s, "_wall": 99}, t))  # the wall cap is not part of the identity

    def test_user_text_never_reaches_the_id(self):
        s, t = h100.validate_args(GOOD, self.ctx())
        rid = h100.derive_run_id("../../x; reboot", s, t)
        self.assertRegex(rid, r"^fl-[0-9a-f]{12}$")


class SshLayerTest(unittest.TestCase):
    def test_allowlist(self):
        ok = [h100.CMD_HASH, f"{h100.REMOTE_CTL} box", f"{h100.REMOTE_CTL} gc", f"{h100.REMOTE_CTL} status fl-0123456789ab",
              f"{h100.REMOTE_CTL} put fl-0123456789ab settings.json", f"{h100.REMOTE_CTL} get fl-0123456789ab final_stats",
              f"{h100.REMOTE_CTL} getpdb fl-0123456789ab 1_x_model2.pdb"]
        bad = ["ls", f"{h100.REMOTE_CTL} status fl-0123456789ab; id", f"{h100.REMOTE_CTL} status ../x", f"{h100.REMOTE_CTL} status fl-0123456789AB",
               f"{h100.REMOTE_CTL} status fl-0123456789ab extra", f"{h100.REMOTE_CTL} put fl-0123456789ab /etc/passwd",
               f"{h100.REMOTE_CTL} getpdb fl-0123456789ab ../x.pdb", f"{h100.REMOTE_CTL} getpdb fl-0123456789ab a b.pdb",
               f"{h100.REMOTE_CTL} box fl-0123456789ab", f"{h100.REMOTE_CTL} exec fl-0123456789ab", f"{h100.REMOTE_CTL} status",
               f"{h100.REMOTE_CTL} status fl-0123456789ab\nid", f"{h100.REMOTE_CTL}  status fl-0123456789ab", "", f"{h100.CMD_HASH} x"]
        for r in ok:
            self.assertTrue(h100._remote_ok(r), r)
        for r in bad:
            self.assertFalse(h100._remote_ok(r), repr(r))

    def test_argv_is_fixed_and_never_a_shell(self):
        seen = {}

        def fake_run(argv, **kw):
            seen["argv"], seen["kw"] = argv, kw
            return mock.Mock(returncode=0, stdout=b"ok", stderr=b"")

        with mock.patch.object(h100.subprocess, "run", fake_run):
            h100.run_ssh(f"{h100.REMOTE_CTL} status fl-0123456789ab", b"data")
        argv = seen["argv"]
        self.assertIsInstance(argv, list)
        self.assertIs(seen["kw"].get("shell"), False)
        self.assertEqual(argv[0], "ssh")
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("ConnectTimeout=15", argv)
        self.assertIn("ServerAliveInterval=15", argv)
        self.assertEqual(argv[-3], "--")
        self.assertEqual(argv[-2], "nebius-h100")
        self.assertEqual(argv[-1], f"{h100.REMOTE_CTL} status fl-0123456789ab")
        self.assertEqual(seen["kw"]["input"], b"data")

    def test_refuses_unexpected_remote_without_spawning(self):
        with mock.patch.object(h100.subprocess, "run") as run:
            with self.assertRaises(StepError):
                h100.run_ssh("id; cat /etc/shadow")
            run.assert_not_called()

    def test_host_alias_is_validated(self):
        with mock.patch.dict("os.environ", {"H100_SSH_HOST": "-oProxyCommand=evil"}):
            with mock.patch.object(h100.subprocess, "run") as run:
                with self.assertRaises(StepError):
                    h100.run_ssh(f"{h100.REMOTE_CTL} box")
                run.assert_not_called()

    def test_ssh_failures_are_returned_not_raised(self):
        with mock.patch.object(h100.subprocess, "run", side_effect=h100.subprocess.TimeoutExpired("ssh", 1)):
            self.assertEqual(h100.run_ssh(f"{h100.REMOTE_CTL} box")[0], 255)
        with mock.patch.object(h100.subprocess, "run", side_effect=FileNotFoundError()):
            self.assertEqual(h100.run_ssh(f"{h100.REMOTE_CTL} box")[0], 255)


class LauncherTest(Base):
    def test_installed_when_missing_and_skipped_when_current(self):
        self.box.hash = None
        h100.ensure_launcher()
        self.assertEqual(self.box.installed, 1)
        h100.ensure_launcher()
        self.assertEqual(self.box.installed, 1)

    def test_reinstalled_when_changed(self):
        self.box.hash = "0" * 64
        h100.ensure_launcher()
        self.assertEqual(self.box.installed, 1)


class RunTest(Base):
    def test_happy_path_and_upload_contents(self):
        logs: list[str] = []
        res = h100._bindcraft(GOOD, self.ctx(logs=logs))
        d = res.data
        self.assertEqual(d["count"], 2)
        self.assertEqual(len(d["sequences"]), 2)
        self.assertEqual(d["sequences"][0], "SRYKKLSEEELKKKREELLKEVERNVPVVVEHYHGPTEKNPEEAEKIERVARRLYENKVERIMEMYRKP")
        self.assertEqual(d["scores"], [x["iptm"] for x in d["designs"]])
        self.assertAlmostEqual(d["designs"][0]["iptm"], 0.82)
        self.assertAlmostEqual(d["plddt"], 0.82)
        self.assertEqual(d["binder_chain"], "B")
        self.assertEqual(len(d["structure_files"]), 2)
        self.assertEqual(d["structure_file"], "steps/bc/design_1.pdb")
        self.assertIn("design_1.pdb", res.files)
        self.assertIn("final_design_stats.csv", res.files)
        self.assertIn("trajectory_stats.csv", res.files)
        self.assertRegex(d["job_id"], r"^fl-[0-9a-f]{12}$")
        self.assertTrue(any("started fl-" in line for line in logs))
        run = self.box.runs  # still on the box for re-attach (gc removes it later)
        self.assertIn(d["job_id"], run)
        settings = json.loads(run[d["job_id"]]["files"]["settings.json"])
        self.assertEqual(settings, {"chain": "A", "hotspots": "A30,A40-44", "min_length": 40, "max_length": 50, "n_designs": 2,
                                    "max_trajectories": 2, "reduced": True, "filters": "none"})
        target = run[d["job_id"]]["files"]["target.pdb"].decode()
        self.assertTrue(all(ln.startswith(("ATOM", "END")) for ln in target.splitlines()))
        self.assertTrue(" A   4 " in target)
        self.assertFalse(" A  61 " in target)

    def test_every_remote_command_is_fixed_template(self):
        h100._bindcraft(GOOD, self.ctx())
        self.assertTrue(self.box.calls)
        for c in self.box.calls:
            self.assertTrue(h100._remote_ok(c), c)

    def test_blind_run_defaults(self):
        res = h100._bindcraft({"target": "pdb:7DJN", "residues": "4-60"}, self.ctx())
        rid = res.data["job_id"]
        s = json.loads(self.box.runs[rid]["files"]["settings.json"])
        self.assertEqual((s["hotspots"], s["min_length"], s["max_length"], s["n_designs"], s["max_trajectories"], s["filters"]), ("", 65, 120, 5, None, "default"))

    def test_failure_exit_code_reports_log_tail(self):
        self.box.rc = "1"
        with self.assertRaises(StepError) as cm:
            h100._bindcraft(GOOD, self.ctx())
        self.assertIn("exit code 1", str(cm.exception))
        self.assertIn("something broke", str(cm.exception))

    def test_killed_job_has_no_rc(self):
        self.box.rc = "none"
        with self.assertRaises(StepError) as cm:
            h100._bindcraft(GOOD, self.ctx())
        self.assertIn("exit code none", str(cm.exception))

    def test_zero_accepted_designs_fails_honestly(self):
        self.box.final = FINAL.splitlines()[0] + "\n"
        with self.assertRaises(StepError) as cm:
            h100._bindcraft(GOOD, self.ctx())
        self.assertIn("without any accepted design", str(cm.exception))

    def test_wall_clock_cap_kills_and_fails(self):
        self.box.running_polls = 10**6
        self.box.age = 99999
        with self.assertRaises(StepError) as cm:
            h100._bindcraft({**GOOD, "max_wall_s": 60}, self.ctx())
        self.assertIn("wall-clock cap", str(cm.exception))
        self.assertTrue(self.box.cleaned)

    def test_wall_clock_cap_keeps_accepted_designs_on_the_box(self):
        # at the cap the run used to `cleanup` (rm -rf), deleting designs that had already been accepted
        self.box.running_polls = 10**6
        self.box.age = 99999
        self.box.running_accepted = 4
        with self.assertRaises(StepError) as cm:
            h100._bindcraft({**GOOD, "max_wall_s": 60}, self.ctx())
        msg = str(cm.exception)
        self.assertIn("wall-clock cap", msg)
        self.assertIn("4 accepted", msg)
        self.assertIn("kept on the box", msg)
        self.assertIn("/data/bindcraft/runs/fl-", msg)
        self.assertFalse(getattr(self.box, "cleaned", []), "cleanup must not run when designs were accepted")

    def test_cancel_while_running_kills_only_this_run(self):
        self.box.running_polls = 10**6
        stop = threading.Event()
        out = {}

        def work():
            try:
                h100._bindcraft(GOOD, self.ctx(cancelled=stop.is_set))
            except StepError as exc:
                out["err"] = str(exc)

        t = threading.Thread(target=work)
        t.start()
        time.sleep(0.3)
        stop.set()
        t.join(5)
        self.assertEqual(out.get("err"), "cancelled")
        self.assertEqual(len(self.box.cleaned), 1)
        self.assertEqual(self.box.runs, {})
        self.assertFalse(h100._GPU_LOCK.locked())

    def test_cancel_before_start_waits_nothing(self):
        with self.assertRaises(StepError) as cm:
            h100._bindcraft(GOOD, self.ctx(cancelled=lambda: True))
        self.assertEqual(str(cm.exception), "cancelled")

    def test_foreign_job_makes_us_wait_then_run(self):
        self.box.running_polls = 3
        self.box.runs["fl-aaaaaaaaaaaa"] = {"launched": True, "polls": 0, "files": {}, "cleaned": False}  # someone else's job
        logs: list[str] = []
        # the foreign job only finishes when polled; poll it from a helper thread
        stop = threading.Event()

        def finish_foreign():
            time.sleep(0.2)
            self.box.runs["fl-aaaaaaaaaaaa"]["polls"] = 10

        threading.Thread(target=finish_foreign).start()
        res = h100._bindcraft(GOOD, self.ctx(logs=logs))
        self.assertEqual(res.data["count"], 2)
        self.assertTrue(any("waiting for the GPU" in x for x in logs), logs)
        self.assertEqual(self.box.calls.count(h100.REMOTE_CTL + " launch " + res.data["job_id"]) >= 2, True)

    def test_cancel_while_waiting_for_gpu_cleans_up(self):
        self.box.runs["fl-aaaaaaaaaaaa"] = {"launched": True, "polls": 0, "files": {}, "cleaned": False}
        self.box.running_polls = 10**6
        stop = threading.Event()
        out = {}

        def work():
            try:
                h100._bindcraft(GOOD, self.ctx(cancelled=stop.is_set))
            except StepError as exc:
                out["err"] = str(exc)

        t = threading.Thread(target=work)
        t.start()
        time.sleep(0.3)
        stop.set()
        t.join(5)
        self.assertEqual(out.get("err"), "cancelled")
        self.assertEqual(list(self.box.runs), ["fl-aaaaaaaaaaaa"], "only our staged run is removed")

    def test_queue_wait_cap(self):
        self.box.runs["fl-aaaaaaaaaaaa"] = {"launched": True, "polls": 0, "files": {}, "cleaned": False}
        self.box.running_polls = 10**6
        with mock.patch.object(h100, "QUEUE_WAIT_MAX_S", 0.2):
            with self.assertRaises(StepError) as cm:
                h100._bindcraft(GOOD, self.ctx())
        self.assertIn("stayed busy", str(cm.exception))

    def test_ssh_down_gives_up_but_leaves_job_for_reattach(self):
        self.box.running_polls = 10**6
        calls = {"n": 0}
        orig = self.box.__call__

        def flaky(remote, stdin=None, timeout=60.0):
            if " status " in remote:
                calls["n"] += 1
                if calls["n"] > 1:  # first status (existence check) fine, then ssh dies
                    return 255, b"", b"ssh: Connection timed out"
            return orig(remote, stdin, timeout)

        with mock.patch.object(h100, "run_ssh", flaky):
            with self.assertRaises(StepError) as cm:
                h100._bindcraft(GOOD, self.ctx())
        self.assertIn("re-attaches", str(cm.exception))
        self.assertEqual(getattr(self.box, "cleaned", []), [])  # not killed

    def test_ssh_blip_is_survived(self):
        self.box.running_polls = 2
        calls = {"n": 0}
        orig = self.box.__call__

        def flaky(remote, stdin=None, timeout=60.0):
            if " status " in remote:
                calls["n"] += 1
                if calls["n"] in (3, 4):
                    return 255, b"", b"blip"
            return orig(remote, stdin, timeout)

        with mock.patch.object(h100, "run_ssh", flaky):
            res = h100._bindcraft(GOOD, self.ctx())
        self.assertEqual(res.data["count"], 2)

    def test_two_jobs_in_one_runner_never_overlap(self):
        self.box.running_polls = 4
        results, errors = [], []

        def work(key):
            try:
                results.append(h100._bindcraft(GOOD, self.ctx(key=key)))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        ts = [threading.Thread(target=work, args=(f"r-{i}:bc:0",)) for i in range(3)]
        [t.start() for t in ts]
        [t.join(20) for t in ts]
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 3)
        self.assertEqual(len({r.data["job_id"] for r in results}), 3)
        self.assertEqual(self.box.max_running, 1)


class ReattachTest(Base):
    def test_resumed_step_reattaches_to_same_job_instead_of_launching_again(self):
        class Crash(BaseException):
            pass

        self.box.running_polls = 3

        def log_then_crash(msg):
            if "started fl-" in msg:
                raise Crash()

        c1 = self.ctx()
        c1.log = log_then_crash
        with self.assertRaises(Crash):  # the runner dies right after launching
            h100._bindcraft(GOOD, c1)
        self.assertFalse(h100._GPU_LOCK.locked())
        first_id = next(iter(self.box.runs))
        self.assertEqual(sum(" launch " in c for c in self.box.calls), 1)
        logs: list[str] = []
        res = h100._bindcraft(GOOD, self.ctx(logs=logs))  # same idempotency key, same settings
        self.assertEqual(res.data["job_id"], first_id)
        self.assertEqual(sum(" launch " in c for c in self.box.calls), 1, "must not launch a second job")
        self.assertTrue(any("re-attaching" in x for x in logs))
        self.assertEqual(res.data["count"], 2)

    def test_finished_job_is_collected_on_reattach(self):
        h100._bindcraft(GOOD, self.ctx())
        n = sum(" launch " in c for c in self.box.calls)
        res = h100._bindcraft(GOOD, self.ctx())
        self.assertEqual(sum(" launch " in c for c in self.box.calls), n)
        self.assertEqual(res.data["count"], 2)

    def test_changed_settings_start_a_new_job(self):
        a = h100._bindcraft(GOOD, self.ctx())
        b = h100._bindcraft({**GOOD, "n_designs": 3}, self.ctx())
        self.assertNotEqual(a.data["job_id"], b.data["job_id"])


class ParseTest(unittest.TestCase):
    def test_real_final_stats_fixture(self):
        d = h100.parse_final_stats(FINAL)
        self.assertEqual([x["rank"] for x in d], [1, 2])
        self.assertEqual(d[0]["length"], 69)
        self.assertAlmostEqual(d[0]["iptm"], 0.82)
        self.assertAlmostEqual(d[1]["iptm"], 0.18)
        self.assertAlmostEqual(d[0]["plddt"], 0.82)
        self.assertAlmostEqual(d[0]["pae"], 0.35)
        self.assertAlmostEqual(d[0]["dg"], -58.67)
        self.assertTrue(d[0]["interface_residues"].startswith("B"))

    def test_garbage_rows_are_skipped(self):
        text = "Rank,Design,Sequence,Length\n1,x,$(id),5\n2,y,ACDE,4\n,z,,1\n"
        self.assertEqual([x["design"] for x in h100.parse_final_stats(text)], ["y"])

    def test_box_parse(self):
        out = ("gpu=57,6900,81559\ndisk_free_gb=1036\ntmux=fl-0123456789ab,x,\nbindcraft_procs=1\nbindcraft_runs=fl-0123456789ab,\n"
               "flow_dirs=fl-0123456789ab:12m,junk:1m,fl-aaaaaaaaaaaa:7m,\n")
        d = h100.parse_box(out)
        self.assertTrue(d["busy"])
        self.assertEqual(d["gpu_util_pct"], 57)
        self.assertEqual(d["gpu_mem_total_mb"], 81559)
        self.assertEqual(d["tmux_sessions"], ["fl-0123456789ab", "x"])
        self.assertEqual([x["run_id"] for x in d["flow_run_dirs"]], ["fl-0123456789ab", "fl-aaaaaaaaaaaa"])
        idle = h100.parse_box("gpu=1,900,81559\ndisk_free_gb=5\ntmux=\nbindcraft_procs=0\nbindcraft_runs=\nflow_dirs=\n")
        self.assertFalse(idle["busy"])
        self.assertEqual(idle["tmux_sessions"], [])

    def test_status_tool(self):
        box = FakeBox(ctl_hash=hashlib.sha256(h100.LOCAL_CTL.read_bytes()).hexdigest())
        with mock.patch.object(h100, "run_ssh", box):
            tmp = Path(tempfile.mkdtemp())
            res = h100._status_tool({}, Ctx(tmp, tmp, Path("/x"), "k"))
        self.assertTrue(res.data["reachable"])
        self.assertFalse(res.data["busy"])
        self.assertEqual(res.data["disk_free_gb"], 900)


class EngineTest(Base):
    """The real RunStore/Executor around the tool, with only ssh faked."""

    def test_spec_runs_through_engine(self):
        store = RunStore(self.tmp.name + "/runs", default_catalog(), 5.0)
        spec = {"spec_version": "0.1", "name": "h100", "budget": {"usd_max": 0}, "steps": [
            {"id": "box", "tool": "h100.status", "args": {}},
            {"id": "bc", "tool": "h100.bindcraft", "needs": ["box"], "timeout_s": 600, "args": GOOD}],
            "outputs": {"seqs": "${steps.bc.sequences}", "job": "${steps.bc.job_id}", "pdb": "${steps.bc.structure_file}"}}
        rid, _ = store.create(spec, {})
        state = Executor(store).execute(rid)
        self.assertEqual(state["status"], "succeeded", state.get("error"))
        out = json.loads((store.path(rid) / "outputs.json").read_text())
        self.assertEqual(len(out["seqs"]), 2)
        self.assertTrue((store.path(rid) / out["pdb"]).is_file())
        self.assertTrue((store.path(rid) / "steps" / "bc" / "final_design_stats.csv").is_file())

    def test_engine_cancel_stops_job(self):
        self.box.running_polls = 10**6
        store = RunStore(self.tmp.name + "/runs", default_catalog(), 5.0)
        spec = {"spec_version": "0.1", "name": "h100", "budget": {"usd_max": 0}, "steps": [
            {"id": "bc", "tool": "h100.bindcraft", "args": GOOD}]}
        rid, _ = store.create(spec, {})
        threading.Timer(0.5, lambda: store.cancel(rid)).start()
        state = Executor(store).execute(rid)
        self.assertEqual(state["status"], "cancelled")
        self.assertEqual(self.box.runs, {})
        self.assertTrue(self.box.cleaned)

    def test_engine_timeout_kills_job(self):
        self.box.running_polls = 10**6
        store = RunStore(self.tmp.name + "/runs", default_catalog(), 5.0)
        spec = {"spec_version": "0.1", "name": "h100", "budget": {"usd_max": 0}, "steps": [
            {"id": "bc", "tool": "h100.bindcraft", "timeout_s": 1, "args": GOOD}]}
        rid, _ = store.create(spec, {})
        state = Executor(store).execute(rid)
        self.assertEqual(state["status"], "failed")
        self.assertIn("timed out", state["error"])
        time.sleep(0.5)
        self.assertEqual(self.box.runs, {})

    def test_catalog_entries(self):
        cat = default_catalog()
        for name in ("h100.bindcraft", "h100.status"):
            t = cat.get(name)
            self.assertIsNotNone(t)
            self.assertEqual(t.cost_usd, 0.0)
        self.assertGreaterEqual(cat.get("h100.bindcraft").timeout_s, 14400 + h100.QUEUE_WAIT_MAX_S)
        self.assertLessEqual(cat.get("h100.bindcraft").timeout_s, 21600)


if __name__ == "__main__":
    unittest.main()
