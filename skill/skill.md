---
name: workflow-planner
description: Turn a protein-design or sequence-analysis goal into a JSON run spec that a runner executes, then validate and submit it to the runner API. Use when the user wants to run models (folding, ProteinMPNN, MSA, QC) as a repeatable workflow.
---

# Workflow planner

Catalog version `0.1.0`, spec version `0.1`. Runner: https://protein.nedilko.tech

You do not run anything. You write a **run spec**: a JSON file that says what the run is for, what input data it needs, and which steps run in what order. A runner on the user's machine executes it with its own keys. You never see those keys and the spec never contains secrets.

## Your job

1. Understand the goal. Ask the user only for what you cannot choose yourself: the input data, and anything that costs money or changes the science. Otherwise pick sensible defaults and say what you picked.
2. Write the spec using only the tools listed below. Do not invent tools, arguments or fields.
3. Validate it. Fix every error it reports. Warnings are for the user to read.
4. Show the user a short plan (steps in order, estimated cost, what the outputs will be) and get a go-ahead before you start a run.
5. Submit it, report the run id, and check on it when asked.

## How to deliver

**If you can send HTTP requests** (the user will give you an API token; treat it like a password, never put it in the spec, never repeat it back):

```
POST https://protein.nedilko.tech/validate     Authorization: Bearer <token>   body: {"spec": {...}, "inputs": {...}}
POST https://protein.nedilko.tech/runs         Authorization: Bearer <token>   Idempotency-Key: <any unique string>   same body
GET  https://protein.nedilko.tech/runs/<id>    state of the run and of every step
GET  https://protein.nedilko.tech/runs/<id>/outputs      the spec's outputs, after success
GET  https://protein.nedilko.tech/runs/<id>/steps/<step> one step's full output
GET  https://protein.nedilko.tech/runs/<id>/files        artifact names;  .../files/<path> downloads one
POST https://protein.nedilko.tech/runs/<id>/cancel
POST https://protein.nedilko.tech/runs/<id>/approve      body {"step": "<step id>"}
POST https://protein.nedilko.tech/runs/<id>/fork         body {"fork_intent": "...", "args": {"step": {"arg": value}}}
POST https://protein.nedilko.tech/decisions              body {"phase", "choice", "reason", "citations": [{"ref": "run:<id>", "contribution": "..."}]}
GET  https://protein.nedilko.tech/decisions/<id>
POST https://protein.nedilko.tech/runs/<id>/invalidate   body {"reason": "..."}
POST https://protein.nedilko.tech/runs/external         body {"name", "command", "exit_code", "stdout"}  records a finished script
POST https://protein.nedilko.tech/catalog/proposals     body {"name", "summary", "reads", "returns", "fixture", "proved_by"}  proposes that script as a tool. It is not callable yet
POST https://protein.nedilko.tech/catalog/proposals/<name>/accept   a different person accepts it. It joins the catalog as untested, with no cost and no gate
POST https://protein.nedilko.tech/mcp                   one JSON-RPC message. Same eight tools as `python3 -m proteinrouter.flow mcp`.
```

`/validate` runs nothing. `/runs` returns 202 with an id. Reusing an Idempotency-Key returns the same run instead of starting a second one, so retry freely. A run goes `queued`, `running`, then `succeeded`, `failed` or `cancelled` (or `waiting_approval`). Poll every 10 to 30 seconds; folding steps can take minutes.

A recorded script is not a tool by itself. Propose it with the external run that recorded the script bytes, the arguments it reads, the fields it returns, and one concrete fixture. It stays out of the catalog until a different person accepts it. The accepted tool is `script.<slug>`, free, and has no approval or screening gate. It stays untested until a run calls it with the fixture arguments: the runner passes those arguments as one JSON object on stdin and expects one JSON object on stdout. A script cannot give itself a cost, an approval, or a gate.

A decision is stored only when every citation names a run in the ledger and says what that run contributed. A provider quirk also needs `ttl_days`. `invalidate` keeps the run on disk, records who marked it stale, and marks decisions that cite it stale. `/validate` adds warnings for a crop-only check, weak Boltz-2 settings, a skipped residue range, and controls scored differently. Those warnings still leave the spec valid. `POST /panels` is refused unless the controls were scored with the same settings.

**If you cannot send HTTP requests**, give the user two fenced JSON blocks: the spec, then the `inputs` object. Say they can submit with
`curl -H "Authorization: Bearer $FLOW_API_TOKEN" -H 'Content-Type: application/json' -d @body.json https://protein.nedilko.tech/runs` where body.json is `{"spec": ..., "inputs": ...}`.

## Spec format

```json
{
  "spec_version": "0.1",
  "name": "qc-and-fold",
  "inputs": {
    "fasta": {
      "type": "fasta",
      "required": true,
      "description": "binder sequences, FASTA"
    }
  },
  "budget": {
    "usd_max": 0
  },
  "steps": [
    {
      "id": "parse",
      "tool": "local.parse_fasta",
      "args": {
        "text": "${inputs.fasta}"
      }
    },
    {
      "id": "qc",
      "tool": "local.qc",
      "map_over": "${steps.parse.sequences}",
      "args": {
        "sequence": "${item}"
      }
    },
    {
      "id": "fold",
      "tool": "nvidia.boltz2",
      "needs": [
        "qc"
      ],
      "map_over": "${steps.parse.sequences}",
      "concurrency": 2,
      "on_error": "continue",
      "args": {
        "chains": {
          "A": "${item}"
        }
      }
    }
  ],
  "outputs": {
    "ids": "${steps.parse.ids}",
    "ptm": "${steps.fold.items.*.ptm}",
    "plddt": "${steps.fold.items.*.plddt}"
  }
}
```

- `spec_version`: always `"0.1"`. `name`: short label, letters, digits, space, dot, dash, underscore.
- `inputs`: the data the run needs, declared once so the same spec can run again on different data. Types: string, integer, number, boolean, json, list, fasta. Give `required: true` or a `default`. Values are supplied at submit time in the `inputs` object, not inside the spec. Never put keys or tokens in inputs.
- `budget.usd_max`: the most this run may spend, in US dollars (default 1 if left out; use 0 when every tool you use is free). The runner refuses a spec whose estimated cost is over it and stops a run that reaches it. The server also has a per-run ceiling of $5 (`FLOW_MAX_RUN_USD`) that applies to `usd_max` itself: a spec with a larger `usd_max` is rejected at validation, whatever it would actually cost. There is no separate per-tool or per-token spend cap.
- `steps`: a step starts as soon as the steps it depends on are done, and independent steps run in parallel (up to 4 per run, still within each provider's own limits), so put independent arms in one run instead of chaining them with `needs`. Each has a unique `id` (lowercase letters, digits, underscore), a `tool`, and `args`. Order in the list does not matter; dependencies come from the references you use, plus an optional `needs: [ids]` when one step must wait for another without using its data.
- `map_over`: run the step once per item of a list, either a reference like `"${steps.parse.sequences}"` or a literal list (at most 200 items). Inside, `${item}` is the current element and `${index}` its position. The step's result is `items` (one result per element) and `count`. Add `est_items` when the list size is not known up front. `concurrency` (1 to 4) runs items in parallel; use 2 for NVIDIA hosted tools, which are rate limited. `on_error: "continue"` records a failed item and carries on, otherwise the first failure stops the run.
- `capability` instead of `tool`: see Capabilities and routes below. A step has exactly one of `tool` and `capability`; `route` and `lane_args` only go with `capability`.
- `approval: true` pauses the run before that step until someone approves it.
- `outputs`: named results returned at the end.

### References

- `${inputs.name}`, `${steps.<id>.<field>}`, `${item}`, `${item.<field>}`, `${index}`, `${run.id}`.
- An argument that is exactly one reference keeps its type (a list stays a list). A reference inside a longer string becomes text.
- Reference nested values with dots: `${steps.x.records.0.sequence}`. Use `*` to collect a field from every element: `${steps.fold.items.*.ptm}`.
- For a map step, read results through `items`: `${steps.fold.items.*.ptm}`. Reference only fields the tool declares under Returns; validation checks this.
- A reference must name a field: `${steps.fold.iptm}` works (also in `outputs`), the bare `${steps.fold}` is rejected at validation, because a step's result is only reachable through its fields. For a map step use `${steps.fold.items}` or `${steps.fold.count}`.
- A reference to a step makes the current step wait for it automatically.

### Run kinds and arms

Set a top-level `kind` on every run you write. It labels the experiment type so the dashboard can group and filter runs. Pick the closest of these:

- `generation-cycle`: design binders, refold against the full target, screen
- `validation`: score candidates against known binders: filters, calibration, co-fold controls
- `generator-comparison`: two or more design generators run side by side from the same target, hotspots and refold, e.g. RFD4 and RFD3+ProteinMPNN
- `metal-site`: arms with and without a metal or hotspots, to test metal-assisted binding

Use a new slug (lowercase letters, digits, dash, 2 to 40 characters) only if none of them fits; validation then warns that the dashboard will use its generic view.

Put `arm` (a slug such as `rfd4` or `rfd3_mpnn`, lowercase letters, digits, underscore, dash, at most 32 characters) on every step that belongs to one side of a side-by-side comparison. Leave shared steps (crop, MSA, parse) without it. Both fields are display only: they change nothing about execution, order or caching.

## Capabilities and routes (say what to compute; the router picks where)

A step may name a `capability` instead of a `tool` (exactly one of the two). The runner then chooses the provider, fills in the model settings and moves to another provider when one fails. Prefer a capability whenever one fits; use a `tool` only for what no capability covers or when the user insists on one provider.

| Capability | Lanes in order (deadline before failing over) | Common returns |
| --- | --- | --- |
| `msa` | `nvidia.msa_search` (300s) > `sciai.msa_search` (600s) | `a3m`, `a3m_file`, `depth`, `database` |
| `fold_monomer` | `japanfold.fold` (300s) > `nvidia.boltz2` (300s) > `sciai.boltz2` (600s) | `structure_file`, `structure_format`, `ptm`, `iptm`, `plddt`, `confidence`, `n_structures` |
| `fold_complex` | `japanfold.fold` (300s) > `nvidia.boltz2` (300s) > `sciai.boltz2` (600s) | `structure_file`, `structure_format`, `ptm`, `iptm`, `plddt`, `confidence`, `n_structures` |
| `inverse_fold` | `nvidia.proteinmpnn` (180s) > `sciai.proteinmpnn` (900s) | `sequences`, `scores`, `count`, `native` |
| `binder_design` | `h100.bindcraft` (7200s) | `sequences`, `scores`, `count`, `structure_file`, `structure_format`, `binder_chain`, `iptm`, `ptm`, `plddt` |

Arguments (defaults applied by the router, so every lane gets the same settings). Reference only the common returns and `route`; lane-specific extras are not guaranteed.

- `msa`: Multiple sequence alignment (A3M) for one protein sequence. `sequence` (string; required): protein sequence
- `fold_monomer`: Fold ONE protein chain with Boltz-2 (confidence scores and an mmCIF). `sequence` (string; required): one protein sequence; `msa` (string; optional): optional A3M text for the chain (from the `msa` capability); JapanFold builds its own when this is given; `sampling_steps` (integer; default 50; max 200): diffusion steps (JapanFold has no such control and ignores it); `recycling_steps` (integer; default 10; max 10): recycling steps; `diffusion_samples` (integer; default 5; max 5): structures to sample
- `fold_complex`: Fold a complex of up to 8 protein chains with Boltz-2 (no ligands: pin nvidia.boltz2 with lane_args for those). `chains` (json; required): object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}; `msas` (json; optional): optional object of chain id to A3M text; JapanFold builds its own alignment when this is given; `sampling_steps` (integer; default 50; max 200): diffusion steps (JapanFold has no such control and ignores it); `recycling_steps` (integer; default 10; max 10): recycling steps; `diffusion_samples` (integer; default 5; max 5): structures to sample
- `inverse_fold`: ProteinMPNN: design new sequences for an existing backbone. `structure` (structure; required): `pdb:7DJN`, a `structure_file` from an earlier step (mmCIF is converted), or inline PDB text; `chain` (string; optional): keep and redesign only this chain, e.g. A; `residues` (string; optional): keep only this residue range, e.g. 4-60; `num_sequences` (integer; default 8; max 32): sequences to design; `temperature` (number; default 0.1): sampling temperature
- `binder_design`: Design protein binders against a target structure with BindCraft. `target` (structure; required): target structure (`pdb:7DJN`, a structure_file, or inline PDB); `chain` (string; default "A"): target chain; `residues` (string; optional): keep only this residue range, e.g. 4-120; `hotspots` (list; optional): target residues the binder should touch, e.g. ["A56"]; `min_length` (integer; default 65; max 250): shortest binder, residues; `max_length` (integer; default 120; max 250): longest binder, residues; `n_designs` (integer; default 5; max 30): accepted designs to stop after

