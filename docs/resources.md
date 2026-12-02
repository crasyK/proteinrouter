# Resources and tool status

As of 27 Nov 2026, evening. Secrets live only in the gitignored `.env`, never in this file. The machine-readable version of this page is `docs/provider_matrix.csv` and the heatmap files next to it (see "Provider matrix and heatmap" below); update the matrix as jobs finish.

## Compute and credit pools

We have eight places to run work, and Runpod is not one we plan on (see its row). JapanFold is the broadest and cheapest, the Nebius Scientific AI workspace covers most of the pipeline through one API, and NVIDIA's hosted endpoints, Tamarind, Rowan and two keyless services give independent routes to some of the same models.

| Pool | Size | How we reach it | Status on 27 Nov |
| --- | --- | --- | --- |
| Nebius Scientific AI workspace | Budget shows as unlimited; 10 GB private bucket | MCP and REST with a Bearer key, plus a web workbench | Working; 76 models listed, about 30 are speech, video and LLM models unrelated to proteins. Fresh smoke on 27 Nov: MSA 36 s, ProteinMPNN 38 s, Boltz-2 65 s, ESM2 149 s, RFdiffusion 442 s (cold start). ESMFold2 returned nothing in 30 minutes and was cancelled |
| Nebius H100 box | One H100 80GB, 1.1T free on `/data` | `ssh nebius-h100` (host `rfd-1`, user `rfd`) | BindCraft installed and smoke-tested 27 Nov; how to use it: [nebius-h100-bindcraft.md](nebius-h100-bindcraft.md). No design runs yet |
| JapanFold | About US$1,100 | Bearer API key; design protocols include `rfd4-binder`, `nanobody-anything` | Key works; balance US$1,100; 7 of 7 smoke jobs ran on generic targets (see below) |
| InXBio | US$50 | Web UI and `@InXBio` MCP | Tool catalog read live through the MCP on 27 Nov: BindCraft2 (with rank, score, filter and a campaign workflow), RFdiffusion3, RFD4-Proteina with beam search, Boltz-2, Chai-1, ESMFold2, ColabFold, AF2 initial guess, MMseqs2 MSA, ProteinMPNN. **No job run by us yet.** The MCP tools take the key as an `api_key` argument, not only as a header |
| Runpod | US$500 on the team | Pods over SSH with a dedicated agent key kept outside the repo | **Out of scope by decision (27 Nov):** the workflow has to fit the 24 hour window and the compute we were given. Nothing in the code uses it |
| Claude API, Amass, Exa | US$25, US$200, US$50 | API keys | All three keys are set in `.env`; Exa answers (used to search for this setup) |
| NVIDIA hosted NIMs | Free tier, rate limited; no credit figure seen | Bearer `NVIDIA_CLOUD_API_KEY` against `https://health.api.nvidia.com/v1/biology/...` | Key works; RFD4 smoke-tested, MSA search, ProteinMPNN and Boltz-2 ran on tiny inputs (see below) |
| Keyless public services | Free, shared, no SLA | ESM Atlas (ESMFold) and the ColabFold MSA server, via `src/proteinrouter/free_providers.py` | Both tested on 27 Nov; more free providers in `docs/providers.md` |
| Tamarind Bio | Free plan: 10 jobs a month, 404 tools | REST with an `x-api-key` header (`TAMARIND_API_KEY`) | Account claimed 27 Nov. One esmfold job ran: queued about 5 to 9 minutes, then complete. Carries Proteina-Complexa, BindCraft2 and BoltzGen, which are blocked on Nebius. Spend the 10 jobs carefully |
| Rowan | Org credits (about 600; GPU costs 3 credits a minute) | REST or `rowan-python` (`ROWAN_API_KEY`) | Co-folding ran: ubiquitin in 79 s for 3.27 credits. The MSA workflow is refused on this plan. Binder design is enabled but not run |

The brief mentions 12 H100 for Nebius; the box we can reach has one. The Scientific AI workspace runs on the platform's shared compute, so it does not use that H100.

