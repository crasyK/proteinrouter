# Research synthesis: swarm of 22 Haiku agents (20 reported)

Supersedes the conclusions in `hackathon-evidence.md` where they differ. Full per-agent reports (evidence tables, quotes, URLs) are in the session scratchpad under `swarm/` (D2–D8, O1–O10, O12–O14). No credentials or personal data are quoted here.

**Coverage gaps.** Two agents did not report. D1 (first half of session 01, ~15:24–21:00 UTC: epitope work, InXBio setup) and O11 (biosecurity and governance) were stopped by the model's biology safeguard and were not redone. So the biosecurity picture is empty and the first ~5 hours of the main session are unanalysed. O13 (vendor threat map) and O14 (compute cost and limits) were run afterwards; see the two sections below.

Tags: [V] verified on a primary source or file, [S] snippet only, [U] unverified. Hypotheses H1–H6 are from `swarm/BRIEF.md`.

## Verdict by hypothesis

| | Verdict | Strongest evidence |
|---|---|---|
| H1 provenance and decision trace get lost | **Strongly supported** | See "Provenance" below. Also Galaxy preprint: unsupervised agents "leave no verifiable provenance" [V]; a public design-competition write-up rebuilt its funnel from provider archives because rejection reasons were never exposed [V] |
| H2 cross-provider routing is a real pain for a small team | **Mostly not supported** | LLM gateways already do failover and none of them routes bio jobs [V]. Chat had 0 "where do I run this?" messages. Compute pain in user accounts is Colab quota and GPU downgrades (13/43 accounts, all single-provider) [V]. Competition sponsors pool credits [V]. Narrow real need: shared budget cap, job ownership, and "if the free queue or 429 persists, use the paid endpoint within a daily cap" |
| H3 agents bypass a router that lacks a tool | **Supported, but visibility matters more than capability gaps** | Aggrescan3D reimplemented locally; one team's transcripts show 118 of 411 pushes skipped a hook [V]; tool-description quality drives selection (10x usage change from rewriting descriptions) [V]; reword-only fixes recover at most 23% of failures, enforcement-side fixes 59–91% [V] |
| H4 knowledge from one agent session never reaches teammates' agents | **Supported, partly being built by vendors** | Claude Code memory is individual-only (open feature request since 2026-03) [V]; Devin memory personal [V]. But GitHub Copilot shared repo memory (preview, citation-checked, expires after 28 days) and Anthropic Managed Agents org-scoped memory (API only) exist [V]. Open niche: cross-harness, reviewed, provenance-carrying rules |
| H5 self-deployable team board is wanted and paid for | **Weak** | No source states willingness to pay for coordination software. Academic free tiers are the norm. Self-deploy already exists in vendors (BioLM hub, NIM containers, Boltz on-prem) [V]. Precedent for OSS plus hosted plus services is strong (services is the most common OSS revenue line, 63% of companies) [V] |
| H6 git-like run lineage is needed and not already covered | **Partly contradicted** | Lineage for agent sessions and pipelines exists (see "What already exists"). Not found anywhere: a typed decision trace (phase, choice, reason, skipped), a per-person team board with forks across providers, local and GPU lanes in one record |

## Provenance: what actually broke (H1)

Quantified from the agent histories, archive and logs.

- **Rework.** In the handoff session, ~40–45% of 405 tool calls were rework: script fixes, reruns, recomputation after lost data [V, D3].
- **21 handoff errors** logged, e.g.:
  - The master scorecard silently lost all FcRn results (`fcrn_tested=no` for 75 designs).
  - "0.39–0.89 over 5 seeds" was really 3 seeds in 5 runs.
  - "20/20 hold" hid two collapses.
  - `data/japanfold/` was missing, so pose and fold RMSD became impossible for new designs, and 12 of 52 paid folds failed.
  - The shipped `.venv` was a Windows venv in a macOS handoff.
