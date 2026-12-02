"""Generate skill.md, the one file a planner session needs.

It is built from the catalog and the spec schema, never written by hand, so it
cannot list a tool the runner does not have. The examples below are validated by
the tests against the same catalog.
"""

from __future__ import annotations

import json
from typing import Any

from proteinrouter.flow import spec as specmod
from proteinrouter.flow.catalog import Catalog, Param, Tool

EXAMPLES: list[dict[str, Any]] = [
    {
        "title": "Check a pasted FASTA, then fold each sequence",
        "inputs_note": "The user pastes FASTA text as the `fasta` input.",
        "inputs": {"fasta": ">binder_1\nMQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG\n"},
        "spec": {
            "spec_version": "0.1",
            "name": "qc-and-fold",
            "inputs": {"fasta": {"type": "fasta", "required": True, "description": "binder sequences, FASTA"}},
            "budget": {"usd_max": 0},
            "steps": [
                {"id": "parse", "tool": "local.parse_fasta", "args": {"text": "${inputs.fasta}"}},
                {"id": "qc", "tool": "local.qc", "map_over": "${steps.parse.sequences}", "args": {"sequence": "${item}"}},
                {"id": "fold", "tool": "nvidia.boltz2", "needs": ["qc"], "map_over": "${steps.parse.sequences}",
                 "concurrency": 2, "on_error": "continue", "args": {"chains": {"A": "${item}"}}},
            ],
            "outputs": {"ids": "${steps.parse.ids}", "ptm": "${steps.fold.items.*.ptm}", "plddt": "${steps.fold.items.*.plddt}"},
        },
    },
    {
        "title": "Design sequences for a backbone, then re-predict each one",
        "inputs_note": "No inputs: the structure is one of the three public PDBs in the repo.",
        "inputs": {},
        "spec": {
            "spec_version": "0.1",
            "name": "mpnn-then-fold",
            "budget": {"usd_max": 0},
            "steps": [
                {"id": "design", "tool": "nvidia.proteinmpnn",
                 "args": {"structure": "pdb:7DJN", "chain": "A", "residues": "4-60", "num_sequences": 4}},
                {"id": "fold", "tool": "nvidia.boltz2", "map_over": "${steps.design.sequences}", "est_items": 4,
                 "concurrency": 2, "on_error": "continue", "args": {"chains": {"A": "${item}"}}},
            ],
            "outputs": {"sequences": "${steps.design.sequences}", "ptm": "${steps.fold.items.*.ptm}"},
        },
    },
    {
        "title": "Fold one sequence with an MSA",
        "inputs_note": "The user gives one sequence as the `sequence` input.",
        "inputs": {"sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"},
        "spec": {
            "spec_version": "0.1",
            "name": "fold-with-msa",
            "inputs": {"sequence": {"type": "string", "required": True}},
            "budget": {"usd_max": 0},
            "steps": [
                {"id": "msa", "tool": "nvidia.msa_search", "args": {"sequence": "${inputs.sequence}"}},
                {"id": "fold", "tool": "nvidia.boltz2",
                 "args": {"chains": {"A": "${inputs.sequence}"}, "msas": {"A": "${steps.msa.a3m}"}}},
            ],
            "outputs": {"ptm": "${steps.fold.ptm}", "structure": "${steps.fold.structure_file}"},
        },
    },
    {
        "title": "Design many sequences, keep the best two, refold them, keep the confident ones",
        "inputs_note": "No inputs. ProteinMPNN scores are lower-is-better, so rank ascending. zip_fields pairs each sequence with its score so select_top can rank them.",
        "inputs": {},
        "spec": {
            "spec_version": "0.1",
            "name": "design-rank-refold",
            "budget": {"usd_max": 0},
            "steps": [
                {"id": "design", "tool": "nvidia.proteinmpnn",
                 "args": {"structure": "pdb:7DJN", "chain": "A", "residues": "4-60", "num_sequences": 8}},
                {"id": "pair", "tool": "local.zip_fields",
                 "args": {"fields": {"sequence": "${steps.design.sequences}", "score": "${steps.design.scores}"}}},
                {"id": "top", "tool": "local.select_top",
                 "args": {"items": "${steps.pair.items}", "key": "score", "n": 2, "order": "asc"}},
                {"id": "fold", "tool": "nvidia.boltz2", "map_over": "${steps.top.sequences}", "est_items": 2,
                 "concurrency": 2, "on_error": "continue", "args": {"chains": {"A": "${item}"}}},
                {"id": "keep", "tool": "local.filter",
                 "args": {"items": "${steps.fold.items}", "key": "ptm", "op": ">=", "threshold": 0.7}},
            ],
            "outputs": {"kept": "${steps.keep.count}", "ptm": "${steps.fold.items.*.ptm}", "structures": "${steps.keep.items.*.structure_file}"},
        },
    },
    {
        "title": "Fold a sequence, then redesign its backbone and refold the designs",
        "inputs_note": "The user gives one sequence as the `sequence` input. The Boltz-2 structure_file goes straight into ProteinMPNN (mmCIF is converted for you).",
        "inputs": {"sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"},
        "spec": {
            "spec_version": "0.1",
            "name": "fold-redesign-refold",
            "inputs": {"sequence": {"type": "string", "required": True}},
            "budget": {"usd_max": 0},
            "steps": [
                {"id": "fold", "tool": "nvidia.boltz2", "args": {"chains": {"A": "${inputs.sequence}"}}},
                {"id": "redesign", "tool": "nvidia.proteinmpnn",
                 "args": {"structure": "${steps.fold.structure_file}", "num_sequences": 4}},
                {"id": "refold", "tool": "nvidia.boltz2", "map_over": "${steps.redesign.sequences}", "est_items": 4,
                 "concurrency": 2, "on_error": "continue", "args": {"chains": {"A": "${item}"}}},
                {"id": "diverse", "tool": "local.diversity", "args": {"sequences": "${steps.redesign.sequences}"}},
            ],
            "outputs": {"ptm": "${steps.refold.items.*.ptm}", "sequences_distinct": "${steps.diverse.ok}"},
        },
    },
    {
        "title": "Free fast lane: QC, then MSA and ESMFold in parallel (no key, seconds)",
        "inputs_note": "The user gives one public or generic sequence as `sequence`. Keyless public services (no SLA): do not send confidential sequences. The MSA chains into nvidia.boltz2 (`msas`) and the PDB into nvidia.proteinmpnn (`structure`).",
        "inputs": {"sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"},
        "spec": {
            "spec_version": "0.1",
            "name": "free-fast-lane",
            "inputs": {"sequence": {"type": "string", "required": True}},
            "budget": {"usd_max": 0},
            "steps": [
                {"id": "qc", "tool": "local.qc", "args": {"sequence": "${inputs.sequence}"}},
                {"id": "msa", "tool": "free.colabfold_msa", "needs": ["qc"], "args": {"sequence": "${inputs.sequence}", "max_depth": 512}},
                {"id": "fold", "tool": "free.esmatlas_fold", "needs": ["qc"], "args": {"sequence": "${inputs.sequence}"}},
            ],
            "outputs": {"depth": "${steps.msa.depth}", "plddt": "${steps.fold.plddt}", "structure": "${steps.fold.structure_file}", "msa": "${steps.msa.a3m_file}"},
        },
    },
    {
        "title": "BindCraft binder design on the H100 (slow: minutes to hours, one job at a time)",
        "inputs_note": "No inputs. Check the box first; BindCraft queues behind any job already on the single GPU. Give the step a `timeout_s` that covers the job. A small target slice and `reduced` keep a smoke run to minutes; a full target takes hours.",
        "inputs": {},
        "spec": {
            "spec_version": "0.1",
            "name": "bindcraft-h100",
            "budget": {"usd_max": 0},
            "steps": [
                {"id": "box", "tool": "h100.status", "args": {}},
                {"id": "design", "tool": "h100.bindcraft", "needs": ["box"], "timeout_s": 5400,
                 "args": {"target": "pdb:7DJN", "chain": "A", "residues": "4-60", "hotspots": ["A30"], "min_length": 40,
                          "max_length": 50, "n_designs": 1, "max_trajectories": 1, "reduced": True, "filters": "none", "max_wall_s": 4800}},
            ],
            "outputs": {"busy": "${steps.box.busy}", "sequences": "${steps.design.sequences}", "iptm": "${steps.design.scores}", "complex": "${steps.design.structure_file}"},
        },
    },
    {
        "title": "Router: fold one sequence with an MSA and never name a provider (capability + route fast)",
        "inputs_note": "The user gives one sequence as the `sequence` input. `capability` steps are run by the router: it tries the lanes in order and fails over by itself. The output carries a `route` record (which lane ran, every attempt, the effective settings); `${steps.fold.route}` returns it. Folds try JapanFold first (paid, about $0.01 a call, the most reliable lane), then the free NVIDIA and Nebius lanes. With `budget.usd_max` 0 JapanFold is skipped and the free lanes run; 0.05 lets it run.",
        "inputs": {"sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"},
        "spec": {
            "spec_version": "0.1",
            "name": "routed-fold",
            "inputs": {"sequence": {"type": "string", "required": True}},
            "budget": {"usd_max": 0.05},
            "steps": [
                {"id": "msa", "capability": "msa", "args": {"sequence": "${inputs.sequence}"}},
                {"id": "fold", "capability": "fold_monomer", "route": "fast",
                 "args": {"sequence": "${inputs.sequence}", "msa": "${steps.msa.a3m}"}},
            ],
            "outputs": {"ptm": "${steps.fold.ptm}", "plddt": "${steps.fold.plddt}", "structure": "${steps.fold.structure_file}", "route": "${steps.fold.route}"},
        },
    },
    {
        "title": "Router: redesign the albumin-binding VHH of 8Z8V eight ways and refold each against full-length HSA",
        "inputs_note": "Scaffold redesign, not de novo design: de novo binder backbones (nvidia.rfdiffusion_binder) are not routable yet. `hsa_sequence` is the full-length HSA sequence (585 residues, from the 8Z8V record); never refold only against a crop. Both steps are capability steps, so a rate limit or a dead lane on one provider moves that call to the next. usd_max 0.2 lets the folds run on JapanFold first (about $0.01 a call; at most 2 at once, the rest go to the free lanes); with 0 it is skipped. `route: \"pin:nvidia.boltz2\"` forces one provider. Check where each candidate binds, not only iptm.",
        "inputs": {"hsa_sequence": "DAHKSEVAHRFKDLGEENFKALVLIAFAQYLQQCPFEDHVKLVNEVTEFAKTCVADESAENCDKSLHTLFGDKLCTVATLRETYGEMADCCAKQEPERNECFLQHKDDNPNLPRLVRPEVDVMCTAFHDNEETFLKKYLYEIARRHPYFYAPELLFFAKRYKAAFTECCQAADKAACLLPKLDELRDEGKASSAKQRLKCASLQKFGERAFKAWAVARLSQRFPKAEFAEVSKLVTDLTKVHTECCHGDLLECADDRADLAKYICENQDSISSKLKECCEKPLLEKSHCIAEVENDEMPADLPSLAADFVESKDVCKNYAEAKDVFLGMFLYEYARRHPDYSVVLLLRLAKTYETTLEKCCAAADPHECYAKVFDEFKPLVEEPQNLIKQNCELFEQLGEYKFQNALLVRYTKKVPQVSTPTLVEVSRNLGKVGSKCCKHPEAKRMPCAEDYLSVVLNQLCVLHEKTPVSDRVTKCCTESLVNRRPCFSALEVDETYVPKEFNAETFTFHADICTLSEKERQIKKQTALVELVKHKPKATKEQLKAVMDDFAAFVEKCCKADDKETCFAEEGKKLVAASQAALGL"},
        "spec": {
            "spec_version": "0.1",
            "name": "alb8-redesign-hsa-refold",
            "inputs": {"hsa_sequence": {"type": "string", "required": True, "description": "full-length human serum albumin sequence"}},
            "budget": {"usd_max": 0.2},
            "steps": [
                {"id": "design", "capability": "inverse_fold", "args": {"structure": "pdb:8Z8V", "chain": "B", "num_sequences": 8}},
                {"id": "fold", "capability": "fold_complex", "map_over": "${steps.design.sequences}", "est_items": 8,
                 "concurrency": 2, "on_error": "continue", "args": {"chains": {"A": "${inputs.hsa_sequence}", "B": "${item}"}}},
            ],
            "outputs": {"sequences": "${steps.design.sequences}", "iptm": "${steps.fold.items.*.iptm}", "lane": "${steps.fold.items.*.route.lane}"},
        },
    },
]