## Model status matrix (Nebius Scientific AI)

Of 21 pipeline-relevant models tried this morning, 11 passed a tiny smoke job, 6 were still running at the time of writing, and 4 are stuck or blocked. The "Running" rows below were never read back, so their real state is unknown; the flow catalog lists AlphaFold 3, ESMFold2, RFD4 and Mosaic as untested handlers. Smoke inputs were generic (ubiquitin, a VHH, chain B of 8Z8V), not HSA. A pass means the job ran and its validator accepted the output; it says nothing about design quality.

| Model | Role | Smoke result | Notes |
| --- | --- | --- | --- |
| RFdiffusion | Generate backbone | Passed | Unconditional 50-residue backbone, about 42 s of model time. Fresh run on 27 Nov: 442 s wall, mostly a cold start |
| RFD4-Proteina | Generate | Result not read | Needs an annotated CIF; used the upstream example. Untested in the flow catalog |
| BindCraft | Generate binder | Result not read; blocked in the flow catalog | Runs natively on the H100 box instead (see below) |
| Mosaic | Generate binder | Result not read | Target FASTA plus hotspot positions; optimizer steps at least 20 |
| BoltzGen | Generate binder | Stuck | Both archive layouts failed at configure: "artifact leaves its authorized tree"; jobs cancelled |
| Proteina-Complexa | Generate binder | Blocked | 502 from the eu-south1 cluster, "private input copy: Forbidden" |
| NanoBodyBuilder2 | VHH structure | Passed | One FASTA record with header `H` |
| ProteinMPNN | Sequence design | Passed | Native endpoint, inline PDB. Fresh run: 38 s |
| AntiFold | Sequence design | Passed | Nanobody mode, chains B and A |
| ESM-IF1 | Sequence design | Passed | Needed the same chain arguments as AntiFold; heavy chain only failed |
| Chai-1 | Re-predict | Passed | Tar bundle with an input FASTA |
| Boltz-2 | Re-predict | Passed | Native endpoint, about 30 s, pTM 0.91 on ubiquitin; needs an A3M passed inline. Fresh run through the flow tool: 65 s, pTM 0.91 |
| Protenix-v2 | Re-predict | Passed | No-MSA lane only |
| OpenFold3 | Re-predict | Passed (native), running (OpenBind) | Native endpoint wants `input_id`, `output_format` cif, `molecules` with `type` |
| AlphaFold3 | Re-predict | Result not read | Raw fold JSON; runs a CPU data pipeline first |
| ESMFold2, ESMFold2-Fast | Single-chain fold | Fresh run on 27 Nov: no result within 30 minutes, cancelled | Single-sequence input only for the fast one. Cold start or stuck; unknown which |
| OpenFold2 | Fold | Blocked | Same eu-south1 "Forbidden" error as Proteina-Complexa |
| PyRosetta interface metrics | Score interface | Blocked | Admission fails: asset `bindcraft-tree` is not granted to our account |
| ESM2-650M | Score sequences | Passed | Pseudo-log-likelihood on two sequences. Fresh run: 149 s |
| MSA search (PDB70) | Alignments | Passed | Returns A3M; feeds Boltz-2. Fresh run: 36 s |

Not tried: Flex ddG, Stab-ddG, DiffDock and the molecular dynamics tools (GROMACS, OpenMM, AMBER, NAMD, LAMMPS); the catalog marks the MD engines as awaiting live qualification.

## Compute scope

The workflow has to fit the 24 hour window on the compute we were given plus free public services, so nothing here needs a GPU rental. In scope: the Nebius workspace and H100 box, JapanFold, InXBio, Amass, Claude and Exa credits, and free services (NVIDIA hosted endpoints, ESM Atlas, ColabFold MSA, the Tamarind and Rowan free tiers). Runpod, Hugging Face, BioLM (domain down) and Neurosnap (one free credit) are out; see `docs/providers.md`.