- **Stale submission** at 00:23: 15 of the top 25 designs were missing. Labels are reassigned on every build (`HSA_binder_20` was a different 70-aa design at 00:22 and a 67-aa design at 02:26) [V, D2].
- **Silent pass-throughs**, found only at 03:50: missing developability data counted as clash-free, and a filter passed any design with no self-consistency value [V, D2].
- **Name-keyed storage.** 160 RFD4 design names repeat across four result files with different sequences; final structures were written unconditionally by name; caches are keyed by name, not sequence; a competition table survives only in logs [V, D6]. Four ID schemes; the name map agrees with the submission for 0 of 19 [V, D6].
- **Chain of evidence.** For 20/20 submitted candidates it holds back to the validation job, then breaks at the generation job (never stored), the submission table (no job id column), and cached rows (no id, blank ipTM on 36 of 46) [V, D6]. No billing record exists; the stated per-job price does not reconcile with the stated remaining balance [V, D6].
- **Lessons recur because they live in prose.** Under-sampling caused false negatives three times despite being documented [V, D6].
- **Rules changed after results.** Gate 8 was added after the fatty-acid run finished and the deck does not say so; methods.md says the second judge was not a filter, the deck uses it as one and it removed five designs [V, D7]. Selection rules need versions and timestamps.
- **Traceability of the pitch.** Untraceable deck claims: hit rates (749/1080, 73/262), the FcRn footprint split, slide-7 thresholds. No compute cost or time by provider is stated anywhere in the final package [V, D7].
- **Subagent results.** Subagent answers were mostly accurate. Errors came from the main agent's recall (Aggrescan values off by about one unit), from workflow output truncated to 8,140 of ~30,100 characters and never reopened, and from one agent answering from memory yet rating itself "medium" confidence [V, D4].
- **Disputed.** The "BindCraft held the H100 for 7.5 h" figure: the runner log shows ~4 h elapsed at 03:08 against a 4 h cap [V, D2]. Treat 7.5 h as unconfirmed.
- **Corrected from the earlier doc.** The router/portal episode (D3): the agent grepped for router terms, got six hits including the handoff file, opened none, and told the user it found nothing. The user's text never names a router. So "the router was not discoverable" is not established; "the agent did not read its own hits" is.

## What already exists (H6, and the competitor map)

All primary-source verified unless tagged.

- **Chaperone** (RosettaCommons, MIT, created 2026-10-12, 181 stars, pushed 2026-11-18): chains RFD3, MPNN, Boltz-2, AF3 as blocks with structure lineage between blocks; local, Slurm or cloud; 14 agent skills. Closest open-source competitor. Its preprint claims 86% fewer tokens and 64% lower GPU cost versus baseline agents (vendor claim).
- **T-REX** (MIT, 26 stars): ResultRecords, design lineage, queue-admission decisions and LLM-call audits, local planner, Slurm workers. Closest to a run and decision trace.
- **Artisan** (UW IPD): provenance-first Prefect engine with content-addressed artifacts built for protein-design campaigns; BSD-3, early (4 stars).
- **Ovo** (MSD): multi-user design platform with a SQL store and a Nextflow CLI.
- **Ariax CLI** (Oct 2026): hosted design tools plus a shared workspace driven by the user's own coding agent.
- **Tamarind Assay Portal** (2026-04): design-to-assay ordering with Adaptyv and Ginkgo.
- **Agent session capture:** Entire CLI (MIT, 5.4k stars, pushed 2026-11-28) stores transcripts as git objects with commit trailers; git-ai uses `refs/notes/ai`; agentgit has fork and diff.
- **Pipeline lineage:** Nextflow lineage with an `AgentRun` type (experimental); DVC experiments as hidden git refs with `exp branch`; TRACE (Apache-2.0, W3C PROV, MCP) is a decision-provenance schema.
- **Gone or gated:** Neptune shut down 2026-03 and deleted data with no export; W&B run forking is paid cloud only; Phoenix is ELv2 and lakeFS is BSL 1.1 (weak fit for a self-deployable product).
- **Funding** (verified on sources): Tamarind $13.6M, Boltz $110M Series A, Chai $400M at $3.8B, Adaptyv $40M, Phylo/Biomni $13.5M seed. Market-size reports conflict and are unusable as TAM [U].