- `route`: `"fast"` (default: healthy lanes in the order above, skipping any lane this machine has not configured; `FLOW_LANE_ORDER` replaces that order when set) or `"pin:<tool name>"` (exactly that lane, no failover; the name must be one of the capability's lanes and configured here).
- `lane_args`: optional `{"<tool name>": {...}}` extras for one lane (for example `ligands` for `nvidia.boltz2`). They apply only to that lane, so a failover lane runs without them; pin the lane if they matter. No references inside `lane_args`.
- Failover: a retryable failure (HTTP 429, 5xx, timeout, the lane's deadline, connection error, empty output, lane credentials) cancels that attempt and moves to the next lane. A caller's mistake (bad argument, other 4xx) fails the step at once and is not retried elsewhere. If every lane fails, the step fails and lists each lane's error.
- A lane that failed three times in 10 minutes is skipped for 10 minutes (then probed once). If every lane is skipped they are tried anyway.
- Budget: each lane actually started is charged at that tool's cost, so `budget.usd_max` still holds. A lane that does not fit the remaining budget is skipped. Folds try JapanFold first (reliability) and spill to the free lanes when its two job slots are busy.
- Every routed output has `route`: `{capability, lane, attempts: [{lane, status, seconds, error?}], failed_over, settings}`. `settings` are the effective model settings (for Boltz-2: diffusion_samples, recycling_steps, sampling_steps) and may differ by lane: say which lane ran when you report a result. The `msa` lanes search different databases (`settings.database`).
- Not routable yet, still plain tools: RFdiffusion binder design, Tamarind, InXBio and SciAI BindCraft, nanobody design, scoring. `binder_design` is only `h100.bindcraft`. JapanFold cannot take a supplied alignment: it builds its own when `msa` or `msas` is given.

## Tools you can use

A tool marked `(untested, risk: <level>: <reason>)` has never run through the flow engine. The scale is the risk legend under "Tools that do not work" below: read the level before you put such a tool on the critical path.

### `local.wait`
Sleep for a few seconds, logging progress and honouring cancel. Free. Use it to demo or health-check live telemetry and cancel.

Arguments:
  - `seconds` (number; default 5; max 60): how long to wait, 0.1 to 60
  - `message` (string; optional): optional line written to the log when the wait starts

Returns (reference as `${steps.<id>.<field>}`):
  - `waited_s`: seconds actually waited

Cost: free tier, rate limited.

### `local.parse_fasta`
Split FASTA text into records. Use it to turn a pasted FASTA input into a list you can map over.

Arguments:
  - `text` (string; required): FASTA text, one or more records

Returns (reference as `${steps.<id>.<field>}`):
  - `records`: list of {id, sequence}
  - `ids`: list of record ids
  - `sequences`: list of sequences
  - `count`: number of records

Cost: free tier, rate limited.

### `local.qc`
Challenge sequence check: only the 20 standard amino acids and no unpaired cysteine (odd cysteine count fails).

Arguments:
  - `sequence` (string; required): one amino-acid sequence
  - `must_pass` (boolean; default true): fail the step when QC fails (default true); set false to only record the result

Returns (reference as `${steps.<id>.<field>}`):
  - `ok`: boolean
  - `length`: residues
  - `cysteine_count`: number
  - `illegal`: list of bad letters
  - `notes`: list of messages

Cost: free tier, rate limited.
Note: The HSA target itself fails QC (35 cysteines). Only run it on binders, or set must_pass to false.

### `local.select_top`
Keep the best N of a list. Items are numbers, or objects ranked by `key`. Use it to keep the top designs after scoring.

Arguments:
  - `items` (list; required): list of numbers, or of objects such as the output of local.zip_fields or `${steps.fold.items}`
  - `key` (string; optional): field to rank by; required when items are objects
  - `n` (integer; default 1; max 500): how many to keep
  - `order` (string; default "desc"; one of "asc", "desc"): desc keeps the highest, asc the lowest (e.g. ProteinMPNN score)

Returns (reference as `${steps.<id>.<field>}`):
  - `items`: the kept items, best first
  - `indices`: positions of the kept items in the input list
  - `values`: the ranking value of each kept item
  - `sequences`: the `sequence` field of each kept item that has one
  - `count`: how many were kept
  - `skipped`: items with no numeric value (failed items, missing field)

Cost: free tier, rate limited.
Note: Items without a number (a failed map item, a null score) are skipped, not ranked.

### `local.filter`
Keep the items whose number passes a threshold, e.g. ptm >= 0.8. Items are numbers or objects.

Arguments:
  - `items` (list; required): list of numbers, or of objects such as `${steps.fold.items}`
  - `key` (string; optional): field to test; required when items are objects
  - `op` (string; default ">="; one of ">", ">=", "<", "<=", "==", "!="): comparison
  - `threshold` (number; required): value to compare against

Returns (reference as `${steps.<id>.<field>}`):
  - `items`: the items that pass, in input order
  - `indices`: their positions in the input list
  - `values`: the tested value of each
  - `sequences`: the `sequence` field of each passing item that has one
  - `count`: how many passed
  - `dropped`: how many did not pass or had no number

Cost: free tier, rate limited.
Note: An empty result is fine here, but a later map_over or select_top on it will fail.

### `local.zip_fields`
Combine parallel lists (e.g. sequences and scores) into a list of objects so select_top or filter can rank them.

Arguments:
  - `fields` (json; required): object of field name to list, all the same length, e.g. {"sequence": "${steps.d.sequences}", "score": "${steps.d.scores}"}

Returns (reference as `${steps.<id>.<field>}`):
  - `items`: list of objects, one per position
  - `count`: number of items

Cost: free tier, rate limited.
Note: Name the sequence field `sequence` and select_top will also give you a `sequences` list.

### `local.to_fasta`
Turn a list of sequences (and optional ids) into FASTA text and a FASTA artifact.

Arguments:
  - `sequences` (list; required): list of sequences
  - `ids` (list; optional): one id per sequence (default seq_1, seq_2, ...)
  - `prefix` (string; default "seq"): id prefix when ids are not given

Returns (reference as `${steps.<id>.<field>}`):
  - `fasta`: FASTA text
  - `fasta_file`: run-relative path of the FASTA artifact
  - `ids`: ids used
  - `count`: number of sequences

Cost: free tier, rate limited.

### `local.crop_structure`
Crop a structure to a chain and residue ranges and write it as mmCIF (default) or PDB, renumbered from 1 per chain. Use it to shrink a target before japanfold.design_rfd4 (which refuses mmCIF above 1,100,000 characters) or h100.bindcraft, and to get a contig that is valid across unresolved gaps. Free.

Arguments:
  - `structure` (structure; required): source: `pdb:<id>` (any PDB id: downloaded as mmCIF from RCSB, cached in the run; 7DJN, 8OI2 and 8Z8V are bundled and work offline), `file:<run path>` / a `structure_file` value from an earlier step, or inline PDB/mmCIF text
  - `chain` (string; optional): chain to keep, e.g. A (one to four letters or digits); leave out to keep every protein chain
  - `residues` (string; optional): residue ranges to keep in that chain, original numbering, e.g. 192-353 or 10-50,60-90; needs `chain` when the structure has several chains; leave out to keep the whole chain
  - `format` (string; default "mmcif"; one of "mmcif", "pdb"): output format; RFD4 accepts mmCIF only
  - `numbering` (string; default "auth"; one of "auth", "label"): which numbering and chain ids `chain` and `residues` refer to in an mmCIF source: auth_* (default, as in PDB files) or label_*

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the cropped file (cropped.cif or cropped.pdb); pass it, or `file:<path>`, as any structure argument
  - `structure_format`: mmcif or pdb
  - `size_chars`: characters in the written file; compare with the consumer's limit
  - `chains`: chain ids kept
  - `residue_count`: residues kept
  - `atom_count`: atoms kept
  - `chain_summary`: per chain: {chain, residues, atoms, original_first, original_last, written_first, written_last, gap_count, missing_requested (requested numbers that are absent, only when `residues` is set)}
  - `numbering`: chain -> list of {original, written} runs; original is the source numbering, written is the number in the output file
  - `gaps`: unresolved residues between kept residues: list of {chain, after_original, before_original, missing (original numbers), count, after_written, before_written}
  - `contigs`: chain -> contig of the kept residues in WRITTEN numbering with gaps as designed spacers, e.g. {"A": "A1-107, 2, A108-160"}
  - `contig`: the same string, only when exactly one chain was kept
  - `renumbered`: always true: residues are renumbered from 1 per chain
  - `note`: how to read the numbering

Cost: free tier, rate limited.
Note: Only protein ATOM records of the first model are kept (waters, ligands and other HETATM are dropped; first alt-loc only). Use the WRITTEN numbers in RFD4 contigs, hotspots and BindCraft residue ranges for the cropped file. `pdb:<id>` of a bundled structure (7DJN, 8OI2, 8Z8V) is read from data/structures offline; any other id is downloaded from RCSB (https://files.rcsb.org, 20 s timeout, 12 MB cap) and cached read-only in the step folder. Whole entries can exceed the 1,100,000-character RFD4 limit, so crop first.

### `local.diversity`
Challenge diversity rule: flag sequence pairs at or above 70% global identity (panel.py). Up to 60 sequences.

Arguments:
  - `sequences` (list; required): list of sequences, at most 60
  - `ids` (list; optional): one id per sequence
  - `cutoff` (number; default 0.7): identity fraction that counts as redundant

Returns (reference as `${steps.<id>.<field>}`):
  - `ok`: true when no pair reaches the cutoff
  - `cutoff`: cutoff used
  - `max_identity`: highest pairwise identity, 0 to 1
  - `redundant_pairs`: list of {left, right, identity} at or above the cutoff
  - `pairs`: every pair compared, {left, right, identity}, in row order (first id against all later ones, then the second, ...)
  - `unique_indices`: positions to keep if the later member of each redundant pair is dropped
  - `unique_sequences`: the sequences at those positions
  - `count`: sequences compared

Cost: free tier, rate limited.
Note: Does not fail the step when sequences are redundant; read `ok`. `pairs` lists all n(n-1)/2 comparisons (at most 1,770 for 60 sequences, about 150 KB of JSON), far under the per-step data cap.

### `local.aggregation`
Aggregation-propensity PREDICTOR, free and local (pure Python, no GPU, no network). Not a measured aggregation or solubility result. From a sequence (or a chain of a structure) it runs the AGGRESCAN sequence method (Conchillo-Sole 2007: per-residue a3v scale of de Groot 2005, window-averaged a4v profile, hot spots = >=5 consecutive residues above HST -0.02 without proline). From a structure (method a3d, the default for a structure) it runs Aggrescan3D (Zambrano 2015: scale x exposure x neighbours within 10 A) with a pure-Python Shrake-Rupley relative SASA; no FoldX minimisation first. Returns per-residue scores, headline total/mean/max, hot spots or the worst regions, and a summary. Use it to rank or filter designs; higher score = more aggregation-prone. Free.

Arguments:
  - `sequence` (string; optional): one amino-acid sequence (20 standard letters, 5 to 5000 residues); use `sequences` for a batch or `structure` for a model
  - `sequences` (list; optional): list of sequences scored in one call (at most 500); gives `results`, one entry per sequence, and `mean_scores`
  - `structure` (structure; optional): source: `file:<run path>` / a `structure_file` value from an earlier step, `pdb:<id>` of a bundled structure, or inline PDB/mmCIF text; ATOM records of the first model only (ligands, waters, hydrogens ignored)
  - `chain` (string; optional): chain to score (needed when the structure has several chains, unless in_complex is true)
  - `method` (string; optional; one of "aggrescan1d", "a3d"): aggrescan1d (sequence profile; default for a sequence) or a3d (structure-based; default for a structure)
  - `in_complex` (boolean; default false): a3d only: compute exposure and neighbours with every chain present, so interface residues count as buried; default false scores the chain alone, as a free protein
  - `radius` (integer; default 10; one of 5, 10): a3d only: sphere radius in Angstrom (10 is the Aggrescan3D default, 5 isolates individual residues)
  - `window` (integer; optional; one of 5, 7, 9, 11): aggrescan1d only: sliding window 5, 7, 9 or 11; default by length (<=75: 5, <=175: 7, <=300: 9, else 11)
  - `ids` (list; optional): with `sequences`: one id per sequence, echoed as `id` in each result
  - `per_residue` (boolean; default true): include the per-residue arrays (a3v/a4v or rsa/scores); false keeps only the summaries

Returns (reference as `${steps.<id>.<field>}`):
  - `method`: aggrescan1d or a3d
  - `n_residues`: residues scored
  - `sequence`: the sequence scored (for a structure, the residues with a CA atom in the chain)
  - `total_score`: aggrescan1d: sum of a4v over the sequence (a4vSS); a3d: sum of the A3D scores
  - `mean_score`: total_score / residues (use this to compare designs of different length; higher = more aggregation-prone)
  - `max_score`: highest per-residue a4v (aggrescan1d) or A3D score
  - `n_hot_spots`: aggrescan1d: number of hot spots (>=5 consecutive residues with a4v above HST, no proline)
  - `hot_spots`: aggrescan1d: list of {start, end, length, sequence, mean_a4v, peak_a4v, peak_position, area}, positions 1-based
  - `worst_regions`: aggrescan1d: up to 5 hot spots by area; a3d: up to 5 runs of consecutive residues with score > 0 by summed score, as {start, end, length, sequence, sum_score, max_score} with residue ids like A:12
  - `worst_residues`: a3d: up to 10 highest-scoring residues {id, aa, score, rsa}
  - `a3v`: aggrescan1d, per residue: intrinsic scale value
  - `a4v`: aggrescan1d, per residue: window-averaged profile
  - `residue_ids`: per-residue ids (chain:number) for a structure input
  - `rsa`: a3d, per residue: relative accessible surface in percent
  - `residue_scores`: a3d, per residue: A3D score
  - `summary`: aggrescan1d: a4vSS, Na4vSS (per 100 residues), a3vSA, mean/max a4v, nHS, NnHS, THSA, hot_spot_residues, hst, window; a3d: total, mean, max, min, counts, radius
  - `results`: with `sequences`: one result per sequence in the same shape; `count`, `mean_scores` and `n_hot_spots` are parallel lists

Cost: free tier, rate limited.
Note: A propensity PREDICTOR from published scales, never a measurement. No reference output (web server or Aggrescan3D run) was available to compare against, so absolute numbers are unverified; compare designs against each other, not against thresholds. aggrescan1d: the a3v values come from the psico reimplementation (16 of 20 cross-checked against the Aggrescan3D matrix); HST -0.02 is the web server's value. a3d: SASA is a Shrake-Rupley approximation of the authors' Lee-Richards (a few RSA points off near the 10 % cut-off) and no FoldX repair is applied; a structure with more than 12,000 protein atoms in scope is refused. Non-standard residues are skipped. A chain of a complex is scored as a free protein unless in_complex is true. Checked on synthetic sequences and backbone models against the published a3v scale and hot-spot rule.

### `local.ipsae`
ipSAE interface score (Dunbrack) of a binder/target complex from the predictor's PAE matrix and structure: ipsae in both directions and their max, d0chn/d0dom variants, PAE-based ipTM, interface residue counts, pDockQ, pDockQ2 and LIS. Free, CPU only. A confidence score, not measured binding.

Arguments:
  - `structure` (structure; required): the predicted complex: `file:<run path>` / a `structure_file` value from the fold step (mmCIF or PDB), or inline text
  - `pae` (string; required): the PAE matrix of the SAME prediction: `file:<run path>` of the .npz (JapanFold `<name>_pae.npz`, Boltz-2 `pae_*.npz`; key `pae`, N x N, Angstrom) or of a JSON file with `pae` / `predicted_aligned_error` (AlphaFold 3, ColabFold, AFDB), or the JSON text itself
  - `binder_chain` (string; default "B"): chain id of the binder
  - `target_chain` (string; default "A"): chain id of the target
  - `pae_cutoff` (number; default 10): PAE cutoff in Angstrom; only residue pairs below it count (reference default 10)
  - `dist_cutoff` (number; default 15): distance cutoff in Angstrom for the `*_within_dist` interface counts only (reference default 15)

Returns (reference as `${steps.<id>.<field>}`):
  - `ipsae`: max over both directions of the reference's headline ipSAE (d0res variant), 0 to 1, higher is better
  - `ipsae_binder_to_target`: binder residues aligned, target scored
  - `ipsae_target_to_binder`: target residues aligned, binder scored
  - `ipsae_min`: the smaller of the two directions (not in the reference; the conservative reading)
  - `ipsae_best_direction`: which direction gave `ipsae`
  - `ipsae_d0chn`: d0 from chain 1 + chain 2 residue count; also _binder_to_target and _target_to_binder
  - `ipsae_d0dom`: d0 from the interface residue count; also _binder_to_target and _target_to_binder
  - `iptm_d0chn`: ipTM from PAE with no cutoff and d0chn; also _binder_to_target and _target_to_binder
  - `d0`: n0chn, d0chn and, per direction, n0dom, d0dom, n0res, d0res (the residue counts and d0 values used)
  - `interface_residues`: per direction: residues with at least one PAE-passing partner on each side, and the same also within dist_cutoff of CB
  - `peak_residue`: per direction: the aligned residue that gave the d0res maximum (null when the score is 0)
  - `pdockq`: pDockQ (8 A contacts and pLDDT), null if the structure's B-factors are not pLDDT
  - `pdockq2`: max of the two pDockQ2 directions; also pdockq2_binder_to_target and pdockq2_target_to_binder
  - `lis`: Local Interaction Score, mean of the two directions; also lis_binder_to_target and lis_target_to_binder
  - `plddt_source`: where pDockQ's pLDDT came from
  - `binder_chain`: chain used as binder
  - `target_chain`: chain used as target
  - `binder_residues`: protein residues in the binder chain
  - `target_residues`: protein residues in the target chain
  - `pae_tokens`: rows of the PAE matrix given
  - `pae_format`: npz or json
  - `pae_cutoff`: cutoff used
  - `dist_cutoff`: cutoff used
  - `variant`: which reference variant `ipsae` is
  - `metric_note`: ipSAE is predicted confidence, not measured binding

Cost: free tier, rate limited.
Note: A predicted-confidence metric, not measured binding: it scores how sure the structure predictor is about the relative placement of the two chains. Port of DunbrackLab/IPSAE ipsae.py v4 (Dunbrack 2025, bioRxiv 10.1101/2025.02.10.637595), pure Python, no GPU, no network. ipsae(1->2) is the largest, over aligned residues i of chain 1, of the mean of 1/(1+(PAE[i][j]/d0)^2) over the residues j of chain 2 with PAE[i][j] < pae_cutoff (strict); d0 = 1.24 (L-15)^(1/3) - 1.8 with a minimum of 1.0, where L (the reference's three variants) is the chain-pair size (d0chn), the number of interface residues of both chains (d0dom), or, per aligned residue, the number of chain-2 residues under the cutoff (d0res, the reference's headline ipSAE). PAE is read as the reference reads it: row i = residue j's error when aligned on i, so the binder->target value uses the binder rows. The reference exposes the three variants side by side rather than as a choice, so this tool does the same; the PAE cutoff (10) and distance cutoff (15 A, used only for the `*_within_dist` interface counts) are its two command-line numbers. pDockQ, pDockQ2 and LIS follow the reference formulas; the reference reads pLDDT from the model's confidence file, this tool from the B-factor column of the structure (the same numbers for AF2/AF3 files; for Boltz the reference multiplies by 100 when the maximum is <= 1, so does this tool), and returns null for pdockq/pdockq2 when the column does not look like pLDDT. `ipsae_min` (smaller of the two directions) is NOT in the reference; it is added because panel rules quote an ipSAE_min. Where this differs from the reference: protein chains only (a nucleic-acid chain is refused), first model and first alt-loc only, a residue without CB uses its CA for distances, and the ipTM from the predictor's own summary file is not an input (the `iptm_d0chn` here is the reference's PAE-based ipTM, no cutoff). The PAE and the structure must come from the same prediction. A PAE with ligand-atom rows is cut to the residues the way the reference does (one token per CA; ligand atoms dropped). japanfold.fold with `write_pae: true` (boltz2) returns `pae_file`, which this tool reads as `file:<pae_file>`. The handler is checked on synthetic PAE matrices that follow the Dunbrack formula; a live provider file has not been the fixture.

### `local.ramachandran`
Backbone Ramachandran check from N, CA and C. Each scored residue is favored, allowed, or an outlier. Free, and not a MolProbity contour.

Arguments:
  - `structure` (structure; required): PDB or mmCIF: `file:<run path>`, a structure_file from an earlier step, or inline text
  - `chain` (string; optional): score only this chain; omit to score every protein chain
  - `per_residue` (boolean; default true): include phi, psi and class for each scored residue

Returns (reference as `${steps.<id>.<field>}`):
  - `chains`: chain ids scored
  - `n_residues`: protein residues with a CA
  - `n_scored`: residues with both phi and psi
  - `n_favored`: residues in a favored box
  - `n_allowed`: residues in the wider allowed box
  - `n_outlier`: residues outside both boxes
  - `outlier_fraction`: n_outlier / n_scored
  - `residues`: per residue: {id, aa, phi, psi, class}; omitted when per_residue is false
  - `note`: what the boxes are and are not

Cost: free tier, rate limited.
Note: Phi is C(previous)-N-CA-C and psi is N-CA-C-N(next). A residue without both angles is not scored. The boxes are a simple favored/allowed split, wider for glycine and narrower in phi for proline. They are not MolProbity.

### `local.identity`
Smith–Waterman local alignment of two protein sequences. Reports the aligned identity, not a global identity. Free.

Arguments:
  - `query` (string; required): one amino-acid sequence, 1 to 2000 residues
  - `target` (string; required): the sequence to align it against, 1 to 2000 residues

Returns (reference as `${steps.<id>.<field>}`):
  - `identity`: matches / alignment columns, 0 to 1
  - `matches`: identical columns
  - `alignment_length`: columns in the local alignment, including gaps
  - `score`: Smith–Waterman score (match +2, mismatch -1, gap -2)
  - `query_start`: first query residue in the alignment, 1-based
  - `query_end`: last query residue in the alignment, 1-based
  - `target_start`: first target residue in the alignment, 1-based
  - `target_end`: last target residue in the alignment, 1-based
  - `query_aligned`: query side of the alignment, gaps as -
  - `target_aligned`: target side of the alignment, gaps as -
  - `query_length`: query residues
  - `target_length`: target residues
  - `note`: local alignment, not global

Cost: free tier, rate limited.
Note: Local alignment only. A shared motif scores high even when the rest of the two sequences disagree. Identity counts a gap column, so a gappy alignment is lower than the same matches over a gap-free span.

### `local.self_consistency`
Design-vs-prediction self-consistency: superpose a refolded (predicted) complex on the designed complex using the target chain, then report the binder RMSD without refitting, the whole-complex RMSD after a global fit, and per-residue binder deviations. Pure local geometry (Kabsch superposition, sequence alignment when numbering differs). Free.

Arguments:
  - `design` (structure; required): the designed model: `file:<run path>` / a `structure_file` value from the design step, or inline PDB/mmCIF text
  - `prediction` (structure; required): the predicted model (refold of the designed sequence): `file:<run path>` / `structure_file`, or inline PDB/mmCIF text
  - `chains` (json; optional): optional chain mapping, default {"binder": "B", "target": "A"} in both files. Each value is one chain id (same in both) or [design id, prediction id], e.g. {"binder": ["B", "L"], "target": ["A", "H"]}
  - `align_on` (string; default "target"; one of "target", "binder", "complex"): which atoms the prediction is superposed on before the binder is measured: the target chain (default, the standard protocol), the binder, or the whole complex
  - `atoms` (string; default "CA"; one of "CA", "backbone"): atoms compared: CA (default) or the backbone N, CA, C, O
  - `min_matched_fraction` (number; default 0.5): fail if fewer than this fraction of a design chain's residues match the prediction (default 0.5)
  - `min_identity` (number; default 0.5): fail if the matched residues of a chain are less identical than this fraction (default 0.5): guards against wrong chain ids

Returns (reference as `${steps.<id>.<field>}`):
  - `binder_rmsd`: the key number: binder RMSD in angstrom after superposing on `aligned_on` (default target), without refitting the binder
  - `aligned_rmsd`: RMSD of the atoms used for the superposition, after the fit
  - `target_rmsd`: target RMSD under the same transform (useful when align_on is binder)
  - `complex_rmsd`: RMSD over all matched target and binder atoms after their own global best fit
  - `binder_fit_rmsd`: binder RMSD after refitting the binder alone (fold agreement ignoring where the binder sits)
  - `max_binder_deviation`: largest per-residue binder deviation
  - `binder_residues`: per binder residue: {design_number, prediction_number, design_residue, prediction_residue, deviation} (deviation in angstrom, RMS over the atoms compared)
  - `matched`: {target, binder}: residue pairs used
  - `atom_counts`: {aligned, binder, complex}: atoms entering each RMSD
  - `dropped_missing_atoms`: {target, binder}: matched residues left out because an atom was missing in either file
  - `alignment`: per role: {method, design_length, prediction_length, aligned, identity}; method says whether residues were paired by order (identical sequences) or by global alignment
  - `chains`: chain ids used per role in each file
  - `aligned_on`: align_on used
  - `atoms`: atoms compared
  - `rotation`: 3x3 rotation that moves the prediction onto the design (align_on fit)
  - `translation`: translation that goes with it
  - `note`: how to read the numbers

Cost: free tier, rate limited.
Note: Compares two models; it does not measure binding. The first model of each file, protein ATOM records and the first alt-loc are used; mmCIF chains and numbers follow auth_*. Residues are paired by order when the two chains have identical sequences, otherwise by a global alignment (match +2, mismatch -1, gap -2); the step fails when too few residues match or the matched residues are not similar enough. Typical use: refold the designed sequence with a predictor, then pass the design step's structure_file and the refold's model here.

### `local.calibrate`
Calibrate a confidence score before trusting a threshold: place candidate scores within the scores of the SAME scorer on known binders (or known non-binders), report rank, percentile and a robust z-score, and the control pass rate (the share of known binders that pass the threshold). If known binders mostly fail the threshold, candidate pass/fail is withheld. It calibrates a score; it does not prove binding. Free.

Arguments:
  - `references` (list; required): scores of the same scorer on known binders or known non-binders: a list of {name, value} (a map step over the reference set gives this)
  - `candidates` (list; optional): the scores to place: a list of {name, value}
  - `higher_is_better` (boolean; required): true if a higher score is better (e.g. ipTM), false if lower is better (e.g. interface PAE); no default, you must say
  - `threshold` (number; optional): the literature cut-off in use; needed for the control pass rate and pass/fail
  - `references_are` (string; default "binders"; one of "binders", "nonbinders"): what the reference set is: known binders (default) or known non-binders

Returns (reference as `${steps.<id>.<field>}`):
  - `control_pass_rate`: fraction of the references that pass the threshold (null without a threshold); for binders this should be high
  - `calibrated`: true when the control supports using the threshold (at least half of known binders pass, or at most half of known non-binders), false when it does not, null without a threshold
  - `candidates`: per candidate: {name, value, rank (1 = better than every reference), of, percentile (0-100, ties count half, oriented so high = better), robust_z (positive = better; median/MAD, or mean/std when MAD is 0), z_method, inside_reference_range, position, raw_passes_threshold, passes_threshold (null when not calibrated)}
  - `reference_summary`: {n, min, q25, median, q75, max, mean, std, mad}
  - `verdict`: plain-language findings, including warnings
  - `skipped`: entries with an `_error` (failed map items), not scored
  - `references_are`: binders or nonbinders
  - `note`: what this does and does not show

Cost: free tier, rate limited.
Note: Calibrates a score; it does not prove binding. Use it as a control: score known binders with the same scorer, then pass them as `references`. If known binders fail the literature threshold, that threshold is meaningless for this target and candidate pass/fail must not be used. Fewer than 5 references give a weak calibration.

### `nvidia.msa_search`
ColabFold MSA search on the hosted NVIDIA endpoint. Returns an A3M alignment. Slow on long chains.

Arguments:
  - `sequence` (string; required): protein sequence
  - `database` (string; default "Uniref30_2302"; one of "Uniref30_2302", "colabfold_envdb_202108"): alignment database

Returns (reference as `${steps.<id>.<field>}`):
  - `a3m`: alignment text
  - `a3m_file`: run-relative path of the A3M artifact
  - `depth`: number of sequences
  - `database`: database used

Cost: free tier, rate limited.

### `nvidia.proteinmpnn`
ProteinMPNN: design new sequences for an existing backbone. Takes a PDB, returns designed sequences.

Arguments:
  - `structure` (structure; required): `pdb:7DJN` (also 8Z8V, 8OI2; any other PDB id: `local.crop_structure` (free) fetches ANY id from RCSB and its `structure_file` is passed on as `file:<path>`), a `structure_file` from an earlier step (mmCIF is converted automatically), or inline PDB text
  - `chain` (string; optional): keep only this chain, e.g. A
  - `residues` (string; optional): keep only this residue range, e.g. 4-60
  - `num_sequences` (integer; default 8; max 32): sequences to design
  - `temperature` (number; default 0.1): sampling temperature
  - `soluble` (boolean; default false): use the soluble-protein model

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: list of designed sequences
  - `scores`: list of ProteinMPNN scores (lower is better)
  - `count`: number designed
  - `native`: native sequence of the input

Cost: free tier, rate limited.
Note: Pick a chain or residue range for big structures; the whole of 7DJN is 585 residues. Prefer nvidia.proteinmpnn when soluble design matters: it has the `soluble` switch (set `soluble: true`) and sciai.proteinmpnn does not.

### `nvidia.boltz2`
Boltz-2 complex structure prediction (hosted). Returns confidence scores and saves the model as an mmCIF artifact.

Arguments:
  - `chains` (json; required): object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}
  - `msas` (json; optional): optional object of chain id to A3M text (from nvidia.msa_search)
  - `ligands` (list; optional): optional ligands placed in the complex, at most 20: [{"ccd": "ZN"}] for a Zn ion or another CCD code, or [{"smiles": "CC(=O)O"}]; optional "id" (default L1, L2, ...)
  - `sampling_steps` (integer; default 50; max 200): diffusion steps
  - `recycling_steps` (integer; default 10; max 10): recycling steps
  - `diffusion_samples` (integer; default 5; max 5): structures to sample

Returns (reference as `${steps.<id>.<field>}`):
  - `ptm`: predicted TM score, 0 to 1
  - `iptm`: interface pTM, 0 to 1 (0 for a single chain)
  - `plddt`: complex pLDDT, 0 to 1
  - `confidence`: overall confidence score, 0 to 1
  - `n_structures`: structures returned
  - `structure_file`: run-relative path of the first model (mmCIF); pass it to any `structure` argument
  - `structure_files`: run-relative paths of every sampled model
  - `structure_format`: "mmcif"

Cost: free tier, rate limited.
Note: Confidence scores are not measured affinity. Passing the run is not a scientific result. The defaults are diffusion_samples 5 and recycling_steps 10 (about 3x the runtime of diffusion_samples 1 and recycling_steps 3, still fractions of a cent). For a quick check set diffusion_samples 1 and recycling_steps 3, but do not act on a result from those: they are fast and weak. In one test an approved albumin binder scored ipTM 0.25 at diffusion_samples 1 and recycling_steps 3 and 0.63 at 5 and 10. Never validate a binder only against a cropped target: one binder scored ipTM 0.70 against a 62-residue crop and 0.32 against the full protein, because it had bound a surface that is buried in the real protein. Also check where it bound (contacts with the intended site), not just the confidence number.

### `nvidia.rfdiffusion_binder`
RFdiffusion v1 binder backbones against a target (hosted). Returns the complex as a PDB: a backbone-only binder (no sequence) plus the target. Follow with nvidia.proteinmpnn on the binder chain to get sequences.

Arguments:
  - `target` (structure; required): target structure, e.g. `pdb:7DJN` (bundled: 7DJN, 8Z8V, 8OI2), or a `structure_file` from an earlier step; for any other PDB id `local.crop_structure` (free) fetches it from RCSB and its `structure_file` is passed on as `file:<path>`
  - `chain` (string; optional): keep only this target chain, e.g. A
  - `contigs` (string; required): contig string, e.g. 'A25-300/0 60-100' (target residues, `/0`, binder length range)
  - `hotspots` (list; optional): optional hotspot residues like ["A56", "A59"]; leave out to let the model choose the interface
  - `diffusion_steps` (integer; default 50; max 200): diffusion steps

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the PDB with the designed binder backbone and the target
  - `structure_format`: "pdb"
  - `binder_chain`: chain id of the designed binder (all-glycine backbone), null if it could not be told apart
  - `binder_length`: residues in the binder
  - `target_chain`: chain id of the target in the output (residues renumbered)
  - `chains`: object of chain id to residue count
  - `elapsed_ms`: model time reported by the service

Cost: free tier, rate limited.
Note: The output has no designed sequence; pass `structure_file` and `chain` = binder_chain to nvidia.proteinmpnn.

### `sciai.esm2`
ESM2-650M pseudo-log-likelihood of each sequence (Nebius). Higher (closer to 0) means the language model finds the sequence more natural; compare sequences of similar length or use mean_scores.

Arguments:
  - `sequences` (list; required): list of amino-acid sequences to score, in order
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: the sequences scored, cleaned, in input order
  - `scores`: summed pseudo-log-likelihood per sequence, natural log, higher is better
  - `mean_scores`: scores divided by length, higher is better
  - `lengths`: residues scored per sequence
  - `count`: number of sequences
  - `scores_file`: run-relative path of scores.csv
  - `job_id`: provider operation id
  - `provider_state`: last state the provider reported

Cost: free tier, rate limited.
Note: Scores are model likelihoods, not stability or binding. About 2 minutes for the first call, quicker when warm.

### `sciai.chai1`
Chai-1 complex structure prediction (Nebius), no MSA. Saves each sampled model as an mmCIF artifact.

Arguments:
  - `chains` (json; required): object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}
  - `num_samples` (integer; default 1; max 5): diffusion samples; models are ranked by Chai-1's aggregate score
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the best model (model_0.cif or model_0.pdb); pass it to any structure argument
  - `structure_files`: run-relative paths of every saved model, best first
  - `structure_format`: mmcif or pdb
  - `job_id`: provider operation id
  - `provider_state`: last state the provider reported
  - `ptm`: predicted TM score of the best model, 0 to 1
  - `iptm`: interface pTM, 0 to 1; null for a single chain
  - `plddt`: mean pLDDT, 0 to 1 (null when more than one sample was requested)
  - `aggregate_score`: Chai-1 ranking score, 0 to 1
  - `n_structures`: models returned, best first

