"""Offline tests for the Tamarind flow tools: a fake HTTP layer replays the response shapes observed on 2026-11-27.

Fixtures under tests/fixtures/tamarind/ are copies of real API answers (job row, validate-job,
job list) and of the files inside a finished esmfold job's result zip, minus secrets.
"""

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import tamarind as tm

FIX = Path(__file__).parent / "fixtures" / "tamarind"
UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
SECRET = "tmk-secret-should-never-appear"


def fx(name):
    return (FIX / name).read_text()


def result_zip(extra=None):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for n in ("metrics.csv", "model.pdb", "output.log", "settings.json"):
            zf.writestr(n, fx(n))
        for n, data in (extra or {}).items():
            zf.writestr(n, data)
    return buf.getvalue()


class FakeApi:
    """Stands in for tm._http and tm._download. Scripts the job's states and the submit answer."""

    def __init__(self, *, states=("In Queue", "Running", "Complete"), submit=(200, "{name} submitted to queue."), validate=None,
                 existing=None, zip_bytes=None, listed=None, result_answers=(), row="job_esmfold_complete.json"):
        self.states = list(states)
        self.row_fixture = row
        self.submit = submit
        self.validate = validate or json.loads(fx("validate_ok_esmfold2.json"))
        self.existing = existing  # a row for GET jobName=<name> before any submit
        self.zip_bytes = zip_bytes if zip_bytes is not None else result_zip()
        self.listed = listed if listed is not None else {"jobs": []}
        self.result_answers = list(result_answers)
        self.calls = []
        self.bodies = {}
        self.submitted = []
        self.stopped = []
        self.lock = threading.Lock()
        self.net_fail_submit = False
        self.on_poll = None

    def __call__(self, method, path, body=None):
        with self.lock:
            self.calls.append((method, path.split("?")[0]))
            if method == "POST":
                self.bodies.setdefault(path, []).append(body)
        base = path.split("?")[0]
        if base == "/api/validate-job":
            return 200, {}, json.dumps(self.validate).encode()
        if base == "/api/submit-job":
            if self.net_fail_submit:
                raise tm._NetError("connection reset")
            code, text = self.submit
            if 200 <= code < 300:
                with self.lock:
                    self.submitted.append(body["jobName"])
                return code, {}, text.format(name=body["jobName"]).encode()
            return code, {}, text.encode()
        if base == "/api/jobs" and "jobName=" in path:
            name = path.split("jobName=")[1]
            if name not in self.submitted:
                if self.existing and name:
                    return 200, {}, json.dumps(dict(self.existing, JobName=name)).encode()
                return 400, {}, b'{"error":"job not found"}'
            if self.on_poll:
                self.on_poll()
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            row = json.loads(fx(self.row_fixture))
            row.update(JobName=name, JobStatus=state)
            return 200, {}, json.dumps(row).encode()
        if base == "/api/jobs":
            return 200, {}, json.dumps(self.listed).encode()
        if base == "/api/stop-job":
            self.stopped.append(body["jobName"])
            return 200, {}, b'{"message":"Stopped","stoppedCount":1}'
        if base == "/api/result":
            if body.get("fileName") == "output.log":
                return 200, {}, b'"https://downloads.tamarind.bio/log.txt?sig=1"'
            if self.result_answers:
                return self.result_answers.pop(0)
            return 200, {}, b'"https://downloads.tamarind.bio/result.zip?sig=1"'
        return 404, {}, b"{}"

    def download(self, url):
        if "log.txt" in url:
            return b"Running job\nTraceback: CUDA out of memory\n"
        return self.zip_bytes


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name) / "run"
        self.run_dir.mkdir()
        env = mock.patch.dict(os.environ, {"TAMARIND_QUOTA_DIR": str(Path(self.tmp.name) / "quota"), "TAMARIND_API_KEY": SECRET, "TAMARIND_MONTHLY_CAP": "8"})
        env.start()
        self.addCleanup(env.stop)
        tm._guard = None
        self.addCleanup(setattr, tm, "_guard", None)
        sleep = mock.patch.object(tm.time, "sleep", lambda s: None)
        sleep.start()
        self.addCleanup(sleep.stop)
        self.logs = []
        self.cancel = False

    def ctx(self, key="r-1:a", cancelled=None):
        return Ctx(run_dir=self.run_dir, step_dir=self.run_dir / "steps" / "a", repo=cat.REPO, idempotency_key=key,
                   log=self.logs.append, cancelled=cancelled or (lambda: self.cancel))

    def call(self, tool, args, api, key="r-1:a"):
        with mock.patch.object(tm, "_http", api), mock.patch.object(tm, "_download", api.download):
            return default_catalog().get(tool).handler(args, self.ctx(key))

    def used(self):
        return tm.guard().used()