The free endpoints are open to every team, so the NVIDIA endpoint is not an edge by itself. What a team can do with it is the edge: route one request across several providers by load, and get a first signal back quickly. Say that plainly in the pitch instead of presenting free access as ours alone.

## NVIDIA hosted endpoints

Client: `src/proteinrouter/nvidia_nim.py` (generic call, retries, helpers) and `src/proteinrouter/nvidia_rfd4.py` (RFD4 request builder and smoke test). Key: `NVIDIA_CLOUD_API_KEY` in `.env`, sent as a Bearer header. Base URL: `https://health.api.nvidia.com/v1/biology/<org>/<model>/<action>`.

Probed on 27 Nov with an empty POST body: a 422 means the route exists and the key is accepted. "Ran" means a tiny real input returned a result. Inputs were generic (a 60-residue monomer, ubiquitin, residues 4 to 60 of 7DJN chain A), not an albumin design, and a result says nothing about design quality.

| Model | Route | Result | Same model on Nebius | Notes |
| --- | --- | --- | --- | --- |
| RFD4-Proteina | `ipd/rfd4-proteina/generative` | Ran: 60-residue monomer, 172 s the first time and 17 s on a rerun | Result not read | Annotated CIF in, backbone and sequence out. The 172 s was most likely queueing. The monomer is the only mode run here; binder conditioning is untested on this route |
| MSA search | `colabfold/msa-search/predict` | Ran: ubiquitin, UniRef30, 8.5 s, then 9.8 s | Passed | Returns A3M; databases `Uniref30_2302` and `colabfold_envdb_202108` |
| ProteinMPNN | `ipd/proteinmpnn/predict` | Ran: 60-residue chain, 2 sequences, 0.9 s, then 1.1 s | Passed | Needs a PDB with the designed chain; returns a multi-FASTA with scores |
| Boltz-2 | `mit/boltz2/predict` | Ran: ubiquitin with no MSA, 20 steps, 7.3 s, then 3.3 s; a two-chain complex took 5.5 s | Passed | MSA is optional here; nest it as `msa.msa_search.a3m.alignment` |
| RFdiffusion (v1) | `ipd/rfdiffusion/generate` | Ran on 27 Nov through the flow runner: ubiquitin target, contig `A1-76/0 40-60`, 3 hotspots, 15 steps, 2.7 s | Passed (unconditional) | Needs `contigs`; `hotspot_res` is optional. Response is `{output_pdb, elapsed_ms}`: one PDB with the designed binder as an all-glycine backbone (chain A, 41 residues) and the target renumbered as chain B. No sequence, so run ProteinMPNN on the binder chain (`nvidia.rfdiffusion_binder` splits it out and returns `binder_chain`) |
| OpenFold3 | `openfold/openfold3/predict` | Route exists, not run | Passed native | Body is `inputs`; schema not exercised yet |
| Evo 2 40B | `arc/evo2-40b/generate` | Route exists, not run | Not listed | DNA language model; not useful for a protein binder |
| GenMol | `nvidia/genmol/generate` | Answered an empty body with molecules | Not listed | Small molecules; not useful for a protein binder |
| DiffDock, MolMIM | `mit/diffdock`, `nvidia/molmim/generate` | HTTP 500 on an empty body, unclear | DiffDock not tried | Small-molecule tools; skip unless the plan changes |
| ESMFold | `nvidia/esmfold` | HTTP 404, "not found for account" | ESMFold2 running | Not entitled on this key |
| OpenFold2, Proteina-Complexa, La-Proteina, ESM2 | guessed routes | HTTP 404 | OpenFold2 and Complexa blocked | The routes may simply be different; an absence here is not confirmed |

What this changes on the Nebius list:

- Proteina-Complexa and OpenFold2 are blocked on Nebius (eu-south1) and had no working route on the hosted endpoints, so they are still open questions for the organizers.
- Boltz-2, ProteinMPNN, OpenFold3, MSA search and RFdiffusion exist on both sides. If Nebius cold starts or admission slots get in the way overnight, the hosted route is a fallback, with the free-tier rate limit as the cost.
- PyRosetta interface metrics has no hosted equivalent here, so that item stays blocked.
- The hosted RFD4 request can carry a `metrics` block and `search` options (reward-guided search), and RFD4 can return hotspot conditioning metrics. None of that was exercised.

