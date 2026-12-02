"""Tamarind Bio tools: models that are blocked on other routes (Proteina-Complexa, BindCraft, BoltzGen, OpenFold3).

The free plan allows about 10 jobs a month for the whole team, so every job goes through a
persistent quota guard (`QuotaGuard`, runs/_quota/tamarind.json). The count is incremented
before a submit and refunded when the provider rejects it. `TAMARIND_MONTHLY_CAP` (default 8)
keeps headroom under the plan's 10.

Flow of every tool (`run_job`): look for a job already submitted under this step's name (a
retry adopts it and spends nothing), POST /api/validate-job (free), reserve a quota slot,
POST /api/submit-job, poll GET /api/jobs?jobName=, POST /api/result for a signed URL, download
the result zip with size caps. Structures are sent as inline PDB text (an uploaded file is not
needed: validate-job accepts multi-line text in a file setting).

Observed on 2026-11-27: submit-job answers plain text `<name> submitted to queue.`; GET
/api/jobs?jobName= returns the job row directly (JobStatus: In Queue, Running, Complete,
Stopped; Score is a JSON string with plddt on 0..100 and ptm on 0..1); POST /api/result returns
a quoted presigned URL of a zip. See tests/fixtures/tamarind/.
"""

from __future__ import annotations

import contextlib
import csv
import fcntl
import hashlib
import io
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from proteinrouter.flow.catalog import REPO, Ctx, P, Result, StepError, Tool, load_structure_pdb, structure_format

BASE = "https://app.tamarind.bio"
POLL_S = 15
MAX_RUN_S = 2700  # give up (and stop the job) after this long; the tools' timeout_s is a little higher
RESULT_PREP_TRIES = 30  # 202 "preparing" answers, 10 s apart
MAX_ZIP_BYTES = 80_000_000
MAX_MEMBER_BYTES = 40_000_000
MAX_UNZIPPED_BYTES = 120_000_000
MAX_MEMBERS = 400
MAX_STRUCTURES = 12
MAX_TEXT_ARTIFACT_BYTES = 8_000_000
MAX_SETTINGS_BYTES = 2_000_000  # the platform refuses request bodies over about 4.5 MB
MAX_PDB_BYTES = 3_000_000
PLAN_CAP = 10

# Tool types `tamarind.run` may submit. Never pass an arbitrary type; extend this list on purpose.
ALLOWLIST = (
    "proteina-complexa",
    "bindcraft",
    "bindcraft2",
    "freebindcraft",
    "boltzgen",
    "boltzdesign",
    "rfdiffusion3",
    "rf3",
    "openfold3-nim",
    "esmfold2",
    "esmfold",
    "boltz",
    "boltz2-nim",
    "chai",
    "proteinmpnn",
    "ligandmpnn",
)

_NOTE_QUOTA = "Consumes one of the ~10 monthly free-plan jobs shared by the team (guarded locally, see tamarind.quota). cost_usd is 0 because the plan is free. Queue wait is minutes. "
_FAILED = ("stopped", "failed", "error", "cancelled", "canceled", "aborted")
_DONE = ("complete", "completed", "succeeded")
_NAME_OK = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")


# ---------------------------------------------------------------- quota guard


def _cap() -> int:
    raw = os.environ.get("TAMARIND_MONTHLY_CAP", "").strip()
    try:
        return max(0, min(int(raw), 1000)) if raw else 8
    except ValueError:
        return 8