class QuotaGuardTest(Base):
    def test_counts_and_persists_by_month(self):
        g = tm.QuotaGuard(Path(self.tmp.name) / "q.json")
        self.assertEqual((g.reserve("a", cap=3), g.reserve("b", cap=3)), (1, 2))
        self.assertEqual(tm.QuotaGuard(Path(self.tmp.name) / "q.json").used(), 2)  # a new object reads the file
        data = json.loads((Path(self.tmp.name) / "q.json").read_text())
        self.assertEqual(list(data["months"]), [tm._month()])
        self.assertEqual(g.used("1999-01"), 0)  # another month starts at zero

    def test_cap_refuses_with_a_clear_message(self):
        g = tm.QuotaGuard(Path(self.tmp.name) / "q.json")
        g.reserve("a", cap=1)
        with self.assertRaises(StepError) as cm:
            g.reserve("b", cap=1)
        msg = str(cm.exception)
        self.assertIn("1 of 1 jobs used", msg)
        self.assertIn("resets on", msg)
        self.assertEqual(g.used(), 1)

    def test_floor_from_the_account_job_list_counts(self):
        g = tm.QuotaGuard(Path(self.tmp.name) / "q.json")
        self.assertEqual(g.reserve("a", cap=3, floor=2), 3)
        with self.assertRaises(StepError):
            g.reserve("b", cap=3, floor=0)

    def test_refund(self):
        g = tm.QuotaGuard(Path(self.tmp.name) / "q.json")
        g.reserve("a", cap=3)
        g.reserve("b", cap=3)
        g.refund("b")
        self.assertEqual(g.used(), 1)
        g.refund("zzz")
        g.refund("zzz")
        self.assertEqual(g.used(), 0)
        g.refund("zzz")
        self.assertEqual(g.used(), 0)  # never negative

    def test_next_reset_rolls_the_year(self):
        self.assertEqual(tm._next_reset(datetime(2026, 12, 15, tzinfo=timezone.utc)), "2027-01-01")
        self.assertEqual(tm._next_reset(datetime(2026, 11, 27, tzinfo=timezone.utc)), "2026-12-01")

    def test_cap_env(self):
        with mock.patch.dict(os.environ, {"TAMARIND_MONTHLY_CAP": "3"}):
            self.assertEqual(tm._cap(), 3)
        with mock.patch.dict(os.environ, {"TAMARIND_MONTHLY_CAP": "junk"}):
            self.assertEqual(tm._cap(), 8)
        with mock.patch.dict(os.environ):
            os.environ.pop("TAMARIND_MONTHLY_CAP")
            self.assertEqual(tm._cap(), 8)

    def test_concurrent_reserves_never_overspend(self):
        g = tm.QuotaGuard(Path(self.tmp.name) / "q.json")
        wins, fails = [], []

        def worker(i):
            try:
                g.reserve(f"j{i}", cap=5)
                wins.append(i)
            except StepError:
                fails.append(i)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((len(wins), len(fails)), (5, 35))
        self.assertEqual(g.used(), 5)

    def test_concurrent_submits_through_the_runner_never_overspend(self):
        api = FakeApi(states=("Complete",))
        os.environ["TAMARIND_MONTHLY_CAP"] = "3"
        api.listed = {"jobs": [{"JobName": "earlier", "Created": tm._month() + "-01 10:00:00"}]}  # one job already this month
        results = []

        def worker(i):
            try:
                tm.run_job("esmfold2", {"sequence": UBQ + "A" * i}, self.ctx(key=f"r-{i}:a"))
                results.append("ok")
            except StepError as exc:
                results.append(str(exc))

        with mock.patch.object(tm, "_http", api), mock.patch.object(tm, "_download", api.download):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        self.assertEqual(results.count("ok"), 2)
        self.assertEqual(len(api.submitted), 2)
        self.assertEqual(self.used(), 3)
        self.assertTrue(all("cap reached" in r for r in results if r != "ok"))


