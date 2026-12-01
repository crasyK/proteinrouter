"""Substrate bundle, clone, branch history, and explicit merge. No network."""

import hashlib
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.__main__ import main
from proteinrouter.flow.bundle import clone_bundle, export_bundle, history
from proteinrouter.flow.cas import ContentStore
from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import Executor, RunStore, SpecInvalid
from proteinrouter.flow.index import SubstrateIndex
from proteinrouter.flow.provenance import candidate_id
from proteinrouter.flow.server import FlowService, make_handler

SEQ_A = "ACDE"
SEQ_B = "AAAA"
PARENT = "r-" + "11" * 6
CHILD = "r-" + "22" * 6
LEFT = "r-" + "aa" * 6
RIGHT = "r-" + "bb" * 6


def _cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    return code, out.getvalue(), err.getvalue()


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=1) + "\n", encoding="utf-8")


def _note(args, ctx):
    return Result({"value": args["value"]}, {"note.txt": args["value"]})


class BundleCloneTest(unittest.TestCase):
    def test_bundle_then_clone_round_trips_a_run_and_rejects_a_tampered_checksum(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "src"
        cif = b"data_cif ATOM ACDE\n"
        digest = hashlib.sha256(cif).hexdigest()
        ContentStore(root / "_cas").put(cif)
        cid = candidate_id(SEQ_A)
        _write_json(
            root / PARENT / "spec.json",
            {"spec_version": "0.1", "name": "parent", "steps": [{"id": "fold", "tool": "t.note"}]},
        )
        _write_json(root / PARENT / "state.json", {"id": PARENT, "name": "parent", "status": "succeeded", "steps": {}})
        _write_json(
            root / CHILD / "spec.json",
            {
                "spec_version": "0.1",
                "name": "child",
                "parent_run_id": PARENT,
                "steps": [{"id": "fold", "tool": "t.note"}],
            },
        )
        _write_json(
            root / CHILD / "state.json",
            {
                "id": CHILD,
                "name": "child",
                "status": "succeeded",
                "parent_run_id": PARENT,
                "steps": {
                    "fold": {
                        "status": "done",
                        "provenance": {
                            "calls": [
                                {
                                    "artifacts": [
                                        {
                                            "name": "model_0.cif",
                                            "sha256": digest,
                                            "bytes": len(cif),
                                            "cas": f"sha256/{digest[:2]}/{digest}",
                                        }
                                    ]
                                }
                            ]
                        },
                    }
                },
            },
        )
        _write_json(
            root / "campaigns" / "handoff" / "panels" / "v1.json",
            {
                "candidates": [{"candidate_id": cid, "label": "pep", "sequence": SEQ_A}],
                "citations": [{"ref": f"run:{CHILD}", "contribution": "the fold"}],
            },
        )
        _write_json(
            root / "campaigns" / "handoff" / "decisions" / "d-000000000001.json",
            {
                "id": "d-000000000001",
                "author": "ada",
                "phase": "choice",
                "choice": "keep the short peptide",
                "reason": "the fold finished",
                "rule_kind": "campaign_decision",
                "citations": [{"ref": f"run:{CHILD}", "contribution": "the fold"}],
            },
        )
        _write_json(root / "campaigns" / "handoff" / "rules" / "v1.json", {"name": "short-gate", "iptm_min": 0.5})

        zip_path = Path(tmp.name) / "handoff.zip"
        code, _out, err = _cli(["bundle", "--campaign", "handoff", "--out", str(zip_path), "--runs-dir", str(root)])
        self.assertEqual(code, 0, err)
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
            self.assertIn("manifest.json", names)
            self.assertIn("candidates.csv", names)
            self.assertIn("panel_v1.fasta", names)
            self.assertIn("METHODS_AND_DECISIONS.md", names)
            self.assertIn(f"cas/sha256/{digest[:2]}/{digest}", names)
            fasta = archive.read("panel_v1.fasta").decode()
            self.assertIn(SEQ_A, fasta)
            self.assertIn(cid, fasta)
            methods = archive.read("METHODS_AND_DECISIONS.md").decode()
            self.assertIn("keep the short peptide", methods)
            self.assertIn("short-gate", methods)
            csv_text = archive.read("candidates.csv").decode()
            self.assertIn(cid, csv_text)
            self.assertIn(SEQ_A, csv_text)
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(manifest["files"]["panel_v1.fasta"], hashlib.sha256(archive.read("panel_v1.fasta")).hexdigest())
            self.assertNotIn("no panel file", " ".join(manifest.get("notes") or []))

        dest = Path(tmp.name) / "dest"
        dest.mkdir()
        (dest / "keep.txt").write_text("stay", encoding="utf-8")
        other = b"keep-me"
        other_digest = hashlib.sha256(other).hexdigest()
        ContentStore(dest / "_cas").put(other)
        code, out, err = _cli(["clone", "--bundle", str(zip_path), "--runs-dir", str(dest)])
        self.assertEqual(code, 0, err)
        mapping = json.loads(out)["runs"]
        self.assertEqual(set(mapping), {PARENT, CHILD})
        self.assertNotEqual(mapping[CHILD], CHILD)
        self.assertNotEqual(mapping[PARENT], PARENT)
        child_state = json.loads((dest / mapping[CHILD] / "state.json").read_text(encoding="utf-8"))
        child_spec = json.loads((dest / mapping[CHILD] / "spec.json").read_text(encoding="utf-8"))
        self.assertEqual(child_state["id"], mapping[CHILD])
        self.assertEqual(child_state["parent_run_id"], mapping[PARENT])
        self.assertEqual(child_spec["parent_run_id"], mapping[PARENT])
        panel = (dest / "campaigns" / "handoff" / "panels" / "v1.json").read_text(encoding="utf-8")
        self.assertIn(mapping[CHILD], panel)
        self.assertNotIn(CHILD, panel)
        cloned = dest / "_cas" / "sha256" / digest[:2] / digest
        self.assertEqual(cloned.read_bytes(), cif)
        self.assertEqual((dest / "_cas" / "sha256" / other_digest[:2] / other_digest).read_bytes(), other)
        self.assertEqual((dest / "keep.txt").read_text(encoding="utf-8"), "stay")

        tampered = Path(tmp.name) / "tampered.zip"
        _rewrite_zip(zip_path, tampered, _flip_checksum)
        bad = Path(tmp.name) / "bad"
        bad.mkdir()
        (bad / "keep.txt").write_text("stay", encoding="utf-8")
        code, _out, err = _cli(["clone", "--bundle", str(tampered), "--runs-dir", str(bad)])
        self.assertEqual(code, 1)
        self.assertIn("checksum", err)
        self.assertEqual((bad / "keep.txt").read_text(encoding="utf-8"), "stay")
        self.assertFalse((bad / "campaigns").exists())
        self.assertEqual(list(bad.glob("r-*")), [])

        dropped = Path(tmp.name) / "dropped.zip"
        _rewrite_zip(zip_path, dropped, lambda manifest, blobs: _drop_cas(manifest, blobs, digest))
        missing = Path(tmp.name) / "missing"
        missing.mkdir()
        (missing / "keep.txt").write_text("stay", encoding="utf-8")
        code, _out, err = _cli(["clone", "--bundle", str(dropped), "--runs-dir", str(missing)])
        self.assertEqual(code, 1)
        self.assertIn("missing", err)
        self.assertIn(digest, err)
        self.assertEqual((missing / "keep.txt").read_text(encoding="utf-8"), "stay")
        self.assertFalse((missing / "campaigns").exists())
        self.assertEqual(list(missing.glob("r-*")), [])

    def test_bundle_without_a_panel_writes_an_empty_fasta_and_refuses_a_missing_campaign(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        _write_json(root / "campaigns" / "solo" / "rules" / "v1.json", {"name": "short-gate", "iptm_min": 0.5})
        zip_path = root / "solo.zip"
        code, _out, err = _cli(["bundle", "--campaign", "solo", "--out", str(zip_path), "--runs-dir", str(root)])
        self.assertEqual(code, 0, err)
        with zipfile.ZipFile(zip_path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertEqual(archive.read("panel_v0.fasta"), b"")
            self.assertTrue(any("no panel file" in note for note in manifest["notes"]))
            self.assertIn("short-gate", archive.read("METHODS_AND_DECISIONS.md").decode())
        code, _out, err = _cli(["bundle", "--campaign", "missing", "--out", str(root / "no.zip"), "--runs-dir", str(root)])
        self.assertEqual(code, 1)
        self.assertIn("campaign directory not found", err)
        self.assertFalse((root / "no.zip").exists())

    def test_clone_finds_the_cloned_run_by_name_without_a_hand_reindex(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "src"
        name = "albumin handover"
        _write_json(
            root / CHILD / "state.json",
            {"id": CHILD, "name": name, "status": "succeeded", "steps": {}},
        )
        _write_json(
            root / "campaigns" / "handoff" / "decisions" / "d-0000000000ab.json",
            {
                "id": "d-0000000000ab",
                "choice": "keep the handover",
                "reason": "the run finished",
                "citations": [{"ref": f"run:{CHILD}", "contribution": "the fold"}],
            },
        )
        zip_path = Path(tmp.name) / "handoff.zip"
        export_bundle(root, "handoff", zip_path)
        dest = Path(tmp.name) / "dest"
        mapping = clone_bundle(zip_path, dest)
        index = SubstrateIndex(dest / "_index" / "substrate.db")
        self.assertEqual(
            index.search(name, "run"),
            [{"ref": f"run:{mapping[CHILD]}", "title": name, "kind": "run"}],
        )


class BranchHistoryTest(unittest.TestCase):
    def test_two_branches_share_a_parent_and_history_reaches_the_root(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        params = (Param("value", "string", "a value", required=True),)
        catalog = Catalog([Tool("t.note", "note", "ok", params, {"value": "v"}, handler=_note)], version="0.1.0")
        store = RunStore(tmp.name, catalog, 5.0)
        executor = Executor(store)
        root, _ = store.create(
            {"spec_version": "0.1", "name": "root", "steps": [{"id": "a", "tool": "t.note", "args": {"value": "kept"}}]},
            {},
        )
        finished = executor.execute(root)
        self.assertEqual(finished["status"], "succeeded", finished.get("error"))

        left, reused = store.fork(root, {"branch": "site-a", "fork_intent": "same_question_swap_model"})
        right, _reused_right = store.fork(root, {"branch": "site-b", "fork_intent": "same_question_swap_model"})
        self.assertEqual(reused, ["a"])
        self.assertNotEqual(left, right)
        self.assertEqual(store.state(left)["parent_run_id"], root)
        self.assertEqual(store.state(right)["parent_run_id"], root)
        self.assertEqual(store.state(left)["branch"], "site-a")
        self.assertEqual(store.state(right)["branch"], "site-b")
        self.assertEqual(json.loads((store.path(left) / "spec.json").read_text())["branch"], "site-a")
        self.assertEqual(json.loads((store.path(right) / "spec.json").read_text())["branch"], "site-b")

        deeper, _reused_deeper = store.fork(left, {"branch": "site-a", "fork_intent": "same_question_swap_model"})
        self.assertEqual([row["id"] for row in history(store, deeper)], [deeper, left, root])
        self.assertNotIn("parent_run_id", history(store, root)[-1])
        with self.assertRaises(SpecInvalid):
            store.fork(root, {"branch": "Not A Slug"})

        token = "h" * 32
        service = FlowService(store, workers=1)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        open_request = urllib.request.Request(base + f"/runs/{deeper}/history")
        with self.assertRaises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(open_request, timeout=5)
        self.assertEqual(refused.exception.code, 401)

        authed = urllib.request.Request(
            base + f"/runs/{deeper}/history",
            headers={"Authorization": f"Bearer {token}"},
        )
        with urllib.request.urlopen(authed, timeout=5) as resp:
            body = json.loads(resp.read().decode())
            self.assertEqual(resp.status, 200)
        self.assertEqual([row["id"] for row in body["history"]], [deeper, left, root])
        self.assertEqual(body["history"][1]["branch"], "site-a")
        self.assertEqual(body["history"][1]["parent_run_id"], root)
        self.assertNotIn("parent_run_id", body["history"][-1])


class MergeTest(unittest.TestCase):
    def test_merge_refuses_an_omitted_conflict_and_stores_a_named_resolution(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        seq_a = candidate_id(SEQ_A)
        seq_b = candidate_id(SEQ_B)
        _write_run(
            root,
            LEFT,
            {
                seq_a: {"iptm": {"state": "measured", "value": 0.5}, "kd": {"state": "not_measured", "value": None}},
                seq_b: {"iptm": {"state": "measured", "value": 0.2}},
            },
        )
        _write_run(
            root,
            RIGHT,
            {
                seq_a: {"iptm": {"state": "measured", "value": 0.9}, "kd": {"state": "measured", "value": 1}},
                seq_b: {"iptm": {"state": "measured", "value": 0.2}},
            },
        )
        omitted = root / "omit.json"
        omitted.write_text(json.dumps({"kept": [seq_a], "resolved_by": "ada", "conflicts": []}), encoding="utf-8")
        code, _out, err = _cli(
            ["merge", "--left", LEFT, "--right", RIGHT, "--resolution", str(omitted), "--runs-dir", str(root)]
        )
        self.assertEqual(code, 1)
        self.assertIn("iptm", err)
        self.assertIn(seq_a, err)
        self.assertIn("does not name", err)
        self.assertFalse((root / "_merges").exists())

        named = root / "keep.json"
        named.write_text(
            json.dumps(
                {
                    "kept": [seq_a],
                    "resolved_by": "ada",
                    "conflicts": [{"candidate_id": seq_a, "metric": "iptm"}],
                }
            ),
            encoding="utf-8",
        )
        code, out, err = _cli(
            ["merge", "--left", LEFT, "--right", RIGHT, "--resolution", str(named), "--runs-dir", str(root)]
        )
        self.assertEqual(code, 0, err)
        merge_id = out.strip()
        self.assertRegex(merge_id, r"^m-[0-9a-f]{12}$")
        stored = json.loads((root / "_merges" / f"{merge_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(stored["id"], merge_id)
        self.assertEqual(stored["left"], LEFT)
        self.assertEqual(stored["right"], RIGHT)
        self.assertEqual(stored["kept"], [seq_a])
        self.assertEqual(stored["resolved_by"], "ada")
        self.assertEqual(
            [(item["candidate_id"], item["metric"]) for item in stored["conflicts"]],
            [(seq_a, "iptm")],
        )
        self.assertEqual(stored["conflicts"][0]["left_value"], 0.5)
        self.assertEqual(stored["conflicts"][0]["right_value"], 0.9)
        self.assertNotIn("winner", stored)


def _write_run(root: Path, run_id: str, metrics: dict) -> None:
    _write_json(
        root / run_id / "state.json",
        {
            "id": run_id,
            "name": "score",
            "status": "succeeded",
            "steps": {},
            "candidates": [{"candidate_id": cid, "metrics": values} for cid, values in metrics.items()],
        },
    )


def _rewrite_zip(src: Path, dest: Path, edit) -> None:
    with zipfile.ZipFile(src) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        blobs = {name: archive.read(name) for name in archive.namelist() if name != "manifest.json"}
    manifest, blobs = edit(manifest, blobs)
    with zipfile.ZipFile(dest, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest, indent=1, sort_keys=True) + "\n")
        for name, raw in blobs.items():
            archive.writestr(name, raw)


def _flip_checksum(manifest: dict, blobs: dict) -> tuple[dict, dict]:
    digest = manifest["files"]["candidates.csv"]
    manifest["files"]["candidates.csv"] = ("0" if digest[0] != "0" else "1") + digest[1:]
    return manifest, blobs


def _drop_cas(manifest: dict, blobs: dict, digest: str) -> tuple[dict, dict]:
    arc = f"cas/sha256/{digest[:2]}/{digest}"
    del manifest["files"][arc]
    del blobs[arc]
    return manifest, blobs


if __name__ == "__main__":
    unittest.main()