Cost: free tier, rate limited.
Note: Runs without an MSA. Confidence scores are not measured affinity.

### `sciai.nanobodybuilder2`
NanoBodyBuilder2: VHH structure from sequence (Nebius). Four-model ensemble with OpenMM refinement; PDB output.

Arguments:
  - `sequence` (string; required): VHH amino-acid sequence (one domain, about 120 residues)
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the best model (model_0.cif or model_0.pdb); pass it to any structure argument
  - `structure_files`: run-relative paths of every saved model, best first
  - `structure_format`: mmcif or pdb
  - `job_id`: provider operation id
  - `provider_state`: last state the provider reported
  - `ptm`: always null (the model does not report it)
  - `iptm`: always null
  - `plddt`: always null; see uncertainty_angstrom
  - `uncertainty_angstrom`: mean CA ensemble coordinate spread in angstrom (lower is more certain), from the B-factor column
  - `modelled_sequence`: the VHH domain actually modelled (flanking residues may be trimmed)
  - `residues`: residues in the model

Cost: free tier, rate limited.
Note: One VHH per call; use map_over for a list.

### `sciai.protenix`
Protenix v2 complex structure prediction (Nebius), no-MSA lane only.

Arguments:
  - `chains` (json; required): object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}
  - `sample_count` (integer; default 1; max 5): structures to sample, ranked by Protenix ranking score
  - `seed` (integer; default 101): model seed
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the best model (model_0.cif or model_0.pdb); pass it to any structure argument
  - `structure_files`: run-relative paths of every saved model, best first
  - `structure_format`: mmcif or pdb
  - `job_id`: provider operation id
  - `provider_state`: last state the provider reported
  - `ptm`: predicted TM score, 0 to 1
  - `iptm`: interface pTM, 0 to 1; null for a single chain
  - `plddt`: complex pLDDT, 0 to 1
  - `ranking_score`: Protenix ranking score, 0 to 1
  - `n_structures`: models returned, best first