class FoldTest(Base):
    def test_esmfold2_through_the_tool(self):
        api = FakeApi()
        res = self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        d = res.data
        self.assertEqual(d["provider_state"], "Complete")
        self.assertTrue(d["job_id"].startswith("jb-esmfold2-"))
        self.assertEqual((d["ptm"], d["plddt"]), (0.829, 0.9048))  # plddt 90.477 on 0..100 becomes 0..1
        self.assertIsNone(d["iptm"])  # missing is null, never 0
        self.assertEqual(d["structure_file"], "steps/a/model.pdb")
        self.assertEqual(d["structure_format"], "pdb")
        self.assertIn("ATOM", res.files["model.pdb"])
        self.assertEqual(self.used(), 1)
        body = api.bodies["/api/submit-job"][0]
        self.assertEqual((body["type"], body["settings"]["sequence"]), ("esmfold2", UBQ))
        self.assertTrue(any("submitted Tamarind job" in m for m in self.logs))
        self.assertTrue(any("In Queue" in m for m in self.logs) and any("Running" in m for m in self.logs))
        self.assertNotIn(SECRET, json.dumps(d) + "".join(self.logs))
        # validate-job runs before submit and costs nothing
        order = [c for c in api.calls if c[1] in ("/api/validate-job", "/api/submit-job")]
        self.assertEqual([c[1] for c in order], ["/api/validate-job", "/api/submit-job"])

    def test_bad_sequence_is_refused_before_any_call(self):
        api = FakeApi()
        for args in ({}, {"sequence": "MK1"}, {"sequence": "M" * 2001}):
            with self.assertRaises(StepError):
                self.call("tamarind.esmfold2", args, api)
        self.assertEqual(api.calls, [])
        self.assertEqual(self.used(), 0)

    def test_missing_key_is_a_clear_error_that_does_not_leak(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("TAMARIND_API_KEY")
            with self.assertRaises(StepError) as cm:
                tm._http("GET", "/api/jobs")
        self.assertIn("TAMARIND_API_KEY is not set", str(cm.exception))


class RealShapeTest(Base):
    """The files a real esmfold2 job returned on 2026-11-27 (metrics.csv, result_0.json/.cif; the .pdb copy and a 3 MB a3m are not kept)."""

    def zip_real(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("metrics.csv", fx("esmfold2_metrics.csv"))
            zf.writestr("result_0.json", fx("esmfold2_result_0.json"))
            zf.writestr("result_0.cif", fx("esmfold2_result_0.cif"))
            zf.writestr("result_0.pdb", fx("model.pdb"))
            zf.writestr("job_1.a3m", ">q\n" + UBQ + "\n")
        return buf.getvalue()

    def test_monomer_iptm_is_null_not_zero_and_one_structure_per_model(self):
        row = json.loads(fx("job_esmfold_complete.json"))
        api = FakeApi(zip_bytes=self.zip_real())
        res = self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        d = res.data
        self.assertIsNone(d["iptm"])  # Tamarind's metrics say 0.0 for one chain
        self.assertEqual((d["ptm"], d["plddt"]), (0.829, 0.9048))  # from the job row's Score
        self.assertEqual(d["structure_files"], ["steps/a/result_0.pdb"])  # pdb preferred over the cif copy
        self.assertEqual(d["structure_format"], "pdb")
        self.assertNotIn("job_1.a3m", res.files)
        self.assertEqual(row["JobStatus"], "Complete")

    def test_complex_keeps_iptm(self):
        api = FakeApi(zip_bytes=self.zip_real())
        res = self.call("tamarind.esmfold2", {"sequence": UBQ + ":" + UBQ[:20]}, api)
        self.assertEqual(res.data["iptm"], 0.0)  # only a monomer is nulled; a complex reports what metrics.csv says


class ComplexaRealShapeTest(Base):
    """What a real proteina-complexa job returned on 2026-11-27 (target: chain B of 8Z8V, tiny settings)."""

    def zip_real(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("results.csv", fx("complexa_results.csv"))
            zf.writestr("settings.json", fx("complexa_settings.json"))
            zf.writestr("proteina_complexa_rank_001.pdb", fx("complexa_rank_001.pdb"))
            zf.writestr("output.log", "started\n")
            zf.writestr("proteina_complexa_run/evaluation_results/job_0/job_0_binder/esmfold_output/esm_1.pdb_esm_mpnn", "x")
            zf.writestr("proteina_complexa_run/evaluation_results/job_0/job_0.pdb", fx("model.pdb"))
            zf.writestr("proteina_complexa_run/evaluation_results/binder_results_x.csv", "binder_sequence,iptm\nAAAAAAAAAA,0.9\n")
        return buf.getvalue()

    def test_parses_the_real_layout(self):
        api = FakeApi(zip_bytes=self.zip_real(), row="job_complexa_complete.json", validate={"valid": True})
        res = self.call("tamarind.complexa", {"structure": PDB_TARGET, "chains": "B"}, api)
        d = res.data
        self.assertEqual(d["sequences"], ["SQIELEQLAKQAFLQVFKKNVTNIDPQVFEILSKVPNNLEILQETILKLYEAGLIEVPNVAPDSEEEVIVRLKS"])
        self.assertEqual((d["scores"], d["score_name"]), ([0.091], "i_pTM".lower()))
        self.assertEqual((d["iptm"], d["plddt"], d["ptm"]), (0.091, 0.671, None))
        self.assertEqual(d["structure_file"], "steps/a/proteina_complexa_rank_001.pdb")
        self.assertEqual(d["structure_files"], ["steps/a/proteina_complexa_rank_001.pdb"])  # intermediate subfolders are not copied
        self.assertEqual(d["designs"][0]["Rank"], "1")
        self.assertEqual(d["provider_state"], "Complete")
        self.assertNotIn("@", json.dumps(res.files) + json.dumps(d))
        self.assertIn("<account>/", res.files["settings.json"])
        self.assertTrue(all("/" not in n for n in res.files))


class GuardrailTest(Base):
    def test_rejected_submit_refunds_the_quota(self):
        api = FakeApi(submit=(400, '{"error":"jobName already in use"}'))
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertIn("already in use", str(cm.exception))
        self.assertIn("refunded", str(cm.exception))
        self.assertEqual(self.used(), 0)

    def test_validate_rejection_uses_no_quota_and_no_submit(self):
        bad = json.loads(fx("validate_invalid_file.json"))
        api = FakeApi(validate=bad)
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertIn("has not been uploaded", str(cm.exception))
        self.assertNotIn("/api/submit-job", [c[1] for c in api.calls])
        self.assertEqual(self.used(), 0)

    def test_cap_exhausted_refuses_before_submitting(self):
        os.environ["TAMARIND_MONTHLY_CAP"] = "2"
        tm.guard().reserve("x", cap=2)
        tm.guard().reserve("y", cap=2)
        api = FakeApi()
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertIn("2 of 2 jobs used", str(cm.exception))
        self.assertIn("2026-" if tm._month().startswith("2026") else tm._month()[:4], str(cm.exception))
        self.assertNotIn("/api/submit-job", [c[1] for c in api.calls])

    def test_account_job_list_counts_toward_the_cap(self):
        os.environ["TAMARIND_MONTHLY_CAP"] = "1"
        listed = {"jobs": [{"JobName": "other", "Created": tm._month() + "-01 10:00:00"}]}
        api = FakeApi(listed=listed)
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertIn("cap reached", str(cm.exception))
        self.assertNotIn("/api/submit-job", [c[1] for c in api.calls])

    def test_lost_submit_answer_refunds_when_no_job_exists(self):
        api = FakeApi()
        api.net_fail_submit = True
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertIn("refunded", str(cm.exception))
        self.assertEqual(self.used(), 0)

    def test_retry_adopts_the_existing_job_without_spending(self):
        row = json.loads(fx("job_esmfold_complete.json"))
        api = FakeApi(existing=row)
        res = self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertTrue(res.data["adopted_existing_job"])
        self.assertEqual(self.used(), 0)
        self.assertNotIn("/api/submit-job", [c[1] for c in api.calls])
        self.assertNotIn("/api/validate-job", [c[1] for c in api.calls])

    def test_job_name_is_stable_per_step_call(self):
        a = tm._job_name("esmfold2", {"sequence": UBQ}, self.ctx("r-1:a"))
        self.assertEqual(a, tm._job_name("esmfold2", {"sequence": UBQ}, self.ctx("r-1:a")))
        self.assertNotEqual(a, tm._job_name("esmfold2", {"sequence": UBQ}, self.ctx("r-2:a")))
        self.assertRegex(a, tm._NAME_OK)

    def test_cancel_stops_the_job_and_raises(self):
        api = FakeApi(states=("In Queue",))
        polls = []

        def on_poll():
            polls.append(1)
            if len(polls) >= 2:
                self.cancel = True

        api.on_poll = on_poll
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertEqual(str(cm.exception), "cancelled")
        self.assertEqual(len(api.stopped), 1)
        self.assertEqual(api.stopped[0], api.submitted[0])

    def test_failed_job_reports_the_providers_reason(self):
        api = FakeApi(states=("Running", "Stopped"))
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertIn("ended as Stopped", str(cm.exception))
        self.assertIn("CUDA out of memory", str(cm.exception))

    def test_timeout_stops_the_job(self):
        api = FakeApi(states=("In Queue",))
        with mock.patch.object(tm, "MAX_RUN_S", -1):
            with self.assertRaises(StepError) as cm:
                self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertIn("did not finish", str(cm.exception))
        self.assertEqual(len(api.stopped), 1)

    def test_result_preparing_then_ready(self):
        api = FakeApi(result_answers=[(202, {}, b'{"status":"preparing"}')])
        res = self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertEqual(res.data["provider_state"], "Complete")
        self.assertTrue(any("still preparing" in m for m in self.logs))

    def test_result_never_ready(self):
        api = FakeApi(result_answers=[(202, {}, b"{}")] * 40)
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.esmfold2", {"sequence": UBQ}, api)
        self.assertIn("did not finish preparing", str(cm.exception))


class AllowlistAndSizeTest(Base):
    def test_run_rejects_types_off_the_allowlist(self):
        api = FakeApi()
        for t in ("rm -rf", "alphafold", "ESMFOLD2", "", "../esmfold"):
            with self.assertRaises(StepError) as cm:
                self.call("tamarind.run", {"tool_type": t, "settings": {"sequence": UBQ}}, api)
            self.assertIn("not allowed", str(cm.exception))
        self.assertEqual(api.calls, [])
        self.assertEqual(self.used(), 0)

    def test_run_validates_settings(self):
        api = FakeApi()
        for s in (None, {}, "nope", [1]):
            with self.assertRaises(StepError):
                self.call("tamarind.run", {"tool_type": "esmfold", "settings": s}, api)
        big = {"sequence": "M" * (tm.MAX_SETTINGS_BYTES + 10)}
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.run", {"tool_type": "esmfold", "settings": big}, api)
        self.assertIn("limit", str(cm.exception))
        self.assertEqual(api.calls, [])

    def test_run_allowed_type_works_and_accepts_json_text(self):
        api = FakeApi()
        res = self.call("tamarind.run", {"tool_type": "esmfold", "settings": json.dumps({"sequence": UBQ})}, api)
        self.assertEqual(res.data["structure_file"], "steps/a/model.pdb")
        self.assertEqual(api.bodies["/api/submit-job"][0]["type"], "esmfold")

    def test_every_tool_type_the_tools_use_is_allowlisted(self):
        for t in ("proteina-complexa", "bindcraft", "boltzgen", "openfold3-nim", "esmfold2"):
            self.assertIn(t, tm.ALLOWLIST)

    def test_zip_member_and_total_caps(self):
        with mock.patch.object(tm, "MAX_MEMBER_BYTES", 200):
            files = tm._unzip(result_zip({"big.txt": "x" * 500}))
            self.assertNotIn("big.txt", files)
            self.assertIn("settings.json", files)
        with mock.patch.object(tm, "MAX_UNZIPPED_BYTES", 1000):
            with self.assertRaises(StepError):
                tm._unzip(result_zip())
        with mock.patch.object(tm, "MAX_MEMBERS", 2):
            with self.assertRaises(StepError):
                tm._unzip(result_zip())
        with self.assertRaises(StepError):
            tm._unzip(b"not a zip")

    def test_zip_names_are_flattened_and_safe(self):
        files = tm._unzip(result_zip({"../../etc/passwd": "x", "a/b/design 1.pdb": "ATOM"}))
        self.assertTrue(all("/" not in n and not n.startswith(".") for n in files))
        self.assertIn("a__b__design_1.pdb", files)
        self.assertIn("etc__passwd", files)

    def test_download_refuses_other_hosts_and_big_files(self):
        for url in ("http://downloads.tamarind.bio/x.zip", "https://evil.example.com/x.zip", "file:///etc/passwd"):
            with self.assertRaises(StepError):
                tm._download(url)

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return b"x" * n

        with mock.patch.object(tm._opener, "open", lambda *a, **k: Resp()):
            with self.assertRaises(StepError) as cm:
                tm._download("https://downloads.tamarind.bio/x.zip?sig=1")
        self.assertIn("larger than", str(cm.exception))


PDB_TARGET = (
    "ATOM      1  N   MET A   1      11.104   6.134  -6.504  1.00  0.00           N\n"
    "ATOM      2  CA  MET A   1      11.639   6.900  -5.380  1.00  0.00           C\n"
    "TER\n"
    "ATOM      3  N   GLN B   1      20.000   6.134  -6.504  1.00  0.00           N\n"
    "ATOM      4  CA  GLN B   1      21.639   6.900  -5.380  1.00  0.00           C\n"
    "HETATM    5  O   HOH B 101      22.000   6.900  -5.380  1.00  0.00           O\n"
    "END\n"
)
DESIGN_CSV = "sequence,iptm,plddt,rank\nMKTAYIAKQRQISFVKSHFSRQ,0.71,88.2,1\nGSHMLEDPVDAFKKAGLEK,0.64,81.0,2\n"


class DesignTest(Base):
    def design_api(self, **kw):
        return FakeApi(zip_bytes=result_zip({"designs.csv": DESIGN_CSV, "design_0.pdb": fx("model.pdb")}), **kw)

    def test_complexa_sends_only_the_target_chain_and_parses_designs(self):
        api = self.design_api(validate={"valid": True})
        res = self.call("tamarind.complexa", {"structure": PDB_TARGET, "chains": "B", "num_designs": 2, "binder_length": "60,80"}, api)
        body = api.bodies["/api/submit-job"][0]
        self.assertEqual(body["type"], "proteina-complexa")
        s = body["settings"]
        self.assertEqual((s["task"], s["targetChains"], s["numDesigns"], s["binderLengthRange"]), ("protein-binder", ["B"], 2, "60,80"))
        self.assertIn(" GLN B", s["pdbFile"])
        self.assertNotIn(" MET A", s["pdbFile"])
        self.assertNotIn("HOH", s["pdbFile"])
        d = res.data
        self.assertEqual(d["sequences"], ["MKTAYIAKQRQISFVKSHFSRQ", "GSHMLEDPVDAFKKAGLEK"])
        self.assertEqual(d["scores"], [0.71, 0.64])
        self.assertEqual(d["score_name"], "iptm")
        self.assertEqual(len(d["scores"]), len(d["sequences"]))
        self.assertEqual(d["structure_files"], ["steps/a/design_0.pdb", "steps/a/model.pdb"])
        self.assertEqual(d["count"], 2)
        self.assertEqual(self.used(), 1)

    def test_extra_settings_merge_but_never_override_the_target(self):
        api = self.design_api(validate={"valid": True})
        self.call("tamarind.complexa", {"structure": PDB_TARGET, "chains": ["B"], "settings": {"samplesPerJob": 1, "targetChains": ["A"]}}, api)
        s = api.bodies["/api/submit-job"][0]["settings"]
        self.assertEqual((s["samplesPerJob"], s["targetChains"]), (1, ["B"]))

    def test_internal_fields_and_bad_input_are_refused_free(self):
        api = self.design_api()
        bad = (
            {"structure": PDB_TARGET, "chains": "Z"},  # chain not in the structure
            {"structure": PDB_TARGET},  # no chains
            {"chains": "B"},  # no structure
            {"structure": PDB_TARGET, "chains": "B", "binder_length": "9,x"},
            {"structure": PDB_TARGET, "chains": "B", "settings": {"msa": "x"}},
            {"structure": PDB_TARGET, "chains": "B", "settings": [1]},
            {"structure": "pdb:NOPE", "chains": "B"},
        )
        for args in bad:
            with self.assertRaises(StepError):
                self.call("tamarind.complexa", args, api)
        self.assertEqual(api.calls, [])

    def test_bindcraft_and_boltzgen_payloads(self):
        api = self.design_api(validate={"valid": True})
        self.call("tamarind.bindcraft", {"structure": PDB_TARGET, "chains": "B"}, api)
        s = api.bodies["/api/submit-job"][0]["settings"]
        self.assertEqual((s["chains"], s["numDesigns"]), (["B"], 1))
        api2 = self.design_api(validate={"valid": True})
        self.call("tamarind.boltzgen", {"structure": PDB_TARGET, "chains": "B", "binder_type": "de-novo-nanobody"}, api2)
        b = api2.bodies["/api/submit-job"][0]
        self.assertEqual((b["type"], b["settings"]["binderType"], b["settings"]["numDesigns"]), ("boltzgen", "de-novo-nanobody", 10))
        with self.assertRaises(StepError):
            self.call("tamarind.boltzgen", {"structure": PDB_TARGET, "chains": "B", "binder_type": "yaml"}, api2)

    def test_completed_job_with_nothing_usable_is_an_error(self):
        api = FakeApi(zip_bytes=result_zip(), validate={"valid": True})
        empty = io.BytesIO()
        with zipfile.ZipFile(empty, "w") as zf:
            zf.writestr("output.log", "done")
        api.zip_bytes = empty.getvalue()
        with self.assertRaises(StepError) as cm:
            self.call("tamarind.complexa", {"structure": PDB_TARGET, "chains": "B"}, api)
        self.assertIn("no structures or sequences", str(cm.exception))

    def test_openfold3_payload(self):
        api = FakeApi(validate={"valid": True})
        self.call("tamarind.openfold3", {"sequence": UBQ + ":" + UBQ[:30]}, api)
        b = api.bodies["/api/submit-job"][0]
        self.assertEqual(b["type"], "openfold3-nim")
        self.assertEqual(b["settings"]["inputFormat"], "sequence")


class QuotaToolTest(Base):
    def test_quota_tool_reports_without_spending(self):
        tm.guard().reserve("x")
        api = FakeApi(listed={"jobs": [{"JobName": "a", "Created": tm._month() + "-02 01:00:00"}, {"JobName": "b", "Created": "2020-01-01 00:00:00"}]})
        res = self.call("tamarind.quota", {}, api)
        d = res.data
        self.assertEqual((d["used"], d["cap"], d["remaining"]), (1, 8, 7))
        self.assertEqual((d["api_jobs_this_month"], d["plan_remaining_estimate"]), (1, 9))
        self.assertRegex(d["resets_on"], r"^\d{4}-\d{2}-01$")
        self.assertEqual([c for c in api.calls if c[0] == "POST"], [])
        self.assertEqual(self.used(), 1)

    def test_quota_tool_survives_an_unreadable_api(self):
        def boom(*a, **k):
            raise tm._NetError("down")

        with mock.patch.object(tm, "_http", boom):
            res = default_catalog().get("tamarind.quota").handler({}, self.ctx())
        self.assertIsNone(res.data["api_jobs_this_month"])
        self.assertEqual(res.data["remaining"], 8)


class EngineTest(Base):
    """Through the real flow engine: spec, executor, step output on disk."""

    def test_fold_then_quota_in_one_run(self):
        store = RunStore(str(Path(self.tmp.name) / "runs"), default_catalog(), 1.0)
        spec = {
            "spec_version": "0.1",
            "name": "tamarind",
            "steps": [
                {"id": "a", "tool": "tamarind.esmfold2", "args": {"sequence": UBQ}},
                {"id": "q", "tool": "tamarind.quota", "args": {}, "needs": ["a"]},
            ],
        }
        api = FakeApi()
        with mock.patch.object(tm, "_http", api), mock.patch.object(tm, "_download", api.download):
            run_id, _ = store.create(spec, {}, None)
            state = Executor(store).execute(run_id)
        self.assertEqual(state["status"], "succeeded", state)
        out = json.loads((store.path(run_id) / "steps" / "a" / "output.json").read_text())
        self.assertTrue((store.path(run_id) / out["structure_file"]).is_file())
        self.assertEqual((out["ptm"], out["iptm"]), (0.829, None))
        q = json.loads((store.path(run_id) / "steps" / "q" / "output.json").read_text())
        self.assertEqual(q["used"], 1)
        log = (store.path(run_id) / "run.log").read_text()
        self.assertNotIn(SECRET, log)


class CatalogTest(unittest.TestCase):
    def test_tools_registered_honestly(self):
        names = {t.name: t for t in tm.TOOLS}
        self.assertEqual(
            set(names),
            {"tamarind.quota", "tamarind.complexa", "tamarind.bindcraft", "tamarind.boltzgen", "tamarind.openfold3", "tamarind.esmfold2", "tamarind.run"},
        )
        for t in names.values():
            self.assertEqual(t.cost_usd, 0.0)
            self.assertIn(t.status, ("ok", "untested", "blocked"))
            if t.name != "tamarind.quota":
                self.assertIn("monthly", t.note)
                self.assertGreater(t.timeout_s, tm.MAX_RUN_S)


if __name__ == "__main__":
    unittest.main()
