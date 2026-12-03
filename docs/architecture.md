# ProteinRouter v0.2 — Architecture Specification

**Status:** Draft for architectural review  
**Date:** 2026-11-30  
**Scope:** Self-hostable workflow runner, provenance ledger, lineage/fork substrate, and multi-agent coordination layer for small computational structural-biology teams (2–10 people + their coding agents).

---

## 1. Design Thesis & Scope

### 1.1 What problem we are actually solving
Post-mortem reconstruction of the 24-hour Mainz binder campaign (`docs/research-synthesis.md`) and 2025–2026 multi-agent systems research show a sharp split between perceived pain and real bottlenecks:

1. **Provenance loss & silent state corruption (Primary Pain):** 40–45% of follow-up agent calls were rework caused by unrecorded model parameters, `rank_0` confidence paired with `model_4` coordinates, cached blanks parsed as `0.0`, four colliding candidate-naming schemes, and selection rules changed without versioned diffs.
2. **Dark-matter local compute (Agent Bypass):** Whenever a team's shared runner lacked a CPU scorer (`Aggrescan3D`, `ipSAE`, `RMSD`, `Ramachandran`) or exposed a 2,000-line passive doc instead of compact tools, agents wrote ad-hoc local scripts whose inputs, code hashes, and failure modes vanished inside individual laptop transcripts.
3. **Inter-teammate & inter-agent context loss:** Biologists held domain judgment (epitope selection, FcRn/Sudlow exclusions, positive/negative controls) while coding agents executed pipelines on isolated machines. Pasting chat blocks into group messaging apps acted as a lossy, unindexed message bus.
4. **Provider heterogeneity over raw compute scarcity:** Compute spend was ~1% of budget (~$11 of ~$1,100), whereas silent provider traps (weak default sampling, crop-only validation false positives, undocumented payload caps, early-returning poll endpoints) cost hours. Routing is valuable specifically as **budget-capped spillover + preflight trap prevention**, not credit arbitrage.

### 1.2 Core value proposition
ProteinRouter is a **single-command self-hostable team anchor** where:
- One teammate starts the server on a laptop, home server, or lab VM with the team's `.env` keys and SSH GPU boxes configured once.
- Teammates and any coding harness (Claude Code, Cursor, Codex, Gemini CLI) connect via **MCP** and a **live browser dashboard**.
- Every GPU API call, SSH GPU job, and registered local CPU script lands in **one content-addressed provenance graph**, keyed by canonical sequence hash, calibrated against explicit positive/negative reference sets, and annotated with **typed decision traces** (`phase`, `choice`, `reason`, `alternatives_skipped`, `citations[]`).

### 1.3 Non-goals (v0.2)
- Reselling hosted GPU compute or multi-tenant SaaS billing.
- Replacing Git, Nextflow, or Slurm for massive enterprise omics pipelines.
- Hands-on lab automation (any later assay or export join stays behind screening gates and human approval).

---

## 2. Why Python — and How to Make It Feel Smooth

### 2.1 Self-hostability constraint
In a hackathon, iGEM team, or academic spinout, requiring `docker-compose` with Postgres + Redis + Node/Next.js build steps kills adoption before the first job runs. Python is already on every bioinformatics machine and inside every agent sandbox.

### 2.2 Stack architecture ("Zero-Infra Python, Smooth UX")
We keep the **deployment footprint to a single Python >=3.11 process** (`uv run proteinrouter serve` or `python3 -m proteinrouter.flow serve`), while upgrading three internal bottlenecks that make naive Python web apps feel clunky:

| Layer | v0.1 (Current) | v0.2 Target | Why it feels smooth & stays trivial to self-host |
| --- | --- | --- | --- |
| **Runtime & Packaging** | Python >=3.11 stdlib only | Python >=3.11 core, **zero required runtime packages** (decided). Plotting libraries such as matplotlib stay in the scripts a team runs through `proteinrouter exec`, so a figure lands in the store without the server importing them. | Clones and runs in <2 seconds anywhere (`python3` or `uvx`), zero native compile issues on macOS/Linux/WSL. |
| **Canonical Storage** | Flat `runs/<id>/*.json` + duplicated `.npz`/`.cif` files | **Immutable JSON records** (git-friendly) + **`sha256` Content-Addressed Store (`runs/_cas/`)** | Eliminates 650 MB duplicate PAE/PDB bloat; immutable JSON files can be committed or pushed to a Git repo directly. |
| **Query & Graph Index** | Directory `stat()` scan on `GET /runs` | **Derived SQLite index (`sqlite3` stdlib, `WAL` mode + `FTS5`)** | Built into Python stdlib; gives <1 ms filtering by candidate sequence, lineage parent, metric gate, or full-text decision search without running Postgres. Rebuildable from JSON records at any time (`flow reindex`). |
| **Live Transport** | Threaded HTTP/1.1 + SSE (`events.py`) | Keep **SSE + optimistic UI** + JSON-RPC **MCP (stdio + Streamable HTTP `/mcp`)** | SSE already streams cleanly through reverse proxies and Cloudflare tunnels without WebSocket proxy headaches. |
| **Frontend Dashboard** | Single-file `static/dashboard.html` (~3.1k lines vanilla JS) | Modular zero-build files in `static/` (decided). A paid hosted product can replace this later without changing the ledger. | Instant page loads, keyboard-driven candidate table, interactive DAG + fork modal, inline 3D viewer (`Mol*` / `3Dmol.js` lazy-loaded on structure click) without requiring `npm install` to run the server. |

