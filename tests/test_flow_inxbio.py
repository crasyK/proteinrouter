"""Offline tests for the InXBio flow tools: a fake MCP server replays real response shapes.

Fixtures under tests/fixtures/inxbio/ are copies of what platform.inx.bio/api/mcp returned on
2026-11-27 for one ESMFold2 job on ubiquitin (account and user ids replaced). The key never
appears in them. Boltz-2 and BindCraft2 were never run: their tests use shapes built from the
tool schemas and check what the handlers do with them, not that InXBio behaves that way.
"""

import base64
import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow import catalog as cat
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Ctx, StepError, default_catalog
from proteinrouter.flow.engine import Executor, RunStore
from proteinrouter.flow.tools import inxbio

FIX = Path(__file__).parent / "fixtures" / "inxbio"
UBQ = "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
KEY = "inxbio-test-key-0123456789abcdef"
URL = "https://platform.inx.bio/api/mcp/"
HIST, FASTA_ID = "041d4841706c617d", "dc8066a4799cee06"


def fx(name):
    return json.loads((FIX / f"{name}.json").read_text())


CIF = (FIX / "esmfold2_head.cif").read_text()


def sse(result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": 1}
    msg.update({"error": error} if error else {"result": result})
    return 200, ("event: message\ndata: " + json.dumps(msg) + "\n\n").encode()


def ok(structured):
    return sse({"content": [{"type": "text", "text": json.dumps(structured)}], "structuredContent": structured, "isError": False})


def tool_error(text):
    return sse({"content": [{"type": "text", "text": text}], "isError": True})


class FakeMcp:
    """Stands in for inxbio._http. Records every tool call (with the key removed)."""

    def __init__(self, *, job_states=("running", "ok"), overrides=None, download_host="demo.protxplain.com"):
        self.job_states = list(job_states)
        self.overrides = overrides or {}
        self.download_host = download_host
        self.tool_calls = []
        self.uploads = []
        self.http_calls = []
        self.polls = 0
        self.run_fix = fx("run_tool_esmfold2")

    def __call__(self, method, url, body=None, headers=None):
        headers = headers or {}
        self.http_calls.append((method, url, dict(headers)))
        if method == "GET":  # a dataset download
            if headers.get("x-api-key") != KEY:
                return 403, b'{"err_msg":"HistoryDatasetAssociation is not accessible by user"}'
            return 200, CIF.encode()
        req = json.loads(body)
        if req["method"] == "tools/list":
            return sse({"tools": [{"name": n, "description": "", "inputSchema": {}} for n in fx("tools_list")["names"]]})
        assert req["method"] == "tools/call"
        name, args = req["params"]["name"], dict(req["params"]["arguments"])
        assert args.pop("api_key") == KEY
        self.tool_calls.append((name, args))
        if name in self.overrides:
            return self.overrides[name](args)
        if name == "create_history":
            return ok({"name": args["name"], "id": HIST, "deleted": False})
        if name == "upload_file_from_url":
            self.uploads.append(args)
            return ok({"outputs": [{"id": FASTA_ID, "name": args["file_name"], "state": "queued"}], "jobs": [{"id": "73eedf3193782fb8"}]})
        if name == "get_dataset_details":
            return ok({"dataset": {"name": "x", "state": "ok"}})
        if name == "run_tool":
            return ok(self.run_fix)
        if name == "get_job_status":
            state = self.job_states[min(self.polls, len(self.job_states) - 1)]
            self.polls += 1
            status = fx("job_status_ok")
            status["job"]["state"] = state
            return ok(status)
        if name == "peek_dataset_content":
            return ok(fx("peek_summary"))
        if name == "download_dataset":
            meta = fx("download_dataset")
            meta["download_url"] = f"https://{self.download_host}/api/datasets/{args['dataset_id']}/display"
            return ok(meta)
        if name == "get_job_errors":
            return ok({"dataset_id": args["dataset_id"], "state": "error", "exit_code": 1, "stderr": "CUDA out of memory", "info": None})
        if name == "get_collection_details":
            return ok(fx("collection_structures"))
        return tool_error(f"unknown tool {name}")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_dir = Path(self.tmp.name)
        self.logs = []
        self.cancel = False
        env = mock.patch.dict(os.environ, {"INXBIO_API_KEY": KEY, "INXBIO_MCP_URL": URL}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for name in ("INXBIO_MAX_USD_PER_JOB", "INXBIO_MAX_USD_TOTAL"):
            os.environ.pop(name, None)
        patches = (mock.patch.object(inxbio.time, "sleep", lambda s: None), mock.patch.object(inxbio, "POLL_S", 0), mock.patch.object(inxbio, "_spent", 0.0))
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def ctx(self):
        return Ctx(self.run_dir, self.run_dir / "steps" / "a", cat.REPO, "run-1234:a", log=self.logs.append, cancelled=lambda: self.cancel)

    def call(self, tool, args, api):
        with mock.patch.object(inxbio, "_http", api):
            return default_catalog().get(tool).handler(args, self.ctx())


class Esmfold2Test(Base):
    def test_success_uploads_runs_polls_and_parses_the_summary(self):
        api = FakeMcp()
        out = self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)
        d = out.data
        self.assertAlmostEqual(d["ptm"], 0.7724, places=3)
        self.assertIsNone(d["iptm"])  # InXBio reports 0.0 for a single chain; the convention says null
        self.assertAlmostEqual(d["plddt"], 0.8186, places=3)
        self.assertEqual(d["structure_format"], "mmcif")
        self.assertEqual(d["structure_file"], "steps/a/model_0.cif")
        self.assertEqual(d["job_id"], "9265b28ef07c1953")
        self.assertEqual(d["history_id"], HIST)
        self.assertEqual(out.files["model_0.cif"], CIF)
        names = [n for n, _ in api.tool_calls]
        self.assertEqual(names[:3], ["create_history", "upload_file_from_url", "get_dataset_details"])
        self.assertLess(names.index("run_tool"), names.index("get_job_status"))
        up = api.uploads[0]
        self.assertTrue(up["url"].startswith("base64://"))
        self.assertEqual(base64.b64decode(up["url"][9:]).decode(), f">A\n{UBQ}\n")
        self.assertEqual(up["file_type"], "fasta")
        run_args = dict(api.tool_calls)["run_tool"]
        self.assertEqual(run_args["tool_id"], "andromeda_esmfold2")
        self.assertEqual(run_args["inputs"], {"sequences": {"src": "hda", "id": FASTA_ID}})
        self.assertTrue(any("submitted" in l for l in self.logs))

    def test_key_goes_only_to_inxbio_hosts(self):
        api = FakeMcp()
        self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)
        gets = [(u, h) for m, u, h in api.http_calls if m == "GET"]
        self.assertEqual(len(gets), 1)
        self.assertTrue(gets[0][0].startswith("https://demo.protxplain.com/"))
        evil = FakeMcp(download_host="evil.example.com")
        with self.assertRaisesRegex(StepError, "unexpected host"):
            self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, evil)
        self.assertFalse([1 for m, u, h in evil.http_calls if m == "GET"])

    def test_every_request_carries_a_user_agent_cloudflare_accepts(self):
        # the real server answers 403 error 1010 to Python-urllib: _http must set its own agent
        seen = {}

        class Resp:
            status = 200
            headers = {}

            def read(self, n=-1):
                return b"{}"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(req, timeout=0):
            seen.update({k.lower(): v for k, v in req.header_items()})
            return Resp()

        with mock.patch.object(inxbio._opener, "open", fake_open):
            inxbio._http("POST", URL, b"{}", {})
        self.assertEqual(seen["user-agent"], "proteinrouter-flow/0.1")

    def test_job_error_reports_stderr(self):
        api = FakeMcp(job_states=("running", "error"))
        with self.assertRaisesRegex(StepError, r"ESMFold2 error \(job 9265b28ef07c1953\): CUDA out of memory"):
            self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)

    def test_cancel_says_the_remote_job_keeps_running(self):
        api = FakeMcp(job_states=("running",))
        ctx = self.ctx()
        n = []

        def cancelled():
            n.append(1)
            return len(n) > 8

        ctx.cancelled = cancelled
        with mock.patch.object(inxbio, "_http", api):
            with self.assertRaisesRegex(StepError, r"cancelled \(InXBio has no cancel for tool jobs"):
                default_catalog().get("inxbio.esmfold2").handler({"chains": {"A": UBQ}}, ctx)

    def test_tool_error_text_is_scrubbed(self):
        api = FakeMcp(overrides={"create_history": lambda a: tool_error(f"bad key {KEY}")})
        with self.assertRaises(StepError) as cm:
            self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)
        self.assertNotIn(KEY, str(cm.exception))
        self.assertIn("[redacted]", str(cm.exception))

    def test_jsonrpc_error_and_http_errors(self):
        for api, pattern in (
            (lambda *a, **k: sse(error={"code": -32602, "message": "Invalid params"}), "Invalid params"),
            (lambda *a, **k: (403, b'{"error_code":1010,"title":"Error 1010: Access denied"}'), "Cloudflare blocked"),
            (lambda *a, **k: (502, b"bad gateway"), "HTTP 502"),
        ):
            with self.subTest(pattern=pattern):
                with self.assertRaisesRegex(StepError, pattern):
                    self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)

    def test_network_error(self):
        def api(*a, **k):
            raise inxbio._NetError("connection reset")

        with self.assertRaisesRegex(StepError, "network error: connection reset"):
            self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)

    def test_size_caps(self):
        with mock.patch.object(inxbio, "MAX_UPLOAD_BYTES", 20):
            with self.assertRaisesRegex(StepError, "larger than"):
                self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, FakeMcp())
        with mock.patch.object(inxbio, "_http", FakeMcp()):
            with self.assertRaisesRegex(StepError, "result is larger than"):
                inxbio.download("2bcc6c50b2997b99", cap=10)
        with mock.patch.object(inxbio, "MAX_BYTES", 10):
            with self.assertRaisesRegex(StepError, "response is larger than"):
                self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, FakeMcp())

    def test_bad_chains(self):
        for chains, pattern in (({}, "chains must be"), ({"A": "MK V1"}, "protein sequence"), ({"A b": "MKV"}, "chain id"), ({"A": "M" * 5000}, "longer than")):
            with self.subTest(chains=chains):
                with self.assertRaisesRegex(StepError, pattern):
                    self.call("inxbio.esmfold2", {"chains": chains}, FakeMcp())

    def test_upload_that_never_gets_ok_fails(self):
        api = FakeMcp(overrides={"get_dataset_details": lambda a: ok({"dataset": {"state": "error"}})})
        with self.assertRaisesRegex(StepError, "ended as error"):
            self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)

    def test_two_chains_keep_iptm(self):
        peek = fx("peek_summary")
        header, row = peek["content_preview"].splitlines()[:2]
        cols = header.split("\t")
        vals = row.split("\t")
        vals[cols.index("iptm")] = "0.61"
        peek["content_preview"] = header + "\n" + "\t".join(vals) + "\n"
        api = FakeMcp(overrides={"peek_dataset_content": lambda a: ok(peek)})
        out = self.call("inxbio.esmfold2", {"chains": {"A": UBQ, "B": UBQ[:30]}}, api)
        self.assertEqual(out.data["iptm"], 0.61)
        self.assertEqual(base64.b64decode(api.uploads[0]["url"][9:]).decode().count(">"), 2)


