import io
import json
import sys
import tarfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter import free_providers as fp


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def tar_bytes(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, text in files.items():
            raw = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(raw)
            tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


class SequenceChecks(unittest.TestCase):
    def test_rejects_bad_letters_and_long_input(self):
        with self.assertRaises(fp.FreeProviderError):
            fp.esmatlas_fold("MKT*")
        with self.assertRaises(fp.FreeProviderError):
            fp.esmatlas_fold("A" * (fp.ESM_MAX_RESIDUES + 1))

    def test_whitespace_and_case_are_normalised(self):
        with mock.patch.object(fp.urllib.request, "urlopen", return_value=FakeResponse(b"ATOM  1  N")) as m:
            fp.esmatlas_fold("mkt\nay")
        self.assertEqual(m.call_args[0][0].data, b"MKTAY")

    def test_no_atoms_is_an_error(self):
        with mock.patch.object(fp.urllib.request, "urlopen", return_value=FakeResponse(b"nope")):
            with self.assertRaises(fp.FreeProviderError):
                fp.esmatlas_fold("MKTAY")


class ColabFold(unittest.TestCase):
    def test_ticket_poll_download(self):
        responses = [
            FakeResponse(json.dumps({"id": "T1", "status": "PENDING"}).encode()),
            FakeResponse(json.dumps({"id": "T1", "status": "COMPLETE"}).encode()),
            FakeResponse(tar_bytes({"uniref.a3m": ">q\nMKTAY\n", "msa.sh": "x"})),
        ]
        sent = []

        def fake(req, timeout=None):
            sent.append(req)
            return responses.pop(0)

        with mock.patch.object(fp.urllib.request, "urlopen", fake), mock.patch.object(fp.time, "sleep"):
            files = fp.colabfold_msa("MKTAY")
        self.assertEqual(files["uniref.a3m"], ">q\nMKTAY\n")
        self.assertIn(b'name="q"; filename="q.fa"', sent[0].data)  # the server needs `q` as a file part
        self.assertIn(b">q\nMKTAY\n", sent[0].data)

    def test_error_ticket_raises(self):
        with mock.patch.object(fp.urllib.request, "urlopen", return_value=FakeResponse(json.dumps({"id": "T", "status": "ERROR"}).encode())):
            with self.assertRaises(fp.FreeProviderError):
                fp.colabfold_msa("MKTAY")


if __name__ == "__main__":
    unittest.main()