# The one definition of the risk scale. Every `(untested, risk: ...)` marker in the skill is read against it.
RISK_LEGEND_TITLE = "Risk legend"
RISK_LEGEND: dict[str, str] = {
    "high": "a paid or long-running GPU or queue job, or a core design or fold step, that has never run through the flow engine or has a history of provider-side failures or queueing. Do not build the plan on it without a working fallback, and smoke-test it first with the smallest input.",
    "medium": "never run, but cheap and short, so a failure costs minutes. Also the default when there is no run history.",
    "low": "cheap and quick, simple input and output, and a failure is obvious and harmless.",
}


def _status_marker(t: Tool) -> str:
    """Heading suffix: empty unless the tool is untested, then the severity and its reason."""
    if t.status != "untested":
        return ""
    return f"  *(untested, risk: {t.effective_risk}" + (f": {t.risk_reason}" if t.risk_reason else "") + ")*"


def _risk_legend() -> list[str]:
    return [
        f"**{RISK_LEGEND_TITLE}** for `(untested, risk: <level>: <reason>)` on the tools above. `untested` means the handler is written but has not run through the flow engine on a real input; the level says what a failure would cost you.",
        "",
        *[f"- `{lvl}`: {RISK_LEGEND[lvl]}" for lvl in ("high", "medium", "low")],
        "",
        "The blocked tools below are a different case: they were run and failed, so never plan with them.",
        "",
    ]