Free-tier behaviour seen or documented: 429 (rate limited), 503 and 504 (no free worker) are retried by the client. NVIDIA's blog calls the hosted endpoint not recommended for production runs.

## JapanFold smoke results

`scripts/japanfold_smoke.py` runs one tiny job per building block on generic targets (ubiquitin and PD-L1 from PDB 5O45), never HSA. The account rate is US$0.26 per processor-hour; all seven jobs together took the balance from 1100.00 to 1099.98. Job status did not report a per-job cost, so that figure is the balance difference. A pass means the job succeeded and returned results, not that the output is any good.

| Block | Model id | Result | Time |
| --- | --- | --- | --- |
| Fold | `esmfold2` | Passed | 32 s |
| Fold / complex | `boltz2` | Passed, with a confidence file | 32 s |
| Embed | `esmc-300m` | Passed | 15 s |
| Design | `rfd4-binder` | Passed on the second try, 2 designs, ranked | 32 s |
| Design | `rfd3-binder` | Passed | 61 s |
| Design | `pxdesign-binder` | Passed (backbone only, no sequence) | 22 s |
| Design | `protein-anything` (BoltzGen) | Passed | 116 s |

Notes for real runs:

- `pdb:5O45` is accepted as a target name, so nothing needs pasting.
- The RFD4 contig uses the file's own `label_seq_id` numbering, which is not the PDB numbering. 5O45 chain A is numbered 1 to 129 there, so `A17-131` was refused with a free 400 and `A1-129` ran. For 7DJN, check the numbering before writing a contig or hotspots.
- RFD3 accepted `A17-131` on the same entry, so the two models do not read residue numbers the same way. Check each.
- The RFD4 `designed_sequence` includes the target chain, so the binder is the designed-length part; split by chain before QC.
- Designs are ranked by motif and chain count, not by confidence. Refold with Boltz-2 or OpenFold3 and read `iptm`.
- The smoke script writes `designs/japanfold_smoke.json`; the second run overwrote the first, which is why it shows only the RFD4 case.
- A second run through the flow tools (`scripts/provider_smoke.py`) took longer because it includes the wait and download: esmfold2 22 s, boltz2 complex 18 s, esmc 34 s, rfd4 56 s, rfd3 61 s, pxdesign 71 s, boltzgen 173 s.
- `/v1/cluster` reports live queue load (jobs queued and running, accounts waiting, online agents), and `/v1/models` limits include `bc2_*` BindCraft2 keys although no BindCraft2 model is listed yet.

## Tamarind, Rowan, InXBio and the H100 box

What each one can do, measured where marked. Details and limits per route are in `docs/provider_matrix.csv`.

| Provider | Measured today | Not measured | Watch out for |
| --- | --- | --- | --- |
| Tamarind | One esmfold job (ubiquitin): complete about 9 minutes after submit, mostly queue. `validate-job` accepts a bare sequence for 4 of 10 probed tools; the other 6 need more settings | Everything else in the 404-tool catalog, including Proteina-Complexa, BindCraft2, BoltzGen | 10 jobs a month, and 1 is used. A free `validate-job` call does not spend a job. The submit reply is plain text, not JSON |
| Rowan | Protein co-folding ran to completion (79 s, 3.27 credits). The MSA workflow was refused: "upgrade your subscription" | `protein_binder_design`, `protein_md` and the rest of the 40 enabled workflows | A `max_credits` of 3 stopped the first co-fold at 3.07 credits; use at least 20. `whoami()` through the SDK shows 0 credits while the web UI shows the org balance |
| InXBio | Tool list through the MCP (53 tools, including BindCraft2, RFdiffusion3, RFD4, Boltz-2, Chai-1) | Any job | US$50 shared by the team; MCP tools need the key as an `api_key` argument |
| H100 box | BindCraft runs natively (conda env `BindCraft`, `/data/bindcraft`). A reduced-settings run on 7DJN chain A with no hotspots made 4 trajectories in 1 h 30 min and accepted 2 designs. One trajectory is about 40 minutes plus 13 minutes of validation | A full-settings run, RFdiffusion (only output files from earlier today exist) | One GPU. It showed 60% use from another process when checked, so expect contention. Run it in tmux. Usage notes are in `docs/nebius-h100-bindcraft.md` |

