"""Preflight warnings stay on an exploratory spec. An official panel is refused when controls differ."""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from proteinrouter.flow.catalog import Catalog, Param, Result, Tool
from proteinrouter.flow.engine import RunStore
from proteinrouter.flow.mcp import McpApp
from proteinrouter.flow.server import FlowService, make_handler
from proteinrouter.flow.spec import validate


def _hold(args, ctx):
    return Result({})


def _catalog():
    crop_params = (
        Param("residues", "string", "ranges"),
        Param("structure", "string", "a structure"),
    )
    fold_params = (
        Param("structure", "string", "a structure"),
        Param("sequence", "string", "a sequence"),
        Param("recycling_steps", "integer", "recycles"),
        Param("diffusion_samples", "integer", "samples"),
        Param("sampling_steps", "integer", "steps"),
    )
    crop = Tool("local.crop_structure", "crop", "ok", crop_params, {"structure_file": "file", "gaps": "gaps"}, handler=_hold)
    fold = Tool("nvidia.boltz2", "fold", "ok", fold_params, {"structure_file": "file"}, handler=_hold)
    return Catalog([crop, fold])


def _spec(steps):
    return {"spec_version": "0.1", "name": "preflight", "steps": steps}


def _fold(step_id, **args):
    body = {"recycling_steps": 10, "diffusion_samples": 5, "sampling_steps": 50}
    body.update(args)
    return {"id": step_id, "tool": "nvidia.boltz2", "args": body}


def _settings(**overrides):
    settings = {"model": "boltz2", "diffusion_samples": 5, "recycling_steps": 10, "sampling_steps": 50, "use_msa": True}
    settings.update(overrides)
    return settings


class PreflightTest(unittest.TestCase):
    def setUp(self):
        self.catalog = _catalog()

    def _warnings(self, steps):
        report = validate(_spec(steps), self.catalog, {}, 5.0)
        self.assertTrue(report["ok"], report["errors"])
        return report["warnings"]

    def test_a_weak_boltz_setting_warns_and_stays_valid(self):
        warnings = self._warnings([_fold("fold", recycling_steps=3, diffusion_samples=1)])
        self.assertTrue(any("recycling_steps to 3" in item for item in warnings))
        self.assertTrue(any("diffusion_samples to 1" in item for item in warnings))

    def test_catalog_defaults_and_a_full_chain_fold_stay_quiet(self):
        warnings = self._warnings([
            {"id": "crop", "tool": "local.crop_structure", "args": {"residues": "10-20"}},
            _fold("fold", sequence="ACDE"),
        ])
        self.assertEqual(warnings, [])

    def test_a_crop_with_a_gap_and_no_full_chain_follow_up_warns(self):
        warnings = self._warnings([
            {"id": "crop", "tool": "local.crop_structure", "args": {"residues": "10-20,40-50"}},
            _fold("fold", structure="${steps.crop.structure_file}"),
        ])
        self.assertTrue(any("crop-only validation in crop" in item for item in warnings))
        self.assertTrue(any("not contiguous" in item for item in warnings))

    def test_a_control_scored_differently_warns(self):
        warnings = self._warnings([
            _fold("fold", diffusion_samples=5),
            _fold("control_fold", diffusion_samples=1),
        ])
        self.assertTrue(any("diffusion_samples" in item and "control_fold" in item for item in warnings))

    def test_validate_spec_keeps_the_warning_and_does_not_error(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RunStore(tmp.name, self.catalog, 5.0)
        app = McpApp(store, author="ada")
        response = app.handle({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "validate_spec", "arguments": {"spec": _spec([_fold("fold", recycling_steps=3)])}},
        })
        self.assertFalse(response["result"]["isError"])
        report = json.loads(response["result"]["content"][0]["text"])
        self.assertTrue(report["ok"])
        self.assertTrue(any("recycling_steps" in item for item in report["warnings"]))


class PanelRouteTest(unittest.TestCase):
    def test_an_official_panel_requires_matched_controls(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = RunStore(tmp.name, Catalog([]), 5.0)
        service = FlowService(store, workers=1)
        service.start()
        token = "t" * 32
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, {token: "ada"}, "http://127.0.0.1"))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.shutdown)
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def post(body):
            req = urllib.request.Request(
                base + "/panels",
                data=json.dumps(body).encode(),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode())

        candidates = [{"candidate_id": "seq_" + "ab" * 8, "label": "one"}]
        refused, errors = post({
            "name": "round-1",
            "candidate_settings": _settings(diffusion_samples=5),
            "control_settings": _settings(diffusion_samples=1),
            "candidates": candidates,
        })
        self.assertEqual(refused, 422)
        self.assertTrue(any("diffusion_samples" in item for item in errors["errors"]))
        self.assertEqual(list(Path(tmp.name).glob("_panels/*.json")), [])

        status, created = post({
            "name": "round-1",
            "candidate_settings": _settings(),
            "control_settings": _settings(),
            "candidates": candidates,
        })
        self.assertEqual(status, 201, created)
        req = urllib.request.Request(base + created["url"], headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req) as resp:
            panel = json.loads(resp.read().decode())
        self.assertEqual(panel["author"], "ada")
        self.assertTrue(panel["official"])
        self.assertEqual(panel["candidates"][0]["candidate_id"], candidates[0]["candidate_id"])