---

## 3. Multi-Agent Collaboration Principles (From 2025–2026 Swarm Literature)

Recent empirical studies on collaborating LLM agent swarms directly explain why ad-hoc multi-agent setups fail and dictate concrete substrate rules for ProteinRouter:

### 3.1 Substrate-centric stigmergy over chat message-passing
- **Research basis:** *ScaleMAS: Scaling Multi-Agent Intelligence with Substrate-Centric Coordination* (Qi et al., Oct 2026, [arXiv:2610.16120](https://arxiv.org/abs/2610.16120)); *SwarmWorld: Stigmergic Technological Evolution* (Aug 2026, [arXiv:2608.26081](https://arxiv.org/abs/2608.26081)); *Unprompted Coordination Through Shared Memory* (Nov 2026, [arXiv:2611.12412](https://arxiv.org/abs/2611.12412)).
- **Finding:** All-to-all debate (`MAD`), rigid central orchestrators (`AOrchestra`), and unbounded shared-context blackboards (`DeLM`) degrade past 4–8 agents due to linear context bloat, diluted signal, and coordinator single-point failures. By contrast, `ScaleMAS` coordinates asynchronous agents strictly through a shared datastore with **three bounded operations**—`publish(subtask, artifact, rationale, references[])`, `search(query) -> top_k`, and `visit(ids)`—scaling cleanly to 128 agents, cutting token burn ~50%, and tolerating 80% per-step agent dropout (matching teammates opening/closing laptops).
- **ProteinRouter rule:** Agents never message other agents. Every agent interacts with the **Substrate API/MCP** using bounded reads (`top_k <= 10` summaries; explicit `visit` for details) and structured writes.

### 3.2 Citation-enforced publishing & decaying peer-citation rank
- **Research basis:** *ScaleMAS* ([arXiv:2610.16120](https://arxiv.org/abs/2610.16120)); *GitHub Copilot Agentic Memory* & *Cloud ex Machina Memory Drift Audit* (`docs/research-synthesis.md`, where 1/3 of agent workaround memories outlived the underlying bug); *Stale Instruction Debt* ([arXiv:2610.30571](https://arxiv.org/abs/2610.30571)).
- **Finding:** In `ScaleMAS`, a `publish` call is **rejected by the substrate** unless every ID in `references[]` exists and the `rationale` explicitly states what each reference contributed. Search combines BM25 lexical relevance with a **decaying citation score** ($s_m \leftarrow s_m + \alpha(1 - s_m)$ on each downstream citation; $s_m \leftarrow \gamma s_m$ decay over time), which surfaced gold evidence 2× more often than uncited notes (85% vs 29% in top vs bottom citation quintile).
- **ProteinRouter rule:** Every `DecisionRecord` and `Note` published to the board **must cite at least one existing `run_id`, `step_id`, `candidate_id`, or `calibration_id`**. Uncited free-floating "tips" are rejected or quarantined as ephemeral scratch notes with a short TTL (`ttl_hours`), preventing stale workarounds from steering later sessions.

### 3.3 Split cognition from consequence via deterministic validation bottlenecks
- **Research basis:** *Towards a Science of Scaling Agent Systems* (Kim & Liu, Google Research 2026, [arXiv:2512.08296](https://arxiv.org/abs/2512.08296)); *MAST: Why Do Multi-Agent LLM Systems Fail?* (Cemri et al., NeurIPS 2025, [arXiv:2503.13657](https://arxiv.org/abs/2503.13657)); *SwarmWorld* ([arXiv:2608.26081](https://arxiv.org/abs/2608.26081)).
- **Finding:** Across 260 configurations (`Kim & Liu`), unchecked independent agents amplified trace-level errors **17.2×** and suffered **24.1% context omission**, whereas validation bottlenecks before aggregation contained amplification to **4.4×** and cut context omission to **8.3%**. In `MAST` (1,642 traces), step repetition (15.7%), reasoning-action mismatch (13.2%), and superficial/incorrect verification (17.3% combined) dominated failures.
- **ProteinRouter rule:** Agents propose declarative specs, forks, and selection rules (*cognition*), while ProteinRouter's deterministic engine executes steps, hashes per-sample artifacts, checks calibration pass rates (`local.calibrate`), and blocks promotion to the canonical candidate panel if required controls or sample-integrity checks fail (*consequence*).

### 3.4 Preserve minority signals via parallel forks + empirical critics (never LLM consensus debate)
- **Research basis:** *Understanding Communication Failures in MAS* (Pitre et al., Oct 2026, [arXiv:2610.32060](https://arxiv.org/abs/2610.32060)); *Talk Isn't Always Cheap* (Wynn et al., [arXiv:2509.05396](https://arxiv.org/abs/2509.05396)); *The Virtual Lab* (Swanson et al., *Nature* 2025); *Towards an AI Co-Scientist* (Gottweis et al., [arXiv:2502.18864](https://arxiv.org/abs/2502.18864)).
- **Finding:** Multi-round conversational debate suppresses correct minority ideas as group size grows (rescue drops from 7.9% at 3 agents to 2.5% at 7 agents, ending at ~90% confidence on wrong answers). Conversely, grounded evidence retrieval cuts failure rates from **74.6% to 36.4%**, and both *Virtual Lab* (specialist agents + Scientific Critic) and *AI Co-Scientist* (asynchronous hypothesis generation + pairwise evaluation against experimental constraints) succeed by pitting parallel branches against objective critics/controls.
- **ProteinRouter rule:** Encourage **divergent parallel forks** (`POST /runs/<id>/fork` with `arm` labels, e.g., Site 1 vs Site 5, `RFD4` vs `BindCraft`) and resolve competition solely through **Calibration Sets** (e.g., `ALB8`, `1TF0` ABD, apo crystal baselines) and versioned gate tables—never by asking an orchestrator LLM to summarize chat opinions.

### 3.5 Full execution traces & blast-radius invalidation
- **Research basis:** *TraceElephant* (ACL 2026, [arXiv:2604.22708](https://arxiv.org/abs/2604.22708)); *From Spark to Fire: Error Cascades* (Xie et al., May 2026, [arXiv:2603.04474](https://arxiv.org/abs/2603.04474)); OWASP Agentic Top 10 2026 (`ASI07` / `ASI08`).
- **Finding:** Storing full execution traces (resolved inputs, tool versions, intermediate outputs) improves step-level root-cause localization by **+76%** over output-only logs (`TraceElephant`). Meanwhile, a corrupted hub artifact (like the Mainz `rank_0`/`model_4` mismatch) infects **100%** of downstream steps unless invalidated (`Xie et al.`).
- **ProteinRouter rule:** Persist full resolved step inputs + SHA-256 artifact digests on every step, and support **`POST /artifacts/<sha256>/invalidate` (or `POST /runs/<id>/invalidate`)**, which walks the SQLite dependency DAG and marks every downstream measurement, decision, and panel snapshot as `stale: true` with the invalidation reason.

---

## 4. System Architecture & Data Model

```
┌──────────────────────────────────────────────────────────────────────────────────┐
│                     Teammates & Coding Agents (Any Harness)                      │
│   Claude Code (MCP)  │  Cursor / Codex (MCP)  │  Browser UI (SSE + Same-Origin)  │
└──────────────┬───────┴───────────┬────────────┴─────────────────┬────────────────┘
               │                   │                              │
               ▼                   ▼                              ▼
┌──────────────────────────────────────────────────────────────────────────────────┐
│                  ProteinRouter Single-Process Python Server                      │
│  ┌─────────────────────┐  ┌─────────────────────────┐  ┌──────────────────────┐  │
│  │ HTTP + SSE Handler  │  │ Thin MCP Server (/mcp   │  │ Auth, RBAC, Scrub &  │  │
│  │ (REST + Dashboard)  │  │  & stdio JSON-RPC)      │  │ Screening Gate       │  │
│  └──────────┬──────────┘  └────────────┬────────────┘  └──────────┬───────────┘  │
│             └──────────────────────────┼──────────────────────────┘              │
│                                        ▼                                         │
│  ┌────────────────────────────────────────────────────────────────────────────┐  │
│  │                       Substrate & Execution Core                           │  │
│  │  • Preflight Validator & Quirk Rules    • Capability Router & Breaker      │  │
│  │  • Deterministic DAG Executor           • Calibration & Panel Engine       │  │
│  │  • External CPU Work Registrar          • Blast-Radius Invalidator         │  │
│  └──────────┬──────────────────────────┬──────────────────────────┬───────────┘  │
└─────────────┼──────────────────────────┼──────────────────────────┼──────────────┘
              ▼                          ▼                          ▼
┌──────────────────────────┐ ┌────────────────────────┐ ┌──────────────────────────┐
│ Git-Friendly JSON Ledger │ │ Content-Addressed CAS  │ │ Derived SQLite WAL Index │
│ runs/<id>/record.json    │ │ runs/_cas/sha256/ab/.. │ │ runs/_index/substrate.db │
│ decisions/*.json         │ │ (deduped .cif/.npz/py) │ │ (FTS5 + lineage + rank)  │
│ panels/v<N>.json         │ └────────────────────────┘ └──────────────────────────┘
└──────────────────────────┘
              │
              ▼  (Outbound Compute Lanes)
┌──────────────────────────────────────────────────────────────────────────────────┐
│  Hosted GPU APIs (NIM, JapanFold, SciAI, Rowan, Tamarind, InXBio)                │
│  + Team SSH GPU Nodes (H100 BindCraft)  + Recorded Local CPU Tools (A3D, ipSAE)  │
└──────────────────────────────────────────────────────────────────────────────────┘
```

### 4.1 On-disk layout (`FLOW_RUNS_DIR`, default `runs/`)
Designed so that small JSON metadata can optionally live in a Git repo (`records/`), while heavy binary blobs stay in gitignored CAS and the SQLite index is 100% disposable/rebuildable:

```text
runs/
├── _cas/
│   └── sha256/<2-hex>/<64-hex>        # immutable deduplicated .cif, .pdb, .npz, .a3m, external .py
├── _index/
│   └── substrate.db                   # derived SQLite (WAL + FTS5); rebuilt via `flow reindex`
├── _health/
│   └── lanes.json                     # circuit breaker state
├── _events/
│   └── events.jsonl                   # global append-only event stream
├── campaigns/<campaign_slug>/
│   ├── calibration_sets/<id>.json     # reusable positive/negative reference sets (e.g. ALB8, 1TF0)
│   ├── rules/v<N>.json                # versioned gate & ranking definitions
│   └── panels/v<N>.json               # immutable candidate panel snapshots + diff vs v<N-1>
└── <run_id>/                          # r-<12-hex>
    ├── spec.json                      # submitted declarative spec (or external-work manifest)
    ├── inputs.json                    # resolved inputs (redacted for non-owners if sensitive)
    ├── state.json                     # run & step execution state, provenance, sample manifest
    ├── decisions/
    │   └── d-<8-hex>.json             # typed DecisionRecords anchored to this run
    ├── steps/<step_id>/               # output.json + symlinks/refs into _cas/sha256/...
    └── events.jsonl                   # per-run event log
```

### 4.2 Canonical Entities & Schemas

#### A. Step Provenance & Per-Sample Bundle (Fixes `rank_0` / `model_4` & missing-arg bugs)
Every executed step in `state.json` (and `steps/<sid>/provenance.json`) persists:

```json
{
  "step_id": "fold_candidates",
  "tool": "japanfold.fold",
  "tool_version": "boltz2@2026-11",
  "git_commit": "a1b2c3d",
  "provider_job_id": "jf_01937a8b...",
  "resolved_args_sha256": "9f86d081...",
  "resolved_args": {
    "model": "boltz2",
    "diffusion_samples": 5,
    "recycling_steps": 10,
    "use_msa": true
  },
  "note": "Full-length 7DJN validation; never crop",
  "samples": [
    {
      "sample_rank": 0,
      "is_primary": true,
      "structure_cas": "sha256:4a7d1ed4...",
      "pae_cas": "sha256:8f14e45f...",
      "metrics": {
        "iptm": {"state": "measured", "value": 0.963},
        "ipsae_min": {"state": "measured", "value": 0.834},
        "kd_nm": {"state": "not_measured", "value": null, "reason": "SPR required"}
      }
    }
  ],
  "stale": false,
  "stale_reason": null
}
```

- **Typed Metric Values:** Every metric in candidate scorecards carries `state: "measured" | "not_measured" | "failed" | "stale"`. A filter gate **never** coerces `"not_measured"` or `"failed"` to `0.0` or clash-free; the rule must explicitly state `on_missing: "hold" | "fail"`.
- **Sample-locked pairing:** `local.ipsae` and `local.self_consistency` verify that `structure_cas` and `pae_cas` belong to the same `(run_id, step_id, sample_rank)` tuple unless explicitly overridden, making the `rank_0`/`model_4` bug structurally impossible.

#### B. Sequence-Keyed Candidate Identity (Fixes the 4-ID-system chaos)
Every protein sequence entering or leaving a step is normalized (uppercase, stripped whitespace, chain-split) and hashed:
- **`candidate_id`:** `seq_<sha256(normalized_sequence)[:16]>` (canonical primary key across the entire workspace).
- **`aliases`:** `[{"namespace": "panel_v2", "label": "HSA_01"}, {"namespace": "screen", "label": "HIT_002"}, {"namespace": "rfd4_s8000", "label": "c1_d7"}]`.
- Caches, deduplication, and assay joins key **exclusively on `candidate_id`**, never on mutable human labels. Resolving any alias via API/MCP returns the canonical `candidate_id` and its full alias history.

#### C. Run Lineage & Fork (`parent_id`)
`spec.json` and `state.json` gain optional lineage fields:
```json
{
  "parent_run_id": "r-bfa4edfc21d7",
  "parent_step_id": "crop_target",
  "fork_intent": "same_question_swap_generator",
  "fork_diff_summary": "Replaced h100.bindcraft with japanfold.design_rfd4 on identical cropped 7DJN Site 1 hotspots"
}
```
`POST /runs/<id>/fork` clones `spec.json` and `inputs.json`, sets `parent_run_id`, optionally reuses finished upstream step outputs via CAS hashes (so cropping or MSA isn't recomputed), applies caller overrides, validates, and enqueues the forked run.

The store is a database of JSON records, not a Git repository. The operations people expect from Git are still first-class, under our own names:

- **Branch.** A fork with a `branch` slug. Several branches can share a parent.
- **Clone.** `flow bundle` exports a campaign (records plus the CAS objects they cite) so another machine can import it. The copy is a new workspace, not a live shared checkout.
- **Merge.** A merge record names two parents and an explicit resolution: which candidate ids are kept, which metrics conflict, and who resolved them. Nothing is merged by guessing.
- **History.** `parent_run_id` is the ancestry. A branch can be read back to its root.

#### D. Typed Decision Record (The core differentiator)
Stored under `runs/<id>/decisions/d-<hex>.json` (or `campaigns/<slug>/decisions/`) and indexed in SQLite `FTS5` + citation graph:
```json
{
  "id": "d-7c91e2a0",
  "created_at": "2026-11-30T01:15:00Z",
  "author": "bene",
  "agent_harness": "claude-code",
  "phase": "epitope_selection",
  "choice": "Switch primary production target from Site 5 (IIB) to Site 1 (IIA/IIB groove)",
  "reason": "Site 1 achieved 13/30 validated hits vs 1/25 on Site 5 and remains 23.5 A disjoint from FcRn.",
  "alternatives_skipped": [
    {"option": "Site 5 (IIB)", "why_skipped": "1/25 hit rate under identical RFD3 + Boltz-2 validation"},
    {"option": "Unconstrained whole-albumin", "why_skipped": "20/20 severe steric overlap"}
  ],
  "citations": [
    {"ref": "run:r-81ac02f190ab", "contribution": "Site 1 pilot hit rate 13/30"},
    {"ref": "run:r-44de9100bc12", "contribution": "Site 5 pilot hit rate 1/25"}
  ],
  "rule_kind": "campaign_decision",
  "ttl_days": null,
  "superseded_by": null
}
```
- **Substrate citation check (`ScaleMAS` rule):** `POST /decisions` rejects any record whose `citations[]` is empty or references a non-existent `run:`, `step:`, `cand:`, or `cal:` ID, or omits `contribution`.
- **Operational quirks vs scientific decisions:** When an agent records a provider quirk (`rule_kind: "provider_quirk"`, e.g., *"Endpoint X times out above 50 items"*), it carries a mandatory `ttl_days: 14` and must cite the failing `run_id`, preventing permanent superstition memories.

#### E. External Work Registration & Tool-Gap Reporting (Fixes Agent Bypass)
When an agent needs a custom Python calculation (a contact script, a charge curve, a matplotlib figure) not yet in `catalog.py`:

- **`proteinrouter exec -- python score.py`** is the path that records the run by running it. It hashes the script, captures stdout, the exit code, and new files, and writes a `kind: "external-local"` record. Matplotlib and the rest of a team's usual scientific Python stay inside that script. The server does not import them.
- **`POST /runs/external`** registers work that already happened: `command`, `script_cas`, environment, `input_cas[]`, `output_cas[]`, and per-candidate metrics. It does not re-run the script.
- **Agent hook.** A project hook on the coding agent's shell tool watches finished commands. If the command ran Python and was not `proteinrouter exec`, the hook registers that finished result itself: script hash, argv, exit code, and the stdout already in the tool result. It does not run the script a second time. If the server is unreachable, the hook appends one line telling the agent to register the run. The hook ships with the repo so a teammate's agent installs it with the project, rather than each session inventing the reminder.
- **`POST /catalog/gaps`:** Structured endpoint for agents to log `{wanted_capability, why_existing_tools_failed, fallback_used_run_id}` so the team lead sees exactly which local/GPU wrappers to promote into `catalog.py`.
- **Script proposals.** `POST /catalog/proposals` names a succeeded external script (`name` `script.<slug>`, summary, `reads`, `returns`, a concrete `fixture`, and `proved_by`). The file lands under `runs/_proposals/` as **proposed**. A spec cannot call it. A different person accepts it with `POST /catalog/proposals/<name>/accept`. It then appears in the catalog as **untested**, with cost 0, `requires_approval` false, and no gate. The runner writes the recorded bytes to the step directory and runs them with `python -I`, passing the step arguments as one JSON object on stdin. Stdout must be one JSON object with the declared fields. The child process does not receive API keys. A later run whose arguments are the fixture marks the tool `ok`. The person who proposed it cannot accept it, and the body cannot set a cost, an approval, or a gate.

#### F. Calibration Sets & Versioned Panel Rules
- **`CalibrationSet`:** First-class list of known positive binders (e.g., `ALB8`, `1TF0` ABD) and negative controls with expected behavior. Any scorer step can bind `calibration_set_id`, enforcing **matched model settings** (`diffusion_samples`, `recycling_steps`, `use_msa`) between candidates and controls.
- **`PanelRule` & `PanelSnapshot`:** Selection gates (`ipSAE_min >= 0.61`, `unpaired_cys == 0`, `palmitate_delta_iptm >= -0.15`) are saved as `rules/v<N>.json`. Running `POST /campaigns/<slug>/select` produces an immutable `panels/v<N>.json` with an automatic diff against `v<N-1>` (which `candidate_id` entered/exited and which gate caused it).

---

## 5. Agent-Native Discovery Surface (MCP + Preflight Guardrails)

Empirical tool-use studies (`O12`: [arXiv:2605.24660](https://arxiv.org/abs/2605.24660), [arXiv:2606.16364](https://arxiv.org/abs/2606.16364)) show that exposing 60+ raw tools or a 2,000-line markdown file degrades tool selection and causes local-script bypass. ProteinRouter v0.2 exposes **one thin MCP server** (`python3 -m proteinrouter.flow mcp` over stdio, plus `/mcp` Streamable HTTP) with **8 high-signal verbs**, each written with explicit *"Use when / Do NOT use when"* descriptions:

1. `substrate_search(query, kind?, limit=8)` — BM25 + citation-weighted search across runs, candidates, calibration sets, and decisions. *Use before starting any new design, scorer, or script.*
2. `substrate_visit(refs[])` — Fetch full provenance, metrics, and downstream citers for up to 8 `run:`, `cand:`, `dec:`, or `cal:` IDs.
3. `find_capability(goal, modality?)` — Returns matching routed capabilities and top `ok`/`untested` tools (max 7 results) with cost, live breaker health, and known quirks.
4. `validate_spec(spec, inputs?)` — Runs structural validation **plus preflight scientific lints** (warns on crop-only validation without full-chain follow-up, weak Boltz-2 sampling defaults, unresolved PDB residue gaps, and unmatched control settings).
5. `submit_run(spec, inputs?, idempotency_key)` — Enqueues a validated spec (or returns existing run on replay).
6. `fork_run(parent_run_id, patch, fork_intent)` — Branches an existing teammate/agent run with step-cache reuse.
7. `publish_decision(phase, choice, reason, citations[], alternatives_skipped[])` — Records a citation-checked decision or provider quirk on the shared board.
8. `register_external_run(name, script_path_or_sha, inputs, outputs, candidate_metrics?, gap_note?)` — Logs local CPU scripts/plots into the shared provenance graph when no catalog tool fits.

---

## 6. Security, Ownership & Biosecurity Governance

### 6.1 Team token model & ownership (`server.py`)
- Named tokens (`FLOW_API_TOKENS=mark:<tok>,bene:<tok>,megat:<tok>`) authenticate both HTTP and MCP calls.
- **Shared read and shared edits.** Any teammate token can read the graph, fork a run, approve a waiting step, cancel a run, and mark a result stale. The actor's token name is stored on the event.
- **Delete is separate from stale.** Marking a run stale keeps it on disk and flags what depends on it. Deleting a run removes it. Delete is admin-only, off unless `FLOW_ALLOW_DELETE=1`, and the request must repeat the run id so a mis-click cannot do it. Cancelled runs stay in the ledger.
- **Secret & PII scrubbing (`engine.py`):** Scrubbing covers `KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|IBAN|CLAIM_URL` across logs, errors, events, and validated specs/decisions before persistence.

### 6.2 Biosecurity & target governance (`catalog.py` `GATES`)
- **Target provenance:** Runs record target PDB/UniProt accession or sequence hash at submission.
- **Export-style screening gate (`biosecurity_screen_configured`):** Tools that would export final construct tables declare `gate="biosecurity_screen_configured"` and `requires_approval=True`, so they need a configured `FLOW_SCREENING_URL` plus explicit human sign-off before they run.

### 6.3 Verified handoff & archive export (`flow bundle`)
`python3 -m proteinrouter.flow bundle --campaign <slug> --out handoff.zip` produces a self-verifying archive containing:
- Canonical `candidates.csv` + `panel_v<N>.fasta` (guaranteed sequence-to-PDB match check),
- Referenced CAS structures/plots (with manifest checksums—zero missing `data/japanfold/` surprises and zero `.venv` bloat),
- Auto-rendered `METHODS_AND_DECISIONS.md` compiled directly from the citation graph and rule changelog.

---

## 7. Implementation Phases

1. **Phase 1 — CAS, SQLite Index & Bulletproof Step Provenance (`engine.py`, `cas.py`, `index.py`):**
   - `sha256` CAS deduplication, per-sample `samples[]` locking structure + PAE, resolved args + versions in `state.json`, typed `MetricValue` (`measured | not_measured | failed`), sequence-hash `candidate_id` + alias table, actor recorded on cancel and approve, delete admin-only with a typed confirmation.
2. **Phase 2 — Substrate Coordination: Decisions, Citations, Forks & External Runs (`substrate.py`, `server.py`):**
   - `POST /decisions` with `ScaleMAS` citation validation + decaying citation rank + `FTS5` search; `POST /runs/<id>/fork` with upstream CAS cache reuse; `POST /runs/external` + `POST /catalog/gaps`; blast-radius `invalidate`.
3. **Phase 3 — Thin MCP Server, `exec`, and the shell hook (`mcp.py`, `spec.py`, local tools):**
   - 8-verb MCP server (`stdio` + `/mcp`), `proteinrouter exec`, the shell hook that registers a finished Python command, preflight lints (crop-only, weak Boltz-2 defaults, residue gaps), promote `local.aggregation` and `local.ipsae` to `ok` with synthetic fixtures, add pure-Python `local.ramachandran` and local Smith-Waterman `local.identity`.
4. **Phase 4 — Dashboard v2 & Verified Handoff Bundle (`dashboard.html` / UI, `bundle.py`):**
   - Cross-user lineage/fork graph view, candidate comparison matrix with calibration overlays, decision timeline inspector, and `flow bundle` exporter.

---

## 8. Decisions (locked 2026-11-30)

- **Q1. Runtime stays stdlib.** Locked. Matplotlib and the rest of a team's scientific Python run inside `proteinrouter exec` scripts. They are not dependencies of the server. A hosted product can add a web framework later by wrapping the same ledger.
- **Q2. Dashboard stays zero-build.** Locked. Replace `static/` when a paid product needs it. The HTTP API does not change to do that.
- **Q3. Records are JSON in SQLite, with Git-shaped operations.** Locked. The server does not drive Git. Branch, clone, merge, and history are substrate operations (section 4.2.C).
- **Q4. `proteinrouter exec` plus a shell hook.** Locked. `exec` records a script by running it, including a matplotlib script. The project hook registers a finished Python command that bypassed `exec`, using the stdout the agent already captured. It does not run the script a second time.
- **Q5. An official panel requires a matched calibration set.** Locked. Exploratory runs stay open. Naming a candidate set as the official panel is refused when the cited controls are missing or were scored with different settings.
- **Q6. Any teammate can edit a live run. Only an admin can delete one.** Locked. Delete is off unless `FLOW_ALLOW_DELETE=1`, and the request must repeat the run id. Marking a result stale is the normal correction, and any teammate can do it. The actor is always recorded. Cancelled runs stay in the ledger.
- **Q7. Prove the ledger on synthetic fixtures.** Locked. The tests reproduce the failure shapes: two sequences under one display name, a structure and a confidence matrix from different samples stored as one result, a blank metric read as zero, a panel refused for lack of matched controls, and a decision refused for lack of a citation. Fixtures use short generic sequences already in the unit tests. The archived campaign, its transcripts, and `hackdata/` stay out of the repo and out of agent context.

---

## 9. Status (2026-12-02)

The ledger in `src/proteinrouter/flow` is the product. The page at `/` is the ledger dashboard in `static/dashboard.html`.

### Done

- Step provenance: resolved args, artifact hashes, tool version, provider job id, and structure/PAE pairs locked by sample rank. A blank metric stays `not_measured`. A measured zero stays zero.
- Content-addressed store under `runs/_cas`, and a SQLite index that can be rebuilt with `proteinrouter.flow reindex`.
- Forks. `POST /runs/<id>/fork` copies an unchanged finished step and records `parent_run_id`, `fork_intent`, and an optional `branch` slug. `GET /runs/<id>/history` walks `parent_run_id` back to the root.
- Routing follows the machine. A lane is used only when its credential is set (`JAPANFOLD_API_KEY`, `NVIDIA_CLOUD_API_KEY`, `SCIAI_API_KEY`, or `H100_SSH_HOST`). `FLOW_LANE_ORDER` replaces the default order. Folding stays on Boltz-2. `binder_design` is only `h100.bindcraft`. A capability with no configured lane fails before any provider is called.
- Citation-checked decisions. An empty citation, a missing contribution, or a `run:` id that is not in the index is refused. A provider quirk needs `ttl_days`. Citing a stale run is refused.
- Citation rank. `GET /search` and `substrate_search` rank runs, decisions, candidates, and calibration sets. A live decision within 3 hops applies `s = s + 0.5 * (1 - s)`, then the score halves every 14 days. A stale decision adds no rank and does not carry a later hop.
- Invalidate. The run stays on disk. Every other run that shares its artifact bytes is marked stale, with `stale_because` set to the invalidated run. Decisions that cite the invalidated run or those sharing runs are marked stale. A campaign panel whose text cites one of those runs is marked stale in place. The response includes `stale_runs` and `panels`. Files stay on disk.
- Calibration sets, versioned gate rules, and immutable panel snapshots under `runs/campaigns/<slug>/`. `GET /campaigns`, `GET /campaigns/<slug>/calibration-sets`, `GET /campaigns/<slug>/rules`, and `GET /campaigns/<slug>/panels` list what is stored. An unknown slug is 404. An empty collection is an empty list. Version 1 has an empty diff. A later version names who entered, who exited, and the gate: the last gate passed, the first gate failed, or `not_in_pool`. `on_missing: hold` does not fail a gate on an unmeasured metric. A measured miss still fails it. A missing calibration set, or controls scored with different settings, is refused. `POST /panels` is unchanged.
- Alias table. A display label is stored on `candidate_id`. `GET /aliases` lists them, and `GET /aliases/resolve` returns the canonical id and the full alias list. One label in a namespace cannot name two sequences.
- Substrate `bundle`, `clone`, and `merge` on the command line. Clone checks every checksum before it writes, assigns new run ids, and rebuilds the destination index. `reindex` also loads decision records that live only under `campaigns/<slug>/`. A merge is stored only when the resolution names every measured conflict.
- External work. `POST /runs/external` records a finished command. `proteinrouter.flow exec` runs a command once and records it. The shell hook posts a finished Python command without running it again.
- MCP. `proteinrouter.flow mcp` and `POST /mcp` expose eleven tools. The original eight are search, visit, find a capability, validate, submit, fork, publish a decision, and register an external run. Search accepts kinds `run`, `decision`, `candidate`, and `calibration`. Three read-only tools follow them: `run_history`, `list_campaign`, and `resolve_alias`. `bundle`, `clone`, and `merge` stay on the command line.
- Preflight warnings on validate: crop-only checks, weak Boltz-2 settings, a skipped residue range, and controls scored differently. The spec stays valid.
- Actors. Cancel stores `cancelled_by`. Approve stores `approved_by`.
- Admin delete. Off unless `FLOW_ALLOW_DELETE=1`. Only names in `FLOW_ADMINS` may delete, and the body must repeat the run id. Cancelled runs stay. A deleted run marks decisions that cited it stale.
- Catalog gaps. `POST /catalog/gaps` records a missing capability and the fallback run.
- Script proposals. A succeeded external script can be proposed as `script.<slug>`. It is not callable until a different person accepts it. The accepted tool has no cost, no approval, and no gate, and it stays untested until a run uses its fixture.
- Local scorers. `local.aggregation` and `local.ipsae` are `ok` on synthetic fixtures. `local.ramachandran` and Smith–Waterman `local.identity` are pure-Python tools in the catalog.
- Ledger dashboard. `/` and `/dashboard` serve `static/dashboard.html`. It lists runs, draws the fork tree and the workflow, and downloads a run as a zip. The same file is what a public reverse proxy should front when `FLOW_PUBLIC_URL` is set.
- Evaluation brief. `/about` serves `static/about.html`: a short public page for agents and humans deciding whether ProteinRouter fits, separate from the large operating skill at `/skill`.