**Not found anywhere:** a typed decision trace with skipped options; a per-person team board with cross-provider forks; automatic provider failover for bio jobs; cross-teammate agent knowledge in bio.

## Vendor threat (O13)

No announcement found makes a neutral multi-provider board redundant: every vendor's lineage is single-vendor. The threat is to teams that live inside one vendor.

Ranked, all verified on primary pages:
1. **Anthropic Claude Science** (beta, 2026-06-30): auditable history on every output, runs on the lab's HPC or Modal, routes to Evo 2, Boltz-2 and OpenFold3 through BioNeMo skills; reasoning model is Claude only. Needs an org admin. Anthropic gives 10,000 scientist seats free or at $15 premium.
2. **OpenAI bought Orchestra Bio** (2026-10-20): findings linked to "studies, decisions, and next steps". The closest frontier-lab move to a decision trace. OpenAI-only; 30 seats free for 12 months.
3. **Benchling Agents / Science Foundries** (2026-08/10): agents run several strategies against one goal side by side. The nearest fork-like primitive, but inside Benchling.
4. **Seqera Co-Scientist** (2026-04/10): audited, reproducible workflows with agents shared across the workspace. Pipeline lineage for bioinformatics teams.
5. **Biomni Swarm and Lab API** (2026-11, beta): swarm agents share findings and hand off with a readable trace, within one swarm.
6. **Fondo Probe** (2026-10-21): a shared workspace for ML experiments, decisions and context. The closest single product to the whole idea, though not protein-specific. Worth a hands-on look.
7. **Boltz API** (2026-06-16): agent plugins for Claude Code, Codex and Gemini CLI. Removes routing pain for Boltz-only teams.

Not found: team features for Google, Lila, Potato, Periodic, Isomorphic; pricing for Seqera, Benchling, Tamarind, Microsoft Discovery.

Why vendors will not build neutrality: models and compute are their revenue, the ledger is lock-in, harness owners want the trace inside their product, vendors converge on protocols (MCP, skills) not ledgers, and enterprises prefer one data-processing agreement. This is the researcher's reasoning, not a sourced finding.

H5 is contradicted at the small-team tier: heavily subsidised seats make "pay for a team tool" harder.

## Compute reality (O14)

- **Money was not the constraint.** Team spend was about $11 of ~$1,100, roughly 1% [V, local].
- **Dominant cost for a 3–5 person team: heterogeneity** (hours lost to provider quirks, a $0.05 charge per failed run, 15 false failures), then coordination. Scarcity is last in dollars and binds only on free tiers at high volume.
- **Free-tier limits** [V]: AlphaFold Server 30 jobs/day; public ColabFold throttles after ~25 sequences and timed out a 200-query batch on 2026-11-04; NVIDIA free tier 40 RPM with no increase path.
- **Boltz pricing discrepancy resolved:** the hosted API's $0.025 is the 0–256-residue bucket; a ~646-residue job is $0.10 on the same table [V via a transcription; mapping U]. The "0.35 cents" was the team's own JapanFold measurement, and the team's docs also say ~$0.002 per job, which implies a GPU rate below any list price [U]. Do not quote those figures.
- **Rented-GPU Boltz-2:** ~$0.03 per prediction (5 samples, L4, 127 s), ~$340 per 10k predictions [V, 2026-06-30 benchmark].
- **BindCraft:** ~5 min per 250-residue trajectory on an H100, 2–3 h at 900 residues [V]. A 1,000-design campaign is roughly $330 to $9.9k [arithmetic, U].
- **Credits are real but one-off** [V]: Anthropic/Adaptyv up to $50k per academic team (closed); Modal up to $250k for open protein-design researchers; Boltz $100 academic / $2,000 company; NVIDIA credits ended Sept 2025.
- **Not found:** Tamarind and Neurosnap queue complaints, ACCESS allocation sizes, a public cost-per-campaign invoice.

Implication: "heterogeneity" favours the preflight validator, quirk library and typed results over pooling or failover, which matches the revised order below.