Cost: free tier, rate limited.
Note: First job after idle took 15 minutes (cold start); later ones are quicker. Ubiquitin scores a low pTM without an MSA (0.64); judge relative to other runs.

### `sciai.esmfold2`  *(untested, risk: high: the ESMFold2 and ESMFold2-Fast jobs sat QUEUED for a GPU for 25 minutes up to the 2 hour deadline on 27 Nov and never started; output parsing is a guess.)*
ESMFold2 single-chain structure prediction (Nebius). Set fast=true for ESMFold2-Fast.

Arguments:
  - `chains` (json; optional): one chain as {"A": "SEQ"}; or give `sequence` instead
  - `sequence` (string; optional): amino-acid sequence (alternative to chains)
  - `fast` (boolean; default false): use the ESMFold2-Fast trunk
  - `seed` (integer; optional): optional seed
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the best model (model_0.cif or model_0.pdb); pass it to any structure argument
  - `structure_files`: run-relative paths of every saved model, best first
  - `structure_format`: mmcif or pdb
  - `job_id`: provider operation id
  - `provider_state`: last state the provider reported
  - `ptm`: pTM, 0 to 1, or null if the model did not report it
  - `iptm`: always null (single chain)
  - `plddt`: mean pLDDT, 0 to 1, or null
  - `model`: esmfold2 or esmfold2-fast

Cost: free tier, rate limited.
Note: Never ran on our account: the ESMFold2 and ESMFold2-Fast jobs sat QUEUED for a GPU (no stage ever started) for 25 minutes on a fresh job and until the 2 hour deadline on the first smoke jobs. Output parsing is written against a guessed shape. Retry when the provider has capacity.

### `sciai.openfold3`
OpenFold3 Preview2 complex prediction (Nebius native endpoint, one sample, fixed seed 42). Optional MSAs.

Arguments:
  - `chains` (json; required): object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}
  - `msas` (json; optional): optional object of chain id to A3M text (from sciai.msa_search or nvidia.msa_search)
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the best model (model_0.cif or model_0.pdb); pass it to any structure argument
  - `structure_files`: run-relative paths of every saved model, best first
  - `structure_format`: mmcif or pdb
  - `job_id`: provider operation id
  - `provider_state`: last state the provider reported
  - `ptm`: predicted TM score, 0 to 1
  - `iptm`: interface pTM, 0 to 1; null for a single chain
  - `plddt`: complex pLDDT, 0 to 1
  - `confidence`: overall confidence score, 0 to 1
  - `n_structures`: models returned (1)

Cost: free tier, rate limited.
Note: Native endpoint takes about 25 s warm. Protein chains only.

### `sciai.boltz2`
Boltz-2 complex structure prediction (Nebius native endpoint). Same inputs and output fields as nvidia.boltz2, so the two are interchangeable.

Arguments:
  - `chains` (json; required): object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}
  - `msas` (json; optional): optional object of chain id to A3M text (from sciai.msa_search or nvidia.msa_search)
  - `sampling_steps` (integer; default 50; max 200): diffusion steps
  - `recycling_steps` (integer; default 10; max 10): recycling steps (10 matches nvidia.boltz2; 3 is fast but weak)
  - `diffusion_samples` (integer; default 5; max 5): structures to sample (5 matches nvidia.boltz2; 1 is fast but weak)
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the best model (model_0.cif or model_0.pdb); pass it to any structure argument
  - `structure_files`: run-relative paths of every saved model, best first
  - `structure_format`: mmcif or pdb
  - `job_id`: provider operation id
  - `provider_state`: last state the provider reported
  - `ptm`: predicted TM score, 0 to 1
  - `iptm`: interface pTM, 0 to 1; null for a single chain or when the endpoint omits it
  - `plddt`: mean CA pLDDT, 0 to 1, read from the model's B-factor column
  - `confidence`: overall confidence score, 0 to 1
  - `n_structures`: structures returned

Cost: free tier, rate limited.
Note: Defaults are diffusion_samples 5 and recycling_steps 10, the same as nvidia.boltz2, so a router can switch between them without weaker science; 1 and 3 are fast but weak (a known albumin binder scored ipTM 0.25 vs 0.63). Protein only, no ligands or affinity. Without msas a one-row alignment (no MSA) is sent; pass sciai.msa_search output for real alignments.

### `sciai.msa_search`
MMseqs2 search against the pinned PDB70 database (Nebius native endpoint). Returns an A3M alignment, like nvidia.msa_search.

Arguments:
  - `sequence` (string; required): protein sequence (6 to 4096 residues)
  - `max_sequences` (integer; default 500; max 5000): maximum alignment rows
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `a3m`: alignment text
  - `a3m_file`: run-relative path of the A3M artifact
  - `depth`: number of sequences
  - `database`: database used (pdb70_220313)
  - `job_id`: provider operation id
  - `provider_state`: last provider state

Cost: free tier, rate limited.
Note: PDB70 only, so depth is small for novel sequences; nvidia.msa_search has UniRef30.

### `sciai.alphafold3`  *(untested, risk: high: the smoke job was still QUEUED for a GPU after 2 hours on 27 Nov and it runs a slow CPU data pipeline first; output parsing is a guess.)*
AlphaFold 3 structure prediction (Nebius). Runs a CPU data pipeline first; slow.

Arguments:
  - `chains` (json; required): object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}
  - `seed` (integer; default 1): model seed
  - `timeout_minutes` (integer; optional; max 360): give up (and cancel the job) after this many minutes; cold starts take 10 or more

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the best model (model_0.cif or model_0.pdb); pass it to any structure argument
  - `structure_files`: run-relative paths of every saved model, best first
  - `structure_format`: mmcif or pdb
  - `job_id`: provider operation id
  - `provider_state`: last state the provider reported
  - `ptm`: pTM, 0 to 1, or null if not found in the output
  - `iptm`: interface pTM, 0 to 1; null for a single chain
  - `plddt`: mean pLDDT, 0 to 1, or null

Cost: free tier, rate limited.
Note: Never seen to finish on our account: the smoke job was still QUEUED for a GPU after 2 hours. Output parsing is written against a guessed shape. Use sciai.openfold3 or sciai.chai1 meanwhile.

### `sciai.proteinmpnn`
ProteinMPNN on Nebius (native endpoint): design sequences for an existing backbone. Same inputs and outputs as nvidia.proteinmpnn, so either can be used in a spec.

Arguments:
  - `structure` (structure; required): `pdb:7DJN` (also 8Z8V, 8OI2; any other PDB id: run `local.crop_structure` first, it fetches ANY id from RCSB for free and its `structure_file` is passed on as `file:<path>`), `file:<path inside this run>`, or inline PDB/mmCIF text; mmCIF (for example a Boltz-2 model) is converted
  - `chain` (string; optional): keep and redesign only this chain, e.g. A
  - `residues` (string; optional): keep only this residue range, e.g. 4-60
  - `num_sequences` (integer; default 8; max 32): sequences to design
  - `temperature` (number; default 0.1): sampling temperature, 0.01 to 1
  - `seed` (integer; default 1): random seed

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: list of designed sequences
  - `scores`: list of ProteinMPNN scores aligned with sequences (lower is better)
  - `seq_recovery`: list aligned with sequences: fraction of the native sequence kept, 0 to 1
  - `count`: number designed
  - `native`: native sequence of the input
  - `job_id`: Nebius operation id
  - `provider_state`: last operation state reported

Cost: free tier, rate limited.
Note: Pick a chain or residue range for big structures. No `soluble` switch on this route. Prefer nvidia.proteinmpnn when soluble design matters (it has the `soluble` switch; set `soluble: true`).

### `sciai.antifold`
AntiFold: inverse folding for antibodies and nanobodies. Redesigns the CDRs of a VHH (or Fv) given its structure, optionally with the antigen as context.

Arguments:
  - `structure` (structure; required): complex structure (`pdb:7DJN` (also 8Z8V, 8OI2; any other PDB id: run `local.crop_structure` first, it fetches ANY id from RCSB for free and its `structure_file` is passed on as `file:<path>`), `file:<path inside this run>`, or inline PDB/mmCIF text) holding the antibody/VHH and, if given, its antigen
  - `nanobody_chain` (string; optional): chain id of the VHH to redesign, e.g. B (use this OR heavy_chain)
  - `heavy_chain` (string; optional): chain id of an antibody heavy chain to redesign
  - `light_chain` (string; optional): chain id of the paired light chain
  - `antigen_chain` (string; optional): chain id of the antigen, used as context
  - `regions` (string; default "CDR1 CDR2 CDR3"): regions to redesign, space separated
  - `num_sequences` (integer; default 8; max 32): sequences to sample
  - `temperature` (number; default 0.2): sampling temperature
  - `seed` (integer; default 42): random seed

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: list of designed full-chain sequences (redesigned regions only differ from the input)
  - `scores`: list aligned with sequences: model `score` over the redesigned regions; lower is better (a mean negative log-likelihood, so native-like sequences score high; inferred from the output, not documented)
  - `global_scores`: list aligned with sequences: `global_score` over the whole chain, same direction as scores
  - `seq_recovery`: list aligned with sequences: fraction of residues equal to the input, 0 to 1
  - `mutations`: list aligned with sequences: list of changes like H:S36N
  - `count`: number designed
  - `native`: input chain sequence
  - `log_probs_file`: run-relative CSV of per-residue log-probabilities
  - `job_id`: Nebius operation id
  - `provider_state`: last operation state reported

Cost: free tier, rate limited.
Note: Run live on a VHH (nanobody_chain) in about 2 minutes. The heavy_chain/light_chain (Fv) mode is wired but not yet run. Uses the antibody-specific AntiFold weights; good for CDR variants of a known binder, not for de novo binder design.

### `sciai.esm_if1`
ESM-IF1 inverse folding (via the AntiFold harness): redesigns chains of a nanobody/antibody structure. Same inputs and outputs as sciai.antifold.

Arguments:
  - `structure` (structure; required): complex structure (`pdb:7DJN` (also 8Z8V, 8OI2; any other PDB id: run `local.crop_structure` first, it fetches ANY id from RCSB for free and its `structure_file` is passed on as `file:<path>`), `file:<path inside this run>`, or inline PDB/mmCIF text) holding the antibody/VHH and, if given, its antigen
  - `nanobody_chain` (string; optional): chain id of the VHH to redesign, e.g. B (use this OR heavy_chain)
  - `heavy_chain` (string; optional): chain id of an antibody heavy chain to redesign
  - `light_chain` (string; optional): chain id of the paired light chain
  - `antigen_chain` (string; optional): chain id of the antigen, used as context
  - `regions` (string; default "CDR1 CDR2 CDR3"): regions to redesign, space separated
  - `num_sequences` (integer; default 8; max 32): sequences to sample
  - `temperature` (number; default 0.2): sampling temperature
  - `seed` (integer; default 42): random seed

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: list of designed full-chain sequences (redesigned regions only differ from the input)
  - `scores`: list aligned with sequences: model `score` over the redesigned regions; lower is better (a mean negative log-likelihood, so native-like sequences score high; inferred from the output, not documented)
  - `global_scores`: list aligned with sequences: `global_score` over the whole chain, same direction as scores
  - `seq_recovery`: list aligned with sequences: fraction of residues equal to the input, 0 to 1
  - `mutations`: list aligned with sequences: list of changes like H:S36N
  - `count`: number designed
  - `native`: input chain sequence
  - `log_probs_file`: run-relative CSV of per-residue log-probabilities
  - `job_id`: Nebius operation id
  - `provider_state`: last operation state reported

Cost: free tier, rate limited.
Note: General (not antibody-tuned) ESM-IF1 weights run through the AntiFold pipeline, so it still needs a VHH or antibody chain id and IMGT-numberable input.

### `sciai.rfdiffusion`
RFdiffusion v1.1 backbone design on Nebius. With a target structure it designs a binder backbone against hotspot residues; without one it makes an unconditional backbone. Output is backbone only (glycine placeholders): follow with sciai.proteinmpnn.

Arguments:
  - `contigs` (string; required): contig string, e.g. '50-50' (unconditional) or 'B1-115/0 60-60' (keep target chain B, design 60 residues)
  - `structure` (structure; optional): target structure to bind (`pdb:7DJN` (also 8Z8V, 8OI2; any other PDB id: run `local.crop_structure` first, it fetches ANY id from RCSB for free and its `structure_file` is passed on as `file:<path>`), `file:<path inside this run>`, or inline PDB/mmCIF text); omit for an unconditional backbone
  - `chain` (string; optional): keep only this target chain, e.g. B
  - `hotspots` (list; optional): target hotspot residues like ["B30", "B50"], required with a structure
  - `num_designs` (integer; default 1; max 8): backbones to generate
  - `diffuser_T` (integer; default 50; max 200): diffusion steps (more is slower)
  - `seed` (integer; default 1): random seed

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the first backbone (PDB)
  - `structure_format`: pdb
  - `structure_files`: list of run-relative paths, one per design
  - `n_designs`: backbones returned
  - `residue_count`: residues in the first design file (target included when one was given)
  - `chains`: chain ids in the design file; with a target the target keeps its chain and the binder gets a new one (A when the target is B)
  - `motif_ca_rmsd`: CA RMSD of the kept target to the input in angstrom, null without a target
  - `checkpoint`: RFdiffusion checkpoint artifact used
  - `model_seconds`: model time of the first design
  - `job_id`: Nebius operation id
  - `provider_state`: last operation state reported

Cost: free tier, rate limited.
Note: A cold start can take 5 to 10 minutes. No sequence or score is returned: backbone only.

### `sciai.rfd4`  *(untested, risk: high: never started: both ops (2 h smoke, 42 min through this handler) sat QUEUED at stage generate-main on 27 Nov and were cancelled; the rfd4-proteina GPU pool looks unavailable.)*
RFD4-Proteina generation on Nebius (RFdiffusion4 with Proteina). By default makes an unconditional monomer backbone and sequence of a given length; a pre-annotated CIF can carry conditioning.

Arguments:
  - `length` (integer; default 60; max 300): residues of an unconditional monomer (used when annotated_cif is not given)
  - `annotated_cif` (string; optional): native annotated CIF text with conditioning annotations
  - `num_replicates` (integer; default 1; max 8): designs to generate
  - `recycle_strategy` (string; optional; one of "thinking_low", "thinking_medium", "thinking_high"): upstream recycling preset
  - `seed` (integer; default 1): random seed

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the first generated structure
  - `structure_format`: pdb or mmcif
  - `structure_files`: list of run-relative structure paths
  - `sequences`: designed sequences found in the output, if any
  - `n_designs`: structures returned
  - `job_id`: Nebius operation id
  - `provider_state`: last operation state reported

Cost: free tier, rate limited.
Note: Submit and input are accepted (glycine placeholder CIF passes verify), but no run has finished: on 27 Nov ops op-5b41b58ba25d9091 (smoke, 2 h) and op-8a1c91435ff4d3b2 (through this handler, 42 min) both stayed state running with stage generate-main QUEUED, never started, and were cancelled by us. Other models started within 1 to 2 minutes at the same time, so the rfd4-proteina GPU pool looks unavailable. Output layout is parsed by content and unconfirmed.