class GuardTest(Base):
    def test_per_job_cap_refuses_before_any_remote_call(self):
        api = FakeMcp()
        with mock.patch.dict(os.environ, {"INXBIO_MAX_USD_PER_JOB": "0.1"}):
            with self.assertRaisesRegex(StepError, r"refused: inxbio.esmfold2 is estimated at US\$0.15 per job, above INXBIO_MAX_USD_PER_JOB=0.1"):
                self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)
        self.assertEqual(api.tool_calls, [])

    def test_bindcraft2_is_refused_by_default(self):
        api = FakeMcp()
        pdb = "ATOM      1  N   MET A   1      11.104  13.207   2.100  1.00  0.00           N\nEND\n"
        with self.assertRaisesRegex(StepError, "inxbio.bindcraft2 is estimated at US\\$3.00"):
            self.call("inxbio.bindcraft2", {"target": pdb}, api)
        self.assertEqual(api.tool_calls, [])

    def test_total_cap_counts_jobs_in_this_process(self):
        with mock.patch.dict(os.environ, {"INXBIO_MAX_USD_TOTAL": "0.2"}):
            self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, FakeMcp())
            api = FakeMcp()
            with self.assertRaisesRegex(StepError, "INXBIO_MAX_USD_TOTAL=0.2"):
                self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, api)
            self.assertEqual(api.tool_calls, [])

    def test_bad_cap_values(self):
        with mock.patch.dict(os.environ, {"INXBIO_MAX_USD_PER_JOB": "lots"}):
            with self.assertRaisesRegex(StepError, "must be numbers"):
                self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, FakeMcp())

    def test_missing_key_and_insecure_url(self):
        with mock.patch.dict(os.environ, {"INXBIO_API_KEY": ""}):
            with self.assertRaisesRegex(StepError, "INXBIO_API_KEY is not set"):
                self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, FakeMcp())
        with mock.patch.dict(os.environ, {"INXBIO_MCP_URL": "http://platform.inx.bio/api/mcp/"}):
            with self.assertRaisesRegex(StepError, "https"):
                self.call("inxbio.esmfold2", {"chains": {"A": UBQ}}, FakeMcp())


