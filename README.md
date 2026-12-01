# proteinrouter

ProteinRouter is a self-hosted **workflow runner, provenance ledger, and shared experiment substrate** for small computational structural-biology teams, lifted from the Nucleate Mainz 2026 binder-benchmark runner on human serum albumin (`7DJN`).

## The team anchor

Small research teams should be able to deploy a single lightweight Python service as their shared anchor. Teammates and their coding agents connect to one view of configured compute providers, local CPU scoring tools, and calibration controls. When a fold or alignment job hits a rate limit, a stalled queue, or an unavailable endpoint, the router fails over cleanly within explicit budget caps so researchers spend their time on experimental design and controls rather than babysitting queues.

Researchers and agents inspect work through a live dashboard, an HTTP API, and an MCP surface. Every run appears in a shared lineage graph: teammates can see what has already been tested, check which positive and negative controls passed, and **fork** an existing run—same target and controls, swapping the model or parameters—without overwriting files or losing provenance.

The hardest gap exposed during a 24-hour campaign is **decision provenance**. Reconstructing why a threshold changed, why a binding site shifted, or why a scorer was rejected should never require reverse-engineering pasted chat logs. ProteinRouter stores structured decision records alongside run artifacts (`phase`, `choice`, `reason`, `alternatives_skipped`, and cited evidence) and uses **substrate-centric coordination** so multiple teammates and agents build on verified artifacts without flooding each other's context.

## Governance and responsible use

Lowering operational overhead for computational protein workflows requires built-in guardrails rather than after-the-fact checks:

- **Benign benchmark scope:** Bundled structures and demo specs target standard therapeutic/diagnostic proteins (human serum albumin `7DJN`, `8Z8V`, `8OI2`, and ubiquitin).
- **Human-in-the-loop & budget caps:** Credit-spending steps support mandatory human approval (`requires_approval`), per-run USD ceilings (`FLOW_MAX_RUN_USD`), and per-token concurrency limits.
- **Screening gates:** Catalog tools support declarative preconditions (`Tool.gate` in `src/proteinrouter/flow/catalog.py`), providing a native enforcement point for target allowlists and sequence biosecurity screening (such as IBBIS Common Mechanism or SecureDNA) prior to any synthesis-order export or public deployment.

Architecture details, the v0.2 roadmap, and a done / not-done list live in [`docs/architecture.md`](docs/architecture.md).

## What is here now

The runner, the ledger, and the MCP door are in `src/proteinrouter/flow`. Section 9 of the architecture doc lists what is finished and what is not. The short version: runs, forks, decisions, stale marks, external scripts, preflight warnings, official panels, admin delete, and citation-weighted search work. The new dashboard does not. The page in the browser is still the older console. A replacement is only a static study at `designs/dashboard/index-split/`.

From this directory:

```bash
make test
make flow-serve
```

`make test` runs the unit tests (`PYTHONPATH=src`). `make flow-serve` starts the runner (`python3 -m proteinrouter.flow serve`).

Brought along because the runner and its tests already open them: bundled structures `7DJN`, `8Z8V`, and `8OI2`; the demo spec files under `designs/hsa_replication` and `designs/run_kinds`; `scripts/flow_mock_server.py`; and `scripts/nebius/flow_ctl.sh`.

Left behind in `/home/mark/projects/justbond`:

- the rest of the HSA campaign data
- the rest of `designs/`
- pitch
- qc CLI
- the next-version prompt
