# Flow tool conventions

The rules that let blocks from different providers chain. Every tool module in `src/proteinrouter/flow/tools/` follows them; a test in `tests/` checks what it can.

## Writing a tool

- A tool is a `Tool(...)` in its module's `TOOLS` list, with a handler `fn(args, ctx) -> Result(data, files)`. Params use `P(...)`. `default_catalog()` collects every module's `TOOLS`.
- Raise `StepError("what went wrong, in words the spec author can act on")` for anything the caller should see: bad input, a remote error, a failed job. Other exceptions are caught and reported as `ExceptionType: message`; never let one carry a secret.
- `ctx.log(msg)` reports progress (one short line). Call it at least when a remote job is submitted, when its state changes, and every minute or so in a long wait. It feeds `run.log` and live telemetry.
- `ctx.cancelled()` is true once someone cancels the run. Poll it inside any wait longer than a few seconds, cancel the remote job if the provider allows, then raise `StepError("cancelled")`.
- Files go in `Result.files` (name -> text). Names have no slash. Artifacts land in `ctx.step_dir`; use `ctx.rel(name)` for the run-relative path to return.
- Status is honest: `ok` only after a real run on a real input returned what the handler expects; `untested` if the handler is written but unrun (then also set `risk` and a one-line `risk_reason`, see below); `blocked` with the reason; `planned` if not written. A tool that was `blocked` and now works must be re-verified twice before it becomes `ok`.
- Cost: `cost_usd` is the estimate per call, used for the budget cap. Free tiers are 0.
- Never print or return a key. The engine scrubs env values named KEY, TOKEN, SECRET or PASSWORD from errors and logs as a second line of defence, not the first.
- Handlers must be safe on untrusted specs: no shell, no reading paths outside `data/structures` or the run directory (use `load_structure`), no unbounded sizes (cap lists and text lengths).
- Smoke tests should use small generic inputs (ubiquitin, the VHH, chain B of 8Z8V, a slice of 7DJN chain A) to stay cheap. Nothing forbids albumin jobs.

## Data conventions

These names are what makes `${steps.a.x}` from one provider fit `args.y` of another.

| Kind | Field | Type | Meaning |
| --- | --- | --- | --- |
| Sequences | `sequences` | list of strings | Designed or parsed sequences, order matters |
| | `scores` | list of numbers | Aligned with `sequences`, same length. Say in the tool's `returns` whether lower or higher is better |
| Structure | `structure_file` | string | Run-relative path (`steps/<id>[/<n>]/model_0.cif`). Pass it straight to any `structure` argument. Format is detected from content: mmCIF or PDB |
| | `structure_format` | `"pdb"` or `"mmcif"` | |
| Confidence | `ptm`, `iptm`, `plddt` | number, 0 to 1 | Models that report 0 to 100 are divided by 100. Missing is `null`, never 0 |
| Alignment | `a3m` | string | A3M text |
| Provider job | `job_id` | string | The provider's operation or job id, for debugging |
| | `provider_state` | string | Last state the provider reported |

- A `structure` argument accepts `pdb:<id>`, `file:<run path>`, or inline text, as PDB or mmCIF. A tool that needs PDB converts mmCIF itself (`catalog.structure_as_pdb`), so Boltz-2 output feeds ProteinMPNN without an explicit converter step.
- A map step's output is `{"items": [...], "count": n}`; read it with `${steps.id.items.*.field}`. A failed item under `on_error: continue` is `{"_error": "..."}` and is skipped by `*`.
- Fields that hold files end in `_file` and hold run-relative paths. Large text (alignments, structures) goes in artifacts; keep `data` small enough to read in a terminal.

## Risk on untested tools

`Tool.risk` (`low`, `medium` or `high`) and `Tool.risk_reason` (one line of evidence: a run, a queue history, a cost note) say what an untested tool would cost a user on a 24 h hackathon. An untested tool without a `risk` is shown as `medium`; an `ok` tool carries none and renders as before. The generated skill shows `*(untested, risk: high: <reason>)*` on the tool and defines the scale once, in `skillgen.RISK_LEGEND`, beside the blocked-tools table:

- `high`: a paid or long-running GPU or queue job, or a core design or fold step, that has never run through the flow engine or has a history of provider-side failures or queueing.
- `medium`: never run, but cheap and short, so a failure costs minutes. Use it, with "no run history", when the evidence is thin.
- `low`: cheap and quick, simple input and output, and a failure is obvious and harmless.

Read the tool's note, its blocked or queued history and its cost estimate for the evidence; `tests/test_flow_catalog_risk.py` fails an untested tool with no level or reason. Remove the risk when the tool goes `ok`.

## Choosing between equivalent tools

- Prefer `nvidia.proteinmpnn` over `sciai.proteinmpnn` when soluble design matters: only the NVIDIA tool has the `soluble` switch.
- Most tools resolve `pdb:<id>` only for the bundled 7DJN, 8Z8V and 8OI2. `local.crop_structure` fetches ANY PDB id from RCSB (free) and its `structure_file` is passed on as `file:<path>`, so reference work on other entries (for example the FcRn complex 6QIO) needs no hand-supplied file.

## Scoring caution and calibration

Confidence scores (ipTM, ipAE, ipSAE, AF2-IG metrics, pLDDT, ProteinMPNN score) are not measured binding. A pass is a candidate for the lab, not a result.

- Run the same scorer, with the same settings, on a known-binder reference set first. One team's AF2-IG test found that none of 25 crystal structures of known albumin binders passed the literature threshold, and ALB8, the VHH of an approved drug, scored an interface PAE of 27. A threshold that rejects known binders cannot rank new designs. `local.calibrate` is the catalog tool for this step.
- Never validate against a cropped target only. The same binder scored ipTM 0.70 against a 62-residue crop and 0.32 against full-length albumin, because it had bound a surface that is buried in the real protein. Score the survivors against the full target.
- Check where the binder sits (contacts with the intended site), not only the confidence number.

The generated skill carries the same section (`skillgen._calibration_section`).

## Live tests

`tests/` runs offline and fast with `python3 -m unittest discover -s tests`. Anything that spends money or needs a network goes in `tests/live/` (no `__init__.py`, so discovery skips it) and runs with `PYTHONPATH=src python3 -m unittest discover -s tests/live -v`. Live tests must be cheap, use generic inputs, and say in the module docstring what they cost.