class Boltz2Test(Base):
    """Shapes below are built from the live tool schema, not from a run."""

    def api(self):
        run = fx("run_tool_esmfold2")
        run["outputs"] = [
            {"output_name": "summary", "id": "aaaa1111aaaa1111"},
            {"output_name": "metadata", "id": "bbbb1111bbbb1111"},
        ]
        run["output_collections"] = {"structures_mmcif": {"id": "1502fe8032c4f175", "src": "hdca"}}
        # the live server returned output_collections as a dict in the run_tool answer of ESMFold2
        run["output_collections"] = [{"id": "1502fe8032c4f175", "output_name": "structures_mmcif"}]
        api = FakeMcp()
        api.run_fix = run
        return api

    def test_yaml_input_collection_and_summary(self):
        api = self.api()
        out = self.call("inxbio.boltz2", {"chains": {"A": UBQ, "B": "MKV"}, "use_msa_server": True}, api)
        self.assertEqual(out.data["structure_format"], "mmcif")
        self.assertAlmostEqual(out.data["ptm"], 0.7724, places=3)
        yaml_text = base64.b64decode(api.uploads[0]["url"][9:]).decode()
        self.assertIn("      id: A\n      sequence: " + UBQ, yaml_text)
        self.assertNotIn("msa: empty", yaml_text)
        run_args = dict(api.tool_calls)["run_tool"]
        self.assertEqual(run_args["tool_id"], "andromeda_boltz2")
        self.assertEqual(run_args["inputs"]["input_format"], "yaml")
        self.assertTrue(run_args["inputs"]["use_msa_server"])
        self.assertIn(("get_collection_details", {"collection_id": "1502fe8032c4f175"}), api.tool_calls)

    def test_single_sequence_mode_writes_msa_empty(self):
        api = self.api()
        self.call("inxbio.boltz2", {"chains": {"A": UBQ}}, api)
        self.assertIn("msa: empty", base64.b64decode(api.uploads[0]["url"][9:]).decode())

    def test_missing_outputs_is_an_error(self):
        api = FakeMcp()  # an ESMFold2-shaped answer has no structures_mmcif collection
        with self.assertRaisesRegex(StepError, "returned no structure or summary"):
            self.call("inxbio.boltz2", {"chains": {"A": UBQ}}, api)


