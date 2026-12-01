"""free.* tools offline: a fake HTTP opener replaces the network."""

import io
import json
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Ctx, StepError, default_catalog
from proteinrouter.flow.tools import free

UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"


def pdb_for(seq: str, b: float = 0.9) -> str:
    lines = []
    for i, aa in enumerate(seq, 1):
        lines.append(f"ATOM  {i:5d}  CA  ALA A{i:4d}       1.000   2.000   3.000  1.00{b:6.2f}           C  ")
    return "\n".join(lines) + "\nEND\n"


class Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code: int, retry_after: str | None = None):
    h = Message()
    if retry_after:
        h["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://x", code, "err", h, io.BytesIO(b"busy"))


class FakeOpener:
    """Calls `script(req)` for each request; it returns bytes or raises."""

    def __init__(self, script):
        self.script, self.requests = script, []

    def open(self, req, timeout=None):
        self.requests.append(req)
        out = self.script(req)
        return Resp(out)


def tar_gz(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            raw = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        run = Path(self.tmp.name)
        step = run / "steps" / "s"
        step.mkdir(parents=True)
        self.logs: list[str] = []
        self.cancel = False
        self.ctx = Ctx(run, step, run, "k", log=self.logs.append, cancelled=lambda: self.cancel)
        def fake_sleep(seconds, ctx):  # no real waiting; cancellation is still checked
            self.slept.append(seconds)
            if ctx.cancelled():
                raise StepError("cancelled")

        self.slept: list[float] = []
        p = mock.patch.object(free, "_sleep", fake_sleep)
        p.start()
        self.addCleanup(p.stop)

    def patch(self, script):
        opener = FakeOpener(script)
        p = mock.patch.object(free, "_OPENER", opener)
        p.start()
        self.addCleanup(p.stop)
        return opener


class EsmFold(Base):
    def test_success(self):
        op = self.patch(lambda req: pdb_for(UBQ).encode())
        r = free._esmatlas_fold({"sequence": " " + UBQ.lower() + "\n"}, self.ctx)
        self.assertEqual(op.requests[0].data, UBQ.encode())
        self.assertEqual(r.data["structure_file"], "steps/s/model_0.pdb")
        self.assertEqual(r.data["structure_format"], "pdb")
        self.assertEqual(r.data["plddt"], 0.9)
        self.assertIsNone(r.data["ptm"])
        self.assertEqual(r.data["length"], len(UBQ))
        self.assertIn("ATOM", r.files["model_0.pdb"])

    def test_plddt_on_0_100_scale(self):
        self.patch(lambda req: pdb_for("MKT", 85.0).encode())
        self.assertEqual(free._esmatlas_fold({"sequence": "MKT"}, self.ctx).data["plddt"], 0.85)

    def test_length_cap_and_bad_letters(self):
        op = self.patch(lambda req: b"")
        with self.assertRaisesRegex(StepError, "at most 400"):
            free._esmatlas_fold({"sequence": "A" * 401}, self.ctx)
        with self.assertRaisesRegex(StepError, "20 standard"):
            free._esmatlas_fold({"sequence": "MKTX"}, self.ctx)
        self.assertEqual(op.requests, [])  # nothing was sent

    def test_no_structure_in_answer(self):
        self.patch(lambda req: b"Internal error")
        with self.assertRaisesRegex(StepError, "no structure"):
            free._esmatlas_fold({"sequence": "MKT"}, self.ctx)

    def test_residue_count_mismatch(self):
        self.patch(lambda req: pdb_for("MK").encode())
        with self.assertRaisesRegex(StepError, "2 residues for a 3"):
            free._esmatlas_fold({"sequence": "MKT"}, self.ctx)

    def test_retry_on_429_then_ok(self):
        calls = []

        def script(req):
            calls.append(1)
            if len(calls) < 3:
                raise http_error(429, "1")
            return pdb_for("MKT").encode()

        self.patch(script)
        r = free._esmatlas_fold({"sequence": "MKT"}, self.ctx)
        self.assertEqual(len(calls), 3)
        self.assertTrue(r.data["plddt"])
        self.assertTrue(any("retry 1/4" in m for m in self.logs))

    def test_gives_up_after_retries(self):
        op = self.patch(lambda req: (_ for _ in ()).throw(http_error(503)))
        with self.assertRaisesRegex(StepError, "failed after 5 attempts.*HTTP 503"):
            free._esmatlas_fold({"sequence": "MKT"}, self.ctx)
        self.assertEqual(len(op.requests), 5)
        self.assertEqual(self.slept, [2.0, 4.0, 8.0, 16.0])  # exponential backoff

    def test_client_error_is_not_retried(self):
        op = self.patch(lambda req: (_ for _ in ()).throw(http_error(400)))
        with self.assertRaisesRegex(StepError, "HTTP 400"):
            free._esmatlas_fold({"sequence": "MKT"}, self.ctx)
        self.assertEqual(len(op.requests), 1)

    def test_network_error_retried(self):
        n = []

        def script(req):
            n.append(1)
            if len(n) == 1:
                raise urllib.error.URLError("connection reset")
            return pdb_for("MKT").encode()

        self.patch(script)
        free._esmatlas_fold({"sequence": "MKT"}, self.ctx)
        self.assertEqual(len(n), 2)

    def test_cancel_during_backoff(self):
        def script(req):
            self.cancel = True
            raise http_error(503)

        self.patch(script)
        with self.assertRaisesRegex(StepError, "cancelled"):
            free._esmatlas_fold({"sequence": "MKT"}, self.ctx)

    def test_timeout_is_honest(self):
        self.patch(lambda req: (_ for _ in ()).throw(http_error(503)))
        with self.assertRaisesRegex(StepError, "timed out"):
            free._esmatlas_fold({"sequence": "MKT", "timeout_s": 0.001}, self.ctx)


class RedirectGuard(unittest.TestCase):
    def test_cross_host_redirect_refused_same_host_followed(self):
        h = free._SameHostRedirect()
        req = free.urllib.request.Request("https://api.esmatlas.com/a")
        with self.assertRaises(urllib.error.HTTPError):
            h.redirect_request(req, io.BytesIO(), 302, "m", Message(), "https://evil.example/steal")
        ok = h.redirect_request(req, io.BytesIO(), 302, "m", Message(), "https://api.esmatlas.com/b")
        self.assertEqual(ok.full_url, "https://api.esmatlas.com/b")


A3M = ">query\n" + UBQ + "\n" + "".join(f">hit{i}\t1\n{UBQ[:-1]}{'ACDEFG'[i % 6]}\n" for i in range(10))


class ColabFold(Base):
    def server(self, statuses, files=None, fail_download=False):
        statuses = list(statuses)
        self.sent = []

        def script(req):
            url = req.full_url
            self.sent.append((req.get_method(), url))
            if url.endswith("/ticket/msa"):
                self.body = req.data
                return json.dumps({"id": "TICKET123", "status": statuses.pop(0)}).encode()
            if "/ticket/" in url:
                return json.dumps({"id": "TICKET123", "status": statuses.pop(0)}).encode()
            if "/result/download/" in url:
                return tar_gz(files if files is not None else {"uniref.a3m": A3M, "pdb70.m8": "x"})
            raise AssertionError(url)

        return self.patch(script)

    def test_success_shape_matches_nvidia_msa_search(self):
        self.server(["PENDING", "RUNNING", "COMPLETE"])
        r = free._colabfold_msa({"sequence": UBQ}, self.ctx)
        self.assertEqual(r.data["a3m"], A3M)
        self.assertEqual(r.data["depth"], 11)
        self.assertEqual(r.data["a3m_file"], "steps/s/msa.a3m")
        self.assertEqual(r.files["msa.a3m"], A3M)
        self.assertEqual(r.data["job_id"], "TICKET123")
        self.assertIn(b'name="q"; filename="q.fa"', self.body)
        self.assertIn(b"mode", self.body)
        self.assertTrue(any("RUNNING" in m for m in self.logs))
        for key in default_catalog().get("nvidia.msa_search").returns:
            if key in ("a3m", "a3m_file", "depth", "database"):
                self.assertIn(key, r.data)

    def test_max_depth_trims(self):
        self.server(["COMPLETE"])
        r = free._colabfold_msa({"sequence": UBQ, "max_depth": 3}, self.ctx)
        self.assertEqual(r.data["depth"], 3)
        self.assertEqual(r.data["full_depth"], 11)
        self.assertEqual(r.files["msa.a3m"].count(">"), 3)

    def test_big_alignment_left_out_of_data_but_written(self):
        big = ">query\n" + UBQ + "\n" + "".join(f">h{i}\n{UBQ}\n" for i in range(8000))
        self.server(["COMPLETE"], {"uniref.a3m": big})
        r = free._colabfold_msa({"sequence": UBQ, "max_depth": 9000}, self.ctx)
        self.assertIsNone(r.data["a3m"])
        self.assertEqual(r.data["depth"], 8001)
        self.assertIn("msa.a3m", r.files)

    def test_server_error_status(self):
        self.server(["PENDING", "ERROR"])
        with self.assertRaisesRegex(StepError, "ended as ERROR"):
            free._colabfold_msa({"sequence": UBQ}, self.ctx)

    def test_cancel_while_polling(self):
        op = self.server(["PENDING"] + ["RUNNING"] * 50)
        polls = []
        real = op.script

        def script(req):
            if "/ticket/" in req.full_url and not req.full_url.endswith("/msa"):
                polls.append(1)
                if len(polls) == 2:
                    self.cancel = True
            return real(req)

        op.script = script
        with self.assertRaisesRegex(StepError, "cancelled"):
            free._colabfold_msa({"sequence": UBQ}, self.ctx)
        self.assertEqual(len(polls), 2)

    def test_poll_timeout(self):
        self.server(["PENDING"] + ["RUNNING"] * 100000)
        with mock.patch.object(free.time, "monotonic", side_effect=iter([0.0] * 7 + [1000.0] * 100000)):
            with self.assertRaisesRegex(StepError, "still RUNNING|timed out"):
                free._colabfold_msa({"sequence": UBQ, "timeout_s": 5}, self.ctx)

    def test_missing_uniref_and_bad_query(self):
        self.server(["COMPLETE"], {"other.a3m": A3M})
        with self.assertRaisesRegex(StepError, "no uniref.a3m"):
            free._colabfold_msa({"sequence": UBQ}, self.ctx)
        self.server(["COMPLETE"], {"uniref.a3m": ">query\nMKT\n"})
        with self.assertRaisesRegex(StepError, "does not start with the query"):
            free._colabfold_msa({"sequence": UBQ}, self.ctx)

    def test_bad_ticket_id_is_refused(self):
        self.patch(lambda req: json.dumps({"id": "../../etc", "status": "PENDING"}).encode())
        with self.assertRaisesRegex(StepError, "no usable ticket"):
            free._colabfold_msa({"sequence": UBQ}, self.ctx)

    def test_input_validation(self):
        op = self.server([])
        with self.assertRaisesRegex(StepError, "20 standard"):
            free._colabfold_msa({"sequence": "MK*"}, self.ctx)
        with self.assertRaisesRegex(StepError, "at most"):
            free._colabfold_msa({"sequence": "A" * (free.MSA_MAX_RESIDUES + 1)}, self.ctx)
        self.assertEqual(op.requests, [])

    def test_retries_submit_on_503(self):
        n = []
        good = self.server(["COMPLETE"]).script

        def script(req):
            if req.full_url.endswith("/ticket/msa") and not n:
                n.append(1)
                raise http_error(503)
            return good(req)

        self.patch(script)
        free._colabfold_msa({"sequence": UBQ}, self.ctx)
        self.assertEqual(n, [1])


class Catalog(unittest.TestCase):
    def test_registered_and_shaped(self):
        c = default_catalog()
        for name in ("free.esmatlas_fold", "free.colabfold_msa"):
            t = c.get(name)
            self.assertIsNotNone(t)
            self.assertEqual(t.cost_usd, 0.0)
            self.assertTrue(t.runnable)
            self.assertIn("public", t.note)
        self.assertIn("structure_file", c.get("free.esmatlas_fold").returns)
        self.assertIn("a3m", c.get("free.colabfold_msa").returns)


if __name__ == "__main__":
    unittest.main()
