"""Command line for the workflow runner.

    python3 -m proteinrouter.flow catalog                       tools the runner has
    python3 -m proteinrouter.flow validate spec.json [--inputs inputs.json]
    python3 -m proteinrouter.flow run spec.json [--inputs inputs.json]     run in the foreground
    python3 -m proteinrouter.flow skill [--out skill/skill.md]  write the planner skill file
    python3 -m proteinrouter.flow serve [--port 8801]           HTTP API
    python3 -m proteinrouter.flow demo-seed [--clear]           write synthetic demo runs into the run store
    python3 -m proteinrouter.flow reindex [--runs-dir runs]     rebuild the SQLite index from state.json files
    python3 -m proteinrouter.flow exec -- <command...>          run a command once and record it
    python3 -m proteinrouter.flow mcp [--runs-dir runs]         MCP tools on stdin
    python3 -m proteinrouter.flow token                         print a new random API token
    python3 -m proteinrouter.flow bundle --campaign <slug> --out handoff.zip
    python3 -m proteinrouter.flow clone --bundle handoff.zip --runs-dir <dest>
    python3 -m proteinrouter.flow merge --left <run_id> --right <run_id> --resolution resolution.json --runs-dir <dir>
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

from proteinrouter.envfile import load_env
from proteinrouter.flow import skillgen
from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import REPO, default_catalog
from proteinrouter.flow.engine import Executor, RunStore, clear_demo_runs


def _load(path: str):
    return json.loads(Path(path).read_text())


def _unwrap(doc, inputs_path):
    """spec.json may be a bare spec or {"spec":..., "inputs":...}."""
    inputs = _load(inputs_path) if inputs_path else {}
    if isinstance(doc, dict) and "spec" in doc and "steps" not in doc:
        return doc["spec"], doc.get("inputs") or inputs
    return doc, inputs


def main(argv: list[str] | None = None) -> int:
    load_env(REPO / ".env")
    ap = argparse.ArgumentParser(prog="proteinrouter.flow", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    runs_default = os.environ.get("FLOW_RUNS_DIR", str(REPO / "runs"))
    max_usd = float(os.environ.get("FLOW_MAX_RUN_USD", "5"))
    public = os.environ.get("FLOW_PUBLIC_URL", "https://protein.nedilko.tech")

    sub.add_parser("catalog")
    sub.add_parser("token")
    v = sub.add_parser("validate")
    v.add_argument("spec")
    v.add_argument("--inputs")
    r = sub.add_parser("run")
    r.add_argument("spec")
    r.add_argument("--inputs")
    r.add_argument("--runs-dir", default=runs_default)
    s = sub.add_parser("skill")
    s.add_argument("--out", default=str(REPO / "skill" / "skill.md"))
    sv = sub.add_parser("serve")
    sv.add_argument("--host", default="127.0.0.1")
    sv.add_argument("--port", type=int, default=int(os.environ.get("FLOW_PORT", "8801")))
    sv.add_argument("--workers", type=int, default=2)
    sv.add_argument("--runs-dir", default=runs_default)
    sv.add_argument("--insecure-no-auth", action="store_true")
    ds = sub.add_parser("demo-seed", help="write synthetic demo runs (flagged demo: true) into the run store")
    ds.add_argument("--runs-dir", default=runs_default)
    ds.add_argument("--clear", action="store_true", help="first delete the existing demo runs (never a real run)")
    rx = sub.add_parser("reindex", help="rebuild the SQLite index from the JSON run records")
    rx.add_argument("--runs-dir", default=runs_default)
    ex = sub.add_parser("exec", help="run a command once and record it")
    ex.add_argument("--runs-dir", default=runs_default)
    ex.add_argument("--timeout", type=float, default=60)
    ex.add_argument("command", nargs=argparse.REMAINDER, help="the command, after --")
    mc = sub.add_parser("mcp", help="serve the eight MCP tools on stdin")
    mc.add_argument("--runs-dir", default=runs_default)
    bu = sub.add_parser("bundle", help="export a campaign workspace to a zip")
    bu.add_argument("--campaign", required=True)
    bu.add_argument("--out", required=True)
    bu.add_argument("--runs-dir", default=runs_default)
    cl = sub.add_parser("clone", help="import a bundle into another runs directory")
    cl.add_argument("--bundle", required=True)
    cl.add_argument("--runs-dir", required=True)
    mg = sub.add_parser("merge", help="record an explicit merge of two runs")
    mg.add_argument("--left", required=True)
    mg.add_argument("--right", required=True)
    mg.add_argument("--resolution", required=True)
    mg.add_argument("--runs-dir", required=True)
    args = ap.parse_args(argv)
    catalog = default_catalog()

    if args.cmd == "token":
        print(secrets.token_urlsafe(32))
        return 0
    if args.cmd == "catalog":
        for t in catalog.tools.values():
            print(f"{t.name:28} {t.status:9} ${t.cost_usd:<5.2f} {t.summary}")
        return 0
    if args.cmd == "skill":
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(skillgen.render(catalog, public, max_usd) + "\n")
        print(f"wrote {out} ({out.stat().st_size} bytes)")
        return 0
    if args.cmd in ("validate", "run"):
        spec, inputs = _unwrap(_load(args.spec), args.inputs)
        report = specmod.validate(spec, catalog, inputs, max_usd)
        if args.cmd == "validate" or not report["ok"]:
            print(json.dumps(report, indent=1))
            return 0 if report["ok"] else 1
        store = RunStore(args.runs_dir, catalog, max_usd)
        run_id, _ = store.create(spec, inputs)
        print(f"run {run_id} in {Path(args.runs_dir) / run_id}", file=sys.stderr)
        state = Executor(store).execute(run_id)
        print(json.dumps(state, indent=1))
        if state["status"] == "succeeded":
            print(Path(args.runs_dir, run_id, "outputs.json").read_text())
        return 0 if state["status"] == "succeeded" else 1
    if args.cmd == "demo-seed":
        from proteinrouter.flow import demo_runs

        runs_dir = Path(args.runs_dir)
        if args.clear:
            gone = clear_demo_runs(runs_dir)
            print(f"cleared {len(gone)} demo run(s)")
        ids = demo_runs.write_demo_runs(runs_dir, clear=False)
        for run_id in ids:
            print(run_id)
        print(f"seeded {len(ids)} demo run(s) in {runs_dir}")
        return 0
    if args.cmd == "reindex":
        from proteinrouter.flow.index import reindex

        count = reindex(Path(args.runs_dir))
        print(f"indexed {count} run(s) in {args.runs_dir}")
        return 0
    if args.cmd == "exec":
        from proteinrouter.flow.external import exec_local

        command = list(args.command)
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            print("usage: python3 -m proteinrouter.flow exec -- <command>...", file=sys.stderr)
            return 2
        store = RunStore(args.runs_dir, catalog, max_usd)
        try:
            record = exec_local(store, command, "cli", timeout_s=args.timeout)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(record, indent=1))
        return 0 if record["status"] == "succeeded" else 1
    if args.cmd == "mcp":
        from proteinrouter.flow.mcp import McpApp, serve_stdio
        from proteinrouter.flow.server import FlowService

        store = RunStore(args.runs_dir, catalog, max_usd)
        service = FlowService(store, workers=1)
        service.start()
        serve_stdio(McpApp(store, service.enqueue, "local"))
        return 0
    if args.cmd == "bundle":
        from proteinrouter.flow.bundle import BundleError, export_bundle

        try:
            export_bundle(args.runs_dir, args.campaign, args.out)
        except BundleError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"wrote {args.out}")
        return 0
    if args.cmd == "clone":
        from proteinrouter.flow.bundle import BundleError, clone_bundle

        try:
            mapping = clone_bundle(args.bundle, args.runs_dir)
        except BundleError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps({"runs": mapping}, indent=1, sort_keys=True))
        return 0
    if args.cmd == "merge":
        from proteinrouter.flow.bundle import BundleError, merge_runs

        try:
            resolution = json.loads(Path(args.resolution).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            print(f"resolution is not JSON: {exc}", file=sys.stderr)
            return 1
        try:
            record = merge_runs(args.runs_dir, args.left, args.right, resolution)
        except BundleError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(record["id"])
        return 0
    if args.cmd == "serve":
        from proteinrouter.flow.server import serve

        httpd, _ = serve(args.runs_dir, args.host, args.port, args.workers, public, max_usd, args.insecure_no_auth)
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\n[flow] stopped")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
