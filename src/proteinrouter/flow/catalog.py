"""The tool catalog: the closed set of things a spec may call.

A spec never contains code or secrets. It names a tool from this table and
fills in the arguments. The handlers own every quirk (retries, upload steps,
response shapes), so the planner does not have to know them.

Statuses:
  ok         ran on a real input and returned what the handler expects
  untested   the route exists, the handler is written, no real run yet
  blocked    known not to work from our side (reason says why)
  planned    wanted, not implemented in this runner yet
Only ok and untested tools can run. skill.md lists the rest as unavailable.
A recorded script is not in this table until a different person accepts it
(`proposals.py`). An accepted script is untested, free, and has no gate.

An untested tool also carries a `risk` (low, medium, high) and a one-line `risk_reason`, so a
planner can tell "never run, cheap" from "never run, long and queue-prone". The scale is defined
once, in skillgen.RISK_LEGEND.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[3]

RISK_LEVELS = ("low", "medium", "high")
DEFAULT_RISK = "medium"  # an untested tool with no explicit level: no run history, so assume the middle

PARAM_TYPES = ("string", "integer", "number", "boolean", "json", "list", "fasta", "structure")


class StepError(RuntimeError):
    """A step failed in a way the spec author should see (bad input, gate, remote error)."""


@dataclass(frozen=True)
class Param:
    name: str
    type: str
    description: str
    required: bool = False
    default: Any = None
    choices: tuple[Any, ...] = ()
    maximum: float | None = None


@dataclass
class Result:
    data: dict[str, Any]
    files: dict[str, str | bytes] = field(default_factory=dict)  # artifact name -> text, or bytes for a binary file (e.g. a PAE .npz)


@dataclass
class Ctx:
    run_dir: Path
    step_dir: Path
    repo: Path
    idempotency_key: str
    log: Callable[[str], None] = lambda msg: None  # progress line, shown in run.log and live telemetry
    cancelled: Callable[[], bool] = lambda: False  # poll in long waits; stop and clean up when True

    def rel(self, name: str) -> str:
        """Run-relative path of an artifact this step wrote (usable as `file:<path>` or a structure argument)."""
        return str((self.step_dir / name).resolve().relative_to(self.run_dir.resolve()))


Handler = Callable[[dict[str, Any], Ctx], Result]


@dataclass(frozen=True)
class Tool:
    name: str
    summary: str
    status: str
    params: tuple[Param, ...] = ()
    returns: dict[str, str] = field(default_factory=dict)
    cost_usd: float = 0.0
    handler: Handler | None = None
    requires_approval: bool = False
    gate: str | None = None
    note: str = ""  # blocked/planned reason, or a usage caveat
    timeout_s: float | None = None  # wall-clock limit per call; None = the runner's FLOW_STEP_TIMEOUT_S
    risk: str = ""  # untested tools only: "low" | "medium" | "high" (legend: skillgen.RISK_LEGEND); "" = unset
    risk_reason: str = ""  # one line of evidence for `risk`

    def __post_init__(self) -> None:
        if self.risk and self.risk not in RISK_LEVELS:
            raise ValueError(f"{self.name}: risk must be one of {', '.join(RISK_LEVELS)}, not {self.risk!r}")

    @property
    def effective_risk(self) -> str:
        """The level shown to a planner: only untested tools have one, and unset means DEFAULT_RISK."""
        return (self.risk or DEFAULT_RISK) if self.status == "untested" else ""

    @property
    def runnable(self) -> bool:
        return self.status in ("ok", "untested") and self.handler is not None

    def param(self, name: str) -> Param | None:
        return next((p for p in self.params if p.name == name), None)


class Catalog:
    def __init__(
        self,
        tools: list[Tool],
        version: str = "0.1.0",
        routes: "dict[str, Capability] | None" = None,
        known_dead: "frozenset[str] | set[str] | None" = None,
    ):
        self.version = version
        self.tools = {t.name: t for t in tools}
        self.routes: "dict[str, Capability]" = dict(routes or {})  # capability name -> Capability (see ROUTES)
        self.known_dead: frozenset[str] = frozenset(known_dead or ())  # lanes the router never prefers (see KNOWN_DEAD)

    def get(self, name: str) -> Tool | None:
        return self.tools.get(name)


# --------------------------------------------------------------------------- gates


# A gate is a named precondition a tool can declare (`Tool.gate`); the function returns None
# when it holds, otherwise the reason it does not. Synthesis-export or wet-lab ordering tools
# should declare `gate="biosecurity_screen_configured"` so sequence screening is enforced before export.
def _biosecurity_screen_configured() -> str | None:
    url = os.environ.get("FLOW_SCREENING_URL", "").strip()
    if url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        return None
    return "set FLOW_SCREENING_URL (e.g. IBBIS Common Mechanism or SecureDNA endpoint) before exporting synthesis-ready constructs"


GATES: dict[str, Callable[[], str | None]] = {
    "biosecurity_screen_configured": _biosecurity_screen_configured,
}


# ------------------------------------------------------------------ input helpers

_ALIAS = re.compile(r"^pdb:([0-9A-Za-z]{4})$")


def is_mmcif(text: str) -> bool:
    head = text.lstrip()[:200]
    return head.startswith("data_") or "_atom_site." in text


_CIF_TOKEN = re.compile(r"'[^']*'(?=\s|$)|\"[^\"]*\"(?=\s|$)|\S+")
MAX_STRUCTURE_ATOMS = 400_000


def _cif_atom_rows(text: str) -> tuple[list[str], list[list[str]]]:
    """Columns and rows of the first `_atom_site` loop."""
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        if lines[i].strip() == "loop_" and i + 1 < len(lines) and lines[i + 1].startswith("_atom_site."):
            j = i + 1
            cols: list[str] = []
            while j < len(lines) and lines[j].startswith("_"):
                cols.append(lines[j].strip().split()[0][len("_atom_site."):])
                j += 1
            rows: list[list[str]] = []
            while j < len(lines):
                line = lines[j].strip()
                if not line or line.startswith(("#", "loop_", "_", "data_")):
                    break
                toks = [t[1:-1] if t[0] in "'\"" and len(t) > 1 else t for t in _CIF_TOKEN.findall(line)]
                if len(toks) == len(cols):
                    rows.append(toks)
                j += 1
                if len(rows) > MAX_STRUCTURE_ATOMS:
                    raise StepError("structure has too many atoms")
            return cols, rows
        i += 1
    raise StepError("mmCIF has no _atom_site loop")


def structure_as_pdb(text: str) -> str:
    """PDB text from PDB or mmCIF text. mmCIF: first model only, no waters, one ATOM line per atom.

    Chain ids come from auth_asym_id (label_asym_id if missing), residue numbers from
    auth_seq_id (label_seq_id if missing), B-factor from B_iso_or_equiv.
    """
    if not is_mmcif(text):
        return text
    cols, rows = _cif_atom_rows(text)
    ix = {c: n for n, c in enumerate(cols)}

    def col(row: list[str], *names: str, default: str = "") -> str:
        for name in names:
            n = ix.get(name)
            if n is not None and row[n] not in ("?", "."):
                return row[n]
        return default

    out: list[str] = []
    serial = 0
    model = None
    last_chain = None
    for row in rows:
        m = col(row, "pdbx_PDB_model_num", default="1")
        model = model or m
        if m != model:
            continue
        alt = col(row, "label_alt_id")
        if alt not in ("", "A"):
            continue
        group = col(row, "group_PDB", default="ATOM")
        resname = col(row, "label_comp_id", "auth_comp_id", default="UNK")
        if resname in ("HOH", "WAT", "DOD"):
            continue
        chain = col(row, "auth_asym_id", "label_asym_id", default="A")[:1]
        if last_chain is not None and chain != last_chain:
            out.append("TER")
        last_chain = chain
        try:
            resseq = int(col(row, "auth_seq_id", "label_seq_id", default="0"))
            x, y, z = (float(col(row, f"Cartn_{a}")) for a in "xyz")
            occ = float(col(row, "occupancy", default="1"))
            bfac = float(col(row, "B_iso_or_equiv", default="0"))
        except ValueError:
            raise StepError("mmCIF atom line has a bad number") from None
        name = col(row, "label_atom_id", "auth_atom_id", default="X")
        element = col(row, "type_symbol", default=name[:1]).upper()
        aname = f" {name:<3}" if len(element) == 1 and len(name) < 4 else f"{name:<4}"[:4]
        serial += 1
        out.append(
            f"{'HETATM' if group == 'HETATM' else 'ATOM  '}{serial % 100000:5d} {aname}{alt[:1] or ' '}{resname[:3]:>3} {chain}"
            f"{resseq % 10000:4d}{col(row, 'pdbx_PDB_ins_code')[:1] or ' '}   {x:8.3f}{y:8.3f}{z:8.3f}{occ:6.2f}{bfac:6.2f}"
            f"          {element[:2]:>2}"
        )
    if not out:
        raise StepError("mmCIF had no usable atoms")
    return "\n".join(out) + "\nEND\n"


def load_structure(value: str, ctx: Ctx) -> str:
    """Resolve a `structure` argument to structure text (PDB or mmCIF).

    Accepted: `pdb:7DJN` (a file in data/structures), `file:<path>` (relative to this
    run's directory, so a later step can use an earlier step's artifact), or the
    structure text itself (PDB or mmCIF). Nothing else on this machine is reachable
    from a spec. Use `load_structure_pdb` when the consumer needs PDB.
    """
    if "\nATOM" in value or value.startswith("ATOM") or is_mmcif(value):
        return value
    m = _ALIAS.match(value)
    if m:
        path = REPO / "data" / "structures" / f"{m.group(1).upper()}.pdb"
        if not path.is_file():
            raise StepError(f"no structure {m.group(1).upper()} in data/structures")
        return path.read_text()
    if "\n" not in value and len(value) < 512:
        # `file:steps/x/model_0.cif`, or the bare run-relative path a `structure_file` field holds
        rel = value[5:] if value.startswith("file:") else value
        try:
            path = (ctx.run_dir / rel).resolve()
        except (ValueError, OSError, RuntimeError):  # NUL byte, symlink loop
            raise StepError("file: paths must point at a file inside this run") from None
        if ctx.run_dir.resolve() not in path.parents or not path.is_file():
            raise StepError("file: paths must point at a file inside this run")
        return path.read_text()
    raise StepError("structure must be `pdb:<id>`, a run-relative path (`file:<path>` or a `structure_file` value), or inline PDB/mmCIF text")


def load_structure_pdb(value: str, ctx: Ctx) -> str:
    """Like load_structure, but mmCIF is converted to PDB text."""
    return structure_as_pdb(load_structure(value, ctx))


def structure_format(text: str) -> str:
    return "mmcif" if is_mmcif(text) else "pdb"


def slice_pdb(text: str, chain: str | None, residues: str | None) -> str:
    """Keep protein ATOM lines of one chain and an optional residue range like '4-60'."""
    lo = hi = None
    if residues:
        m = re.fullmatch(r"(\d+)-(\d+)", residues.strip())
        if not m:
            raise StepError("residues must look like '4-60'")
        lo, hi = int(m.group(1)), int(m.group(2))
    kept = []
    for line in text.splitlines():
        if not line.startswith("ATOM"):
            continue
        if chain and line[21] != chain:
            continue
        if lo is not None and not lo <= int(line[22:26]) <= hi:
            continue
        kept.append(line)
    if not kept:
        raise StepError("chain/residue selection left no atoms")
    return "\n".join(kept) + "\nEND\n"



def P(name, type_, description, **kw) -> Param:
    return Param(name, type_, description, **kw)


# --------------------------------------------------------------------------- routes
#
# A capability is "what to compute" (fold a monomer, design sequences for a backbone, make an MSA).
# A step that names a capability instead of a tool is run by the router on one of the capability's
# lanes. This table is written by hand, never read from docs/provider_heatmap_routes.csv at run time.
# A lane is only listed here after reading both tool handlers and checking that the capability's
# arguments can be translated to the lane's arguments and that the lane returns every common field.
# tests/test_flow_router.py enforces: every lane is a real catalog tool with status ok, needs no
# approval, has no gate, accepts what its adapter produces, and returns the capability's common fields.


@dataclass(frozen=True)
class Lane:
    tool: str  # catalog tool name
    adapt: Callable[[dict[str, Any]], dict[str, Any]]  # capability args (defaults applied) -> this tool's args
    deadline_s: float  # longest the router waits on this lane before failing over to the next one
    can_cancel: bool  # True if the handler stops its remote job when ctx.cancelled() turns true
    max_inflight: int = 0  # jobs the account runs at once (0 = no limit). When all are taken the router goes to the next lane at once instead of queueing


@dataclass(frozen=True)
class Capability:
    name: str
    summary: str
    params: tuple[Param, ...]
    returns: dict[str, str]  # fields EVERY lane returns: the only fields a spec may reference
    lanes: tuple[Lane, ...]  # in the order the router tries them (folds: reliability first, so the paid JapanFold lane leads)
    settings: tuple[str, ...] = ()  # lane arguments recorded in route.settings (the ones that change the science)
    result_settings: tuple[str, ...] = ()  # result fields recorded in route.settings (what the lane decided itself)

    def lane(self, tool: str) -> Lane | None:
        return next((ln for ln in self.lanes if ln.tool == tool), None)

    def param(self, name: str) -> Param | None:
        return next((p for p in self.params if p.name == name), None)


def _keep(args: dict[str, Any], *names: str) -> dict[str, Any]:
    return {n: args[n] for n in names if args.get(n) is not None}


def _same(*names: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    return lambda a: _keep(a, *names)


def _mono_chains(a: dict[str, Any]) -> dict[str, Any]:
    out = {"chains": {"A": a["sequence"]}, **_keep(a, "sampling_steps", "recycling_steps", "diffusion_samples")}
    if a.get("msa"):
        out["msas"] = {"A": a["msa"]}
    return out


def _complex_chains(a: dict[str, Any]) -> dict[str, Any]:
    return {**_keep(a, "chains", "msas", "sampling_steps", "recycling_steps", "diffusion_samples")}


def _japanfold_mono(a: dict[str, Any]) -> dict[str, Any]:
    # JapanFold cannot take a supplied alignment; it builds its own when the caller wanted one, none otherwise.
    return {"model": "boltz2", "sequence": a["sequence"], "use_msa": bool(a.get("msa")), **_keep(a, "recycling_steps", "diffusion_samples")}


def _japanfold_complex(a: dict[str, Any]) -> dict[str, Any]:
    return {"model": "boltz2", "chains": a["chains"], "use_msa": bool(a.get("msas")), **_keep(a, "recycling_steps", "diffusion_samples")}


_FOLD_COMMON = {
    "structure_file": "run-relative path of the best model (mmCIF); pass it to any `structure` argument",
    "structure_format": "\"mmcif\"",
    "ptm": "predicted TM score, 0 to 1",
    "iptm": "interface pTM, 0 to 1; null for a single chain",
    "plddt": "pLDDT, 0 to 1",
    "confidence": "overall confidence score, 0 to 1",
    "n_structures": "structures returned",
}
_FOLD_SETTINGS = (
    P("sampling_steps", "integer", "diffusion steps (JapanFold has no such control and ignores it)", default=50, maximum=200),
    P("recycling_steps", "integer", "recycling steps", default=10, maximum=10),
    P("diffusion_samples", "integer", "structures to sample", default=5, maximum=5),
)


_JAPANFOLD_JOBS = max(1, int(os.environ.get("JAPANFOLD_CONCURRENCY", "2")))  # same setting as tools/japanfold.py: the account is held on two jobs at a time

ROUTES: dict[str, Capability] = {
    c.name: c
    for c in (
        Capability(
            "msa",
            "Multiple sequence alignment (A3M) for one protein sequence.",
            (P("sequence", "string", "protein sequence", required=True),),
            {"a3m": "alignment text", "a3m_file": "run-relative path of the A3M artifact", "depth": "number of sequences", "database": "database searched"},
            (
                Lane("nvidia.msa_search", _same("sequence"), deadline_s=300, can_cancel=False),
                Lane("sciai.msa_search", _same("sequence"), deadline_s=600, can_cancel=True),
            ),
            result_settings=("database",),
        ),
        Capability(
            "fold_monomer",
            "Fold ONE protein chain with Boltz-2 (confidence scores and an mmCIF).",
            (
                P("sequence", "string", "one protein sequence", required=True),
                P("msa", "string", "optional A3M text for the chain (from the `msa` capability); JapanFold builds its own when this is given"),
                *_FOLD_SETTINGS,
            ),
            _FOLD_COMMON,
            (
                Lane("japanfold.fold", _japanfold_mono, deadline_s=300, can_cancel=True, max_inflight=_JAPANFOLD_JOBS),  # paid (about $0.01), but the most reliable lane, so first
                Lane("nvidia.boltz2", _mono_chains, deadline_s=300, can_cancel=False),
                Lane("sciai.boltz2", _mono_chains, deadline_s=600, can_cancel=True),
            ),
            settings=("diffusion_samples", "recycling_steps", "sampling_steps", "use_msa", "model"),
        ),
        Capability(
            "fold_complex",
            "Fold a complex of up to 8 protein chains with Boltz-2 (no ligands: pin nvidia.boltz2 with lane_args for those).",
            (
                P("chains", "json", "object of chain id to sequence, e.g. {\"A\": \"SEQ\", \"B\": \"SEQ\"}", required=True),
                P("msas", "json", "optional object of chain id to A3M text; JapanFold builds its own alignment when this is given"),
                *_FOLD_SETTINGS,
            ),
            _FOLD_COMMON,
            (
                Lane("japanfold.fold", _japanfold_complex, deadline_s=300, can_cancel=True, max_inflight=_JAPANFOLD_JOBS),
                Lane("nvidia.boltz2", _complex_chains, deadline_s=300, can_cancel=False),
                Lane("sciai.boltz2", _complex_chains, deadline_s=600, can_cancel=True),
            ),
            settings=("diffusion_samples", "recycling_steps", "sampling_steps", "use_msa", "model"),
        ),
        Capability(
            "inverse_fold",
            "ProteinMPNN: design new sequences for an existing backbone.",
            (
                P("structure", "structure", "`pdb:7DJN`, a `structure_file` from an earlier step (mmCIF is converted), or inline PDB text", required=True),
                P("chain", "string", "keep and redesign only this chain, e.g. A"),
                P("residues", "string", "keep only this residue range, e.g. 4-60"),
                P("num_sequences", "integer", "sequences to design", default=8, maximum=32),
                P("temperature", "number", "sampling temperature", default=0.1),
            ),
            {
                "sequences": "list of designed sequences",
                "scores": "list of ProteinMPNN scores aligned with sequences (lower is better)",
                "count": "number designed",
                "native": "native sequence of the input",
            },
            (
                Lane("nvidia.proteinmpnn", _same("structure", "chain", "residues", "num_sequences", "temperature"), deadline_s=180, can_cancel=False),
                Lane("sciai.proteinmpnn", _same("structure", "chain", "residues", "num_sequences", "temperature"), deadline_s=900, can_cancel=True),
            ),
            settings=("num_sequences", "temperature"),
        ),
        Capability(
            "binder_design",
            "Design protein binders against a target structure with BindCraft.",
            (
                P("target", "structure", "target structure (`pdb:7DJN`, a structure_file, or inline PDB)", required=True),
                P("chain", "string", "target chain", default="A"),
                P("residues", "string", "keep only this residue range, e.g. 4-120"),
                P("hotspots", "list", "target residues the binder should touch, e.g. [\"A56\"]"),
                P("min_length", "integer", "shortest binder, residues", default=65, maximum=250),
                P("max_length", "integer", "longest binder, residues", default=120, maximum=250),
                P("n_designs", "integer", "accepted designs to stop after", default=5, maximum=30),
            ),
            {
                "sequences": "accepted binder sequences, best first",
                "scores": "interface pTM aligned with sequences (higher is better)",
                "count": "number of accepted designs",
                "structure_file": "run-relative path of the best design's complex PDB",
                "structure_format": "\"pdb\"",
                "binder_chain": "binder chain id in the complex",
                "iptm": "i_pTM of the best design, 0 to 1",
                "ptm": "pTM of the best design, 0 to 1",
                "plddt": "pLDDT of the best design, 0 to 1",
            },
            (
                # Only this tool, and only when it is `ok` and H100_SSH_HOST is set. Not a fold lane.
                Lane(
                    "h100.bindcraft",
                    _same("target", "chain", "residues", "hotspots", "min_length", "max_length", "n_designs"),
                    deadline_s=7200,
                    can_cancel=True,
                ),
            ),
            settings=("min_length", "max_length", "n_designs"),
        ),
    )
}

# Lanes the router never prefers because they are known not to schedule. Empty on purpose for the lanes in ROUTES (all
# are `ok`); it is the manual kill switch: add a lane's tool name and every routed step skips it (and tries it only
# when every lane of the capability is out). Untested/blocked tools that are NOT lanes are listed for the record.
KNOWN_DEAD: frozenset[str] = frozenset({"sciai.rfd4", "sciai.mosaic", "sciai.alphafold3", "sciai.esmfold2"})


def default_catalog() -> Catalog:
    """Every tool module contributes a TOOLS list."""
    from proteinrouter.flow.tools import free, h100, inxbio, japanfold, local, nvidia, rowan, sciai, sciai_design, tamarind

    tools: list[Tool] = []
    for module in (local, nvidia, sciai, sciai_design, japanfold, free, h100, tamarind, rowan, inxbio):
        tools.extend(module.TOOLS)
    names = [t.name for t in tools]
    assert len(names) == len(set(names)), "duplicate tool name in catalog"
    return Catalog(tools, routes=ROUTES, known_dead=KNOWN_DEAD)