def _param_line(p: Param) -> str:
    bits = [p.type]
    bits.append("required" if p.required else (f"default {json.dumps(p.default)}" if p.default is not None else "optional"))
    if p.choices:
        bits.append("one of " + ", ".join(json.dumps(c) for c in p.choices))
    if p.maximum is not None:
        bits.append(f"max {p.maximum:g}")
    return f"  - `{p.name}` ({'; '.join(bits)}): {p.description}"


def _tool_block(t: Tool) -> str:
    lines = [f"### `{t.name}`" + _status_marker(t), t.summary]
    if t.params:
        lines += ["", "Arguments:", *[_param_line(p) for p in t.params]]
    if t.returns:
        lines += ["", "Returns (reference as `${steps.<id>.<field>}`):", *[f"  - `{k}`: {v}" for k, v in t.returns.items()]]
    cost = "free tier, rate limited" if t.cost_usd == 0 else f"about ${t.cost_usd:.2f} per call"
    lines += ["", f"Cost: {cost}." + (" Needs approval before each run." if t.requires_approval else "")]
    if t.gate:
        lines.append(f"Gate: refuses to start until `{t.gate}` holds.")
    if t.note:
        lines.append(f"Note: {t.note}")
    return "\n".join(lines)


def _cap_table(catalog: Catalog) -> list[str]:
    rows = ["| Capability | Lanes in order (deadline before failing over) | Common returns |", "| --- | --- | --- |"]
    for c in catalog.routes.values():
        lanes = " > ".join(f"`{ln.tool}` ({ln.deadline_s:g}s)" for ln in c.lanes)
        rows.append(f"| `{c.name}` | {lanes} | {', '.join(f'`{k}`' for k in c.returns)} |")
    return rows