class Bindcraft2Test(Base):
    def test_runs_with_a_raised_cap_and_parses_fasta_and_designs(self):
        run = fx("run_tool_esmfold2")
        run["outputs"] = [
            {"output_name": "sequences", "id": "cccc1111cccc1111"},
            {"output_name": "designs", "id": "dddd1111dddd1111"},
        ]
        run["output_collections"] = [{"id": "1502fe8032c4f175", "output_name": "structures"}]
        api = FakeMcp()
        api.run_fix = run
        designs = "design_id\ti_ptm\nd1\t0.8\n"
        api.overrides["peek_dataset_content"] = lambda a: ok({"content_preview": designs})
        orig = api.__call__

        def get_fasta(method, url, body=None, headers=None):
            if method == "GET" and url.endswith("cccc1111cccc1111/display"):
                return 200, b">d1\nAAAKKK\n>d2\nCCCDDD\n"
            return orig(method, url, body, headers)

        pdb = "ATOM      1  N   MET A   1      11.104  13.207   2.100  1.00  0.00           N\nEND\n"
        with mock.patch.dict(os.environ, {"INXBIO_MAX_USD_PER_JOB": "5"}):
            out = self.call("inxbio.bindcraft2", {"target": pdb, "chain": "A", "hotspots": "A1", "num_designs": 2}, get_fasta)
        self.assertEqual(out.data["sequences"], ["AAAKKK", "CCCDDD"])
        self.assertEqual(out.data["design_rows"], [{"design_id": "d1", "i_ptm": "0.8"}])
        self.assertEqual(out.data["structure_format"], "mmcif")
        self.assertEqual(out.data["structure_file"], "steps/a/design_0.cif")

    def test_input_checks(self):
        pdb = "ATOM      1  N   MET A   1      11.104  13.207   2.100  1.00  0.00           N\nEND\n"
        with mock.patch.dict(os.environ, {"INXBIO_MAX_USD_PER_JOB": "5"}):
            for args, pattern in (
                ({"target": pdb, "num_designs": 9}, "num_designs"),
                ({"target": pdb, "hotspots": "A1; rm"}, "hotspots"),
                ({"target": pdb, "chain": "Z"}, "left no atoms"),
            ):
                with self.subTest(args=args):
                    with self.assertRaisesRegex(StepError, pattern):
                        self.call("inxbio.bindcraft2", args, FakeMcp())


