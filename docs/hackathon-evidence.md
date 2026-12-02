# What the Mainz hackathon says about the product

Synthesis of five Sonnet 5.5 reconstruction reports (team chat, agent histories, final deliverables, Drive archive, competitor research), plus my own read of the zips. No credentials are quoted here.

Read it as one team at one event, not as market validation. All the agent-history evidence comes from one person's machine.

## Verdict

- **Strong evidence:** provenance, decision trace, shared handoff, calibration controls, shared credentials.
- **Weak evidence:** compute routing and pooling. There were zero "where do I run this?" messages in the chat, compute was cheap (~$1,100 budget, about $11 spent; per-prediction price figures in the team's docs are inconsistent, see `research-synthesis.md`), and the router slide in the pitch deck is a placeholder with no usage numbers.
- **One incident matches your story exactly:** the agent bypassed the router for CPU work. See below.
- **Counter-evidence you should weigh:**
  - One strong operator plus agents produced near-complete provenance. The coordination breakdown you describe is not visible in the chat.
  - The team's own post-mortem says strategy, not tooling, decided the result: they missed starting from known backbones.
  - An experienced designer on the team said they were not a fan of letting the agent execute the pipeline.
  - Biologists judged, agents ran, so a compute board mostly serves one operator.

## The bypass (confirmed in session 01)

- The agent needed Aggrescan3D. It assumed the tool was in a teammate's catalog. It was an InXBio tool, and the catalog had only GPU models and storage-style tools.
- It reimplemented the algorithm locally, pulling the real table from a PyPI wheel. It did the same for ipSAE, Smith-Waterman identity, PRODIGY, Ramachandran and self-consistency RMSD.
- That local work became the scoring pipeline behind the submission. Neither the router nor InXBio recorded any of it. Only the transcript and leftover scripts did.
- Session 03 asked for a slide on "the portal that reroutes when a pipeline is full". The agent grepped for router terms, got six hits (including the handoff file), opened none, and told the user it found nothing. The user's visible text never names a router. So the evidence shows the agent did not read its own hits, not that the router was undiscoverable. (Corrected in `research-synthesis.md`.)

**Implication:** agents will go around any router that lacks the tool they need. The product should make local and CPU compute a recorded lane (code hash, inputs, outputs) and give agents a cheap way to report work done outside it.

## Where the cost went

Taken from the team's own pitfall lists and the reconstruction reports.

| Failure | Cost | Feature it points to |
|---|---|---|
| Boltz-2 defaults (1 sample, 3 recycles) gave ALB8 ipTM 0.252 vs 0.625 at proper settings. A false negative three separate times. | Wrong conclusions about an approved drug's binder | Pinned run profiles, matched settings between a candidate and its control |
| Validation on a cropped target: ipTM 0.70 vs 0.32 on full albumin | Two BindCraft designs died | Policy check: validate only against the full resolved chain |
| Rank-0 bug: sample 4's structure saved beside sample 0's PAE | Every interface number wrong, one hit crossed a gate | Per-sample artifacts, geometry and confidence tied to one job and sample |
| Identically named outputs overwrote each other across parallel generators | Lost the 0.963 and 0.961 designs once, then an FcRn retry | Content-addressed storage keyed by sequence hash |
| Three ID systems that do not line up (`cand`, `HIT`, `HSA_binder`); rank vs panel overlapped 7 of 20 | A teammate's render showed the wrong site; one method label was wrong | One stable candidate id with aliases |
| Stale panel: missed 15 of the top 25 designs generated later | Selection redone twice | Selection as named, versioned rules with diffs |
| Blank read as 0.0 on resumed runs | Binders looked collapsed | Typed results: measured, not measured, failed |
| Provider quirks, each paid once: 1.1M-character limit ($0.05), `?wait=60` returning early (15 false failures), 299/300 residue gap, 100-entry history cap, `rows: null`, undocumented $5 cap | Hours and some money | Preflight validator and shared quirk library |
| Aggrescan3D, ipSAE and RMSD tools missing from the catalog | The bypass above | CPU lane, tool-gap reporting |
| Unknown jobs on the shared JapanFold account (two `flow-fold` jobs nobody claimed); a BindCraft run on the shared H100 reported at 7.5 h against a 4 h cap (disputed: the runner log shows ~4 h at 03:08) | Blocked a shared GPU | Job ownership and caps visible to the team |
| Credentials pasted into chat at least five times, plus a Jupyter URL with a token | Exposure | Shared key store with aliases, never in chat |
| "I don't have the chats anymore" | Decision trace gone after the event | History ingest, below |

## Existing solutions, and why your agent missed them

**What exists:**
- Hosted tool hubs (Tamarind, Neurosnap, Rowan, Boltz, NVIDIA NIM, BioLM), mostly with MCP servers or connectors.
- Lineage in Nextflow and Seqera (Enterprise 26.1).
- Latch and Benchling with MCP connectors.
- Generic LLM routers (OpenRouter, LiteLLM, Portkey) and agent tracing (Langfuse, MLflow, W&B Weave).
- Shared agent memory tools for coding agents (Mem0, Zep, Letta, others).
- An open-source `protein-design-mcp` with 19 tools and no team layer.

**What the researcher found nobody combining** (it flags this as "not found", not "absent"):
1. Neutral routing across hosted APIs and your own GPUs.
2. A cross-person run graph with "same question, different model" forks.
3. Decision traces that record what was skipped.
4. Shared learned knowledge anchored to runs.
5. Self-deployable by one person with agent help.

**The risk is a vendor adding it as a feature.** Tamarind and Seqera are the closest. Willingness to pay is also doubtful: most tools have free academic tiers. The researcher's own suggestion is that open source plus hosting or consulting may fit better than a venture-style startup.

**Why your agent did not find these:**
- Category confusion: the idea spans router, experiment tracker and bio platform, and each keyword lands in a different bucket.
- Naming: "decision trace" returns enterprise audit pages.
- Recency: much of it appeared in 2026.
- Paywalls and gated pricing.
- Inconsistent agent-facing docs: Tamarind publishes `llms.txt`, most others do not.
- Aggregator pages with conflicting prices.

## Git for runs: build or reuse?

Do not rebuild git. Use what git gives you and add only what it lacks.

- A run is an immutable record, one JSON file with a `parent_id`, keyed by content hash. A fork is a new run pointing at its parent.
- Artifacts live in a content-addressed store, not in git. The team had 650 MB of PAE matrices copied across three folders.
- A plain directory of those records works in a normal git repo, so history, diff and branches come free if a team wants them.
- Git does not model a graph across people and agents, a "same question, different model" relation, or typed measurements. That part is the product.

This is my recommendation, not something the reports tested.

## Prototype scope

Ordered by evidence strength. The first four mostly fix mistakes this team made.

1. **Run record with provenance:** verbatim payload, provider job id, tool version, seed, settings, input hash, per-sample artifacts, resume state.
2. **Sequence-hash candidate identity** with aliases.
3. **CPU/local lane as a recorded tool kind,** plus an "external run report" call so an agent that goes around the router can still register what it did.
4. **Preflight validator and quirk library:** crop vs full, residue gaps, size limits, caps, default-settings warnings.
5. **Calibration sets and matched-settings guard.**
6. **Agent-history ingest.** Parse Claude Code session files into a timeline of decisions, tool calls and corrections. The reports show the decision trace already exists in session files, and the team lost it. This is also testable immediately on the archive you already have.
7. **`record_decision` tool** for agents: phase, choice, reason, skipped. The sessions show agents write good notebooks when asked, so this is plausible, but nothing proves they call it unprompted.
8. **Shared key store and spend view.**

Lane-aware dispatch and failover come last. The evidence for them is thinnest.

## Out of scope, noted

The pre-commit-hook example you gave, where an agent learns a fact and it never leaves its machine, is the same problem one level up: cross-agent knowledge sharing. Shared-memory tools for coding agents exist but are not tied to runs. I left it out, as you asked.

## Housekeeping: secrets and personal data in the archives

The original chat archives contained live keys (provider tokens and a flow-runner token), a Jupyter URL with a token, and personal contact details. Rotate any keys that may have been exposed. `hackdata/` stays in `.gitignore` and must never be published. Strip personal data before anyone else analyses the chat.