def _capability_section(catalog: Catalog) -> list[str]:
    if not catalog.routes:
        return []
    out = [
        "## Capabilities and routes (say what to compute; the router picks where)",
        "",
        "A step may name a `capability` instead of a `tool` (exactly one of the two). The runner then chooses the provider, fills in the model settings and moves to another provider when one fails. Prefer a capability whenever one fits; use a `tool` only for what no capability covers or when the user insists on one provider.",
        "",
        *_cap_table(catalog),
        "",
        "Arguments (defaults applied by the router, so every lane gets the same settings). Reference only the common returns and `route`; lane-specific extras are not guaranteed.",
        "",
    ]
    for c in catalog.routes.values():
        out.append(f"- `{c.name}`: {c.summary} " + "; ".join(_param_line(p).strip()[2:] for p in c.params))
    out += [
        "",
        "- `route`: `\"fast\"` (default: healthy lanes in the order above, skipping any lane this machine has not configured; `FLOW_LANE_ORDER` replaces that order when set) or `\"pin:<tool name>\"` (exactly that lane, no failover; the name must be one of the capability's lanes and configured here).",
        "- `lane_args`: optional `{\"<tool name>\": {...}}` extras for one lane (for example `ligands` for `nvidia.boltz2`). They apply only to that lane, so a failover lane runs without them; pin the lane if they matter. No references inside `lane_args`.",
        "- Failover: a retryable failure (HTTP 429, 5xx, timeout, the lane's deadline, connection error, empty output, lane credentials) cancels that attempt and moves to the next lane. A caller's mistake (bad argument, other 4xx) fails the step at once and is not retried elsewhere. If every lane fails, the step fails and lists each lane's error.",
        "- A lane that failed three times in 10 minutes is skipped for 10 minutes (then probed once). If every lane is skipped they are tried anyway.",
        "- Budget: each lane actually started is charged at that tool's cost, so `budget.usd_max` still holds. A lane that does not fit the remaining budget is skipped. Folds try JapanFold first (reliability) and spill to the free lanes when its two job slots are busy.",
        "- Every routed output has `route`: `{capability, lane, attempts: [{lane, status, seconds, error?}], failed_over, settings}`. `settings` are the effective model settings (for Boltz-2: diffusion_samples, recycling_steps, sampling_steps) and may differ by lane: say which lane ran when you report a result. The `msa` lanes search different databases (`settings.database`).",
        "- Not routable yet, still plain tools: RFdiffusion binder design, Tamarind, InXBio and SciAI BindCraft, nanobody design, scoring. `binder_design` is only `h100.bindcraft`. JapanFold cannot take a supplied alignment: it builds its own when `msa` or `msas` is given.",
        "",
    ]
    return out


