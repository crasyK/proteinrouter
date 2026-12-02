#!/usr/bin/env python3
"""Mock backend for the live dashboard. Standard library only.

Start it on a spare port (never the live service's 8801; other agents may hold 8811 and 8812, so 8813 here), then open the dashboard against it:

    python3 scripts/flow_mock_server.py --port 8813
    # browser: http://127.0.0.1:8813/?token=mock-token-0123456789&demo=include
    # curl:    curl -s -H "Authorization: Bearer mock-token-0123456789" "http://127.0.0.1:8813/runs?demo=include"
    # stop:    Ctrl-C (or kill the process); it holds no state on disk

The page is served from src/proteinrouter/flow/static/dashboard.html at GET /; the token travels in the URL
fragment (never sent to the server). The mock makes no network calls and costs nothing.

Serves the telemetry contract with fake but realistic data (GET /runs, /runs/<id>, /spec, /inputs,
/outputs, /steps/<sid>, /files, /log, /stats, /events and /runs/<id>/events as SSE or JSON polling,
POST cancel/approve). The filler runs progress over time; new filler runs keep arriving.

DEMO runs. Every mock run is fake, so every one is flagged `demo: true` (a key on each GET /runs item and on GET /runs/<id>,
right after `kind`), like the demo runs a real runner stores. GET /runs takes `demo=exclude` (the default: demo runs are NOT
returned, so the mock's default list is empty) | `include` (both) | `only`; any other value answers 400. The dashboard asks
for `include`. POST cancel and approve answer 409 for a demo run (the mock's own simulation of the fillers can be switched on
with --allow-demo-actions, or POST /__mock/mode {"allow_demo_actions": true}, for UI development). GET /stats counts real runs
only (so, in the mock, all zeros) and carries `demo_runs`, the number of demo runs.

Every run has a `kind` (string or null): a key on each GET /runs item and on GET /runs/<id>, and in the data of
its run.queued event. Spec steps may carry an `arm` (a parallel arm; steps without one are shared).

Nine SYNTHETIC runs come from src/proteinrouter/flow/demo_runs.py (the only place the fixtures live; the same module seeds a real
run store with `python3 -m proteinrouter.flow demo-seed`). Their specs are the real files (designs/hsa_replication/*.spec.json and
designs/run_kinds/*.spec.json, read at start-up), every step output has the shape the real tool produces, filled with
deterministic made-up numbers (nothing was folded), and each run log says SYNTHETIC DEMO DATA:
    r-d3a0c0000001  validation        "hsa-binder-validation (synthetic demo)"          20 candidates, 22 known binders: qc, diversity, japanfold folds
                                       with PAE, ipSAE, A3D, three calibrations, top-5 selection, FcRn control
    r-d3a0c0000002  generation-cycle  "hsa-site1-rfd4-cycle (synthetic demo)"           8 RFD4 designs, refold, self-consistency, local.filter hits
    r-d3a0c0000003  generator-comparison  "rfd4 vs rfd3+proteinmpnn (synthetic demo)"  arms rfd4 (6 of 8 pass ipTM 0.6) and rfd3_mpnn (2 of 5)
    r-d3a0c0000004  metal-site        "zinc site A: arms with and without Zn (synthetic demo)"  arms zn_hot, zn_free, nozn_hot, nozn_free, 3 designs
                                       each; the log says the real gap shrank to 0.73 vs 0.59 with 0 site contacts, so the made-up gap is not evidence
    r-d3a0c0000005  validation        "validation: calibration fails (synthetic demo)"  only 9 of 22 known binders pass ipTM 0.6: calibrated false,
                                       passes_threshold null for every candidate
    r-d3a0c0000006  validation        "ipTM looks fine, ipSAE collapsed (synthetic demo)"  4 candidates, ipTM 0.94 0.95 0.91 0.69, ipSAE_min 0.68 0.74 0 0
    r-d3a0c0000007  generator-comparison  "rfd4 vs rfd3+mpnn vs bindcraft (synthetic demo)"  three arms rfd4, rfd3_mpnn, bindcraft (4 accepted designs)
    r-d3a0c0000008  generation-cycle  "generation cycle: fold too long (synthetic demo)"  FAILED: step fold: sequence too long: 1412 > 1024
    r-d3a0c0000009  validation        "validation: cancelled mid-fold (synthetic demo)"  CANCELLED with fold_r at 9/22
Besides them six filler runs (kind null, one each of running, queued, needs approval, failed, succeeded, cancelled) give the
dashboard every status to develop against; with --runs N there are N more random historical ones.
GET /runs/<id>/inputs returns {"inputs": {name: value}} like the real server.

Fault injection, from the CLI or at runtime with POST /__mock/mode {"drop_every":6,"no_sse":true,"flood":200,"fail_auth":true}:
    --drop-every N   close every SSE connection after N seconds (tests reconnect)
    --no-sse         /events answers 503 unless Accept: application/json (tests polling fallback)
    --flood EPS      emit EPS synthetic item.done events per second on a stress run
    --runs N         extra historical filler runs (try 500)
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from proteinrouter.flow import demo_runs  # noqa: E402
from proteinrouter.flow.demo_runs import DEMO_IDS, DEMO_KINDS, resolve_refs, step_refs  # noqa: E402,F401  (the fixtures live there; re-exported for the tests)

DASH = ROOT / "src" / "proteinrouter" / "flow" / "static" / "dashboard.html"

USERS = ["ana", "bogdan", "chiara", "dmitri", "elif", "farid", "grace", "hiro", "ines", "jonas"]
NAMES = ["binder-screen", "fold-check", "mpnn-redesign", "nb-humanize", "msa-sweep", "epitope-scan", "boltz-batch", "qc-pass"]
LONG = "ATOM      1  N   MET A   1      27.340  24.430   2.614  1.00  9.67           N\n" * 80


def iso(t: float | None) -> str | None:
    return None if t is None else datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


class Mock:
    def __init__(self, extra_runs: int, flood: int, drop_every: float, no_sse: bool, token: str, allow_demo_actions: bool = False):
        self.lock = threading.RLock()
        self.cv = threading.Condition(self.lock)
        self.seq = 0
        self.events: list[dict] = []
        self.runs: dict[str, dict] = {}
        self.t0 = time.time()
        self.token = token
        self.mode = {"drop_every": drop_every, "no_sse": no_sse, "flood": flood, "fail_auth": False, "allow_demo_actions": allow_demo_actions}
        self.n = 0
        self.rng = random.Random(7)
        for i in range(extra_runs):
            self.new_run(age=self.rng.uniform(60, 3 * 3600 + i * 20), history=True)
        self.add_fillers()
        self.add_demo_runs()
        threading.Thread(target=self.loop, daemon=True).start()

    # ---- events
    def emit(self, run_id: str, type_: str, step=None, item=None, **data):
        with self.cv:
            self.seq += 1
            ev = {"seq": self.seq, "ts": round(time.time(), 3), "run_id": run_id, "type": type_, "step": step, "item": item, "data": data}
            self.events.append(ev)
            if len(self.events) > 20000:
                del self.events[:5000]
            run = self.runs.get(run_id)
            if run is not None and type_ == "log":
                run["log"].append(f"{iso(ev['ts'])} {data.get('message')}")
            self.cv.notify_all()

    def log(self, run, msg):
        self.emit(run["id"], "log", message=msg)

    # ---- runs
    def make_spec(self, name: str, n_items: int, approval: bool) -> dict:
        steps = [
            {"id": "parse", "tool": "local.parse_fasta", "args": {"text": "${inputs.fasta}"}},
            {"id": "msa", "tool": "nvidia.msa_search", "args": {"sequence": "${steps.parse.sequences.0}"}},
            {"id": "design", "tool": "nvidia.proteinmpnn", "needs": ["parse"], "map_over": "${steps.parse.sequences}", "concurrency": 2, "on_error": "continue", "args": {"pdb": "${item}"}},
            {"id": "fold", "tool": "nvidia.boltz2", "map_over": "${steps.design.items.*.sequence}", "concurrency": 4, "on_error": "continue", "approval": approval, "args": {"sequence": "${item}", "msa": "${steps.msa.path}"}},
            {"id": "qc", "tool": "local.qc", "args": {"scores": "${steps.fold.items.*.ptm}"}},
            {"id": "rank", "tool": "local.qc", "args": {"x": "${steps.qc.ok}", "y": "${steps.fold.items.*.plddt}"}},
        ]
        return {"spec_version": "0.1", "name": name, "budget": {"usd_max": 2.0}, "inputs": {"fasta": {"type": "fasta"}}, "steps": steps,
                "outputs": {"ids": "${steps.design.items.*.id}", "ptm": "${steps.fold.items.*.ptm}", "plddt": "${steps.fold.items.*.plddt}", "best": "${steps.rank.best}"}}

    def new_run(self, age: float | None = None, history: bool = False, live: str | None = None, outcome: str | None = None) -> dict:
        rng = self.rng
        self.n += 1
        rid = "r-%012x" % (0xabc000000000 + self.n * 7919)
        name = f"{rng.choice(NAMES)}-{self.n}"
        n_items = rng.choice([6, 10, 24, 40])
        approval = live == "waiting_approval" or (not history and rng.random() < .1)
        spec = self.make_spec(name, n_items, approval)
        created = time.time() - (age if age is not None else 0)
        order = [s["id"] for s in spec["steps"]]
        run = {"id": rid, "name": name, "status": "queued", "created": created, "started": None, "finished": None, "error": None, "spent_usd": 0.0,
               "budget_usd": 2.0, "est_cost_usd": round(rng.uniform(.2, 1.4), 2), "submitted_by": rng.choice(USERS), "warnings": [], "approved": [],
               "steps": {s["id"]: {"status": "pending", "tool": s["tool"], "map": "map_over" in s} for s in spec["steps"]},
               "kind": None, "demo": True, "spec": spec, "order": order, "n_items": n_items, "log": [], "cancel": False, "cursor": 0, "item_i": 0, "fail_at": None, "files": [], "next_t": 0,
               "inputs": {"fasta": f">{name}\nMKTAYIAKQRQISFVKSHFSRQLEERLGLIEVQAPILSRVGDGTQDNLSGAEKAVQVKVKALPDAQFEVV\n"}}
        if rng.random() < .4:
            run["warnings"] = ["estimate is based on est_items=" + str(n_items)]
        with self.lock:
            self.runs[rid] = run
        if history:
            outcome = outcome or rng.choices(["succeeded", "failed", "cancelled"], [.7, .2, .1])[0]
            self.finish_history(run, outcome, age)
        elif live == "running":
            self.emit(rid, "run.queued", name=name, submitted_by=run["submitted_by"], kind=None)
            run["fast"] = False
            run["fail_at"] = "fold" if self.n % 2 == 0 else None
        else:
            self.emit(rid, "run.queued", name=name, submitted_by=run["submitted_by"], kind=None)
            if live == "queued":
                run["hold_until"] = time.time() + 25
        if live == "running":
            run["next_t"] = 0
        return run

    def add_fillers(self):
        """A small handful of fake runs, one per status the dashboard has to draw (kind null). The queued one stays queued and the
        needs-approval one stays waiting (nothing may approve it); the running one stops half way through its fold step."""
        plan = [("nb-humanize", "running", "bogdan"), ("mpnn-redesign", "queued", "dmitri"), ("boltz-batch", "waiting_approval", "chiara"),
                ("msa-sweep", "failed", "farid"), ("binder-screen", "succeeded", "ana"), ("epitope-scan", "cancelled", "hiro")]
        base = max(self.n, 20)
        for k, (name, status, user) in enumerate(plan):
            self.n = base + k
            if status in ("failed", "succeeded", "cancelled"):
                run = self.new_run(age=900 + k * 700, history=True, outcome=status)
            else:
                run = self.new_run(live=status)
                run["created"] = time.time() - 60 * (k + 1)
                if status == "queued":
                    run["hold_until"] = float("inf")
                if status == "running":
                    run["freeze"] = True
                    run["fail_at"] = None
                if status != "queued":  # already there when the first request comes in
                    for _ in range(300):
                        run["next_t"] = 0
                        self.advance(run, time.time())
                        if run["status"] == status and (status == "waiting_approval" or run["steps"]["fold"].get("items_done", 0) >= run["steps"]["fold"].get("items_total", 1) // 2 > 0):
                            break
            run.update(name=f"{name}-{self.n}", submitted_by=user)
            run["spec"]["name"] = run["name"]

    def add_demo_runs(self):
        for demo in demo_runs.build_demo_runs(time.time()):
            self.add_demo_run(demo)

    def add_demo_run(self, demo: dict) -> dict:
        """A finished, failed or cancelled run with fixed, tool-shaped step outputs; everything it serves comes from demo_runs."""
        rid = demo["id"]
        ts = lambda s: None if s is None else datetime.fromisoformat(s).timestamp()  # noqa: E731
        run = {"id": rid, "name": demo["name"], "status": demo["status"], "created": ts(demo["created"]), "started": ts(demo["started"]), "finished": ts(demo["finished"]),
               "error": demo["error"], "spent_usd": demo["spent_usd"], "budget_usd": demo["budget_usd"], "est_cost_usd": demo["est_cost_usd"], "submitted_by": demo["submitted_by"],
               "warnings": [], "approved": [], "steps": demo["steps"], "kind": demo["kind"], "demo": True, "spec": demo["spec"], "order": [s["id"] for s in demo["spec"]["steps"]],
               "n_items": 0, "log": demo["log"], "cancel": False, "cursor": 0, "item_i": 0, "fail_at": None, "files": demo_runs.listed_files(demo), "next_t": 0,
               "inputs": demo["inputs"], "fixture": demo}
        with self.lock:
            self.runs[rid] = run
        for key in ("parent_run_id", "fork_intent", "branch"):
            if demo.get(key):
                run[key] = demo[key]
        self.emit(rid, "run.queued", name=run["name"], submitted_by=run["submitted_by"], kind=run["kind"])
        self.emit(rid, "run.started")
        stamps = []
        for sid, st in demo["steps"].items():
            if st.get("started"):
                stamps.append((st["started"], "step.started", sid, {}))
            if st["status"] == "done":
                stamps.append((st["finished"], "step.finished", sid, {}))
            elif st["status"] == "failed":
                stamps.append((st["finished"], "step.failed", sid, {"error": st["error"]}))
        for _, type_, sid, data in sorted(stamps, key=lambda x: x[0]):
            self.emit(rid, type_, step=sid, **data)
        self.emit(rid, "run.finished", status=run["status"], **({"error": run["error"]} if run["error"] else {}))
        return run

    def finish_history(self, run, outcome, age):
        rng = self.rng
        dur = rng.uniform(40, 900)
        run["started"] = run["created"] + 3
        run["finished"] = min(time.time() - 1, run["created"] + dur)
        run["status"] = outcome
        run["spent_usd"] = round(rng.uniform(.05, 1.6), 4)
        ids = list(run["order"])
        stop = len(ids) if outcome == "succeeded" else rng.randrange(1, len(ids) - 1)
        for i, sid in enumerate(ids):
            st = run["steps"][sid]
            if i < stop:
                st.update(status="done", started=iso(run["started"] + i), finished=iso(run["started"] + i + 5), cost_usd=round(rng.uniform(0, .2), 3))
                if st["map"]:
                    st.update(items_total=run["n_items"], items_done=run["n_items"], item_failures=rng.choice([0, 0, 1]))
            elif i == stop and outcome == "failed":
                st.update(status="failed", started=iso(run["started"] + i), finished=iso(run["finished"]), error=rng.choice(["boltz2: HTTP 429 rate limited by nvidia (retry after 30s)", "sequence too long: 1412 > 1024", "gate nvidia.rfdiffusion_binder: docs/epitope-rationale.md does not name an epitope"]))
                if st["map"]:
                    st.update(items_total=run["n_items"], items_done=rng.randrange(0, run["n_items"]), item_failures=3)
                run["error"] = f"step {sid}: {st['error']}"
            else:
                st["status"] = "skipped"
        if outcome == "cancelled":
            run["error"] = "cancelled by request"
        run["files"] = ["steps/fold/model_0.cif", "steps/fold/model_1.cif", "steps/design/items/0.json"] if outcome == "succeeded" else []
        run["log"] = [f"{iso(run['created'])} run queued", f"{iso(run['started'])} run started", f"{iso(run['finished'])} run {outcome}" + (": " + run["error"] if run["error"] else "")]

    # ---- simulation
    def counts(self, run, sid):
        st = run["steps"][sid]
        return st.get("items_done", 0), st.get("items_total", 0)

    def loop(self):
        last_new = time.time()
        last_flood = time.time()
        while True:
            time.sleep(0.4)
            now = time.time()
            if now - last_new > 14:
                last_new = now
                self.new_run()
            fl = self.mode.get("flood") or 0
            if fl:
                self.flood(fl, now - last_flood)
            last_flood = now
            with self.lock:
                runs = list(self.runs.values())
            for run in runs:
                if run["status"] in ("succeeded", "failed", "cancelled") or run.get("fixture"):  # the demo runs never progress
                    continue
                try:
                    self.advance(run, now)
                except Exception as exc:  # keep the simulation alive
                    print("sim error", exc)

    def flood(self, eps, dt):
        with self.lock:
            run = self.runs.get("r-flood")
            if run is None:
                run = self.new_run(age=5)
                del self.runs[run["id"]]
                run["id"], run["name"] = "r-flood", "stress-flood"
                run["status"], run["started"] = "running", run["created"]
                run["steps"]["design"].update(status="running", items_total=200, items_done=0)
                self.runs["r-flood"] = run
                self.emit("r-flood", "run.queued", name="stress-flood", submitted_by="loadtest", kind=None)
        for _ in range(int(eps * dt)):
            run["item_i"] += 1
            i = run["item_i"] % 200
            self.emit("r-flood", "item.done" if i % 17 else "item.failed", step="design", item=i, error="synthetic")

    def advance(self, run, now):
        rid = run["id"]
        if run["cancel"]:
            for st in run["steps"].values():
                if st["status"] in ("pending", "running", "waiting_approval"):
                    st["status"] = "skipped" if st["status"] == "pending" else "failed"
            run.update(status="cancelled", finished=now, error="cancelled by request")
            self.emit(rid, "run.finished", status="cancelled", error="cancelled by request")
            return
        if run["status"] == "queued":
            if now < run.get("hold_until", 0):
                return
            run.update(status="running", started=now)
            self.emit(rid, "run.started")
            self.log(run, "run started")
        if run["status"] == "waiting_approval":
            return
        if now < run["next_t"]:
            return
        sid = run["order"][run["cursor"]] if run["cursor"] < len(run["order"]) else None
        if sid is None:
            ok = "boltz" not in "x"
            run.update(status="succeeded", finished=now)
            run["files"] = ["steps/fold/model_0.cif", "steps/fold/model_1.cif", "steps/design/items/0.json"]
            self.emit(rid, "run.finished", status="succeeded")
            self.log(run, "run succeeded")
            return
        st = run["steps"][sid]
        spec_step = next(s for s in run["spec"]["steps"] if s["id"] == sid)
        if st["status"] == "pending":
            if spec_step.get("approval") and sid not in run["approved"]:
                st["status"] = "waiting_approval"
                run["status"] = "waiting_approval"
                self.emit(rid, "approval.requested", step=sid)
                self.log(run, f"step {sid} waits for approval")
                return
            st.update(status="running", started=iso(now))
            self.emit(rid, "step.started", step=sid)
            self.log(run, f"step {sid} ({st['tool']}) started")
            if st["map"]:
                st.update(items_total=run["n_items"], items_done=0, item_failures=0)
            run["next_t"] = now + 1.2
            return
        if st["status"] == "waiting_approval":
            st["status"] = "pending"
            return
        # running
        if run.get("freeze") and sid == "fold" and st["map"] and st["items_done"] >= st["items_total"] // 2:
            run["next_t"] = now + 3600  # the running filler stays running for as long as the mock lives
            return
        if st["map"]:
            total = st["items_total"]
            batch = min(total - st["items_done"], self.rng.choice([1, 2, 3]))
            for _ in range(batch):
                i = st["items_done"]
                failed = run["fail_at"] == sid and i == 2 or self.rng.random() < .04
                st["items_done"] += 1
                if failed:
                    st["item_failures"] += 1
                    self.emit(rid, "item.failed", step=sid, item=i, error="boltz2: HTTP 503 upstream timeout")
                    self.log(run, f"step {sid} item {i} failed: HTTP 503 upstream timeout")
                else:
                    self.emit(rid, "item.done", step=sid, item=i)
                d = round(self.rng.uniform(.002, .02), 4)
                run["spent_usd"] = round(run["spent_usd"] + d, 4)
                self.emit(rid, "spend", spent_usd=run["spent_usd"], delta=d, tool=st["tool"])
            self.emit(rid, "step.progress", step=sid, items_done=st["items_done"], items_total=total, message=f"{st['items_done']}/{total} done")
            run["next_t"] = now + self.rng.uniform(.4, 1.1)
            if st["items_done"] < total:
                return
            if run["fail_at"] == sid and run["n_items"] >= 24 and self.n % 4 == 0:
                st.update(status="failed", finished=iso(now), error="too many item failures (6/40) for on_error=stop")
                for o in run["order"]:
                    if run["steps"][o]["status"] == "pending":
                        run["steps"][o]["status"] = "skipped"
                run.update(status="failed", finished=now, error=f"step {sid}: {st['error']}")
                self.emit(rid, "step.failed", step=sid, error=st["error"])
                self.emit(rid, "run.finished", status="failed", error=run["error"])
                return
        else:
            d = round(self.rng.uniform(.01, .08), 4)
            run["spent_usd"] = round(run["spent_usd"] + d, 4)
            self.emit(rid, "spend", spent_usd=run["spent_usd"], delta=d, tool=st["tool"])
            run["next_t"] = now + self.rng.uniform(1, 2.5)
        st.update(status="done", finished=iso(now), cost_usd=round(self.rng.uniform(0.01, .2), 3))
        self.emit(rid, "step.finished", step=sid)
        self.log(run, f"step {sid} done")
        run["cursor"] += 1

    # ---- views
    def summary(self, r):
        steps = r["steps"].values()
        it_d = sum(s.get("items_done", 0) for s in steps)
        it_t = sum(s.get("items_total", 0) for s in steps)
        row = {"id": r["id"], "name": r["name"], "kind": r.get("kind"), "demo": r["demo"], "status": r["status"], "created": iso(r["created"]), "finished": iso(r["finished"]),
               "spent_usd": r["spent_usd"], "budget_usd": r["budget_usd"], "error": r["error"], "submitted_by": r["submitted_by"], "items_done": it_d, "items_total": it_t,
               "steps_done": sum(1 for s in steps if s["status"] == "done"), "steps_total": len(r["steps"])}
        for key in ("parent_run_id", "fork_intent", "branch"):
            if r.get(key):
                row[key] = r[key]
        return row

    def state(self, r):
        if r.get("fixture"):
            return demo_runs.state_json(r["fixture"])
        s = {}
        for k in ("id", "name", "kind"):
            s[k] = r[k]
        s["demo"] = r["demo"]
        s.update({k: r[k] for k in ("status", "error", "spent_usd", "budget_usd", "est_cost_usd", "submitted_by", "warnings", "approved", "steps")})
        s.update(created=iso(r["created"]), started=iso(r["started"]), finished=iso(r["finished"]))
        return s

    def outputs(self, r):
        if r.get("fixture"):
            return r["fixture"]["outputs"]
        n = r["n_items"]
        rng = random.Random(r["id"])
        ids = [f"seq_{i:03d}" for i in range(n)]
        return {"ids": ids, "ptm": [round(rng.uniform(.3, .95), 3) for _ in ids], "plddt": [round(rng.uniform(55, 96), 1) for _ in ids], "best": ids[0], "summary": {"n": n, "note": "mock"}}

    def step_out(self, r, sid):
        st = r["steps"].get(sid)
        if r.get("fixture"):
            return demo_runs.step_output(r["fixture"], sid)
        if not st or st["status"] not in ("done", "failed", "running"):
            return None
        rng = random.Random(r["id"] + sid)
        if st["map"]:
            n = st.get("items_done", 0)
            items = [{"id": f"seq_{i:03d}", "sequence": "".join(rng.choice("ACDEFGHIKLMNPQRSTVWY") for _ in range(120)), "ptm": round(rng.uniform(.3, .95), 3), "plddt": round(rng.uniform(55, 96), 1), "structure": LONG if i == 0 else "model_%d.cif" % i} for i in range(n)]
            return {"items": items, "count": len(items)}
        return {"sequences": ["MKTAYIAKQR" * 6, "GSHMLEDPVD" * 5], "length": 60, "evil": "<img src=x onerror=alert(1)> <b>bold</b>", "big": LONG}

    def stats(self):
        with self.lock:
            all_runs = list(self.runs.values())
        runs = [r for r in all_runs if not r["demo"]]  # synthetic runs stay out of every real number (in the mock that is every run)
        c = {k: 0 for k in ("queued", "running", "waiting_approval", "succeeded", "failed", "cancelled")}
        for r in runs:
            c[r["status"]] += 1
        today = sum(r["spent_usd"] for r in runs if time.time() - r["created"] < 86400)
        return {"started": iso(self.t0), "uptime_s": int(time.time() - self.t0), "runs": c, "demo_runs": len(all_runs) - len(runs), "spent_usd_total": round(sum(r["spent_usd"] for r in runs), 4),
                "spent_usd_today": round(today, 4), "queue_depth": c["queued"], "workers": {"total": 4, "busy": min(4, c["running"])},
                "tools": {"nvidia.boltz2": {"calls": 412, "failures": 17, "p50_s": 41.2, "p95_s": 118.0, "last_error": "HTTP 429 rate limited", "last_used": iso(time.time() - 12)},
                          "nvidia.proteinmpnn": {"calls": 220, "failures": 2, "p50_s": 6.1, "p95_s": 14.8, "last_error": None, "last_used": iso(time.time() - 90)},
                          "local.qc": {"calls": 900, "failures": 0, "p50_s": .02, "p95_s": .05, "last_error": None, "last_used": iso(time.time() - 5)}},
                "providers": {"nvidia": {"calls": 632, "failures": 19, "last_error": "HTTP 429 rate limited"}, "sciai": {"calls": 0, "failures": 0, "last_error": None}, "japanfold": {"calls": 31, "failures": 28, "last_error": "connection refused"}}}


def make_handler(m: Mock):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype="application/json"):
            raw = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") or ctype == "application/json" else ""))
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _authed(self):
            h = self.headers.get("Authorization", "")
            if not m.mode["fail_auth"] and h == "Bearer " + m.token:
                return True
            self._send(401, {"error": "missing or wrong bearer token"})
            return False

        def do_GET(self):
            u = urlparse(self.path)
            path = unquote(u.path).rstrip("/") or "/"
            q = parse_qs(u.query)
            if path == "/":
                return self._send(200, DASH.read_bytes(), "text/html")
            if not self._authed():
                return
            parts = path.strip("/").split("/")
            if parts == ["stats"]:
                return self._send(200, m.stats())
            if parts == ["events"]:
                return self.events(None, q)
            if parts == ["runs"]:
                demo = (q.get("demo") or ["exclude"])[-1]
                if demo not in ("exclude", "include", "only"):
                    return self._send(400, {"error": "demo must be exclude, include or only"})
                limit = (q.get("limit") or ["200"])[-1]
                if not limit.isascii() or not limit.isdigit() or len(limit) > 12:
                    return self._send(400, {"error": "limit must be a non-negative integer"})
                with m.lock:
                    runs = sorted((r for r in m.runs.values() if demo == "include" or r["demo"] == (demo == "only")), key=lambda r: r["created"], reverse=True)
                    return self._send(200, {"runs": [m.summary(r) for r in runs][:max(1, min(int(limit), 1000))]})
            if parts[0] == "runs" and len(parts) >= 2:
                run = m.runs.get(parts[1])
                if not run:
                    return self._send(404, {"error": "not found"})
                if len(parts) == 2:
                    return self._send(200, m.state(run))
                what = parts[2]
                if what == "spec":
                    return self._send(200, run["spec"])
                if what == "inputs" and len(parts) == 3:
                    return self._send(200, {"inputs": run["inputs"]})
                if what == "outputs":
                    if run["status"] != "succeeded":
                        return self._send(409, {"error": f"run is {run['status']}, outputs exist only after success"})
                    return self._send(200, m.outputs(run))
                if what == "steps" and len(parts) == 4:
                    out = m.step_out(run, parts[3])
                    return self._send(200, out) if out is not None else self._send(404, {"error": "not found"})
                if what == "files" and len(parts) == 3:
                    return self._send(200, {"files": run["files"]})
                if what == "files":
                    rel = "/".join(parts[3:])
                    if rel not in run["files"]:
                        return self._send(404, {"error": "not found"})
                    if run.get("fixture"):
                        return self._send(200, demo_runs.file_body(run["fixture"], rel), "text/plain")
                    return self._send(200, "data_mock\n" + LONG, "text/plain")
                if what == "log":
                    tail = int((q.get("tail") or ["200"])[0])
                    return self._send(200, "\n".join(run["log"][-tail:]) + "\n", "text/plain")
                if what == "events":
                    return self.events(run["id"], q)
            return self._send(404, {"error": "not found"})

        def events(self, run_id, q):
            after = int((q.get("after") or ["0"])[0] or 0)
            wants_json = "application/json" in self.headers.get("Accept", "")

            def pick(since):
                with m.lock:
                    return [e for e in m.events if e["seq"] > since and (run_id is None or e["run_id"] == run_id)][:500]

            if wants_json:
                evs = pick(after)
                return self._send(200, {"events": evs, "next": evs[-1]["seq"] if evs else max(after, m.seq if False else after)})
            if m.mode["no_sse"]:
                return self._send(503, {"error": "streaming disabled (mock)"})
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            started = time.time()
            last_write = time.time()
            cursor = after
            try:
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                while True:
                    evs = pick(cursor)
                    if evs:
                        out = "".join(f"id: {e['seq']}\ndata: {json.dumps(e)}\n\n" for e in evs)
                        cursor = evs[-1]["seq"]
                        self.wfile.write(out.encode())
                        self.wfile.flush()
                        last_write = time.time()
                        continue
                    drop = m.mode.get("drop_every") or 0
                    if drop and time.time() - started > drop:
                        return
                    with m.cv:
                        m.cv.wait(timeout=1.0)
                    if time.time() - last_write > 15:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        last_write = time.time()
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

        def do_POST(self):
            path = unquote(urlparse(self.path).path).rstrip("/")
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            if path == "/__mock/mode":
                try:
                    m.mode.update(json.loads(raw or b"{}"))
                except ValueError:
                    return self._send(400, {"error": "bad json"})
                return self._send(200, m.mode)
            if not self._authed():
                return
            parts = path.strip("/").split("/")
            run = m.runs.get(parts[1]) if parts[0] == "runs" and len(parts) == 3 else None
            if not run:
                return self._send(404, {"error": "not found"})
            if run["demo"] and (run.get("fixture") or not m.mode.get("allow_demo_actions")) and parts[2] in ("cancel", "approve"):
                verb = "cancelled" if parts[2] == "cancel" else "approved"
                return self._send(409, {"error": f"demo run: a synthetic run for show; it cannot be {verb}"})
            if parts[2] == "cancel":
                if run["status"] in ("succeeded", "failed", "cancelled"):
                    return self._send(409, {"error": f"run already {run['status']}"})
                run["cancel"] = True
                return self._send(202, {"id": run["id"], "cancel": "requested"})
            if parts[2] == "approve":
                try:
                    sid = json.loads(raw or b"{}").get("step")
                except ValueError:
                    sid = None
                if sid not in run["steps"]:
                    return self._send(404, {"error": "not found"})
                run["approved"].append(sid)
                if run["status"] == "waiting_approval":
                    run["status"] = "queued"
                    run["steps"][sid]["status"] = "pending"
                    run["next_t"] = 0
                return self._send(200, {"id": run["id"], "approved": sid})
            return self._send(404, {"error": "not found"})

    return H


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8813)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--token", default="mock-token-0123456789")
    ap.add_argument("--runs", type=int, default=0, help="extra historical filler runs")
    ap.add_argument("--allow-demo-actions", action="store_true", help="let POST cancel/approve act on the filler runs (the nine demo runs always answer 409)")
    ap.add_argument("--flood", type=int, default=0, help="synthetic events per second")
    ap.add_argument("--drop-every", type=float, default=0, help="close SSE connections after N seconds")
    ap.add_argument("--no-sse", action="store_true", help="SSE answers 503, JSON polling still works")
    a = ap.parse_args()
    mock = Mock(a.runs, a.flood, a.drop_every, a.no_sse, a.token, a.allow_demo_actions)
    httpd = ThreadingHTTPServer((a.host, a.port), make_handler(mock))
    httpd.daemon_threads = True
    print(f"mock flow server on http://{a.host}:{a.port}/  (mock token: {a.token})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