### `sciai.mosaic`  *(untested, risk: high: never started: both ops (2 h smoke, 32 min through this handler) sat QUEUED at design-shard-000 and aggregate-main on 27 Nov and were cancelled; the mosaic GPU pool looks unavailable.)*
Mosaic binder design on Nebius (Boltz-2 plus ProteinMPNN optimisation) against a target sequence and hotspot positions.

Arguments:
  - `target_sequence` (string; required): target protein sequence, bare or one FASTA record
  - `hotspots` (list; required): 1-based positions in the target sequence, e.g. [8, 44]
  - `binder_length` (integer; default 60): binder length, 40 to 200
  - `optimizer_steps` (integer; default 20; max 500): optimiser steps, 20 to 500
  - `shard_count` (integer; default 1; max 8): parallel shards
  - `seed` (integer; default 1): base seed

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the first designed complex, if returned
  - `structure_format`: pdb or mmcif
  - `sequences`: binder sequences found in the output, if any
  - `n_designs`: structures returned
  - `job_id`: Nebius operation id
  - `provider_state`: last operation state reported

Cost: free tier, rate limited.
Note: Submit and input are accepted but no run has finished: on 27 Nov ops op-d0cf53a9c9fffd99 (smoke, 2 h) and op-af59f842797b561d (through this handler, 32 min) both stayed state running with stages design-shard-000 and aggregate-main QUEUED, never started, and were cancelled by us. Other models started within 1 to 2 minutes at the same time, so the mosaic GPU pool looks unavailable. Output layout is parsed by content and unconfirmed.

### `japanfold.fold`
Fold a protein or complex with ESMFold-2 (fast, MSA optional) or Boltz-2 (most capable). Returns the mmCIF and ptm/iptm/plddt.