def _calibration_section() -> list[str]:
    return [
        "## Scoring caution and calibration",
        "",
        "Confidence scores (ipTM, ipAE, ipSAE, AF2-IG metrics, pLDDT, ProteinMPNN score) are model outputs, not measured binding. A design that passes a threshold is a candidate for the lab, not a result.",
        "",
        "- **Calibrate before you trust a scorer.** Run the same scorer, with the same settings, on a known-binder reference set first and look at what it does to proteins that really bind. One team's AF2-IG test found that none of 25 crystal structures of known albumin binders passed the literature threshold, and ALB8, the VHH of an approved drug, scored an interface PAE of 27. A threshold that rejects known binders cannot rank new designs.",
        "- **Never validate against a cropped target only.** The same binder scored ipTM 0.70 against a 62-residue crop of the target and 0.32 against full-length albumin: it had bound a surface that is buried in the real protein. Crop to make a tool run if you must, but score the survivors against the full target.",
        "- **Check where it binds**, not just how confident the model is: contacts with the intended site.",
        "- Use `local.calibrate` for this step: see its entry under Tools for what it takes. Run it on the known-binder reference set before you score designs, and report its result next to the design scores.",
        "",
    ]


def catalog_json(catalog: Catalog) -> dict[str, Any]:
    return {
        "catalog_version": catalog.version,
        "spec_version": specmod.SPEC_VERSION,
        "tools": [
            {
                "name": t.name,
                "status": t.status,
                "summary": t.summary,
                "cost_usd": t.cost_usd,
                "requires_approval": t.requires_approval,
                "gate": t.gate,
                "note": t.note,
                "risk": t.effective_risk,
                "risk_reason": t.risk_reason if t.status == "untested" else "",
                "params": [
                    {"name": p.name, "type": p.type, "required": p.required, "default": p.default, "description": p.description,
                     "choices": list(p.choices), "maximum": p.maximum}
                    for p in t.params
                ],
                "returns": t.returns,
            }
            for t in catalog.tools.values()
        ],
        "capabilities": [
            {
                "name": c.name,
                "summary": c.summary,
                "params": [
                    {"name": p.name, "type": p.type, "required": p.required, "default": p.default, "description": p.description, "maximum": p.maximum}
                    for p in c.params
                ],
                "returns": c.returns,
                "lanes": [{"tool": ln.tool, "deadline_s": ln.deadline_s, "can_cancel": ln.can_cancel} for ln in c.lanes],
            }
            for c in catalog.routes.values()
        ],
    }


