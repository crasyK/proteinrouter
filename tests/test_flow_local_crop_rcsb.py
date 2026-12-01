"""Offline tests for local.crop_structure with `pdb:<id>` downloaded from RCSB. The HTTP layer (local._rcsb_open) is always faked."""

import io
import socket
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow.catalog import Ctx, StepError
from proteinrouter.flow.tools import local

# chain A (auth) = label asym X; auth 100-102 vs label_seq_id 1-3; a water that must be dropped.
_COLS = ("group_PDB id type_symbol label_atom_id label_alt_id label_comp_id label_asym_id label_seq_id pdbx_PDB_ins_code "
         "Cartn_x Cartn_y Cartn_z occupancy B_iso_or_equiv auth_seq_id auth_asym_id pdbx_PDB_model_num").split()
_ROWS = []
for n, (label, auth, comp) in enumerate([(1, 100, "ALA"), (2, 101, "GLY"), (3, 102, "SER")]):
    for atom in ("N", "CA"):
        _ROWS.append(f"ATOM {len(_ROWS) + 1} {atom[0]} {atom} . {comp} X {label} ? {auth}.000 1.000 2.000 1.00 20.00 {auth} A 1")
_ROWS.append("HETATM 99 O O . HOH W . ? 5.000 1.000 2.000 1.00 20.00 500 A 1")
CIF = "data_1ABC\n#\nloop_\n" + "".join(f"_atom_site.{c}\n" for c in _COLS) + "\n".join(_ROWS) + "\n#\n"