Arguments:
  - `model` (string; default "esmfold2"; one of "esmfold2", "boltz2"): folding model
  - `sequence` (string; optional): one protein chain (use this or `chains`)
  - `chains` (json; optional): complex: object of chain id to sequence, e.g. {"A": "SEQ", "B": "SEQ"}; up to 8 chains, 1500 residues in total
  - `use_msa` (boolean; default true): build an MSA with JapanFold's server (better accuracy, a little slower)
  - `diffusion_samples` (integer; optional; max 5): structures to sample; unset = 5 for boltz2 (matches nvidia.boltz2; 1 was too weak), 1 for esmfold2
  - `recycling_steps` (integer; optional; max 10): trunk recycling steps, 1 to 10; unset = 10 for boltz2 (matches nvidia.boltz2; the model's own 3 was too weak) and esmfold2's own default (10)
  - `seed` (integer; default 0): noise seed
  - `write_pae` (boolean; default false): Boltz-2 only: also save the PAE matrix (needed by local.ipsae); the matrix belongs to the best model_0

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the best model, mmCIF (model_0.cif)
  - `structure_format`: "mmcif"
  - `ptm`: predicted TM score, 0 to 1
  - `iptm`: interface pTM, 0 to 1; null for a single chain
  - `plddt`: mean pLDDT, 0 to 1
  - `confidence`: Boltz-2 ranking confidence, 0 to 1 (null for ESMFold-2)
  - `n_structures`: models saved (model_0.cif is best)
  - `pair_chains_iptm`: chain-pair ipTM matrix, complexes only
  - `pae_file`: run-relative path of pae.npz (key `pae`, N x N, Angstrom) of the best model; null unless `write_pae` is true
  - `job_id`: JapanFold job id
  - `provider_state`: last job state, succeeded
  - `billed_usd`: what JapanFold billed

Cost: about $0.01 per call.
Note: Billed per processor hour (US$0.26/h); cost_usd is an upper estimate, budget.usd_max is the only spend control. JapanFold keeps a job for 30 days, so a result can be collected later from its job list (no catalog tool for that). Confidence scores are not measured affinity. For boltz2 the defaults are `diffusion_samples: 5` and `recycling_steps: 10`, the same as nvidia.boltz2 (1 sample and 3 recycling were too weak: ozoralizumab/ALB8 ipTM 0.252 default vs 0.625 strong, best candidate 0.903 vs 0.934; about 3x runtime, still fractions of a cent). This tool takes both `diffusion_samples` and `recycling_steps` (JapanFold documents recycling_steps as 1 to 10 in its params table); for esmfold2 they stay at 1 sample and the model's own recycling unless you set them. Never validate a binder only against a cropped target (the same binder scored ipTM 0.70 against a 62-residue crop and 0.32 against full albumin, because it bound a cut surface that is buried in the real protein), and always check WHERE it bound (contacts with the intended site), not only the confidence number. With `write_pae: true` (boltz2 only) the PAE matrix of the best model is saved as pae.npz and returned as `pae_file`; the run fails if JapanFold returns no PAE artifact. Use it with local.ipsae: structure = structure_file, pae = `file:<pae_file>`, chain ids as you submitted them (PAE rows follow the submission chain order). Same cost as without it.

### `japanfold.embed`
ESM Cambrian protein embeddings: one pooled vector per sequence, saved as JSON.

Arguments:
  - `model` (string; default "esmc-600m"; one of "esmc-300m", "esmc-600m"): embedding model
  - `sequence` (string; optional): one protein sequence (use this or `sequences`)
  - `sequences` (list; optional): list of up to 32 sequences
  - `pool` (string; default "mean"; one of "mean", "max", "cls"): how residues are pooled into one vector

Returns (reference as `${steps.<id>.<field>}`):
  - `embeddings_file`: run-relative path of embeddings.json: {ids, vectors, dim, model, pool}
  - `dim`: vector length (960 for 300m, 1152 for 600m)
  - `count`: vectors returned
  - `lengths`: residues per sequence
  - `job_id`: JapanFold job id
  - `provider_state`: last job state, succeeded
  - `billed_usd`: what JapanFold billed

Cost: about $0.01 per call.
Note: Billed per processor hour (US$0.26/h); cost_usd is an upper estimate, budget.usd_max is the only spend control. JapanFold keeps a job for 30 days, so a result can be collected later from its job list (no catalog tool for that). 

### `japanfold.score_af2ig`  *(untested, risk: medium: no job has run: the nested YAML request and result field names are the documented ones, the structure artifact is unverified and the cost is a guess, but it is one short deterministic pass.)*
AF2 initial-guess score (ipTM, interface pAE, pLDDT) of a binder you already have, the standard binder filter. Needs the target and binder in one structure plus the binder sequence.

Arguments:
  - `structure` (structure; required): the complex: target chain AND binder backbone in one structure (`file:<run path>`, inline PDB/mmCIF text, or `pdb:<id>`/`afdb:<acc>`). Text is size-checked here (1,000,000 characters, 1024 residues for target chain plus binder) before anything is sent; ids are not.
  - `binder_sequence` (string; required): the binder's sequence to score; must be the same length as the binder chain in the structure
  - `target_chain` (string; default "A"): target chain id in the structure
  - `binder_chain` (string; default "B"): binder chain id in the structure

Returns (reference as `${steps.<id>.<field>}`):
  - `iptm`: interface pTM, 0 to 1
  - `interface_pae`: interface predicted aligned error in Angstrom (lower is better)
  - `ipae`: same quantity as the provider's `ipae` field, Angstrom
  - `pae`: mean predicted aligned error, Angstrom
  - `ptm`: predicted TM score, 0 to 1
  - `plddt`: mean pLDDT, 0 to 1
  - `metrics`: the provider's raw result row, unmodified
  - `structure_file`: run-relative path of the re-predicted complex when the job lists one, else null
  - `structure_format`: "mmcif" or "pdb" when structure_file is set, else null
  - `target_chain`: chain scored as target
  - `binder_chain`: chain scored as binder
  - `binder_length`: binder residues
  - `job_id`: JapanFold job id
  - `provider_state`: last job state, succeeded
  - `billed_usd`: what JapanFold billed

Cost: about $0.01 per call.
Note: Billed per processor hour (US$0.26/h); cost_usd is an upper estimate, budget.usd_max is the only spend control. JapanFold keeps a job for 30 days, so a result can be collected later from its job list (no catalog tool for that). Not run through the engine yet (untested): the request follows the provider's documentation, the response fields are the documented ones, the dollar cost is a guess (no MSA, one deterministic pass). AF2-IG (AlphaFold2 initial guess, params_model_1_ptm, up to 1024 residues counting target plus binder, no MSA, no sampling, no seed: the same input gives the same answer) re-predicts the complex from the coordinates you give it. Its input is NESTED YAML, which this tool builds for you; by hand it is {"model": "af2ig", "input": <this YAML>}:
target:
  structure: |
    ATOM      1  N   MET A   1  ...   (target chain AND binder backbone, indented)
  chain: A
binder:
  sequence: SPEDEIQALEEKNAQLKQEIAALEEKI
  chain: B
Chains default to target A and binder B. `structure:` also takes `pdb:1ABC` or `afdb:P69905`. A chain list (Boltz-style `sequences:`) is a different input and is refused; so are use_msa_server, sampling_steps and diffusion_samples, and the binder chain must be in the structure with the same length as the sequence. The server's error messages name the problem and show the shape, so read them. Worked example: after japanfold.design_rfd4, pass a design's `structure_file`, its binder `sequences[i]` and (target A, binder B) as they are. For a PXDesign backbone give the sequence from nvidia.proteinmpnn. CALIBRATE BEFORE YOU TRUST A NUMBER: AF2-IG run on 25 crystal structures of known albumin binders passed none of the literature thresholds, and ALB8 (from an approved drug) scored interface pAE 27 (ipAE 27 A). So the literature cut-offs (ipAE below about 10, ipTM above about 0.5) are not a verdict here: first run this same scorer on a known-binder reference set (crystal structures of binders that work against your target) and judge candidates against that distribution, for example with local.calibrate, never against a number from a paper. Scores are predicted confidences, not measured binding.

### `japanfold.design_rfd4`
RFD4-Proteina binder design (all-atom, sequenced) against a target structure. Returns ranked designs with binder sequences.

Arguments:
  - `structure` (structure; required): target: `pdb:<id>` or `afdb:<uniprot>` (JapanFold fetches the mmCIF; numbering is the file's label_seq_id), or an mmCIF `file:<run path>` (also inline mmCIF text). mmCIF only: PDB text is refused. JapanFold rejects a target above 1,100,000 characters and still bills the job; `file:` and inline targets are size-checked here before anything is sent, `pdb:`/`afdb:` ids are not (size unverified). For a big target crop it first with `local.crop_structure` (chain + residue range -> mmCIF) and pass the result as `file:<path>`; an already cropped mmCIF can be passed through `file:` as well.
  - `contig` (string; required): e.g. '60-60, /0, A1-129': designed binder length, new chain, kept target range. Numbering is that of the file actually sent (label_seq_id for an id; a cropped or Biopython-MMCIFIO-written file renumbers from 1). A kept range may not skip an unresolved gap: if residues 299 and 300 are missing (7DJN), 'A192-298, A301-353' is rejected and the gap must be a designed spacer, e.g. 'A1-107, 2, A108-160' in the renumbered file.
  - `hotspots` (list; optional): optional epitope residues like ["A56", "A115"], same numbering as the contig
  - `num_designs` (integer; default 4; max 8): designs to make
  - `recipe` (string; default "thinking_medium"): RFD4 thinking recipe
  - `seed` (integer; default 42): noise seed

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the top-ranked design, mmCIF (target chain plus designed binder)
  - `structure_format`: "mmcif"
  - `structure_files`: run-relative paths of all designs, best first
  - `sequences`: designed binder sequences (target residues cut out), best first
  - `count`: designs returned
  - `designs`: per-design summaries: rank, id, structure_file, sequence and metrics
  - `ptm`: null (the model reports no pTM)
  - `iptm`: null unless the tool says otherwise
  - `plddt`: null
  - `job_id`: JapanFold job id
  - `provider_state`: last job state, succeeded
  - `billed_usd`: what JapanFold billed for this job
  - `scores`: motif_rmsd per design (lower is better; a structural order, not a confidence)
  - `full_sequences`: design sequence including kept target residues

Cost: about $0.05 per call.
Note: Billed per processor hour (US$0.26/h); cost_usd is an upper estimate, budget.usd_max is the only spend control. JapanFold keeps a job for 30 days, so a result can be collected later from its job list (no catalog tool for that). RFD4 accepts mmCIF only (PDB is rejected; it needs bonds and formal charges). The result has `rows: null`: sequences exist only in the mmCIF artifacts, where chain A is the target and chain B the designed binder (the tool reads the binder from chain B). A target above 1,100,000 characters is refused by JapanFold after billing; `file:` and inline targets are checked here first, ids are not (unverified). Designs are ranked by motif and chain count, not confidence: refold with japanfold.fold (boltz2, chains {A: target, B: binder}) and read iptm (see its note for the settings that matter, and check where the binder sits, not only the score).

### `japanfold.design_rfd3`
RFdiffusion3 binder design (all-atom) against a target structure. Returns ranked designs with sequences from the model's own head.

Arguments:
  - `structure` (structure; required): target: `pdb:<id>`, `afdb:<uniprot>`, or `file:<run path>` (PDB or mmCIF)
  - `contig` (string; required): e.g. 'A17-131,/0,60-80': kept target range and the designed binder. Numbering follows the file; check it.
  - `num_designs` (integer; default 4; max 5): designs to make
  - `num_timesteps` (integer; default 100; max 200): sampling steps
  - `seed` (integer; default 42): noise seed

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the top-ranked design, mmCIF (target chain plus designed binder)
  - `structure_format`: "mmcif"
  - `structure_files`: run-relative paths of all designs, best first
  - `sequences`: designed binder sequences (target residues cut out), best first
  - `count`: designs returned
  - `designs`: per-design summaries: rank, id, structure_file, sequence and metrics
  - `ptm`: null (the model reports no pTM)
  - `iptm`: null unless the tool says otherwise
  - `plddt`: null
  - `job_id`: JapanFold job id
  - `provider_state`: last job state, succeeded
  - `billed_usd`: what JapanFold billed for this job
  - `scores`: motif_rmsd per design (lower is better; RFD3 copies the motif so it is usually 0.0)
  - `full_sequences`: design sequence including kept target residues

Cost: about $0.02 per call.
Note: Billed per processor hour (US$0.26/h); cost_usd is an upper estimate, budget.usd_max is the only spend control. JapanFold keeps a job for 30 days, so a result can be collected later from its job list (no catalog tool for that). RFD3 takes no hotspot argument: aim with the contig. Refold designs before trusting them; upstream suggests redesigning with ProteinMPNN.

### `japanfold.design_pxdesign`
PXDesign binder backbones against a target structure. Backbone only: no sequence, no ranking, no confidence.

Arguments:
  - `structure` (structure; required): target: `pdb:<id>`, `afdb:<uniprot>`, or `file:<run path>` (PDB or mmCIF)
  - `chains` (string; required): target chain letters, e.g. A or A,B
  - `hotspots` (list; required): epitope residues like ["A56", "A115"]
  - `binder_length` (integer; default 80; max 200): binder residues, 8 to 200
  - `num_designs` (integer; default 4; max 8): designs to make
  - `n_step` (integer; default 200; max 400): diffusion steps
  - `seed` (integer; default 42): noise seed

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the top-ranked design, mmCIF (target chain plus designed binder)
  - `structure_format`: "mmcif"
  - `structure_files`: run-relative paths of all designs, best first
  - `sequences`: empty: PXDesign returns no sequence
  - `count`: designs returned
  - `designs`: per-design summaries: rank, id, structure_file, sequence and metrics
  - `ptm`: null (the model reports no pTM)
  - `iptm`: null unless the tool says otherwise
  - `plddt`: null
  - `job_id`: JapanFold job id
  - `provider_state`: last job state, succeeded
  - `billed_usd`: what JapanFold billed for this job
  - `scores`: empty
  - `fit_rmsd`: per design; says whether the target conditioning worked (lower is better)

Cost: about $0.02 per call.
Note: Billed per processor hour (US$0.26/h); cost_usd is an upper estimate, budget.usd_max is the only spend control. JapanFold keeps a job for 30 days, so a result can be collected later from its job list (no catalog tool for that). Take a design's structure_file to nvidia.proteinmpnn for sequences, then refold with japanfold.fold.

### `japanfold.design_boltzgen`
BoltzGen (protein-anything) binder design: generate, inverse-fold, refold, score, filter. Returns a ranked, sequenced top set with confidence.

Arguments:
  - `target_sequence` (string; optional): target protein sequence (use this or `structure` plus `chain`)
  - `structure` (structure; optional): target structure to read a chain from: `pdb:7DJN`, `file:<run path>` or inline text (must be resolvable locally)
  - `chain` (string; optional): chain of `structure` to target
  - `binding_residues` (string; optional): epitope as 1-based positions on the target sequence, e.g. '45..52' or '12,45..52'
  - `binder_length_min` (integer; default 60; max 200): shortest binder
  - `binder_length_max` (integer; default 80; max 200): longest binder
  - `num_designs` (integer; default 10; max 10): binders to generate before filtering
  - `budget` (integer; default 10; max 10): ranked designs to keep
  - `fast` (boolean; default false): higher throughput, slightly less accurate
  - `seed` (integer; optional): noise seed (leave out for a fresh draw)

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the top-ranked design, mmCIF (target chain plus designed binder)
  - `structure_format`: "mmcif"
  - `structure_files`: run-relative paths of all designs, best first
  - `sequences`: binder sequences, best first
  - `count`: designs returned
  - `designs`: per-design summaries: rank, id, structure_file, sequence and metrics
  - `ptm`: top design's design_ptm
  - `iptm`: top design's design_to_target_iptm
  - `plddt`: null
  - `job_id`: JapanFold job id
  - `provider_state`: last job state, succeeded
  - `billed_usd`: what JapanFold billed for this job
  - `scores`: design_to_target_iptm per design, 0 to 1 (higher is better)
  - `target_length`: residues in the target sequence sent

Cost: about $0.10 per call.
Note: Billed per processor hour (US$0.26/h); cost_usd is an upper estimate, budget.usd_max is the only spend control. JapanFold keeps a job for 30 days, so a result can be collected later from its job list (no catalog tool for that). Slowest of the design tools (about 2 minutes for 2 designs). Scores come from BoltzGen's own refold, not from measured binding.

### `free.esmatlas_fold`
ESMFold v1 single-sequence structure from the keyless public ESM Atlas API. Fast (1 to 5 s), no MSA, no key. Up to 400 residues. Returns a PDB.

Arguments:
  - `sequence` (string; required): protein sequence, 20 standard amino acids, at most 400 residues
  - `timeout_s` (number; default 120; max 600): wall-clock limit for the call, seconds

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the PDB; pass it to any `structure` argument
  - `structure_format`: "pdb"
  - `plddt`: mean C-alpha pLDDT, 0 to 1
  - `ptm`: always null (the public endpoint does not report pTM)
  - `length`: residues folded
  - `elapsed_s`: wall time of the call

Cost: free tier, rate limited.
Note: Shared public service, no SLA, may throttle or be down. Send only public or generic sequences. Single-sequence prediction: weaker on designed binders and orphan proteins than MSA-based models.

### `free.colabfold_msa`
ColabFold MSA from the keyless public ColabFold server (MMseqs2, UniRef30). Returns an A3M like nvidia.msa_search, so `msas` chains into nvidia.boltz2.

Arguments:
  - `sequence` (string; required): protein sequence, 20 standard amino acids, at most 1500 residues
  - `max_depth` (integer; default 1024; max 16384): keep the query plus this many best-ordered hits (the server returns thousands)
  - `environmental` (boolean; default false): also search the environmental database (slower, deeper)
  - `timeout_s` (number; default 300; max 900): wall-clock limit for the whole job, seconds

Returns (reference as `${steps.<id>.<field>}`):
  - `a3m`: alignment text, or null when over 512 KB (lower max_depth); pass as `msas` {"A": ...} to nvidia.boltz2
  - `a3m_file`: run-relative path of the A3M artifact (always written)
  - `depth`: sequences kept, query included
  - `full_depth`: sequences the server returned
  - `database`: database used
  - `job_id`: ColabFold ticket id
  - `provider_state`: last state the server reported
  - `elapsed_s`: wall time of the job

Cost: free tier, rate limited.
Note: Shared public service, no SLA, stores queries for a while: send only public or generic sequences. Seconds when the query is cached, about 30 s cold, minutes when busy.

### `h100.bindcraft`
BindCraft binder design on the shared Nebius H100 (one GPU, one job at a time: jobs queue). Designs binders against a target chain, optionally steered by hotspot residues, and returns the accepted designs with their AF2 and Rosetta scores. SLOW: a 580-residue target takes 15 to 40 minutes per trajectory and about 1 in 4 passes, so budget hours and ask for few designs.

Arguments:
  - `target` (structure; required): target structure, e.g. `pdb:7DJN` (bundled: 7DJN, 8Z8V, 8OI2), a `structure_file` from an earlier step, or inline PDB text; for any other PDB id `local.crop_structure` (free) fetches it from RCSB and its `structure_file` is passed on as `file:<path>`
  - `chain` (string; default "A"): target chain to design against (one letter or digit)
  - `residues` (string; optional): keep only this residue range of the chain, e.g. 4-120; a smaller target is much faster
  - `hotspots` (list; optional): target residues the binder should touch, like ["A56", "A59-62"]; chain letter must match `chain`; leave out for a blind run
  - `min_length` (integer; default 65; max 250): shortest binder, residues
  - `max_length` (integer; default 120; max 250): longest binder, residues
  - `n_designs` (integer; default 5; max 30): stop after this many accepted designs
  - `max_trajectories` (integer; optional; max 500): stop after this many trajectories that passed the first AF2 check (default: no limit)
  - `reduced` (boolean; default false): fewer optimiser iterations and one MPNN sequence per trajectory: faster, lower quality
  - `filters` (string; default "default"; one of "default", "relaxed", "none"): acceptance filters
  - `max_wall_s` (integer; default 7200; max 14400): hard wall-clock cap after launch; the job is killed and the step fails

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: accepted binder sequences, best first
  - `scores`: interface pTM (Average_i_pTM, 0 to 1, higher is better) aligned with `sequences`
  - `count`: number of accepted designs
  - `designs`: list of per-design records: rank, design, sequence, length, plddt, ptm, iptm, pae, i_pae (BindCraft's 0 to 1 scale, lower is better), i_plddt, dg, dsasa, shape_complementarity, interface_residues, hbonds, relaxed_clashes, structure_file
  - `structure_file`: run-relative path of the best design's complex PDB (target chain A, binder chain B); pass it to any `structure` argument
  - `structure_files`: run-relative paths of every downloaded complex, same order as `sequences`
  - `structure_format`: "pdb"
  - `binder_chain`: "B"
  - `iptm`: i_pTM of the best design, 0 to 1
  - `ptm`: pTM of the best design, 0 to 1
  - `plddt`: pLDDT of the best design, 0 to 1
  - `stats_file`: run-relative path of BindCraft's final_design_stats.csv
  - `trajectory_stats_file`: run-relative path of trajectory_stats.csv (null if unavailable)
  - `job_id`: run id on the box (also the tmux session name)
  - `provider_state`: "finished"

Cost: free tier, rate limited.
Note: Steps in one runner queue for the single GPU. Hotspots are residue numbers of the target as given. Scores are confidence metrics, not measured affinity. Set the step's `timeout_s` high enough for the job. Proven on a 57-residue slice of 7DJN chain A (binder 40-50, one trajectory, about 4 minutes); a full-size target has not been run through this tool, so expect 15 to 40 minutes per trajectory there. BindCraft renumbers the target chain from 1 in the output complexes (residue 4 of the input becomes A1), while `hotspots` use the input numbering.

### `h100.status`
Read-only look at the H100 box: GPU utilisation and memory, running tmux sessions and BindCraft processes, free disk, leftover flow run dirs. Use it to see whether the box is busy.

Returns (reference as `${steps.<id>.<field>}`):
  - `reachable`: true
  - `busy`: true if a BindCraft job or flow tmux session is running or GPU memory is above 40 GB
  - `gpu_util_pct`: GPU utilisation, percent
  - `gpu_mem_used_mb`: GPU memory used, MiB
  - `gpu_mem_total_mb`: GPU memory total, MiB
  - `disk_free_gb`: free space on /data, GB
  - `tmux_sessions`: names of running tmux sessions
  - `bindcraft_processes`: number of BindCraft processes
  - `bindcraft_runs`: run ids of flow jobs running BindCraft ('other' for jobs started by hand)
  - `flow_run_dirs`: list of {run_id, age_min} flow run directories still on the box

Cost: free tier, rate limited.

### `tamarind.quota`
Read-only: monthly Tamarind job quota used, cap and remaining (local guard plus the account's job list). Uses no job.

Returns (reference as `${steps.<id>.<field>}`):
  - `used`: jobs counted locally this month
  - `cap`: TAMARIND_MONTHLY_CAP (default 8)
  - `remaining`: cap minus used
  - `resets_on`: UTC date the counter resets
  - `api_jobs_this_month`: jobs the account lists this month, null if unreadable
  - `plan_remaining_estimate`: 10 minus jobs seen, null if unknown

Cost: free tier, rate limited.
Note: Free and read-only. Tamarind does not expose the plan's real remaining count; the estimate comes from the job list.

### `tamarind.complexa`
Proteina-Complexa protein binder design against a target chain (blocked on Nebius; Tamarind is the only route). Returns binder sequences and structures.

Arguments:
  - `structure` (structure; required): target: `pdb:<id>`, `file:<run path>` or inline PDB/mmCIF; only the listed chains are sent
  - `chains` (string; required): target chain id(s), e.g. "B" or "A,B"
  - `num_designs` (integer; default 1; max 4): designs requested (provider's own count; capped small to keep runtime down)
  - `binder_length` (string; default "70,150"): binder length range 'min,max' residues
  - `settings` (json; optional): optional extra Tamarind settings object merged under these arguments; see /tools.json

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: designed binder sequences parsed from the job's result CSV, [] if the tool wrote none
  - `scores`: aligned with sequences; the column named in score_name (iptm/ipsae/plddt: higher is better), null where missing
  - `score_name`: result column used for scores, or null
  - `designs`: up to 50 per-design CSV rows (strings), for inspection
  - `structure_file`: run-relative path of the first structure the job returned (null if none)
  - `structure_format`: "pdb" or "mmcif"
  - `structure_files`: run-relative paths of up to 12 structures
  - `ptm`: 0 to 1 or null
  - `iptm`: 0 to 1 or null
  - `plddt`: 0 to 1 or null
  - `job_id`: Tamarind job name (jb-...)
  - `provider_state`: Complete
  - `files`: result files saved in the step directory

Cost: free tier, rate limited.
Note: Consumes one of the ~10 monthly free-plan jobs shared by the team (guarded locally, see tamarind.quota). cost_usd is 0 because the plan is free. Queue wait is minutes. Verified 27 Nov with a real job (chain B of 8Z8V, 60-80 residue binder, samplesPerJob 1, 200 steps): 604 s, 7.5 min of it queue. Returns the top-ranked design only (results.csv rank 1); that tiny run scored iptm 0.09, so use the default sampling settings for real design. Defaults: best-of-n, 400 steps.

### `tamarind.bindcraft`  *(untested, risk: high: a core design step that has never run and spends one of the ~10 monthly team jobs; the submit and result path is proven by complexa and esmfold2, BindCraft's own runtime and output are not.)*
BindCraft binder design against a target chain on Tamarind (blocked on Nebius). Returns binder sequences and structures.

Arguments:
  - `structure` (structure; required): target: `pdb:<id>`, `file:<run path>` or inline PDB/mmCIF; only the listed chains are sent
  - `chains` (string; required): target chain id(s), e.g. "B" or "A,B"
  - `num_designs` (integer; default 1; max 4): designs requested (provider's own count; capped small to keep runtime down)
  - `binder_length` (string; default "70,150"): binder length range 'min,max' residues
  - `settings` (json; optional): optional extra Tamarind settings object merged under these arguments; see /tools.json

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: designed binder sequences parsed from the job's result CSV, [] if the tool wrote none
  - `scores`: aligned with sequences; the column named in score_name (iptm/ipsae/plddt: higher is better), null where missing
  - `score_name`: result column used for scores, or null
  - `designs`: up to 50 per-design CSV rows (strings), for inspection
  - `structure_file`: run-relative path of the first structure the job returned (null if none)
  - `structure_format`: "pdb" or "mmcif"
  - `structure_files`: run-relative paths of up to 12 structures
  - `ptm`: 0 to 1 or null
  - `iptm`: 0 to 1 or null
  - `plddt`: 0 to 1 or null
  - `job_id`: Tamarind job name (jb-...)
  - `provider_state`: Complete
  - `files`: result files saved in the step directory

Cost: free tier, rate limited.
Note: Consumes one of the ~10 monthly free-plan jobs shared by the team (guarded locally, see tamarind.quota). cost_usd is 0 because the plan is free. Queue wait is minutes. 

### `tamarind.boltzgen`  *(untested, risk: high: a core design step that has never run, up to 50 designs per job, and it spends one of the ~10 monthly team jobs (the submit path itself is proven by complexa).)*
BoltzGen design (protein, nanobody, antibody or peptide binders) against a target chain on Tamarind.

Arguments:
  - `structure` (structure; required): target: `pdb:<id>`, `file:<run path>` or inline PDB/mmCIF; only the listed chains are sent
  - `chains` (string; required): target chain id(s), e.g. "B" or "A,B"
  - `binder_type` (string; default "protein"; one of "protein", "de-novo-nanobody", "de-novo-antibody", "peptide"): kind of binder
  - `num_designs` (integer; default 10; max 50): designs requested
  - `binder_length` (string; default "100,150"): binder length range 'min,max' residues
  - `settings` (json; optional): optional extra Tamarind settings object merged under these arguments

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: designed binder sequences parsed from the job's result CSV, [] if the tool wrote none
  - `scores`: aligned with sequences; the column named in score_name (iptm/ipsae/plddt: higher is better), null where missing
  - `score_name`: result column used for scores, or null
  - `designs`: up to 50 per-design CSV rows (strings), for inspection
  - `structure_file`: run-relative path of the first structure the job returned (null if none)
  - `structure_format`: "pdb" or "mmcif"
  - `structure_files`: run-relative paths of up to 12 structures
  - `ptm`: 0 to 1 or null
  - `iptm`: 0 to 1 or null
  - `plddt`: 0 to 1 or null
  - `job_id`: Tamarind job name (jb-...)
  - `provider_state`: Complete
  - `files`: result files saved in the step directory

Cost: free tier, rate limited.
Note: Consumes one of the ~10 monthly free-plan jobs shared by the team (guarded locally, see tamarind.quota). cost_usd is 0 because the plan is free. Queue wait is minutes. 

### `tamarind.openfold3`  *(untested, risk: medium: no run history, but a single fold through the same path that took 262 s for esmfold2, and sciai.openfold3 is a working alternative; a failure costs one monthly job.)*
OpenFold3 (NVIDIA NIM) structure prediction from sequence(s) on Tamarind. Returns the structure and confidences.

Arguments:
  - `sequence` (string; required): protein sequence; ':' separates chains of a complex, up to 4096 residues
  - `use_msa` (boolean; default true): use an MSA
  - `settings` (json; optional): optional extra Tamarind settings object merged under these arguments

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the predicted structure
  - `structure_format`: "pdb" or "mmcif"
  - `structure_files`: all structures returned
  - `ptm`: 0 to 1 or null
  - `iptm`: 0 to 1; null for a single chain (Tamarind reports 0.0 there)
  - `plddt`: 0 to 1 or null
  - `job_id`: Tamarind job name
  - `provider_state`: Complete

Cost: free tier, rate limited.
Note: Consumes one of the ~10 monthly free-plan jobs shared by the team (guarded locally, see tamarind.quota). cost_usd is 0 because the plan is free. Queue wait is minutes. 

### `tamarind.esmfold2`
ESMFold-2 structure prediction from a sequence on Tamarind (MSA optional). Returns the structure and ptm/plddt.

Arguments:
  - `sequence` (string; required): protein sequence; ':' separates chains, up to 2000 residues
  - `use_msa` (boolean; default true): use an MSA
  - `settings` (json; optional): optional extra Tamarind settings object merged under these arguments

Returns (reference as `${steps.<id>.<field>}`):
  - `structure_file`: run-relative path of the predicted structure
  - `structure_format`: "pdb" or "mmcif"
  - `structure_files`: all structures returned
  - `ptm`: 0 to 1 or null
  - `iptm`: 0 to 1; null for a single chain (Tamarind reports 0.0 there)
  - `plddt`: 0 to 1 or null
  - `job_id`: Tamarind job name
  - `provider_state`: Complete

Cost: free tier, rate limited.
Note: Consumes one of the ~10 monthly free-plan jobs shared by the team (guarded locally, see tamarind.quota). cost_usd is 0 because the plan is free. Queue wait is minutes. Verified 27 Nov with a real job (ubiquitin): 262 s, ptm 0.73, plddt 0.80.

### `tamarind.run`  *(untested, risk: medium: no run of this generic entry point, but the submit, poll and result path is the one verified by complexa and esmfold2; the settings are yours, so a bad object fails at validation and costs a job at most.)*
Run any allowlisted Tamarind tool with your own settings object (see https://app.tamarind.bio/tools.json). Returns structures, parsed sequences and scores when present.

Arguments:
  - `tool_type` (string; required): Tamarind tool type, one of: proteina-complexa, bindcraft, bindcraft2, freebindcraft, boltzgen, boltzdesign, rfdiffusion3, rf3, openfold3-nim, esmfold2, esmfold, boltz, boltz2-nim, chai, proteinmpnn, ligandmpnn (checked by the tool)
  - `settings` (json; required): the tool's settings object, at most 2 MB; file settings take inline PDB text

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: designed binder sequences parsed from the job's result CSV, [] if the tool wrote none
  - `scores`: aligned with sequences; the column named in score_name (iptm/ipsae/plddt: higher is better), null where missing
  - `score_name`: result column used for scores, or null
  - `designs`: up to 50 per-design CSV rows (strings), for inspection
  - `structure_file`: run-relative path of the first structure the job returned (null if none)
  - `structure_format`: "pdb" or "mmcif"
  - `structure_files`: run-relative paths of up to 12 structures
  - `ptm`: 0 to 1 or null
  - `iptm`: 0 to 1 or null
  - `plddt`: 0 to 1 or null
  - `job_id`: Tamarind job name (jb-...)
  - `provider_state`: Complete
  - `files`: result files saved in the step directory

Cost: free tier, rate limited.
Note: Consumes one of the ~10 monthly free-plan jobs shared by the team (guarded locally, see tamarind.quota). cost_usd is 0 because the plan is free. Queue wait is minutes. Only the listed tool types are accepted.

### `rowan.balance`
Live Rowan credit balance and plan (free, read-only). Use it to check before a co-fold or design step.

Returns (reference as `${steps.<id>.<field>}`):
  - `credits_available`: personal + organization + weekly credits, the number the submit guard uses
  - `user_credits`: personal credits (the SDK shows only this one)
  - `organization_credits`: organization credits
  - `organization_weekly_credits`: organization weekly allowance left
  - `plan`: subscription plan name
  - `max_concurrency`: jobs the account may run at once
  - `enabled_workflows`: workflow slugs the account may submit (the API's own list; MSA is listed but refused)

Cost: free tier, rate limited.
Note: Reads GET /user/me. The SDK's whoami() credits field is 0.0 while the organization holds the real balance, so this tool adds them up.

### `rowan.cofold`
Co-fold proteins (and optionally a small-molecule ligand) with Boltz-2 on Rowan. Same `chains` argument as nvidia.boltz2, so they are interchangeable. Returns the complex as a PDB plus ptm, iptm and plddt.

Arguments:
  - `chains` (json; required): object of chain id to protein sequence, e.g. {"A": "SEQ", "B": "SEQ"}; Rowan names the chains A, B, ... in this order
  - `ligand_smiles` (string; optional): optional ligand SMILES (several: separate with spaces or commas, at most 4)
  - `model` (string; default "boltz_2"; one of "boltz_2", "chai_1r", "openfold_3", "boltz_1"): co-folding model
  - `num_samples` (integer; default 1; max 5): structures to sample
  - `use_msa_server` (boolean; default true): build an MSA on Rowan's server (better accuracy, a little slower)
  - `affinity` (boolean; default false): ask Boltz for a binding-affinity estimate of the first ligand (needs ligand_smiles)
  - `max_credits` (integer; optional): cap for this job in credits; the env var ROWAN_MAX_CREDITS_PER_JOB (default 20) is the ceiling

Returns (reference as `${steps.<id>.<field>}`):
  - `ptm`: predicted TM score, 0 to 1
  - `iptm`: interface pTM, 0 to 1; null for a single chain without ligand
  - `plddt`: mean pLDDT, 0 to 1
  - `confidence`: Rowan's aggregate confidence, 0 to 1
  - `affinity`: object of predicted affinity values (pIC50, probability), or null; a prediction, not a measurement
  - `n_structures`: structures returned
  - `structure_file`: run-relative path of the first model (PDB, heavy atoms only); pass it to any `structure` argument
  - `structure_files`: run-relative paths of every sampled model
  - `structure_format`: "pdb"
  - `job_id`: Rowan workflow uuid
  - `provider_state`: "completed"
  - `credits_charged`: credits the job cost
  - `elapsed_s`: seconds the job ran

Cost: free tier, rate limited.
Note: Costs credits (3 per GPU minute). Ran twice through the flow engine on 27 Nov on ubiquitin: 72 to 84 s, 3.6 and 4.2 credits, ptm 0.91 to 0.92, plddt 0.93. Before every submit the live balance is read and the call is refused if it cannot cover the estimate (about 3 x (1 + residues/150) credits). Only boltz_2 and a single chain were run; a ligand, several chains and other models are unrun.

### `rowan.binder_design`  *(untested, risk: high: a core design step on paid credits that has never run: the credit estimate is a guess and the default 20-credit cap may stop a larger job early.)*
Design binders against a protein target sequence with BoltzGen on Rowan. Returns binder sequences ranked by BoltzGen quality score (higher is better) and the bound complexes as PDB.

Arguments:
  - `target_sequence` (string; required): target protein sequence
  - `binder_length` (string; default "70..100"): binder length as '70..100' (range) or '80'
  - `protocol` (string; default "protein-anything"; one of "protein-anything", "peptide-anything", "nanobody-anything", "protein-small_molecule"): BoltzGen protocol
  - `num_designs` (integer; default 4; max 20): designs to generate
  - `budget` (integer; default 2; max 20): designs kept in the final diversity-optimized set (at most num_designs)
  - `max_credits` (integer; optional): cap for this job in credits; ROWAN_MAX_CREDITS_PER_JOB (default 20) is the ceiling

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: binder sequences, best first
  - `scores`: BoltzGen quality_score aligned with `sequences`, higher is better, null if missing
  - `design_metrics`: list aligned with `sequences` of iptm, design_ptm, min_interaction_pae, num_filters_passed
  - `structure_file`: run-relative path of the best design's bound complex (PDB)
  - `structure_files`: run-relative paths of the complexes
  - `structure_format`: "pdb"
  - `binder_chain`: "B"
  - `n_designs`: designs returned
  - `job_id`: Rowan workflow uuid
  - `provider_state`: "completed"
  - `credits_charged`: credits the job cost
  - `elapsed_s`: seconds the job ran

Cost: free tier, rate limited.
Note: Enabled on the account (listed by rowan.balance) but never run: the credit estimate is a guess and the default cap of 20 credits may stop a larger job early. Target is folded from the sequence (no structure input yet).

### `inxbio.esmfold2`  *(untested, risk: low: the same MCP call sequence ran by hand on 27 Nov (ubiquitin, 90 s, ptm 0.77); one short fold, only the handler is unrun, spend is capped per job.)*
Fold a protein complex with ESMFold2 (fast variant, one A100) on InXBio. Same `chains` argument as nvidia.boltz2. Spends from the shared US$50 InXBio budget.

Arguments:
  - `chains` (json; required): object of chain id to protein sequence, e.g. {"A": "SEQ", "B": "SEQ"}

Returns (reference as `${steps.<id>.<field>}`):
  - `ptm`: predicted TM score, 0 to 1
  - `iptm`: interface pTM, 0 to 1; null for a single chain
  - `plddt`: mean pLDDT, 0 to 1
  - `n_structures`: structures returned (1)
  - `structure_file`: run-relative path of the model (mmCIF); pass it to any `structure` argument
  - `structure_files`: run-relative paths of the models
  - `structure_format`: "mmcif"
  - `job_id`: InXBio job id
  - `provider_state`: "ok"
  - `history_id`: InXBio history that holds the job's datasets (visible in the web UI)

Cost: about $0.15 per call.
Note: The same sequence of MCP calls was run by hand on 27 Nov (ubiquitin, 90 s, ptm 0.77, plddt 0.82, structure fetched), but this handler has not run through the flow engine, so it stays untested. The dollar cost is not shown by InXBio: cost_usd is a guess. Guard: refuses above INXBIO_MAX_USD_PER_JOB (default 2) and INXBIO_MAX_USD_TOTAL (default 10 per runner process). Each call creates one InXBio history named 'proteinrouter-flow ...'. A cancelled run cannot stop the remote job.

### `inxbio.boltz2`  *(untested, risk: medium: no run history and the summary column names are assumed, but it is one short fold with a per-job spend cap (est. US$0.30); nvidia.boltz2 and sciai.boltz2 are working alternatives.)*
Boltz-2 native on InXBio (protein chains, optional hosted MSA). Same `chains` argument as nvidia.boltz2. Spends from the shared US$50 InXBio budget.

Arguments:
  - `chains` (json; required): object of chain id to protein sequence, e.g. {"A": "SEQ", "B": "SEQ"}
  - `use_msa_server` (boolean; default false): build an MSA with the hosted ColabFold server (better, slower); false runs single-sequence
  - `sampling_steps` (integer; default 50; max 200): diffusion steps
  - `diffusion_samples` (integer; default 5; max 5): structures to sample (5 matches nvidia.boltz2; 1 is fast but weak)

Returns (reference as `${steps.<id>.<field>}`):
  - `ptm`: predicted TM score, 0 to 1
  - `iptm`: interface pTM, 0 to 1; null for a single chain
  - `plddt`: mean pLDDT, 0 to 1
  - `n_structures`: structures returned (1)
  - `structure_file`: run-relative path of the model (mmCIF); pass it to any `structure` argument
  - `structure_files`: run-relative paths of the models
  - `structure_format`: "mmcif"
  - `job_id`: InXBio job id
  - `provider_state`: "ok"
  - `history_id`: InXBio history that holds the job's datasets (visible in the web UI)

Cost: about $0.30 per call.
Note: Default diffusion_samples is 5, as on nvidia.boltz2 (1 failed to recognise a known binder). This tool has no recycling_steps argument: nothing in the InXBio tool schema we hold documents one, so it runs at the tool's own default. Never run. Tool schema read live: input is a Boltz YAML (or FASTA), outputs `structures_mmcif` (a collection) and `summary` (tabular); the summary column names are assumed (ptm, iptm, plddt variants). Same spend guard as inxbio.esmfold2. A cancelled run cannot stop the remote job.

### `inxbio.bindcraft2`  *(untested, risk: high: never run, up to 75 min of GPU time, estimate US$3 is above the default US$2 per-job cap so it refuses to start, and output parsing is written from the schema only.)*
BindCraft2 binder design against a target structure on InXBio, tiny campaign (1 to 4 final designs, minutes of runtime). Spends from the shared US$50 InXBio budget.

Arguments:
  - `target` (structure; required): target structure, e.g. `pdb:7DJN` (bundled: 7DJN, 8Z8V, 8OI2), or a `structure_file` from an earlier step (under 200 KB as PDB: slice it with `chain`). For any other PDB id use `local.crop_structure` (free, fetches any id from RCSB) and pass its `structure_file` here as `file:<path>`
  - `chain` (string; optional): keep only this target chain, e.g. A
  - `hotspots` (string; optional): optional hotspot residues like 'A56,A59'
  - `length_min` (integer; default 60): binder length minimum
  - `length_max` (integer; default 90): binder length maximum
  - `num_designs` (integer; default 1; max 4): accepted designs wanted
  - `max_trajectories` (integer; default 2; max 8): maximum trajectories
  - `runtime_hours` (number; default 0.25; max 1): scientific runtime limit in hours

Returns (reference as `${steps.<id>.<field>}`):
  - `sequences`: designed binder sequences from the campaign's sequences FASTA
  - `scores`: null for each sequence (the metrics are in `design_rows`)
  - `design_rows`: rows of the designs table as returned (column names are BindCraft2's), at most 20
  - `n_designs`: designs returned
  - `structure_file`: run-relative path of the first design (mmCIF), or null
  - `structure_files`: run-relative paths of up to 3 designs
  - `structure_format`: "mmcif"
  - `job_id`: InXBio job id
  - `provider_state`: "ok"
  - `history_id`: InXBio history that holds the datasets

Cost: about $3.00 per call. Needs approval before each run.
Note: Never run, and with the default INXBIO_MAX_USD_PER_JOB=2 it refuses to start (estimate US$3, a guess: nothing is billed visibly). Raise the cap only with the team. Schema read live (target FASTA/PDB/mmCIF, sections target_options, binder_options, campaign); output parsing of the `sequences`, `designs` and `structures` outputs is written from the schema, not from a run. A cancelled run cannot stop the remote job.

## Tools that do not work, so do not plan with them

**Risk legend** for `(untested, risk: <level>: <reason>)` on the tools above. `untested` means the handler is written but has not run through the flow engine on a real input; the level says what a failure would cost you.

- `high`: a paid or long-running GPU or queue job, or a core design or fold step, that has never run through the flow engine or has a history of provider-side failures or queueing. Do not build the plan on it without a working fallback, and smoke-test it first with the smallest input.
- `medium`: never run, but cheap and short, so a failure costs minutes. Also the default when there is no run history.
- `low`: cheap and quick, simple input and output, and a failure is obvious and harmless.

The blocked tools below are a different case: they were run and failed, so never plan with them.

| Tool | Status | Why |
| --- | --- | --- |
| `sciai.bindcraft` | blocked | Submit accepted but admission never completes. Op op-879d5f295c08aee1 sat in SCIENTIFIC_STAGE_ADMISSION_PENDING (admission_slot_held, stages NOT_SUBMITTED) for over an hour on 27 Nov and was cancelled by us. Same asset as pyrosetta_interface (bindcraft-tree), which is not granted to tenant nucleate-hackathon. |
| `sciai.pyrosetta_interface` | blocked | Admission fails (retried 27 Nov, op op-0c20f4ee88ce186a): SCIENTIFIC_STAGE_ADMISSION_BLOCKED, "assets: 'bindcraft-tree' is not granted to tenant 'nucleate-hackathon'". |
| `sciai.boltzgen` | blocked | Retried 27 Nov with three more archive layouts ('./' prefixes, inputs/ subdir with a dir entry, and a ligand-only design.yaml with no structure file at all, protocol protein-small_molecule). verify-inputs passes, then stage configure fails every time: EXECUTION_FAILED, "scientific artifact leaves its authorized tree" (ops op-879d72cac33f6a90, op-c858bc9f7ddc7ba1, op-f8f16d8befaca1c5; earlier op-bbcd5d2e7a162347, op-886aac9e38b5a6c9). Failing even for a yaml-only input points at the configure stage image, not our archive. Cancelled by us. |
| `sciai.proteina_complexa` | blocked | Retried 27 Nov, op op-bbce7ddcfbc1daf9: HTTP 502 SCIENTIFIC_STAGE_ADMISSION_PENDING, "kubernetes (eu-south1): private input copy: Forbidden". |
| `sciai.openfold2` | blocked | Retried 27 Nov: HTTP 502 SERVERLESS_REQUEST_FAILED, "kubernetes (eu-south1): trust ConfigMap tenant-nucleate-hackathon/fleet-trust: Forbidden" (request 8a43c1bc-a84e-475d-9238-8eb900d6eab1). |

If the goal needs one of these, say so plainly and propose the closest working alternative or ask the user. Do not substitute silently.

## Rules

- Only tools from this file. If nothing fits, say what is missing instead of guessing.
- Send a `User-Agent` header on every request, set to an honest client string: any descriptive client name, e.g. `workflow-planner/1.0` or `my-team-planner/0.1`. Cloudflare in front of the runner rejects Python's default `Python-urllib` agent with HTTP 403 (error 1010); naming your client fixes it. Do not fake a browser User-Agent (no `Mozilla/5.0 ...`): that is the wrong move, it misidentifies the client and can trip Cloudflare's browser-signature checks. `curl` and `requests` already send their own names and are fine.
- No secrets in the spec or inputs. No file paths other than `pdb:<id>` and `file:` paths inside a run. Most tools resolve only the three bundled entries, `pdb:7DJN`, `pdb:8Z8V` and `pdb:8OI2`. For any other entry (for example the FcRn complex `pdb:6QIO`, as a reference), add a `local.crop_structure` step: it fetches ANY PDB id from RCSB for free, can crop it to a chain and residue range, and its `structure_file` is passed on as `file:<path>` or `${steps.<id>.structure_file}`. You do not need the user to supply the file by hand.
- Hotspots are optional. Use the ones the user gave; if they gave none, leave `hotspots` out instead of inventing residues.
- Confidence scores (pTM, ipTM, pLDDT, ProteinMPNN score) are model outputs, not measured binding. Never describe a passing run as proof a protein binds.
- Prefer `nvidia.proteinmpnn` over `sciai.proteinmpnn` when soluble design matters: only the NVIDIA tool has the `soluble` switch (set `soluble: true`). Otherwise the two are interchangeable.
- Challenge sequences: the 20 standard amino acids only, no unpaired cysteine, no tags. Put `local.qc` on any binder before spending compute on it.
- Keep specs small. Prefer fewer steps; add `est_items` to every map whose size you cannot see.
- When validation returns errors, fix the spec and validate again. Do not submit a spec that has not validated.

## Scoring caution and calibration

Confidence scores (ipTM, ipAE, ipSAE, AF2-IG metrics, pLDDT, ProteinMPNN score) are model outputs, not measured binding. A design that passes a threshold is a candidate for the lab, not a result.

- **Calibrate before you trust a scorer.** Run the same scorer, with the same settings, on a known-binder reference set first and look at what it does to proteins that really bind. One team's AF2-IG test found that none of 25 crystal structures of known albumin binders passed the literature threshold, and ALB8, the VHH of an approved drug, scored an interface PAE of 27. A threshold that rejects known binders cannot rank new designs.
- **Never validate against a cropped target only.** The same binder scored ipTM 0.70 against a 62-residue crop of the target and 0.32 against full-length albumin: it had bound a surface that is buried in the real protein. Crop to make a tool run if you must, but score the survivors against the full target.
- **Check where it binds**, not just how confident the model is: contacts with the intended site.
- Use `local.calibrate` for this step: see its entry under Tools for what it takes. Run it on the known-binder reference set before you score designs, and report its result next to the design scores.

## Examples

### Check a pasted FASTA, then fold each sequence

The user pastes FASTA text as the `fasta` input.

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "qc-and-fold",
    "inputs": {
      "fasta": {
        "type": "fasta",
        "required": true,
        "description": "binder sequences, FASTA"
      }
    },
    "budget": {
      "usd_max": 0
    },
    "steps": [
      {
        "id": "parse",
        "tool": "local.parse_fasta",
        "args": {
          "text": "${inputs.fasta}"
        }
      },
      {
        "id": "qc",
        "tool": "local.qc",
        "map_over": "${steps.parse.sequences}",
        "args": {
          "sequence": "${item}"
        }
      },
      {
        "id": "fold",
        "tool": "nvidia.boltz2",
        "needs": [
          "qc"
        ],
        "map_over": "${steps.parse.sequences}",
        "concurrency": 2,
        "on_error": "continue",
        "args": {
          "chains": {
            "A": "${item}"
          }
        }
      }
    ],
    "outputs": {
      "ids": "${steps.parse.ids}",
      "ptm": "${steps.fold.items.*.ptm}",
      "plddt": "${steps.fold.items.*.plddt}"
    }
  },
  "inputs": {
    "fasta": ">binder_1\nMQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG\n"
  }
}
```

### Design sequences for a backbone, then re-predict each one

No inputs: the structure is one of the three public PDBs in the repo.

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "mpnn-then-fold",
    "budget": {
      "usd_max": 0
    },
    "steps": [
      {
        "id": "design",
        "tool": "nvidia.proteinmpnn",
        "args": {
          "structure": "pdb:7DJN",
          "chain": "A",
          "residues": "4-60",
          "num_sequences": 4
        }
      },
      {
        "id": "fold",
        "tool": "nvidia.boltz2",
        "map_over": "${steps.design.sequences}",
        "est_items": 4,
        "concurrency": 2,
        "on_error": "continue",
        "args": {
          "chains": {
            "A": "${item}"
          }
        }
      }
    ],
    "outputs": {
      "sequences": "${steps.design.sequences}",
      "ptm": "${steps.fold.items.*.ptm}"
    }
  },
  "inputs": {}
}
```

### Fold one sequence with an MSA

The user gives one sequence as the `sequence` input.

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "fold-with-msa",
    "inputs": {
      "sequence": {
        "type": "string",
        "required": true
      }
    },
    "budget": {
      "usd_max": 0
    },
    "steps": [
      {
        "id": "msa",
        "tool": "nvidia.msa_search",
        "args": {
          "sequence": "${inputs.sequence}"
        }
      },
      {
        "id": "fold",
        "tool": "nvidia.boltz2",
        "args": {
          "chains": {
            "A": "${inputs.sequence}"
          },
          "msas": {
            "A": "${steps.msa.a3m}"
          }
        }
      }
    ],
    "outputs": {
      "ptm": "${steps.fold.ptm}",
      "structure": "${steps.fold.structure_file}"
    }
  },
  "inputs": {
    "sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
  }
}
```

### Design many sequences, keep the best two, refold them, keep the confident ones

No inputs. ProteinMPNN scores are lower-is-better, so rank ascending. zip_fields pairs each sequence with its score so select_top can rank them.

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "design-rank-refold",
    "budget": {
      "usd_max": 0
    },
    "steps": [
      {
        "id": "design",
        "tool": "nvidia.proteinmpnn",
        "args": {
          "structure": "pdb:7DJN",
          "chain": "A",
          "residues": "4-60",
          "num_sequences": 8
        }
      },
      {
        "id": "pair",
        "tool": "local.zip_fields",
        "args": {
          "fields": {
            "sequence": "${steps.design.sequences}",
            "score": "${steps.design.scores}"
          }
        }
      },
      {
        "id": "top",
        "tool": "local.select_top",
        "args": {
          "items": "${steps.pair.items}",
          "key": "score",
          "n": 2,
          "order": "asc"
        }
      },
      {
        "id": "fold",
        "tool": "nvidia.boltz2",
        "map_over": "${steps.top.sequences}",
        "est_items": 2,
        "concurrency": 2,
        "on_error": "continue",
        "args": {
          "chains": {
            "A": "${item}"
          }
        }
      },
      {
        "id": "keep",
        "tool": "local.filter",
        "args": {
          "items": "${steps.fold.items}",
          "key": "ptm",
          "op": ">=",
          "threshold": 0.7
        }
      }
    ],
    "outputs": {
      "kept": "${steps.keep.count}",
      "ptm": "${steps.fold.items.*.ptm}",
      "structures": "${steps.keep.items.*.structure_file}"
    }
  },
  "inputs": {}
}
```

### Fold a sequence, then redesign its backbone and refold the designs

The user gives one sequence as the `sequence` input. The Boltz-2 structure_file goes straight into ProteinMPNN (mmCIF is converted for you).

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "fold-redesign-refold",
    "inputs": {
      "sequence": {
        "type": "string",
        "required": true
      }
    },
    "budget": {
      "usd_max": 0
    },
    "steps": [
      {
        "id": "fold",
        "tool": "nvidia.boltz2",
        "args": {
          "chains": {
            "A": "${inputs.sequence}"
          }
        }
      },
      {
        "id": "redesign",
        "tool": "nvidia.proteinmpnn",
        "args": {
          "structure": "${steps.fold.structure_file}",
          "num_sequences": 4
        }
      },
      {
        "id": "refold",
        "tool": "nvidia.boltz2",
        "map_over": "${steps.redesign.sequences}",
        "est_items": 4,
        "concurrency": 2,
        "on_error": "continue",
        "args": {
          "chains": {
            "A": "${item}"
          }
        }
      },
      {
        "id": "diverse",
        "tool": "local.diversity",
        "args": {
          "sequences": "${steps.redesign.sequences}"
        }
      }
    ],
    "outputs": {
      "ptm": "${steps.refold.items.*.ptm}",
      "sequences_distinct": "${steps.diverse.ok}"
    }
  },
  "inputs": {
    "sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
  }
}
```

### Free fast lane: QC, then MSA and ESMFold in parallel (no key, seconds)

The user gives one public or generic sequence as `sequence`. Keyless public services (no SLA): do not send confidential sequences. The MSA chains into nvidia.boltz2 (`msas`) and the PDB into nvidia.proteinmpnn (`structure`).

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "free-fast-lane",
    "inputs": {
      "sequence": {
        "type": "string",
        "required": true
      }
    },
    "budget": {
      "usd_max": 0
    },
    "steps": [
      {
        "id": "qc",
        "tool": "local.qc",
        "args": {
          "sequence": "${inputs.sequence}"
        }
      },
      {
        "id": "msa",
        "tool": "free.colabfold_msa",
        "needs": [
          "qc"
        ],
        "args": {
          "sequence": "${inputs.sequence}",
          "max_depth": 512
        }
      },
      {
        "id": "fold",
        "tool": "free.esmatlas_fold",
        "needs": [
          "qc"
        ],
        "args": {
          "sequence": "${inputs.sequence}"
        }
      }
    ],
    "outputs": {
      "depth": "${steps.msa.depth}",
      "plddt": "${steps.fold.plddt}",
      "structure": "${steps.fold.structure_file}",
      "msa": "${steps.msa.a3m_file}"
    }
  },
  "inputs": {
    "sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
  }
}
```

### BindCraft binder design on the H100 (slow: minutes to hours, one job at a time)

No inputs. Check the box first; BindCraft queues behind any job already on the single GPU. Give the step a `timeout_s` that covers the job. A small target slice and `reduced` keep a smoke run to minutes; a full target takes hours.

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "bindcraft-h100",
    "budget": {
      "usd_max": 0
    },
    "steps": [
      {
        "id": "box",
        "tool": "h100.status",
        "args": {}
      },
      {
        "id": "design",
        "tool": "h100.bindcraft",
        "needs": [
          "box"
        ],
        "timeout_s": 5400,
        "args": {
          "target": "pdb:7DJN",
          "chain": "A",
          "residues": "4-60",
          "hotspots": [
            "A30"
          ],
          "min_length": 40,
          "max_length": 50,
          "n_designs": 1,
          "max_trajectories": 1,
          "reduced": true,
          "filters": "none",
          "max_wall_s": 4800
        }
      }
    ],
    "outputs": {
      "busy": "${steps.box.busy}",
      "sequences": "${steps.design.sequences}",
      "iptm": "${steps.design.scores}",
      "complex": "${steps.design.structure_file}"
    }
  },
  "inputs": {}
}
```

### Router: fold one sequence with an MSA and never name a provider (capability + route fast)

The user gives one sequence as the `sequence` input. `capability` steps are run by the router: it tries the lanes in order and fails over by itself. The output carries a `route` record (which lane ran, every attempt, the effective settings); `${steps.fold.route}` returns it. Folds try JapanFold first (paid, about $0.01 a call, the most reliable lane), then the free NVIDIA and Nebius lanes. With `budget.usd_max` 0 JapanFold is skipped and the free lanes run; 0.05 lets it run.

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "routed-fold",
    "inputs": {
      "sequence": {
        "type": "string",
        "required": true
      }
    },
    "budget": {
      "usd_max": 0.05
    },
    "steps": [
      {
        "id": "msa",
        "capability": "msa",
        "args": {
          "sequence": "${inputs.sequence}"
        }
      },
      {
        "id": "fold",
        "capability": "fold_monomer",
        "route": "fast",
        "args": {
          "sequence": "${inputs.sequence}",
          "msa": "${steps.msa.a3m}"
        }
      }
    ],
    "outputs": {
      "ptm": "${steps.fold.ptm}",
      "plddt": "${steps.fold.plddt}",
      "structure": "${steps.fold.structure_file}",
      "route": "${steps.fold.route}"
    }
  },
  "inputs": {
    "sequence": "MQIFVKTLTGKTITLEVEPSDTIENVKAKIQDKEGIPPDQQRLIFAGKQLEDGRTLSDYNIQKESTLHLVLRLRGG"
  }
}
```

### Router: redesign the albumin-binding VHH of 8Z8V eight ways and refold each against full-length HSA

Scaffold redesign, not de novo design: de novo binder backbones (nvidia.rfdiffusion_binder) are not routable yet. `hsa_sequence` is the full-length HSA sequence (585 residues, from the 8Z8V record); never refold only against a crop. Both steps are capability steps, so a rate limit or a dead lane on one provider moves that call to the next. usd_max 0.2 lets the folds run on JapanFold first (about $0.01 a call; at most 2 at once, the rest go to the free lanes); with 0 it is skipped. `route: "pin:nvidia.boltz2"` forces one provider. Check where each candidate binds, not only iptm.

```json
{
  "spec": {
    "spec_version": "0.1",
    "name": "alb8-redesign-hsa-refold",
    "inputs": {
      "hsa_sequence": {
        "type": "string",
        "required": true,
        "description": "full-length human serum albumin sequence"
      }
    },
    "budget": {
      "usd_max": 0.2
    },
    "steps": [
      {
        "id": "design",
        "capability": "inverse_fold",
        "args": {
          "structure": "pdb:8Z8V",
          "chain": "B",
          "num_sequences": 8
        }
      },
      {
        "id": "fold",
        "capability": "fold_complex",
        "map_over": "${steps.design.sequences}",
        "est_items": 8,
        "concurrency": 2,
        "on_error": "continue",
        "args": {
          "chains": {
            "A": "${inputs.hsa_sequence}",
            "B": "${item}"
          }
        }
      }
    ],
    "outputs": {
      "sequences": "${steps.design.sequences}",
      "iptm": "${steps.fold.items.*.iptm}",
      "lane": "${steps.fold.items.*.route.lane}"
    }
  },
  "inputs": {
    "hsa_sequence": "DAHKSEVAHRFKDLGEENFKALVLIAFAQYLQQCPFEDHVKLVNEVTEFAKTCVADESAENCDKSLHTLFGDKLCTVATLRETYGEMADCCAKQEPERNECFLQHKDDNPNLPRLVRPEVDVMCTAFHDNEETFLKKYLYEIARRHPYFYAPELLFFAKRYKAAFTECCQAADKAACLLPKLDELRDEGKASSAKQRLKCASLQKFGERAFKAWAVARLSQRFPKAEFAEVSKLVTDLTKVHTECCHGDLLECADDRADLAKYICENQDSISSKLKECCEKPLLEKSHCIAEVENDEMPADLPSLAADFVESKDVCKNYAEAKDVFLGMFLYEYARRHPDYSVVLLLRLAKTYETTLEKCCAAADPHECYAKVFDEFKPLVEEPQNLIKQNCELFEQLGEYKFQNALLVRYTKKVPQVSTPTLVEVSRNLGKVGSKCCKHPEAKRMPCAEDYLSVVLNQLCVLHEKTPVSDRVTKCCTESLVNRRPCFSALEVDETYVPKEFNAETFTFHADICTLSEKERQIKKQTALVELVKHKPKATKEQLKAVMDDFAAFVEKCCKADDKETCFAEEGKKLVAASQAALGL"
  }
}
```