def render(catalog: Catalog, public_url: str = "https://protein.nedilko.tech", max_run_usd: float = 5.0) -> str:
    runnable = [t for t in catalog.tools.values() if t.runnable]
    unavailable = [t for t in catalog.tools.values() if not t.runnable]
    out: list[str] = []
    w = out.append

    w("---")
    w("name: workflow-planner")
    w("description: Turn a protein-design or sequence-analysis goal into a JSON run spec that a runner executes, then validate and submit it to the runner API. Use when the user wants to run models (folding, ProteinMPNN, MSA, QC) as a repeatable workflow.")
    w("---")
    w("")
    w("# Workflow planner")
    w("")
    w(f"Catalog version `{catalog.version}`, spec version `{specmod.SPEC_VERSION}`. Runner: {public_url}")
    w("")
    w("You do not run anything. You write a **run spec**: a JSON file that says what the run is for, what input data it needs, and which steps run in what order. A runner on the user's machine executes it with its own keys. You never see those keys and the spec never contains secrets.")
    w("")
    w("## Your job")
    w("")
    w("1. Understand the goal. Ask the user only for what you cannot choose yourself: the input data, and anything that costs money or changes the science. Otherwise pick sensible defaults and say what you picked.")
    w("2. Write the spec using only the tools listed below. Do not invent tools, arguments or fields.")
    w("3. Validate it. Fix every error it reports. Warnings are for the user to read.")
    w("4. Show the user a short plan (steps in order, estimated cost, what the outputs will be) and get a go-ahead before you start a run.")
    w("5. Submit it, report the run id, and check on it when asked.")
    w("")
    w("## How to deliver")
    w("")
    w("**If you can send HTTP requests** (the user will give you an API token; treat it like a password, never put it in the spec, never repeat it back):")
    w("")
    w("```")
    w(f"POST {public_url}/validate     Authorization: Bearer <token>   body: {{\"spec\": {{...}}, \"inputs\": {{...}}}}")
    w(f"POST {public_url}/runs         Authorization: Bearer <token>   Idempotency-Key: <any unique string>   same body")
    w(f"GET  {public_url}/runs/<id>    state of the run and of every step")
    w(f"GET  {public_url}/runs/<id>/outputs      the spec's outputs, after success")
    w(f"GET  {public_url}/runs/<id>/steps/<step> one step's full output")
    w(f"GET  {public_url}/runs/<id>/files        artifact names;  .../files/<path> downloads one")
    w(f"POST {public_url}/runs/<id>/cancel")
    w(f"POST {public_url}/runs/<id>/approve      body {{\"step\": \"<step id>\"}}")
    w(f"POST {public_url}/runs/<id>/fork         body {{\"fork_intent\": \"...\", \"args\": {{\"step\": {{\"arg\": value}}}}}}")
    w(f"POST {public_url}/decisions              body {{\"phase\", \"choice\", \"reason\", \"citations\": [{{\"ref\": \"run:<id>\", \"contribution\": \"...\"}}]}}")
    w(f"GET  {public_url}/decisions/<id>")
    w(f"POST {public_url}/runs/<id>/invalidate   body {{\"reason\": \"...\"}}")
    w(f"POST {public_url}/runs/external         body {{\"name\", \"command\", \"exit_code\", \"stdout\"}}  records a finished script")
    w(f"POST {public_url}/catalog/proposals     body {{\"name\", \"summary\", \"reads\", \"returns\", \"fixture\", \"proved_by\"}}  proposes that script as a tool. It is not callable yet")
    w(f"POST {public_url}/catalog/proposals/<name>/accept   a different person accepts it. It joins the catalog as untested, with no cost and no gate")
    w(f"POST {public_url}/mcp                   one JSON-RPC message. Same eight tools as `python3 -m proteinrouter.flow mcp`.")
    w("```")
    w("")
    w("`/validate` runs nothing. `/runs` returns 202 with an id. Reusing an Idempotency-Key returns the same run instead of starting a second one, so retry freely. A run goes `queued`, `running`, then `succeeded`, `failed` or `cancelled` (or `waiting_approval`). Poll every 10 to 30 seconds; folding steps can take minutes.")
    w("")
    w("A recorded script is not a tool by itself. Propose it with the external run that recorded the script bytes, the arguments it reads, the fields it returns, and one concrete fixture. It stays out of the catalog until a different person accepts it. The accepted tool is `script.<slug>`, free, and has no approval or screening gate. It stays untested until a run calls it with the fixture arguments: the runner passes those arguments as one JSON object on stdin and expects one JSON object on stdout. A script cannot give itself a cost, an approval, or a gate.")
    w("")
    w("A decision is stored only when every citation names a run in the ledger and says what that run contributed. A provider quirk also needs `ttl_days`. `invalidate` keeps the run on disk, records who marked it stale, and marks decisions that cite it stale. `/validate` adds warnings for a crop-only check, weak Boltz-2 settings, a skipped residue range, and controls scored differently. Those warnings still leave the spec valid. `POST /panels` is refused unless the controls were scored with the same settings.")
    w("")
    w("**If you cannot send HTTP requests**, give the user two fenced JSON blocks: the spec, then the `inputs` object. Say they can submit with")
    w("`curl -H \"Authorization: Bearer $FLOW_API_TOKEN\" -H 'Content-Type: application/json' -d @body.json " + public_url + "/runs` where body.json is `{\"spec\": ..., \"inputs\": ...}`.")
    w("")
    w("## Spec format")
    w("")
    w("```json")
    w(json.dumps(EXAMPLES[0]["spec"], indent=2))
    w("```")
    w("")
    w("- `spec_version`: always `\"0.1\"`. `name`: short label, letters, digits, space, dot, dash, underscore.")
    w("- `inputs`: the data the run needs, declared once so the same spec can run again on different data. Types: string, integer, number, boolean, json, list, fasta. Give `required: true` or a `default`. Values are supplied at submit time in the `inputs` object, not inside the spec. Never put keys or tokens in inputs.")
    w(f"- `budget.usd_max`: the most this run may spend, in US dollars (default 1 if left out; use 0 when every tool you use is free). The runner refuses a spec whose estimated cost is over it and stops a run that reaches it. The server also has a per-run ceiling of ${max_run_usd:g} (`FLOW_MAX_RUN_USD`) that applies to `usd_max` itself: a spec with a larger `usd_max` is rejected at validation, whatever it would actually cost. There is no separate per-tool or per-token spend cap.")
    w("- `steps`: a step starts as soon as the steps it depends on are done, and independent steps run in parallel (up to 4 per run, still within each provider's own limits), so put independent arms in one run instead of chaining them with `needs`. Each has a unique `id` (lowercase letters, digits, underscore), a `tool`, and `args`. Order in the list does not matter; dependencies come from the references you use, plus an optional `needs: [ids]` when one step must wait for another without using its data.")
    w("- `map_over`: run the step once per item of a list, either a reference like `\"${steps.parse.sequences}\"` or a literal list (at most 200 items). Inside, `${item}` is the current element and `${index}` its position. The step's result is `items` (one result per element) and `count`. Add `est_items` when the list size is not known up front. `concurrency` (1 to 4) runs items in parallel; use 2 for NVIDIA hosted tools, which are rate limited. `on_error: \"continue\"` records a failed item and carries on, otherwise the first failure stops the run.")
    w("- `capability` instead of `tool`: see Capabilities and routes below. A step has exactly one of `tool` and `capability`; `route` and `lane_args` only go with `capability`.")
    w("- `approval: true` pauses the run before that step until someone approves it.")
    w("- `outputs`: named results returned at the end.")
    w("")
    w("### References")
    w("")
    w("- `${inputs.name}`, `${steps.<id>.<field>}`, `${item}`, `${item.<field>}`, `${index}`, `${run.id}`.")
    w("- An argument that is exactly one reference keeps its type (a list stays a list). A reference inside a longer string becomes text.")
    w("- Reference nested values with dots: `${steps.x.records.0.sequence}`. Use `*` to collect a field from every element: `${steps.fold.items.*.ptm}`.")
    w("- For a map step, read results through `items`: `${steps.fold.items.*.ptm}`. Reference only fields the tool declares under Returns; validation checks this.")
    w("- A reference must name a field: `${steps.fold.iptm}` works (also in `outputs`), the bare `${steps.fold}` is rejected at validation, because a step's result is only reachable through its fields. For a map step use `${steps.fold.items}` or `${steps.fold.count}`.")
    w("- A reference to a step makes the current step wait for it automatically.")
    w("")
    w("### Run kinds and arms")
    w("")
    w("Set a top-level `kind` on every run you write. It labels the experiment type so the dashboard can group and filter runs. Pick the closest of these:")
    w("")
    for k, desc in specmod.KNOWN_KINDS.items():
        w(f"- `{k}`: {desc}")
    w("")
    w("Use a new slug (lowercase letters, digits, dash, 2 to 40 characters) only if none of them fits; validation then warns that the dashboard will use its generic view.")
    w("")
    w("Put `arm` (a slug such as `rfd4` or `rfd3_mpnn`, lowercase letters, digits, underscore, dash, at most 32 characters) on every step that belongs to one side of a side-by-side comparison. Leave shared steps (crop, MSA, parse) without it. Both fields are display only: they change nothing about execution, order or caching.")
    w("")
    for line in _capability_section(catalog):
        w(line)
    w("## Tools you can use")
    w("")
    if any(t.status == "untested" for t in runnable):
        w(f"A tool marked `(untested, risk: <level>: <reason>)` has never run through the flow engine. The scale is the {RISK_LEGEND_TITLE.lower()} under \"Tools that do not work\" below: read the level before you put such a tool on the critical path.")
        w("")
    for t in runnable:
        w(_tool_block(t))
        w("")
    w("## Tools that do not work, so do not plan with them")
    w("")
    for line in _risk_legend():
        w(line)
    w("| Tool | Status | Why |")
    w("| --- | --- | --- |")
    for t in unavailable:
        w(f"| `{t.name}` | {t.status} | {t.note or t.summary} |")
    w("")
    w("If the goal needs one of these, say so plainly and propose the closest working alternative or ask the user. Do not substitute silently.")
    w("")
    w("## Rules")
    w("")
    w("- Only tools from this file. If nothing fits, say what is missing instead of guessing.")
    w("- Send a `User-Agent` header on every request, set to an honest client string: any descriptive client name, e.g. `workflow-planner/1.0` or `my-team-planner/0.1`. Cloudflare in front of the runner rejects Python's default `Python-urllib` agent with HTTP 403 (error 1010); naming your client fixes it. Do not fake a browser User-Agent (no `Mozilla/5.0 ...`): that is the wrong move, it misidentifies the client and can trip Cloudflare's browser-signature checks. `curl` and `requests` already send their own names and are fine.")
    w("- No secrets in the spec or inputs. No file paths other than `pdb:<id>` and `file:` paths inside a run. Most tools resolve only the three bundled entries, `pdb:7DJN`, `pdb:8Z8V` and `pdb:8OI2`. For any other entry (for example the FcRn complex `pdb:6QIO`, as a reference), add a `local.crop_structure` step: it fetches ANY PDB id from RCSB for free, can crop it to a chain and residue range, and its `structure_file` is passed on as `file:<path>` or `${steps.<id>.structure_file}`. You do not need the user to supply the file by hand.")
    w("- Hotspots are optional. Use the ones the user gave; if they gave none, leave `hotspots` out instead of inventing residues.")
    w("- Confidence scores (pTM, ipTM, pLDDT, ProteinMPNN score) are model outputs, not measured binding. Never describe a passing run as proof a protein binds.")
    w("- Prefer `nvidia.proteinmpnn` over `sciai.proteinmpnn` when soluble design matters: only the NVIDIA tool has the `soluble` switch (set `soluble: true`). Otherwise the two are interchangeable.")
    w("- Challenge sequences: the 20 standard amino acids only, no unpaired cysteine, no tags. Put `local.qc` on any binder before spending compute on it.")
    w("- Keep specs small. Prefer fewer steps; add `est_items` to every map whose size you cannot see.")
    w("- When validation returns errors, fix the spec and validate again. Do not submit a spec that has not validated.")
    w("")
    for line in _calibration_section():
        w(line)
    w("## Examples")
    w("")
    for ex in EXAMPLES:
        w(f"### {ex['title']}")
        w("")
        w(ex["inputs_note"])
        w("")
        w("```json")
        w(json.dumps({"spec": ex["spec"], "inputs": ex["inputs"]}, indent=2))
        w("```")
        w("")
    return "\n".join(out)