## Build vs adopt

- Record: adopt standards (PROV-style fields, TRACE-style decision events, OpenLineage events, RO-Crate export).
- Storage: git-backed records as the system of record (a dedicated ref namespace, parent pointer for forks, commit trailer, typed `decisions[]`), with a derived SQLite index. Evaluate Entire before building a session-capture layer. Counterweight: secrets in immutable git history are hard to remove [V].
- Do not adopt a workflow engine as the lineage layer. Build the thin layer that joins hosted GPU jobs, local runs, forks and decisions.

## Existing code: gaps (D8, with file references)

The runner today stores a run as a directory (`spec.json`, `inputs.json`, `state.json`, per-step outputs, events). Missing or weak:

1. No tool or model version, resolved arguments, or artifact hashes persisted (`engine.py:1153`, `1283-1318`; `catalog.py` has only a constant `0.1.0`). Provider job id only in tool output JSON.
2. The step `note` is dropped; no reason or skipped fields (`spec.py:108`, `engine.py:288-290`).
3. No parent or fork field anywhere.
4. Any token can read, cancel and approve any run; `GET /runs/<id>/inputs` returns plaintext to any token (`server.py:735-766`, `929-951`).
5. Secret scrub is env-name based and misses email, user and IBAN names; spec and outputs are not scanned (`engine.py:57`).
6. No MCP server. `skill.md` is 2,072 lines and opens with "You do not run anything" (`skill.md:12-16`). No channel to report a missing tool or register work done outside.
7. Routing covers four capabilities by static lane order plus a circuit breaker; no credits, queue or latency signals. A caller's 4xx stops a step with no failover.
8. Catalog: 61 tools (41 ok, 15 untested, 5 blocked); 13 local CPU tools. Aggrescan3D and ipSAE exist but are untested; Ramachandran, Protein-Sol, ThermoMPNN, PRODIGY absent; identity is global only, not Smith-Waterman.
9. Spend: estimate only; actual cost never reconciled.

## Revised prototype order

1. **Provenance in the runner:** resolved args, artifact sha256, tool version, provider job id and per-sample outputs in step state; typed measured / not measured / failed.
2. **Candidate identity by sequence hash** with aliases; cache keys by sequence, not name.
3. **Typed decision records** (phase, choice, reason, skipped) with `note` persisted, plus an endpoint agents can call. This is the part nobody ships.
4. **`parent_id` and fork** that copies the spec.
5. **Register external work and report a missing tool:** code hash, inputs, outputs. This is the router's answer to bypass.
6. **Agent-facing surface:** a thin MCP wrapper; a short catalog with "use when / do not use when" descriptions; enforcement hooks instead of more prose.
7. **Ownership checks, redaction, wider secret scrub.**
8. **Local tool gaps:** Ramachandran, Smith-Waterman identity, reference tests that promote aggregation and ipSAE from untested to ok.
9. **Generated handoff bundle** (D3's list): ID manifest, artifact inventory present/missing, errata, question log, rule versions with timestamps.
10. **Later:** assay join table (internal construct id, sequence hash, experiment id, result id) with Adaptyv Foundry (from $99/protein, 3–4 weeks per its page, contested elsewhere) [V/U]. The moat is cross-vendor design provenance joined to outcomes including negatives; ingestion alone is not defensible. Tamarind already sells the ordering side.

Deliberately last: full lane-aware failover. Replace it with a daily budget cap and a "free queue stalled, use paid" rule.

Design risks from the shared-memory research: shared rules go stale (93 of 802 audited agent memories were workarounds; 32 described bugs already fixed [V]) and can be poisoned, so rules need review, expiry and a citation check.

## Biggest caveats

- Single-event, single-author agent trail; no multi-person handoff evidence beyond the chat.
- No first-hand account of anyone wanting a team board or paying for one; no Reddit or X coverage came through the search tool.
- Several competitor numbers are vendor claims or snippets, tagged above.
- D8 cited my earlier doc as evidence for discoverability; that was circular and is corrected above.
