"""Flow tools: the Nebius H100 box (BindCraft). See docs/nebius-h100-bindcraft.md.

Security model (this runner is public and fronts an SSH key):
  * No spec-supplied string ever reaches a shell. `run_ssh` is the only place that spawns a process: fixed argv,
    never shell=True, and it refuses any remote command that is not one of the fixed templates below.
  * The remote side is one script (scripts/nebius/flow_ctl.sh) that takes a command word and a run id of the form
    `fl-<12 hex>` (generated here from a hash, never from user text). Every job parameter travels in settings.json,
    written with json.dumps of validated values and piped to `ssh host 'flow_ctl.sh put ID settings.json'`.
  * The target structure is rebuilt from validated ATOM lines only.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import subprocess
import threading
import time
from typing import Any

from proteinrouter.flow.catalog import REPO, Ctx, P, Result, StepError, Tool, load_structure_pdb, slice_pdb

# ------------------------------------------------------------------ constants

REMOTE_CTL = "/data/bindcraft/flow/flow_ctl.sh"
LOCAL_CTL = REPO / "scripts" / "nebius" / "flow_ctl.sh"
RUN_ID_RE = re.compile(r"fl-[0-9a-f]{12}")
HOTSPOT_RE = re.compile(r"[A-Z][0-9]{1,4}(-[0-9]{1,4})?")
CHAIN_RE = re.compile(r"[A-Za-z0-9]")
RANGE_RE = re.compile(r"[0-9]{1,4}-[0-9]{1,4}")
FILE_RE = re.compile(r"[A-Za-z0-9_.-]{1,200}\.pdb")
HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")

_SIMPLE = ("box", "gc")  # no run id
_WITH_ID = ("status", "kill", "cleanup", "logtail", "ranked", "launch")
_SETTINGS_NAMES = ("settings.json", "target.pdb")
_GET_KINDS = ("final_stats", "traj_stats")
# the two fixed non-ctl commands: read the installed script's hash, install the script (stdin)
CMD_HASH = f"sha256sum {REMOTE_CTL}"
CMD_INSTALL = f"mkdir -p /data/bindcraft/flow && cat > {REMOTE_CTL}.new && chmod 755 {REMOTE_CTL}.new && mv {REMOTE_CTL}.new {REMOTE_CTL}"
FIXED_REMOTE = (CMD_HASH, CMD_INSTALL)

MAX_TARGET_RESIDUES = 1200
MAX_TARGET_ATOMS = 25000
MAX_INLINE_BYTES = 8 * 1024 * 1024
MAX_PDB_FILES = 30
MAX_PDB_BYTES = 3 * 1024 * 1024
MAX_CSV_BYTES = 5 * 1024 * 1024

POLL_S = 20.0  # status poll
LOG_EVERY_S = 60.0
BUSY_RETRY_S = 30.0
QUEUE_WAIT_MAX_S = 5400.0  # waiting for the GPU longer than this fails the step
SSH_FAIL_MAX = 6  # consecutive failed polls before the step gives up

_GPU_LOCK = threading.Lock()  # one BindCraft job at a time per runner


def _host() -> str:
    host = os.environ.get("H100_SSH_HOST", "nebius-h100")
    if not HOST_RE.fullmatch(host):
        raise StepError("H100_SSH_HOST is not a plain host alias")
    return host


# ------------------------------------------------------------------ ssh layer (the only process spawn)


def _remote_ok(remote: str) -> bool:
    if remote in FIXED_REMOTE:
        return True
    parts = remote.split(" ")
    if len(parts) < 2 or parts[0] != REMOTE_CTL:
        return False
    cmd, rest = parts[1], parts[2:]
    if cmd in _SIMPLE:
        return not rest
    if not rest or not RUN_ID_RE.fullmatch(rest[0]):
        return False
    if cmd in _WITH_ID:
        return len(rest) == 1
    if cmd == "put":
        return len(rest) == 2 and rest[1] in _SETTINGS_NAMES
    if cmd == "get":
        return len(rest) == 2 and rest[1] in _GET_KINDS
    if cmd == "getpdb":
        return len(rest) == 2 and FILE_RE.fullmatch(rest[1]) is not None and ".." not in rest[1]
    return False


def run_ssh(remote: str, stdin: bytes | None = None, timeout: float = 60.0) -> tuple[int, bytes, bytes]:
    """Run one fixed remote command. Returns (returncode, stdout, stderr). Tests replace this function."""
    if not _remote_ok(remote):
        raise StepError("internal error: refused an unexpected remote command")
    argv = [
        "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3", "-o", "ClearAllForwardings=yes", "--", _host(), remote,
    ]
    try:
        p = subprocess.run(argv, input=stdin if stdin is not None else b"", capture_output=True, timeout=timeout, shell=False)
    except subprocess.TimeoutExpired:
        return 255, b"", b"ssh timed out"
    except OSError as exc:
        return 255, b"", f"cannot run ssh: {type(exc).__name__}".encode()
    return p.returncode, p.stdout, p.stderr


def _ctl(cmd: str, *args: str, stdin: bytes | None = None, timeout: float = 60.0) -> tuple[int, str]:
    remote = " ".join([REMOTE_CTL, cmd, *args])
    rc, out, err = run_ssh(remote, stdin, timeout)
    return rc, out.decode("utf-8", "replace") if rc == 0 else (out + err).decode("utf-8", "replace")


def _kv(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out


def ensure_launcher() -> None:
    """Install scripts/nebius/flow_ctl.sh on the box when it is missing or changed."""
    body = LOCAL_CTL.read_bytes()
    want = hashlib.sha256(body).hexdigest()
    rc, out, _ = run_ssh(CMD_HASH)
    if rc == 0 and out.decode("utf-8", "replace").split()[:1] == [want]:
        return
    rc, _, err = run_ssh(CMD_INSTALL, body)
    if rc != 0:
        raise StepError("could not install the launcher on the H100 box: " + _short(err))
    rc, out, _ = run_ssh(CMD_HASH)
    if rc != 0 or out.decode("utf-8", "replace").split()[:1] != [want]:
        raise StepError("the launcher on the H100 box does not match after install")


def _short(raw: bytes | str, n: int = 300) -> str:
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    return " ".join(text.split())[:n]


# ------------------------------------------------------------------ validation


def _int(args: dict, name: str, default: int | None, lo: int, hi: int) -> int | None:
    v = args.get(name, default)
    if v is None:
        return None
    if type(v) is not int or not lo <= v <= hi:
        raise StepError(f"{name} must be an integer from {lo} to {hi}")
    return v


def build_target_pdb(value: Any, chain: str, residues: str | None, ctx: Ctx) -> str:
    """Sanitised single-chain target PDB text: only well-formed protein ATOM lines of `chain`."""
    if not isinstance(value, str) or not value.strip():
        raise StepError("target must be a structure")
    if len(value) > MAX_INLINE_BYTES:
        raise StepError("target structure is too large")
    pdb = load_structure_pdb(value, ctx)
    good = []
    for line in pdb.splitlines():
        if not line.startswith("ATOM") or not 54 <= len(line) <= 100 or not line.isascii() or not line.isprintable():
            continue
        if line[21] != chain or line[16] not in " A":
            continue
        try:
            int(line[22:26])
            [float(line[i:i + 8]) for i in (30, 38, 46)]
        except ValueError:
            continue
        good.append(line)
    if not good:
        raise StepError(f"target has no usable protein atoms in chain {chain}")
    sliced = slice_pdb("\n".join(good) + "\n", chain, residues)
    lines = [ln for ln in sliced.splitlines() if ln.startswith("ATOM")]
    if len(lines) > MAX_TARGET_ATOMS:
        raise StepError(f"target slice has {len(lines)} atoms; the limit is {MAX_TARGET_ATOMS}. Choose a smaller residue range.")
    nres = len({(ln[22:26], ln[26]) for ln in lines})
    if nres > MAX_TARGET_RESIDUES:
        raise StepError(f"target slice has {nres} residues; the limit is {MAX_TARGET_RESIDUES}. Choose a smaller residue range.")
    return "\n".join(lines) + "\nEND\n"


def validate_args(args: dict, ctx: Ctx) -> tuple[dict, str]:
    """Return (settings dict that is json.dumps'd to the box, target PDB text). Raises StepError on anything odd."""
    chain = args.get("chain", "A")
    if not isinstance(chain, str) or not CHAIN_RE.fullmatch(chain):
        raise StepError("chain must be one letter or digit, e.g. A")
    residues = args.get("residues")
    if residues is not None and (not isinstance(residues, str) or not RANGE_RE.fullmatch(residues)):
        raise StepError("residues must look like '4-60'")
    target = build_target_pdb(args.get("target"), chain, residues, ctx)
    present = {int(ln[22:26]) for ln in target.splitlines() if ln.startswith("ATOM")}

    hotspots = args.get("hotspots") or []
    if not isinstance(hotspots, list) or len(hotspots) > 40:
        raise StepError('hotspots must be a list of at most 40 items like ["A56", "A59-62"]')
    for h in hotspots:
        if not isinstance(h, str) or not HOTSPOT_RE.fullmatch(h):
            raise StepError(f"hotspot {str(h)[:20]!r} must look like A56 or A59-62")
        if h[0] != chain:
            raise StepError(f"hotspot {h} is not on target chain {chain}")
        lo, _, hi = h[1:].partition("-")
        if int(lo) not in present or (hi and (int(hi) not in present or int(hi) < int(lo))):
            raise StepError(f"hotspot {h} is not a residue of the target slice")
    min_len = _int(args, "min_length", 65, 8, 250)
    max_len = _int(args, "max_length", 120, 8, 250)
    if min_len > max_len:
        raise StepError("min_length must not exceed max_length")
    filters = args.get("filters", "default")
    if filters not in ("default", "relaxed", "none"):
        raise StepError("filters must be default, relaxed or none")
    reduced = args.get("reduced", False)
    if type(reduced) is not bool:
        raise StepError("reduced must be true or false")
    wall = _int(args, "max_wall_s", 7200, 60, 14400)
    settings = {
        "chain": chain,
        "hotspots": ",".join(hotspots),
        "min_length": min_len,
        "max_length": max_len,
        "n_designs": _int(args, "n_designs", 5, 1, MAX_PDB_FILES),
        "max_trajectories": _int(args, "max_trajectories", None, 1, 500),
        "reduced": reduced,
        "filters": filters,
    }
    return {**settings, "_wall": wall}, target


def derive_run_id(idempotency_key: str, settings: dict, target_pdb: str) -> str:
    """fl-<12 hex>, stable for the same step and the same job (re-attach after a restart), different otherwise.

    The wall-clock cap is not part of the hash: raising it must not launch a second job."""
    core = {k: v for k, v in settings.items() if not k.startswith("_")}
    blob = json.dumps({"key": idempotency_key, "s": core, "t": hashlib.sha256(target_pdb.encode()).hexdigest()}, sort_keys=True)
    return "fl-" + hashlib.sha256(blob.encode()).hexdigest()[:12]


# ------------------------------------------------------------------ polling helpers


def _sleep(ctx: Ctx, seconds: float) -> bool:
    """Sleep in small steps; True if cancelled meanwhile."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if ctx.cancelled():
            return True
        time.sleep(min(0.5, max(0.0, end - time.monotonic())))
    return ctx.cancelled()


def _status(rid: str) -> dict[str, str]:
    rc, out = _ctl("status", rid)
    if rc != 0:
        raise OSError(_short(out))
    return _kv(out)


def _cancel_out(ctx: Ctx, rid: str) -> None:
    ctx.log(f"cancelled: stopping {rid} on the H100 box and cleaning up")
    _ctl("cleanup", rid)
    raise StepError("cancelled")


def _logtail(rid: str) -> str:
    rc, out = _ctl("logtail", rid)
    return _short(out.replace("\n", " | "), 600) if rc == 0 else ""


# ------------------------------------------------------------------ h100.bindcraft


def _launch(rid: str, settings: dict, target: str, ctx: Ctx) -> None:
    """Stage the run dir and start the tmux session, waiting politely while the GPU is busy."""
    wire = {k: v for k, v in settings.items() if not k.startswith("_")}
    rc, out = _ctl("put", rid, "settings.json", stdin=json.dumps(wire).encode())
    if rc != 0:
        raise StepError("could not upload settings to the H100 box: " + _short(out))
    rc, out = _ctl("put", rid, "target.pdb", stdin=target.encode())
    if rc != 0:
        raise StepError("could not upload the target to the H100 box: " + _short(out))
    waited = time.monotonic()
    last_note = 0.0
    while True:
        if ctx.cancelled():
            _cancel_out(ctx, rid)
        rc, out = _ctl("launch", rid)
        word = out.strip().split("\n")[0] if rc == 0 else ""
        if word.startswith("launched") or word == "already":
            ctx.log(f"started {rid} on the H100 box" if word == "launched" else f"{rid} was already started")
            return
        if rc != 0:
            raise StepError("could not start the BindCraft job: " + _short(out))
        if word.startswith("busy"):
            if time.monotonic() - waited > QUEUE_WAIT_MAX_S:
                _ctl("cleanup", rid)
                raise StepError(f"the H100 GPU stayed busy for {int(QUEUE_WAIT_MAX_S)} s; try again later (see h100.status)")
            if time.monotonic() - last_note >= LOG_EVERY_S:
                ctx.log("waiting for the GPU (the H100 is busy with another BindCraft job)")
                last_note = time.monotonic()
            if _sleep(ctx, BUSY_RETRY_S):
                _cancel_out(ctx, rid)
            continue
        raise StepError("unexpected answer from the H100 box: " + _short(out))


def _bindcraft(args: dict, ctx: Ctx) -> Result:
    settings, target = validate_args(args, ctx)
    wall = settings["_wall"]
    rid = derive_run_id(ctx.idempotency_key, settings, target)
    ctx.log(f"BindCraft job id {rid}")
    ensure_launcher()
    try:
        state = _status(rid)
    except OSError as exc:
        raise StepError("cannot reach the H100 box: " + str(exc)) from None
    if state.get("state") in ("running", "exited"):
        ctx.log(f"re-attaching to {rid} (state {state['state']}, {state.get('accepted', '0')} accepted so far)")
        return _wait_and_collect(rid, wall, ctx)
    _ctl("gc")  # forget old finished flow run dirs (best effort)
    # new job: one at a time per runner, plus the box-side busy check inside `launch`
    t0 = time.monotonic()
    while not _GPU_LOCK.acquire(timeout=1.0):
        if ctx.cancelled():
            raise StepError("cancelled")
        if time.monotonic() - t0 > QUEUE_WAIT_MAX_S:
            raise StepError(f"waited {int(QUEUE_WAIT_MAX_S)} s for another BindCraft job of this runner; try again later")
        if int(time.monotonic() - t0) % int(LOG_EVERY_S) == 0:
            ctx.log("waiting for the GPU (another BindCraft job from this runner is running)")
    try:
        _launch(rid, settings, target, ctx)
        return _wait_and_collect(rid, wall, ctx)
    finally:
        _GPU_LOCK.release()


def _wait_and_collect(rid: str, wall: int, ctx: Ctx) -> Result:
    last_log = 0.0
    fails = 0
    state: dict[str, str] = {}
    while True:
        if ctx.cancelled():
            _cancel_out(ctx, rid)
        try:
            state = _status(rid)
            fails = 0
        except OSError as exc:
            fails += 1
            if fails >= SSH_FAIL_MAX:
                raise StepError(f"lost contact with the H100 box ({exc}); the job {rid} keeps running there and a restart re-attaches") from None
            ctx.log(f"H100 poll failed ({fails}/{SSH_FAIL_MAX}), retrying")
            if _sleep(ctx, POLL_S):
                _cancel_out(ctx, rid)
            continue
        st = state.get("state")
        if st == "exited":
            break
        if st != "running":
            raise StepError(f"the H100 run {rid} vanished (state {st}); the box may have restarted")
        age = int(state.get("age_s", "0") or 0)
        if age > wall:
            acc = state.get("accepted", "0")
            if acc.isdigit() and int(acc) > 0:
                # `cleanup` deletes the run directory: never throw away designs that were already accepted
                _ctl("kill", rid)
                raise StepError(
                    f"hard wall-clock cap of {wall} s reached with {acc} accepted designs; the job was killed and its output is kept on the box "
                    f"in /data/bindcraft/runs/{rid} (raise max_wall_s to let a run go longer)"
                )
            _ctl("cleanup", rid)
            raise StepError(f"hard wall-clock cap of {wall} s reached with {acc} accepted designs; the job was killed")
        if time.monotonic() - last_log >= LOG_EVERY_S:
            ctx.log(
                f"BindCraft running {age // 60} min: {state.get('started', '?')} trajectories started, "
                f"{state.get('passed_af2', '?')} past AF2, {state.get('accepted', '?')} designs accepted"
            )
            last_log = time.monotonic()
        if _sleep(ctx, POLL_S):
            _cancel_out(ctx, rid)
    rc_text = state.get("rc", "none")
    if rc_text != "0":
        tail = _logtail(rid)
        raise StepError(f"BindCraft ended with exit code {rc_text} (job {rid}). Log tail: {tail}")
    return _collect(rid, ctx)


def _fetch(rid: str, kind: str, cap: int) -> str:
    rc, out = _ctl("get", rid, kind, timeout=120)
    if rc != 0:
        raise StepError(f"could not read {kind} from the H100 box: {_short(out)}")
    if len(out.encode()) > cap:
        raise StepError(f"{kind} is larger than {cap} bytes")
    return out


def _num(row: dict, key: str) -> float | None:
    try:
        v = float(row[key])
    except (KeyError, ValueError, TypeError):
        return None
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def parse_final_stats(text: str) -> list[dict]:
    """Rows of BindCraft's final_design_stats.csv as compact design records (scores as BindCraft reports them)."""
    designs = []
    for row in csv.DictReader(io.StringIO(text)):
        seq = (row.get("Sequence") or "").strip()
        if not seq or not re.fullmatch(r"[A-Z]+", seq):
            continue
        designs.append({
            "rank": int(row["Rank"]) if str(row.get("Rank", "")).isdigit() else None,
            "design": row.get("Design"),
            "sequence": seq,
            "length": int(row["Length"]) if str(row.get("Length", "")).isdigit() else len(seq),
            "plddt": _num(row, "Average_pLDDT"),
            "ptm": _num(row, "Average_pTM"),
            "iptm": _num(row, "Average_i_pTM"),
            "pae": _num(row, "Average_pAE"),
            "i_pae": _num(row, "Average_i_pAE"),
            "i_plddt": _num(row, "Average_i_pLDDT"),
            "dg": _num(row, "Average_dG"),
            "dsasa": _num(row, "Average_dSASA"),
            "shape_complementarity": _num(row, "Average_ShapeComplementarity"),
            "interface_residues": row.get("InterfaceResidues"),
            "n_interface_hbonds": _num(row, "Average_n_InterfaceHbonds"),
            "n_interface_unsat_hbonds": _num(row, "Average_n_InterfaceUnsatHbonds"),
            "relaxed_clashes": _num(row, "Average_Relaxed_Clashes"),
        })
    designs.sort(key=lambda d: (d["rank"] is None, d["rank"] or 0))
    return designs


def _collect(rid: str, ctx: Ctx) -> Result:
    final = _fetch(rid, "final_stats", MAX_CSV_BYTES)
    designs = parse_final_stats(final)
    if not designs:
        tail = _logtail(rid)
        raise StepError(f"BindCraft finished (job {rid}) without any accepted design. Log tail: {tail}")
    designs = designs[:MAX_PDB_FILES]
    try:
        traj = _fetch(rid, "traj_stats", MAX_CSV_BYTES)
    except StepError:
        traj = ""
    rc, listing = _ctl("ranked", rid)
    names = [n for n in listing.split() if FILE_RE.fullmatch(n)] if rc == 0 else []
    files: dict[str, str] = {"final_design_stats.csv": final}
    if traj:
        files["trajectory_stats.csv"] = traj
    structure_files: list[str | None] = []
    for d in designs:
        prefix = f"{d['rank']}_{d['design']}_model"
        match = next((n for n in names if n.startswith(prefix)), None)
        rel = None
        if match:
            rc, out = _ctl("getpdb", rid, match, timeout=120)
            if rc == 0 and "ATOM" in out and len(out.encode()) <= MAX_PDB_BYTES:
                # model_<rank>.pdb matches provenance._RANK so each complex pairs with its own sample
                name = f"model_{d['rank']}.pdb"
                files[name] = out
                rel = ctx.rel(name)
        d["structure_file"] = rel
        structure_files.append(rel)
    if not any(structure_files):
        raise StepError(f"BindCraft accepted {len(designs)} designs (job {rid}) but their PDB files could not be downloaded")
    best = designs[0]
    ctx.log(f"collected {len(designs)} accepted designs from {rid}")
    data = {
        "sequences": [d["sequence"] for d in designs],
        "scores": [d["iptm"] for d in designs],
        "count": len(designs),
        "designs": designs,
        "structure_file": next(f for f in structure_files if f),
        "structure_files": [f for f in structure_files if f],
        "structure_format": "pdb",
        "binder_chain": "B",
        "iptm": best["iptm"],
        "ptm": best["ptm"],
        "plddt": best["plddt"],
        "stats_file": ctx.rel("final_design_stats.csv"),
        "trajectory_stats_file": ctx.rel("trajectory_stats.csv") if traj else None,
        "job_id": rid,
        "provider_state": "finished",
    }
    return Result(data, files)


# ------------------------------------------------------------------ h100.status


def parse_box(text: str) -> dict:
    kv = _kv(text)
    gpu = [x for x in kv.get("gpu", "").split(",") if x]

    def num(v: str) -> int | None:
        return int(v) if v.isdigit() else None

    sessions = [s for s in kv.get("tmux", "").split(",") if s]
    runs = [s for s in kv.get("bindcraft_runs", "").split(",") if s]
    procs = num(kv.get("bindcraft_procs", "")) or 0
    mem = num(gpu[1]) if len(gpu) > 1 else None
    dirs = []
    for item in kv.get("flow_dirs", "").split(","):
        name, _, age = item.partition(":")
        if RUN_ID_RE.fullmatch(name) and age.endswith("m") and age[:-1].isdigit():
            dirs.append({"run_id": name, "age_min": int(age[:-1])})
    busy = procs > 0 or any(s.startswith("fl-") for s in sessions) or (mem is not None and mem > 40000)
    return {
        "reachable": True,
        "busy": busy,
        "gpu_util_pct": num(gpu[0]) if gpu else None,
        "gpu_mem_used_mb": mem,
        "gpu_mem_total_mb": num(gpu[2]) if len(gpu) > 2 else None,
        "disk_free_gb": num(kv.get("disk_free_gb", "")),
        "tmux_sessions": sessions,
        "bindcraft_processes": procs,
        "bindcraft_runs": runs,
        "flow_run_dirs": dirs,
    }


def _status_tool(args: dict, ctx: Ctx) -> Result:
    ensure_launcher()
    rc, out = _ctl("box")
    if rc != 0:
        raise StepError("cannot read the H100 box: " + _short(out))
    data = parse_box(out)
    ctx.log("H100 busy" if data["busy"] else "H100 idle")
    return Result(data)


# ------------------------------------------------------------------ catalog

TOOLS: list[Tool] = [
    Tool(
        "h100.bindcraft",
        "BindCraft binder design on the shared Nebius H100 (one GPU, one job at a time: jobs queue). Designs binders against a target chain, "
        "optionally steered by hotspot residues, and returns the accepted designs with their AF2 and Rosetta scores. SLOW: a 580-residue "
        "target takes 15 to 40 minutes per trajectory and about 1 in 4 passes, so budget hours and ask for few designs.",
        "ok",
        (
            P("target", "structure", "target structure, e.g. `pdb:7DJN` (bundled: 7DJN, 8Z8V, 8OI2), a `structure_file` from an earlier step, or inline PDB text; for any other PDB id `local.crop_structure` (free) fetches it from RCSB and its `structure_file` is passed on as `file:<path>`", required=True),
            P("chain", "string", "target chain to design against (one letter or digit)", default="A"),
            P("residues", "string", "keep only this residue range of the chain, e.g. 4-120; a smaller target is much faster"),
            P("hotspots", "list", 'target residues the binder should touch, like ["A56", "A59-62"]; chain letter must match `chain`; leave out for a blind run'),
            P("min_length", "integer", "shortest binder, residues", default=65, maximum=250),
            P("max_length", "integer", "longest binder, residues", default=120, maximum=250),
            P("n_designs", "integer", "stop after this many accepted designs", default=5, maximum=30),
            P("max_trajectories", "integer", "stop after this many trajectories that passed the first AF2 check (default: no limit)", maximum=500),
            P("reduced", "boolean", "fewer optimiser iterations and one MPNN sequence per trajectory: faster, lower quality", default=False),
            P("filters", "string", "acceptance filters", default="default", choices=("default", "relaxed", "none")),
            P("max_wall_s", "integer", "hard wall-clock cap after launch; the job is killed and the step fails", default=7200, maximum=14400),
        ),
        {
            "sequences": "accepted binder sequences, best first",
            "scores": "interface pTM (Average_i_pTM, 0 to 1, higher is better) aligned with `sequences`",
            "count": "number of accepted designs",
            "designs": "list of per-design records: rank, design, sequence, length, plddt, ptm, iptm, pae, i_pae (BindCraft's 0 to 1 scale, lower is better), i_plddt, dg, dsasa, shape_complementarity, interface_residues, hbonds, relaxed_clashes, structure_file",
            "structure_file": "run-relative path of the best design's complex PDB (target chain A, binder chain B); pass it to any `structure` argument",
            "structure_files": "run-relative paths of every downloaded complex, same order as `sequences`",
            "structure_format": "\"pdb\"",
            "binder_chain": "\"B\"",
            "iptm": "i_pTM of the best design, 0 to 1",
            "ptm": "pTM of the best design, 0 to 1",
            "plddt": "pLDDT of the best design, 0 to 1",
            "stats_file": "run-relative path of BindCraft's final_design_stats.csv",
            "trajectory_stats_file": "run-relative path of trajectory_stats.csv (null if unavailable)",
            "job_id": "run id on the box (also the tmux session name)",
            "provider_state": "\"finished\"",
        },
        cost_usd=0.0,
        handler=_bindcraft,
        timeout_s=21600.0,
        note="Steps in one runner queue for the single GPU. Hotspots are residue numbers of the target as given. Scores are confidence metrics, not measured affinity. Set the step's `timeout_s` high enough for the job. Proven on a 57-residue slice of 7DJN chain A (binder 40-50, one trajectory, about 4 minutes); a full-size target has not been run through this tool, so expect 15 to 40 minutes per trajectory there. BindCraft renumbers the target chain from 1 in the output complexes (residue 4 of the input becomes A1), while `hotspots` use the input numbering.",
    ),
    Tool(
        "h100.status",
        "Read-only look at the H100 box: GPU utilisation and memory, running tmux sessions and BindCraft processes, free disk, leftover flow run dirs. Use it to see whether the box is busy.",
        "ok",
        (),
        {
            "reachable": "true",
            "busy": "true if a BindCraft job or flow tmux session is running or GPU memory is above 40 GB",
            "gpu_util_pct": "GPU utilisation, percent",
            "gpu_mem_used_mb": "GPU memory used, MiB",
            "gpu_mem_total_mb": "GPU memory total, MiB",
            "disk_free_gb": "free space on /data, GB",
            "tmux_sessions": "names of running tmux sessions",
            "bindcraft_processes": "number of BindCraft processes",
            "bindcraft_runs": "run ids of flow jobs running BindCraft ('other' for jobs started by hand)",
            "flow_run_dirs": "list of {run_id, age_min} flow run directories still on the box",
        },
        handler=_status_tool,
    ),
]