## Provider matrix and heatmap

Built by `scripts/provider_matrix.py` from the live catalogs, the flow catalog and the smoke results in `designs/provider_smoke.jsonl` (written by `scripts/provider_smoke.py`) plus `designs/provider_smoke_manual.jsonl` for the two jobs run by hand.

| File | What it holds |
| --- | --- |
| `docs/provider_matrix.csv` | One row per route: capability, model, access, auth env var, cost, quota, rate limit, input limits, status, smoke seconds, evidence level, concurrency hint, fast-lane flag, notes |
| `docs/provider_heatmap.csv` | Capability by provider readiness, 0 to 1 |
| `docs/provider_heatmap_routes.csv` | The best route behind each cell |
| `docs/provider_heatmap_evidence.csv` | How sure each cell is: `measured` (our smoke today), `reported` (another agent or logs), `catalog` (listed, never run), `unknown` (handler written, never run) |
| `docs/provider_heatmap.json` | Both grids plus the scoring constants and formula, for retuning |
| `docs/provider_heatmap.html` | The grid as a coloured page; dashed cells are the uncertain ones |

The score is `status_weight * (0.4 + 0.3 * speed + 0.3 * capacity)`. The weights are our guess, not a measurement. Of the 76 routes, 23 are measured. The biggest uncertainties: NVIDIA binder design (only an unconditioned monomer was run there), the Nebius `reported` and `unknown` cells, the H100 timings (from logs, with a shared GPU), the Tamarind timing (an upper bound), and every limit that comes from a provider's docs rather than a test.

## How to call the workspace

Use the MCP endpoint through `src/proteinrouter/sciai.py`; it handles the upload, manifest and polling steps. The key is `SCIAI_API_KEY` in `.env` and goes in a Bearer header.

| Item | Value |
| --- | --- |
| MCP | `https://sciai.nebius.cloud/mcp` |
| REST | `https://sciai.nebius.cloud/v1` (`/models` lists the catalog, `/operations` lists jobs) |
| Bucket | Private 10 GB, S3 endpoint `storage.eu-north1.nebius.cloud`; results land under the `output_prefix` we pass |
| Budget check | MCP tool `get_account_budget`; shows unlimited budget and no concurrency limit |

Two kinds of model:

1. **Native models** (Boltz-2, OpenFold2 and 3, ProteinMPNN, MSA search): one call with the inputs inline. Pass `wait_seconds` 0 and an idempotency key, then poll the operation.
2. **Scientific-batch models** (most of the rest): upload each input as an immutable artifact, upload a manifest that lists them, then submit with `submit_scientific_run`. Poll with `get_operation`, read with `get_operation_result`.

Gotchas we hit:

- The manifest entry name must be the one the model's contract names (`sequence` for NanoBodyBuilder2, `workload` for ESM2 and AntiFold, `target_sequence` for Mosaic). A wrong name is rejected with a clear message.
- Archives that must be compressed (BoltzGen, Proteina-Complexa) declare `compression: gzip` at upload time.
- Errors can come back as a normal result containing an `error` object, not as a failed call, so check for that key.
- Uploading identical bytes twice returns HTTP 412 `KeyAlreadyExists`; that means the file is already stored and is safe to continue past.
- Larger uploads sometimes drop the TLS connection from Python; a curl fallback is built into the client.
- Cold starts of 10 minutes or more are normal for the first job on a model. Batch work per model.
- A failed or stuck graph holds an admission slot until it is cancelled. Cancel before resubmitting corrected inputs.
- Never retry inference with a new idempotency key after a timeout; reuse the original key.
- Passing validation is not a scientific result, and confidence scores are not measured affinity.