class FakeResponse:
    def __init__(self, body: bytes, headers: dict | None = None):
        self._io = io.BytesIO(body)
        self.headers = headers or {}
        self.requested = []

    def read(self, n=-1):
        self.requested.append(n)
        return self._io.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class RcsbCropTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        (self.run_dir / "steps" / "a").mkdir(parents=True)
        self.calls = []
        self.behaviour = lambda url, timeout: FakeResponse(CIF.encode())
        original = local._rcsb_open
        local._rcsb_open = self.fake_open
        self.addCleanup(setattr, local, "_rcsb_open", original)

    def fake_open(self, *args, **kwargs):
        # accept (url, timeout) in any calling style
        url = args[0] if args else kwargs["url"]
        timeout = args[1] if len(args) > 1 else kwargs.get("timeout")
        self.calls.append((url, timeout))
        return self.behaviour(url, timeout)

    def ctx(self):
        return Ctx(run_dir=self.run_dir, step_dir=self.run_dir / "steps" / "a", repo=cat.REPO, idempotency_key="r:a")

    def crop(self, **args):
        return local._crop_structure(args, self.ctx())

    # ---- success
    def test_download_then_crop_auth_numbering(self):
        res = self.crop(structure="pdb:1abc", chain="A", residues="101-102")
        self.assertEqual(self.calls[0][0], "https://files.rcsb.org/download/1ABC.cif")
        self.assertLessEqual(self.calls[0][1], 30)
        self.assertEqual(res.data["residue_count"], 2)
        self.assertEqual(res.data["numbering"]["A"], [{"original": "101-102", "written": "1-2"}])
        self.assertEqual(res.data["contig"], "A1-2")
        self.assertEqual(res.data["gaps"], [])

    def test_download_then_crop_label_numbering(self):
        res = self.crop(structure="pdb:1ABC", chain="X", residues="2-3", numbering="label")
        self.assertEqual(res.data["residue_count"], 2)
        self.assertEqual(res.data["numbering"]["X"], [{"original": "2-3", "written": "1-2"}])

    def test_download_then_crop_pdb_output(self):
        res = self.crop(structure="pdb:1ABC", chain="A", format="pdb")
        self.assertTrue(res.files["cropped.pdb"].startswith("ATOM"))

    def test_cached_in_run_dir_avoids_second_request(self):
        self.crop(structure="pdb:1ABC", chain="A")
        cached = list(self.run_dir.rglob("source.cif"))
        self.assertEqual(len(cached), 1)
        self.assertEqual(cached[0].read_text(), CIF)
        self.assertFalse(cached[0].stat().st_mode & 0o222, "cache must be read-only")
        self.behaviour = lambda url, timeout: self.fail("second request")
        res = self.crop(structure="pdb:1abc", chain="A", residues="100-100")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(res.data["residue_count"], 1)

    def test_nothing_cached_outside_run_dir(self):
        self.crop(structure="pdb:1ABC", chain="A")
        for p in self.run_dir.rglob("*"):
            self.assertIn(self.run_dir, p.parents)

    def test_failed_download_is_not_cached(self):
        self.behaviour = lambda url, timeout: FakeResponse(b"not a structure")
        with self.assertRaises(StepError):
            self.crop(structure="pdb:1ABC")
        self.assertEqual(list(self.run_dir.rglob("source.cif")), [])

    # ---- offline-first and validation
    def test_bundled_id_never_touches_network(self):
        self.behaviour = lambda url, timeout: self.fail("network used for a bundled id")
        res = self.crop(structure="pdb:7DJN", chain="A", residues="192-200")
        self.assertEqual(self.calls, [])
        self.assertEqual(res.data["chains"], ["A"])

    def test_invalid_ids_rejected_before_any_request(self):
        for bad in ("pdb:../x", "pdb:12345", "pdb:123", "pdb:ABCD", "pdb:1AB!", "pdb:1ab/", "pdb:1AB.", "pdb:%2e%2e", "pdb:1ABC/../x", "pdb:1 BC", "pdb:"):
            with self.subTest(bad=bad):
                with self.assertRaises(StepError):
                    self.crop(structure=bad)
        self.assertEqual(self.calls, [])

    # ---- failures
    def test_404_is_unknown_id(self):
        def nf(url, timeout):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        self.behaviour = nf
        with self.assertRaises(StepError) as cm:
            self.crop(structure="pdb:9ZZZ")
        self.assertIn("9ZZZ", str(cm.exception))
        self.assertIn("not found", str(cm.exception).lower())

    def test_other_http_error(self):
        def err(url, timeout):
            raise urllib.error.HTTPError(url, 503, "Unavailable", {}, None)
        self.behaviour = err
        with self.assertRaises(StepError) as cm:
            self.crop(structure="pdb:1ABC")
        self.assertIn("503", str(cm.exception))

    def test_oversize_by_content_length(self):
        resp = FakeResponse(CIF.encode(), {"Content-Length": str(local.RCSB_MAX_BYTES + 1)})
        self.behaviour = lambda url, timeout: resp
        with self.assertRaises(StepError) as cm:
            self.crop(structure="pdb:1ABC")
        self.assertIn("large", str(cm.exception).lower())
        self.assertEqual(resp.requested, [], "must not read the body after an oversize Content-Length")

    def test_oversize_body_without_content_length(self):
        resp = FakeResponse(b"x" * (local.RCSB_MAX_BYTES + 5000))
        self.behaviour = lambda url, timeout: resp
        with self.assertRaises(StepError) as cm:
            self.crop(structure="pdb:1ABC")
        self.assertIn("large", str(cm.exception).lower())
        self.assertTrue(all(n != -1 and n is not None and n <= local.RCSB_MAX_BYTES + 1 for n in resp.requested), resp.requested)

    def test_timeout_and_network_errors(self):
        for exc, word in ((socket.timeout("timed out"), "timed out"),
                          (urllib.error.URLError(socket.timeout("timed out")), "timed out"),
                          (urllib.error.URLError("name resolution"), "network"),
                          (ConnectionResetError("reset"), "network")):
            with self.subTest(exc=exc):
                def boom(url, timeout, exc=exc):
                    raise exc
                self.behaviour = boom
                with self.assertRaises(StepError) as cm:
                    self.crop(structure="pdb:1ABC")
                self.assertIn(word, str(cm.exception).lower())

    def test_timeout_while_reading_body(self):
        class Slow(FakeResponse):
            def read(self, n=-1):
                raise socket.timeout("timed out")
        self.behaviour = lambda url, timeout: Slow(b"")
        with self.assertRaises(StepError) as cm:
            self.crop(structure="pdb:1ABC")
        self.assertIn("timed out", str(cm.exception).lower())

    # ---- the redirect policy of the real opener (no network: the handler is exercised directly)
    def test_redirect_handler_only_follows_https_rcsb(self):
        handler = local._RcsbRedirects()
        import urllib.request
        req = urllib.request.Request("https://files.rcsb.org/download/1ABC.cif")
        ok = handler.redirect_request(req, None, 301, "Moved", {}, "https://files.rcsb.org/other/1ABC.cif")
        self.assertIsNotNone(ok)
        for target in ("https://evil.example/x", "http://files.rcsb.org/x", "https://files.rcsb.org.evil.example/x", "file:///etc/passwd"):
            with self.subTest(target=target):
                with self.assertRaises(urllib.error.URLError):
                    handler.redirect_request(req, None, 302, "Found", {}, target)

    def test_tool_description_mentions_download(self):
        tool = next(t for t in local.TOOLS if t.name == "local.crop_structure")
        param = next(p for p in tool.params if p.name == "structure")
        self.assertIn("RCSB", param.description)
        self.assertEqual(tool.cost_usd, 0)
        self.assertNotIn("no RCSB download", tool.note)


if __name__ == "__main__":
    unittest.main()