def _month(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y-%m")


def _next_reset(now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    year, month = (now.year + 1, 1) if now.month == 12 else (now.year, now.month + 1)
    return datetime(year, month, 1, tzinfo=timezone.utc).strftime("%Y-%m-%d")


class QuotaGuard:
    """A month-keyed job counter in a JSON file: atomic writes, safe across threads and processes.

    Counting is local. Tamarind does not expose the real remaining count, so `reserve` can also
    take `floor`, the number of jobs the account's own job list shows for this month, and uses
    the larger of the two (jobs submitted outside this runner then count too).
    """

    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path else Path(os.environ.get("TAMARIND_QUOTA_DIR") or (REPO / "runs" / "_quota")) / "tamarind.json"
        self._lock = threading.RLock()

    @contextlib.contextmanager
    def _locked(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) and isinstance(data.get("months"), dict) else {"months": {}}
        except (OSError, ValueError):
            return {"months": {}}

    def _write(self, data: dict) -> None:
        tmp = self.path.with_name(self.path.name + f".{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
        os.replace(tmp, self.path)

    def used(self, month: str | None = None) -> int:
        with self._locked():
            return int(self._read()["months"].get(month or _month(), {}).get("used", 0))

    def reserve(self, job_name: str, cap: int | None = None, floor: int = 0) -> int:
        """Count one job before submitting it. Raises StepError when the monthly cap is reached."""
        cap = _cap() if cap is None else cap
        with self._locked():
            data = self._read()
            key = _month()
            entry = data["months"].setdefault(key, {"used": 0, "jobs": []})
            used = max(int(entry.get("used", 0)), int(floor or 0))
            if used >= cap:
                raise StepError(
                    f"Tamarind monthly job cap reached: {used} of {cap} jobs used in {key} (TAMARIND_MONTHLY_CAP; the free plan allows about {PLAN_CAP}). "
                    f"The quota resets on {_next_reset()} (UTC). Nothing was submitted."
                )
            entry["used"] = used + 1
            entry["jobs"] = (entry.get("jobs", []) + [{"job": job_name, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "state": "reserved"}])[-40:]
            self._write(data)
            return entry["used"]

    def refund(self, job_name: str) -> None:
        """Give the slot back after the provider rejected the submit."""
        with self._locked():
            data = self._read()
            key = _month()
            entry = data["months"].get(key)
            if not entry or int(entry.get("used", 0)) <= 0:
                return
            entry["used"] = int(entry["used"]) - 1
            entry["jobs"] = [j for j in entry.get("jobs", []) if j.get("job") != job_name]
            self._write(data)

    def snapshot(self) -> dict:
        with self._locked():
            entry = self._read()["months"].get(_month(), {})
            used = int(entry.get("used", 0))
            return {"month": _month(), "used": used, "jobs": list(entry.get("jobs", []))[-10:]}


_guard: QuotaGuard | None = None


def guard() -> QuotaGuard:
    global _guard
    if _guard is None or (os.environ.get("TAMARIND_QUOTA_DIR") and str(_guard.path.parent) != os.environ["TAMARIND_QUOTA_DIR"]):
        _guard = QuotaGuard()
    return _guard


# ------------------------------------------------------------------ transport


class _NetError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: D401 - urllib hook
        return None


_opener = urllib.request.build_opener(_NoRedirect)
_DOWNLOAD_HOSTS = (".tamarind.bio", ".amazonaws.com", ".cloudfront.net")


def _http(method: str, path: str, body: Any = None) -> tuple[int, dict[str, str], bytes]:
    """One API call. Returns (status, lowercase headers, body) for any status; raises _NetError on a network failure.

    Tests replace this function. The key is read here and never leaves this function.
    """
    key = os.environ.get("TAMARIND_API_KEY", "").strip()
    if not key:
        raise StepError("TAMARIND_API_KEY is not set. Add it to .env (see .env.example).")
    hdrs = {"x-api-key": key, "Accept": "application/json", "User-Agent": "proteinrouter-flow"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=hdrs, method=method)
    try:
        with _opener.open(req, timeout=90) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read(MAX_ZIP_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read(200_000)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise _NetError(str(getattr(exc, "reason", exc))) from None


def _download(url: str) -> bytes:
    """GET a presigned result URL. No API key is sent; only https on Tamarind or its storage is allowed."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "https" or not any(host.endswith(s) for s in _DOWNLOAD_HOSTS):
        raise StepError("Tamarind returned a result URL on an unexpected host; refusing to download it")
    req = urllib.request.Request(url, headers={"User-Agent": "proteinrouter-flow"})
    try:
        with _opener.open(req, timeout=120) as resp:
            payload = resp.read(MAX_ZIP_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise StepError(f"Tamarind result download failed (HTTP {exc.code})") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise StepError(f"Tamarind result download failed: {getattr(exc, 'reason', exc)}") from None
    if len(payload) > MAX_ZIP_BYTES:
        raise StepError(f"Tamarind result is larger than {MAX_ZIP_BYTES // 1_000_000} MB; not downloaded")
    return payload


def _json(payload: bytes) -> Any:
    try:
        return json.loads(payload.decode() or "null")
    except ValueError:
        return None


def _problem(status: int, payload: bytes) -> str:
    data = _json(payload)
    if isinstance(data, dict):
        text = data.get("error") or data.get("message") or data.get("detail") or data.get("title") or data
        return str(text)[:400]
    if isinstance(data, str):
        return data[:400]
    return payload.decode(errors="replace")[:300].strip() or f"HTTP {status}"


def _call(method: str, path: str, body: Any = None) -> tuple[int, dict[str, str], bytes]:
    try:
        return _http(method, path, body)
    except _NetError as exc:
        raise StepError(f"Tamarind unreachable: {exc}") from None


def _nap(ctx: Ctx, seconds: float) -> None:
    """Sleep in one-second slices so a cancel is noticed."""
    left = float(seconds)
    while True:
        if ctx.cancelled():
            raise StepError("cancelled")
        if left <= 0:
            return
        step = min(1.0, left)
        time.sleep(step)
        left -= step


# ------------------------------------------------------------------- job runner


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _unit(value: Any) -> float | None:
    """A confidence on 0..1; models that report 0..100 are divided by 100."""
    number = _num(value)
    if number is None:
        return None
    return round(number / 100 if number > 1.0 else number, 4)


@dataclass
class Outcome:
    job_name: str
    row: dict
    state: str
    files: dict[str, bytes] = field(default_factory=dict)
    adopted: bool = False


def _job_name(tool_type: str, settings: dict, ctx: Ctx) -> str:
    """Stable for one step call: a retried step finds and adopts the job it already submitted."""
    digest = hashlib.sha256((ctx.idempotency_key + "|" + tool_type + "|" + json.dumps(settings, sort_keys=True)).encode()).hexdigest()[:20]
    return f"jb-{re.sub(r'[^A-Za-z0-9]', '', tool_type)[:16]}-{digest}"


def _lookup(name: str) -> dict | None:
    status, _, payload = _call("GET", f"/api/jobs?jobName={urllib.parse.quote(name)}")
    row = _json(payload) if status == 200 else None
    if isinstance(row, dict) and isinstance(row.get("jobs"), list):  # list shape instead of the row
        row = next((j for j in row["jobs"] if isinstance(j, dict) and j.get("JobName") == name), None)
    return row if isinstance(row, dict) and row.get("JobName") == name else None


def api_month_jobs() -> int | None:
    """Jobs this month as the account's own list shows them (None if it cannot be read). Best effort."""
    prefix = _month()
    count = 0
    start = None
    try:
        for _ in range(3):
            path = "/api/jobs" + (f"?startKey={urllib.parse.quote(str(start))}" if start else "")
            status, _, payload = _http("GET", path)
            data = _json(payload) if status == 200 else None
            if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
                return None if count == 0 else count
            count += sum(1 for j in data["jobs"] if isinstance(j, dict) and str(j.get("Created", "")).startswith(prefix))
            start = data.get("startKey")
            if not start:
                break
        return count
    except (_NetError, StepError):
        return None


def _validate(name: str, tool_type: str, settings: dict) -> None:
    status, _, payload = _call("POST", "/api/validate-job", {"jobName": name, "type": tool_type, "settings": settings})
    if status != 200:
        raise StepError(f"Tamarind could not validate the job (HTTP {status}): {_problem(status, payload)}")
    data = _json(payload)
    if not isinstance(data, dict) or not data.get("valid"):
        reason = (data or {}).get("error") if isinstance(data, dict) else None
        raise StepError(f"Tamarind rejected the {tool_type} settings (no job was used): {str(reason or 'invalid payload')[:400]}")


def _stop(name: str, ctx: Ctx) -> None:
    try:
        status, _, _ = _http("POST", "/api/stop-job", {"jobName": name})
        ctx.log(f"asked Tamarind to stop job {name} (HTTP {status})")
    except Exception:  # best effort
        pass


def _log_tail(name: str) -> str:
    try:
        status, _, payload = _http("POST", "/api/result", {"jobName": name, "fileName": "output.log"})
        if status != 200:
            return ""
        data = _json(payload)
        text = _download(data) if isinstance(data, str) and data.startswith("https://") else payload
        return text.decode(errors="replace")[-600:].strip()
    except Exception:
        return ""


def _submit(name: str, tool_type: str, settings: dict, ctx: Ctx) -> None:
    """Reserve quota, submit, refund if the provider rejected it. Raises StepError."""
    q = guard()
    used = q.reserve(name, floor=api_month_jobs() or 0)
    ctx.log(f"Tamarind quota: job {used} of {_cap()} this month ({_month()}) reserved for {name}")
    try:
        status, _, payload = _http("POST", "/api/submit-job", {"jobName": name, "type": tool_type, "settings": settings})
    except _NetError as exc:
        # Ambiguous: the request may have been accepted. Ask before refunding.
        try:
            exists = _lookup(name) is not None
        except StepError:
            raise StepError(f"Tamarind unreachable while submitting ({exc}); the job may exist, so its quota slot ({name}) was kept") from None
        if exists:
            ctx.log(f"submit answer was lost but job {name} exists; continuing")
            return
        q.refund(name)
        raise StepError(f"Tamarind unreachable while submitting ({exc}); no job was created and the quota slot was refunded") from None
    except BaseException:
        q.refund(name)
        raise
    if 200 <= status < 300:
        text = payload.decode(errors="replace")
        ctx.log(f"submitted Tamarind job {name}: {text.strip()[:100]}")
        return
    q.refund(name)
    raise StepError(f"Tamarind refused the {tool_type} job (HTTP {status}, quota slot refunded): {_problem(status, payload)}")


def _poll(name: str, ctx: Ctx) -> dict:
    start = time.monotonic()
    last_state = None
    last_log = 0.0
    errors = 0
    while True:
        if ctx.cancelled():
            _stop(name, ctx)
            raise StepError("cancelled")
        if time.monotonic() - start > MAX_RUN_S:
            _stop(name, ctx)
            raise StepError(f"Tamarind job {name} did not finish within {MAX_RUN_S // 60} minutes (last state {last_state}); it was stopped")
        row = None
        try:
            row = _lookup(name)
            errors = 0 if row else errors + 1
        except StepError:
            errors += 1
        if errors > 8:
            raise StepError(f"Tamarind job {name} cannot be read back after {errors} tries (last state {last_state})")
        if row:
            state = str(row.get("JobStatus") or "")
            now = time.monotonic()
            if state != last_state or now - last_log > 60:
                ctx.log(f"Tamarind job {name}: {state or 'unknown'} ({int(now - start)} s)")
                last_state, last_log = state, now
            low = state.lower()
            if low in _DONE:
                return row
            if low in _FAILED:
                tail = _log_tail(name)
                raise StepError(f"Tamarind job {name} ended as {state}" + (f": {tail}" if tail else ""))
        try:
            _nap(ctx, POLL_S)
        except StepError:  # cancelled during the wait
            _stop(name, ctx)
            raise


def _unzip(blob: bytes) -> dict[str, bytes]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        raise StepError("Tamarind returned a result that is not a zip file") from None
    out: dict[str, bytes] = {}
    total = 0
    infos = [i for i in zf.infolist() if not i.is_dir()]
    if len(infos) > MAX_MEMBERS:
        raise StepError(f"Tamarind result has {len(infos)} files (limit {MAX_MEMBERS})")
    for info in infos:
        if info.file_size > MAX_MEMBER_BYTES:
            continue  # too large to keep; the rest of the result is still useful
        parts = [p for p in info.filename.replace("\\", "/").split("/") if p not in ("", ".", "..")]
        if not parts:
            continue
        name = re.sub(r"[^A-Za-z0-9._+-]", "_", "__".join(parts)).lstrip(".") or "file"
        with zf.open(info) as fh:
            data = fh.read(MAX_MEMBER_BYTES + 1)
        if len(data) > MAX_MEMBER_BYTES:
            continue
        total += len(data)
        if total > MAX_UNZIPPED_BYTES:
            raise StepError("Tamarind result is too large when unpacked")
        out[name] = data
    return out


def _fetch(name: str, ctx: Ctx) -> dict[str, bytes]:
    url = None
    for _ in range(RESULT_PREP_TRIES):
        status, _, payload = _call("POST", "/api/result", {"jobName": name})
        if status == 200:
            data = _json(payload)
            url = data if isinstance(data, str) else None
            if not url:
                raise StepError("Tamarind returned no result URL")
            break
        if status == 202:
            ctx.log(f"Tamarind is still preparing the results of {name}")
            _nap(ctx, 10)
            continue
        raise StepError(f"Tamarind result for {name} unavailable (HTTP {status}): {_problem(status, payload)}")
    if not url:
        raise StepError(f"Tamarind did not finish preparing the results of {name}")
    return _unzip(_download(url))


def run_job(tool_type: str, settings: dict, ctx: Ctx) -> Outcome:
    """Submit one Tamarind job (counting it against the monthly quota), wait for it and return its files."""
    if tool_type not in ALLOWLIST:
        raise StepError(f"tool_type {tool_type!r} is not allowed; use one of: {', '.join(ALLOWLIST)}")
    if not isinstance(settings, dict) or not settings:
        raise StepError("settings must be a non-empty JSON object")
    try:
        size = len(json.dumps(settings))
    except (TypeError, ValueError):
        raise StepError("settings must be JSON-serialisable") from None
    if size > MAX_SETTINGS_BYTES:
        raise StepError(f"settings are {size // 1000} kB; the limit is {MAX_SETTINGS_BYTES // 1000} kB")
    name = _job_name(tool_type, settings, ctx)
    row = _lookup(name)
    adopted = row is not None
    if adopted:
        ctx.log(f"Tamarind job {name} already exists (retry); adopting it without using quota")
    else:
        _validate(name, tool_type, settings)  # free
        if ctx.cancelled():
            raise StepError("cancelled")
        _submit(name, tool_type, settings, ctx)
    row = _poll(name, ctx)
    files = _fetch(name, ctx)
    return Outcome(name, row, str(row.get("JobStatus") or ""), files, adopted)


# ----------------------------------------------------------------- result parsing

_SEQ_COLS = ("sequence", "binder_sequence", "designed_sequence", "design_sequence", "binder_seq", "seq", "binder")
_SCORE_COLS = ("iptm", "i_ptm", "ipsae", "ipSAE", "binder_plddt", "plddt", "ptm", "score", "rank_score")
_VALID_SEQ = re.compile(r"^[A-Za-z:]{5,4000}$")


def _text(data: bytes) -> str | None:
    try:
        return data.decode()
    except UnicodeDecodeError:
        return None


def _csv_rows(text: str) -> list[dict[str, str]]:
    try:
        return [r for r in csv.DictReader(io.StringIO(text))][:5000]
    except csv.Error:
        return []


def _col(row: dict, *names: str) -> Any:
    low = {k.lower().strip(): v for k, v in row.items() if k}
    for n in names:
        if n.lower() in low and low[n.lower()] not in ("", None):
            return low[n.lower()]
    return None


def _parse_designs(files: dict[str, bytes]) -> tuple[list[str], list[float | None], str | None, list[dict]]:
    """Sequences, aligned scores (None where missing), the score column used, and the per-design rows."""
    best: tuple[list[str], list[float | None], str | None, list[dict]] = ([], [], None, [])
    for name in sorted(files):
        text = _text(files[name]) if name.lower().endswith(".csv") else None
        if not text:
            continue
        rows = _csv_rows(text)
        seqs, scores, rowsout, column = [], [], [], None
        for score_name in _SCORE_COLS:
            if any(_num(_col(r, score_name)) is not None for r in rows):
                column = score_name
                break
        for r in rows:
            s = _col(r, *_SEQ_COLS)
            if not isinstance(s, str) or not _VALID_SEQ.match(s.strip()):
                continue
            seqs.append(s.strip().upper())
            raw = _num(_col(r, column)) if column else None
            scores.append(raw)
            rowsout.append({k: v for k, v in list(r.items())[:20] if k})
        if len(seqs) > len(best[0]):
            best = (seqs, scores, column, rowsout)
    if best[0]:
        return best
    for name in sorted(files):  # FASTA fallback
        if name.lower().endswith((".fasta", ".fa", ".faa")):
            text = _text(files[name]) or ""
            seqs = ["".join(b.split()).upper() for b in re.split(r"^>.*$", text, flags=re.M) if b.strip()]
            seqs = [s for s in seqs if _VALID_SEQ.match(s)]
            if seqs:
                return seqs, [None] * len(seqs), None, []
    return best


def _scores_dict(row: dict) -> dict:
    raw = row.get("Score")
    if isinstance(raw, str):
        raw = _json(raw.encode())
    return {str(k).lower(): v for k, v in raw.items()} if isinstance(raw, dict) else {}


def _pick(sc: dict, row: dict, *names: str) -> Any:
    """First metric found under any of `names`, in the job row's Score then in the result CSV row (case-insensitive)."""
    for n in names:
        if sc.get(n.lower()) not in (None, ""):
            return sc[n.lower()]
    return _col(row, *names)


_EMAIL_PATH = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+/")


def _clean(text: str) -> str:
    """Tamarind prefixes stored file paths with the account's email; do not copy that into run artifacts."""
    return _EMAIL_PATH.sub("<account>/", text)


def _collect(out: Outcome, ctx: Ctx, kind: str, single_chain: bool = False) -> Result:
    """Turn a finished job into the flow data conventions. `single_chain`: iptm is meaningless, report null."""
    files = out.files
    result_files: dict[str, str] = {}
    top = {n: b for n, b in files.items() if "__" not in n}  # files at the zip root; subfolders hold intermediate output
    has_top_structure = any(n.lower().endswith((".pdb", ".cif", ".mmcif")) for n in top)
    pool = top if has_top_structure else {n: b for n, b in files.items() if len(n) <= 120}
    structures = [n for n in sorted(pool) if n.lower().endswith((".pdb", ".cif", ".mmcif")) and "input" not in n.lower()]
    stems: dict[str, str] = {}  # the same model often comes as .pdb and .cif: keep one, preferring PDB
    for n in structures:
        stem = n.rsplit(".", 1)[0]
        if stem not in stems or n.lower().endswith(".pdb"):
            stems[stem] = n
    structures = [n for n in structures if n in stems.values()]
    for n in structures[:MAX_STRUCTURES]:
        t = _text(pool[n])
        if t and len(t) <= MAX_TEXT_ARTIFACT_BYTES:
            result_files[n] = _clean(t)
    kept = [n for n in structures if n in result_files]
    # keep small text companions (metrics, logs, settings) so the run is self-explanatory
    for n in sorted(top):
        if n in result_files or not n.lower().endswith((".csv", ".json", ".log", ".txt", ".fasta", ".fa", ".yaml")):
            continue
        t = _text(top[n])
        if t and len(t) <= 1_000_000 and not n.lower().endswith(".pae.txt") and len(result_files) < 40:
            result_files[n] = _clean(t)
    seqs, scores, score_col, design_rows = _parse_designs(top)
    if not seqs and not has_top_structure:
        seqs, scores, score_col, design_rows = _parse_designs(files)
    sc = _scores_dict(out.row)
    metric_row = design_rows[0] if design_rows else {}
    if not metric_row and "metrics.csv" in files:  # fold jobs: one row of ptm/iptm/plddt
        rows = _csv_rows(_text(files["metrics.csv"]) or "")
        metric_row = rows[0] if rows else {}
    data: dict[str, Any] = {
        "job_id": out.job_name,
        "provider_state": out.state,
        "files": sorted(result_files),
        "n_structures": len(kept),
        "ptm": _unit(_pick(sc, metric_row, "ptm")),
        "iptm": None if single_chain else _unit(_pick(sc, metric_row, "iptm", "i_ptm")),
        "plddt": _unit(_pick(sc, metric_row, "plddt", "binder_plddt")),
    }
    if kept:
        data["structure_file"] = ctx.rel(kept[0])
        data["structure_format"] = structure_format(result_files[kept[0]])
        data["structure_files"] = [ctx.rel(n) for n in kept]
    else:
        data["structure_file"] = None
        data["structure_format"] = None
        data["structure_files"] = []
    if kind == "designs" or seqs:
        data["sequences"] = seqs
        data["scores"] = scores
        data["score_name"] = score_col
        data["designs"] = design_rows[:50]
        data["count"] = len(seqs)
    if out.adopted:
        data["adopted_existing_job"] = True
    if kind == "designs" and not seqs and not kept:
        raise StepError(f"Tamarind job {out.job_name} completed but its result had no structures or sequences (files: {', '.join(sorted(files)[:12]) or 'none'})")
    if kind == "fold" and not kept:
        raise StepError(f"Tamarind job {out.job_name} completed but returned no structure file (files: {', '.join(sorted(files)[:12]) or 'none'})")
    return Result(data, result_files)


# ----------------------------------------------------------------------- inputs


def _chains_arg(value: Any) -> list[str]:
    if isinstance(value, str):
        items = [c for c in re.split(r"[\s,]+", value.strip()) if c]
    elif isinstance(value, list):
        items = [str(c).strip() for c in value]
    else:
        items = []
    if not items or len(items) > 8 or any(not re.fullmatch(r"[A-Za-z0-9]{1,4}", c) for c in items):
        raise StepError("chains must be a chain id or a list of up to 8 ids, e.g. \"B\" or [\"A\", \"B\"]")
    return items


def _target_pdb(args: dict, ctx: Ctx, chains: list[str], key: str = "structure") -> str:
    if not args.get(key):
        raise StepError(f"`{key}` is required (pdb:<id>, file:<run path> or inline PDB/mmCIF text)")
    pdb = load_structure_pdb(str(args[key]), ctx)
    lines = [
        l for l in pdb.splitlines()
        if l.startswith("TER") or (l.startswith(("ATOM", "HETATM")) and l[21:22] in chains and l[17:20].strip() not in ("HOH", "WAT"))
    ]
    present = {l[21:22] for l in lines if l.startswith(("ATOM", "HETATM"))}
    missing = [c for c in chains if c not in present]
    if missing:
        raise StepError(f"chain(s) {', '.join(missing)} not found in the structure (it has {', '.join(sorted({l[21:22] for l in pdb.splitlines() if l.startswith('ATOM')})) or 'none'})")
    text = "\n".join(lines) + "\nEND\n"
    if len(text) > MAX_PDB_BYTES:
        raise StepError("target structure is too large; slice it to the chains and region you need first")
    return text


def _int(args: dict, name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int(args.get(name, default))
    except (TypeError, ValueError):
        raise StepError(f"`{name}` must be an integer") from None
    return max(lo, min(hi, value))


def _range(args: dict, name: str, default: str) -> str:
    value = str(args.get(name) or default).replace(" ", "")
    if not re.fullmatch(r"\d{1,4},\d{1,4}", value) or int(value.split(",")[0]) > int(value.split(",")[1]) or int(value.split(",")[1]) > 400:
        raise StepError(f"`{name}` must look like '70,150' (min,max residues, max 400)")
    return value


def _extra(args: dict, base: dict) -> dict:
    """Merge the optional `settings` object over the tool's own settings (keys of the tool win for the target)."""
    extra = args.get("settings")
    if extra in (None, "", {}):
        return base
    if isinstance(extra, str):
        extra = _json(extra.encode())
    if not isinstance(extra, dict):
        raise StepError("`settings` must be a JSON object")
    if len(json.dumps(extra)) > 100_000:
        raise StepError("`settings` is larger than 100 kB")
    if any(k in extra for k in ("submit_method", "msa", "monomer_msa")):
        raise StepError("settings must not contain submit_method, msa or monomer_msa (Tamarind internal fields)")
    merged = dict(extra)
    merged.update(base)  # the tool's explicit arguments are not overridden
    return merged


def _seq(value: Any, name: str = "sequence", limit: int = 2000) -> str:
    s = "".join(str(value or "").split()).upper()
    if not re.fullmatch(r"[ACDEFGHIKLMNPQRSTVWYX:]+", s) or len(s.replace(":", "")) > limit:
        raise StepError(f"`{name}` must be amino-acid letters (use ':' between chains), at most {limit} residues")
    return s


# ---------------------------------------------------------------------- handlers


def _complexa(args: dict, ctx: Ctx) -> Result:
    chains = _chains_arg(args.get("chains"))
    settings = _extra(
        args,
        {
            "task": "protein-binder",
            "pdbFile": _target_pdb(args, ctx, chains),
            "targetChains": chains,
            "numDesigns": _int(args, "num_designs", 1, 1, 4),
            "binderLengthRange": _range(args, "binder_length", "70,150"),
        },
    )
    return _collect(run_job("proteina-complexa", settings, ctx), ctx, "designs")


def _bindcraft(args: dict, ctx: Ctx) -> Result:
    chains = _chains_arg(args.get("chains"))
    settings = _extra(
        args,
        {
            "pdbFile": _target_pdb(args, ctx, chains),
            "chains": chains,
            "numDesigns": _int(args, "num_designs", 1, 1, 4),
            "binderLengthRange": _range(args, "binder_length", "70,150"),
        },
    )
    return _collect(run_job("bindcraft", settings, ctx), ctx, "designs")


def _boltzgen(args: dict, ctx: Ctx) -> Result:
    chains = _chains_arg(args.get("chains"))
    binder_type = str(args.get("binder_type") or "protein")
    if binder_type not in ("protein", "de-novo-nanobody", "de-novo-antibody", "peptide"):
        raise StepError("binder_type must be protein, de-novo-nanobody, de-novo-antibody or peptide")
    settings = _extra(
        args,
        {
            "binderType": binder_type,
            "targetFile": _target_pdb(args, ctx, chains),
            "numDesigns": _int(args, "num_designs", 10, 1, 50),
            "lengthRange": _range(args, "binder_length", "100,150"),
        },
    )
    return _collect(run_job("boltzgen", settings, ctx), ctx, "designs")


def _openfold3(args: dict, ctx: Ctx) -> Result:
    seq = _seq(args.get("sequence"), limit=4096)
    settings = _extra(args, {"sequence": seq, "inputFormat": "sequence", "useMSA": bool(args.get("use_msa", True))})
    return _collect(run_job("openfold3-nim", settings, ctx), ctx, "fold", single_chain=":" not in seq)


def _esmfold2(args: dict, ctx: Ctx) -> Result:
    seq = _seq(args.get("sequence"))
    settings = _extra(args, {"sequence": seq, "inputFormat": "sequence", "useMSA": bool(args.get("use_msa", True))})
    return _collect(run_job("esmfold2", settings, ctx), ctx, "fold", single_chain=":" not in seq)


def _run(args: dict, ctx: Ctx) -> Result:
    tool_type = str(args.get("tool_type") or "")
    if tool_type not in ALLOWLIST:
        raise StepError(f"tool_type {tool_type!r} is not allowed; use one of: {', '.join(ALLOWLIST)}")
    settings = args.get("settings")
    if isinstance(settings, str):
        settings = _json(settings.encode())
    if not isinstance(settings, dict) or not settings:
        raise StepError("`settings` must be a non-empty JSON object (see https://app.tamarind.bio/tools.json for each tool's settings)")
    return _collect(run_job(tool_type, settings, ctx), ctx, "any")


def _quota(args: dict, ctx: Ctx) -> Result:
    snap = guard().snapshot()
    cap = _cap()
    api = None
    try:
        api = api_month_jobs()
    except Exception:
        api = None
    used = max(snap["used"], api or 0)
    data = {
        "month": snap["month"],
        "used": used,
        "used_local": snap["used"],
        "cap": cap,
        "remaining": max(0, cap - used),
        "resets_on": _next_reset(),
        "plan_cap_assumed": PLAN_CAP,
        "api_jobs_this_month": api,
        "plan_remaining_estimate": None if api is None else max(0, PLAN_CAP - max(api, snap["used"])),
        "recent_jobs": snap["jobs"],
        "note": "Tamarind does not expose the plan's remaining job count; api_jobs_this_month counts rows in the account's job list created this UTC month.",
    }
    return Result(data)


# ------------------------------------------------------------------------- tools

_STATUS = "untested"  # per tool below: ok only where a real job went through the flow engine
_TIMEOUT = MAX_RUN_S + 300
_DESIGN_RETURNS = {
    "sequences": "designed binder sequences parsed from the job's result CSV, [] if the tool wrote none",
    "scores": "aligned with sequences; the column named in score_name (iptm/ipsae/plddt: higher is better), null where missing",
    "score_name": "result column used for scores, or null",
    "designs": "up to 50 per-design CSV rows (strings), for inspection",
    "structure_file": "run-relative path of the first structure the job returned (null if none)",
    "structure_format": "\"pdb\" or \"mmcif\"",
    "structure_files": "run-relative paths of up to 12 structures",
    "ptm": "0 to 1 or null", "iptm": "0 to 1 or null", "plddt": "0 to 1 or null",
    "job_id": "Tamarind job name (jb-...)",
    "provider_state": "Complete",
    "files": "result files saved in the step directory",
}
_TARGET = (
    P("structure", "structure", "target: `pdb:<id>`, `file:<run path>` or inline PDB/mmCIF; only the listed chains are sent", required=True),
    P("chains", "string", "target chain id(s), e.g. \"B\" or \"A,B\"", required=True),
    P("num_designs", "integer", "designs requested (provider's own count; capped small to keep runtime down)", default=1, maximum=4),
    P("binder_length", "string", "binder length range 'min,max' residues", default="70,150"),
    P("settings", "json", "optional extra Tamarind settings object merged under these arguments; see /tools.json"),
)

TOOLS: list[Tool] = [
    Tool(
        "tamarind.quota",
        "Read-only: monthly Tamarind job quota used, cap and remaining (local guard plus the account's job list). Uses no job.",
        "ok",
        (),
        {"used": "jobs counted locally this month", "cap": "TAMARIND_MONTHLY_CAP (default 8)", "remaining": "cap minus used", "resets_on": "UTC date the counter resets",
         "api_jobs_this_month": "jobs the account lists this month, null if unreadable", "plan_remaining_estimate": "10 minus jobs seen, null if unknown"},
        cost_usd=0.0,
        handler=_quota,
        note="Free and read-only. Tamarind does not expose the plan's real remaining count; the estimate comes from the job list.",
        timeout_s=120,
    ),
    Tool(
        "tamarind.complexa",
        "Proteina-Complexa protein binder design against a target chain (blocked on Nebius; Tamarind is the only route). Returns binder sequences and structures.",
        "ok",
        _TARGET,
        _DESIGN_RETURNS,
        cost_usd=0.0,
        handler=_complexa,
        note=_NOTE_QUOTA + "Verified 27 Nov with a real job (chain B of 8Z8V, 60-80 residue binder, samplesPerJob 1, 200 steps): 604 s, 7.5 min of it queue. Returns the top-ranked design only (results.csv rank 1); that tiny run scored iptm 0.09, so use the default sampling settings for real design. Defaults: best-of-n, 400 steps.",
        timeout_s=_TIMEOUT,
    ),
    Tool(
        "tamarind.bindcraft",
        "BindCraft binder design against a target chain on Tamarind (blocked on Nebius). Returns binder sequences and structures.",
        _STATUS,
        _TARGET,
        _DESIGN_RETURNS,
        cost_usd=0.0,
        handler=_bindcraft,
        note=_NOTE_QUOTA,
        timeout_s=_TIMEOUT,
        risk="high",
        risk_reason="a core design step that has never run and spends one of the ~10 monthly team jobs; the submit and result path is proven by complexa and esmfold2, BindCraft's own runtime and output are not.",
    ),
    Tool(
        "tamarind.boltzgen",
        "BoltzGen design (protein, nanobody, antibody or peptide binders) against a target chain on Tamarind.",
        _STATUS,
        (
            P("structure", "structure", "target: `pdb:<id>`, `file:<run path>` or inline PDB/mmCIF; only the listed chains are sent", required=True),
            P("chains", "string", "target chain id(s), e.g. \"B\" or \"A,B\"", required=True),
            P("binder_type", "string", "kind of binder", default="protein", choices=("protein", "de-novo-nanobody", "de-novo-antibody", "peptide")),
            P("num_designs", "integer", "designs requested", default=10, maximum=50),
            P("binder_length", "string", "binder length range 'min,max' residues", default="100,150"),
            P("settings", "json", "optional extra Tamarind settings object merged under these arguments"),
        ),
        _DESIGN_RETURNS,
        cost_usd=0.0,
        handler=_boltzgen,
        note=_NOTE_QUOTA,
        timeout_s=_TIMEOUT,
        risk="high",
        risk_reason="a core design step that has never run, up to 50 designs per job, and it spends one of the ~10 monthly team jobs (the submit path itself is proven by complexa).",
    ),
    Tool(
        "tamarind.openfold3",
        "OpenFold3 (NVIDIA NIM) structure prediction from sequence(s) on Tamarind. Returns the structure and confidences.",
        _STATUS,
        (
            P("sequence", "string", "protein sequence; ':' separates chains of a complex, up to 4096 residues", required=True),
            P("use_msa", "boolean", "use an MSA", default=True),
            P("settings", "json", "optional extra Tamarind settings object merged under these arguments"),
        ),
        {
            "structure_file": "run-relative path of the predicted structure", "structure_format": "\"pdb\" or \"mmcif\"", "structure_files": "all structures returned",
            "ptm": "0 to 1 or null", "iptm": "0 to 1; null for a single chain (Tamarind reports 0.0 there)", "plddt": "0 to 1 or null", "job_id": "Tamarind job name", "provider_state": "Complete",
        },
        cost_usd=0.0,
        handler=_openfold3,
        note=_NOTE_QUOTA,
        timeout_s=_TIMEOUT,
        risk="medium",
        risk_reason="no run history, but a single fold through the same path that took 262 s for esmfold2, and sciai.openfold3 is a working alternative; a failure costs one monthly job.",
    ),
    Tool(
        "tamarind.esmfold2",
        "ESMFold-2 structure prediction from a sequence on Tamarind (MSA optional). Returns the structure and ptm/plddt.",
        "ok",
        (
            P("sequence", "string", "protein sequence; ':' separates chains, up to 2000 residues", required=True),
            P("use_msa", "boolean", "use an MSA", default=True),
            P("settings", "json", "optional extra Tamarind settings object merged under these arguments"),
        ),
        {
            "structure_file": "run-relative path of the predicted structure", "structure_format": "\"pdb\" or \"mmcif\"", "structure_files": "all structures returned",
            "ptm": "0 to 1 or null", "iptm": "0 to 1; null for a single chain (Tamarind reports 0.0 there)", "plddt": "0 to 1 or null", "job_id": "Tamarind job name", "provider_state": "Complete",
        },
        cost_usd=0.0,
        handler=_esmfold2,
        note=_NOTE_QUOTA + "Verified 27 Nov with a real job (ubiquitin): 262 s, ptm 0.73, plddt 0.80.",
        timeout_s=_TIMEOUT,
    ),
    Tool(
        "tamarind.run",
        "Run any allowlisted Tamarind tool with your own settings object (see https://app.tamarind.bio/tools.json). Returns structures, parsed sequences and scores when present.",
        _STATUS,
        (
            P("tool_type", "string", "Tamarind tool type, one of: " + ", ".join(ALLOWLIST) + " (checked by the tool)", required=True),
            P("settings", "json", "the tool's settings object, at most 2 MB; file settings take inline PDB text", required=True),
        ),
        _DESIGN_RETURNS,
        cost_usd=0.0,
        handler=_run,
        note=_NOTE_QUOTA + "Only the listed tool types are accepted.",
        timeout_s=_TIMEOUT,
        risk="medium",
        risk_reason="no run of this generic entry point, but the submit, poll and result path is the one verified by complexa and esmfold2; the settings are yours, so a bad object fails at validation and costs a job at most.",
    ),
]