## Blocked items and questions for the organizers

None of these can be fixed from our side. When asking, send the operation ID and error message only, without credentials or private input data.

- [ ] **PyRosetta interface metrics.** Admission fails with "assets: 'bindcraft-tree' is not granted". Can our workspace be granted it? It is the interface scorer for the Stage 1 metrics.
- [ ] **Proteina-Complexa and OpenFold2.** Both fail with a 502 from the eu-south1 cluster ("private input copy: Forbidden" and a `fleet-trust` ConfigMap error). Is this cluster expected to be available to us?
- [ ] **BoltzGen input format.** The campaign archive fails at the configure stage with "scientific artifact leaves its authorized tree". What layout does it expect? An example archive would settle it.
- [ ] **Capacity.** Is there a quota or queue limit on shared compute for parallel overnight runs? The account shows none, but that is not a guarantee.

Open items on our side:

- [x] JapanFold key in `.env` (set; the JapanFold arms have not been run or checked yet).
- [x] Exa key in `.env`.
- [x] JapanFold `rfd4-binder` request format checked by a smoke run; cost is cents per small job.
- [ ] Read the results of the morning's Nebius jobs (AlphaFold3, RFD4, BindCraft, Mosaic, ESMFold2, ESMFold2-Fast, OpenFold3-OpenBind) or rerun them; the flow catalog still lists several as untested.
- [x] Tamarind account claimed (27 Nov), so its key no longer expires. The free plan is still 10 jobs a month.
- [x] Rowan org credits confirmed in the web UI. Rerun co-folding with `max_credits` of 20 or more.
- [ ] Run one InXBio job to learn its real latency and cost; nothing there has been run yet.
- [ ] Smoke NVIDIA RFD4 in binder mode (condition_spec input) so the NVIDIA binder-design cell can be measured.

## Where things live in the repo

Run everything from the repo root with `PYTHONPATH=src`. The repo has no commits yet and everything is untracked.

| Path | What it is |
| --- | --- |
| `.env` | All keys and logins, gitignored; `.env.example` lists the names |
| `src/proteinrouter/sciai.py` | Scientific AI client: MCP calls, artifact upload, manifest, submit, wait |
| `scripts/sciai_smoke.py` | One tiny smoke case per model; `submit [case ...]` runs them, `poll` checks them |
| `designs/smoke_ops.json` | Operation IDs of the smoke jobs, gitignored |
| `src/proteinrouter/japanfold.py` | JapanFold client; the CLI never submits a design |
| `scripts/japanfold_smoke.py` | One tiny JapanFold job per block (`esmfold2 boltz2 esmc rfd4 rfd3 pxdesign boltzgen`) on generic targets |
| `src/proteinrouter/nvidia_nim.py` | NVIDIA hosted NIM client: call with retries, endpoint list, MSA, ProteinMPNN, RFdiffusion and Boltz-2 helpers |
| `src/proteinrouter/nvidia_rfd4.py` | RFD4-Proteina request builder for the hosted endpoint, plus a monomer smoke test |
| `src/proteinrouter/free_providers.py` | Keyless ESM Atlas fold and ColabFold MSA clients |
| `scripts/provider_smoke.py` | One small smoke per provider route, writes `designs/provider_smoke.jsonl` (`--list`, `--only`) |
| `scripts/provider_matrix.py` | Builds `docs/provider_matrix.csv` and the heatmap files from the smoke results |
| `docs/providers.md` | Free and cheap providers beyond the main ones: what was checked, what was dropped and why |
| `data/structures/` | 7DJN, 8Z8V, 8OI2 |

To rerun one smoke case: `PYTHONPATH=src python3 scripts/sciai_smoke.py submit rfd4`. The case names are the `case_` functions in that script.