class ClientTest(Base):
    def test_tools_list_pages_and_the_catalog_listing_matches_the_fixture(self):
        tools = None
        with mock.patch.object(inxbio, "_http", FakeMcp()):
            tools = inxbio.list_tools()
        listing = fx("tools_list")
        self.assertEqual(len(tools), listing["count"])
        self.assertEqual(listing["count"], 53)
        for name in ("run_tool", "get_job_status", "upload_file_from_url", "download_dataset", "peek_dataset_content", "create_history"):
            self.assertIn(name, listing["names"])
            self.assertIn("api_key", listing["observed"][name]["properties"])  # the key is an argument, not only a header

    def test_catalog_entries_and_status_honesty(self):
        c = default_catalog()
        for name in ("inxbio.esmfold2", "inxbio.boltz2", "inxbio.bindcraft2"):
            t = c.get(name)
            self.assertEqual(t.status, "untested", name)
            self.assertGreater(t.cost_usd, 0)
            self.assertIn("cancel", t.note)
        self.assertTrue(c.get("inxbio.bindcraft2").requires_approval)
        self.assertEqual(c.get("inxbio.esmfold2").param("chains").type, "json")

    def test_through_the_flow_engine(self):
        spec = {
            "spec_version": "0.1",
            "name": "inxbio-offline",
            "budget": {"usd_max": 1},
            "steps": [{"id": "fold", "tool": "inxbio.esmfold2", "args": {"chains": {"A": UBQ}}}],
            "outputs": {"file": "${steps.fold.structure_file}", "plddt": "${steps.fold.plddt}"},
        }
        catalog = default_catalog()
        self.assertTrue(specmod.validate(spec, catalog, {})["ok"])
        with mock.patch.object(inxbio, "_http", FakeMcp()):
            with tempfile.TemporaryDirectory() as tmp:
                store = RunStore(tmp, catalog, 5.0)
                run_id, _ = store.create(spec, {})
                state = Executor(store).execute(run_id)
                self.assertEqual(state["status"], "succeeded", state.get("error"))
                outputs = json.loads((store.path(run_id) / "outputs.json").read_text())
                self.assertEqual(outputs["file"], "steps/fold/model_0.cif")
                self.assertTrue(0 < outputs["plddt"] <= 1)
                self.assertNotIn(KEY, (store.path(run_id) / "run.log").read_text())

    def test_a_budget_of_zero_dollars_refuses_the_spec(self):
        spec = {"spec_version": "0.1", "name": "x", "budget": {"usd_max": 0}, "steps": [{"id": "fold", "tool": "inxbio.esmfold2", "args": {"chains": {"A": UBQ}}}]}
        report = specmod.validate(spec, default_catalog(), {})
        self.assertFalse(report["ok"])


if __name__ == "__main__":
    unittest.main()
