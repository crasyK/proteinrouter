# proteinrouter

ProteinRouter is a self-hosted **workflow runner, provenance ledger, and shared experiment substrate** for small computational structural-biology teams.

Live evaluation brief: [protein.nedilko.tech/about](https://protein.nedilko.tech/about)

[![About page preview](docs/images/about-preview.png)](https://protein.nedilko.tech/about)

![hsa-site1-rfd4-cycle run with workflow graph](docs/images/dashboard-run-workflow.png)

## The team anchor

Small research teams should be able to deploy a single lightweight Python service as their shared anchor. Teammates and their coding agents connect to one view of configured compute providers, local CPU scoring tools, and calibration controls. When a fold or alignment job hits a rate limit, a stalled queue, or an unavailable endpoint, the router fails over cleanly within explicit budget caps so researchers spend their time on experimental design and controls rather than babysitting queues.

Researchers and agents inspect work through a live dashboard, an HTTP API, and an MCP surface. Every run appears in a shared lineage graph: teammates can see what has already been tested, check which positive and negative controls passed, and **fork** an existing run—same target and controls, swapping the model or parameters—without overwriting files or losing provenance.

The hardest gap in multi-agent campaigns is **decision provenance**. Reconstructing why a threshold changed, why a binding site shifted, or why a scorer was rejected should never require reverse-engineering pasted chat logs. ProteinRouter stores structured decision records alongside run artifacts (`phase`, `choice`, `reason`, `alternatives_skipped`, and cited evidence) and uses **substrate-centric coordination** so multiple teammates and agents build on verified artifacts without flooding each other's context.

## License and acceptable use

ProteinRouter is dual licensed (source-available, not OSI open source):

- **Free** under the Community License ([LICENSE](LICENSE)) for individuals, academic and non-profit groups, student and competition teams (iGEM, hackathons, courses), and small organizations under 10 people and EUR 1M in revenue plus funding. Shared team deployments are included.
- **Commercial License** for larger organizations, and for anyone offering ProteinRouter as a hosted service to people outside their own team. See [COMMERCIAL.md](COMMERCIAL.md).
- Usage limits: [ACCEPTABLE_USE.md](ACCEPTABLE_USE.md).
- Security reports: [SECURITY.md](SECURITY.md).
- Contributor guide: [CONTRIBUTING.md](CONTRIBUTING.md).

## Governance and responsible use

Lowering operational overhead for computational protein workflows requires built-in guardrails rather than after-the-fact checks:

- **Benign benchmark scope:** Bundled structures and demo specs use ordinary public proteins (human serum albumin `7DJN`, `8Z8V`, `8OI2`, and ubiquitin).
- **Human-in-the-loop & budget caps:** Credit-spending steps support mandatory human approval (`requires_approval`), per-run USD ceilings (`FLOW_MAX_RUN_USD`), and per-token concurrency limits.
- **Screening gates:** Catalog tools support declarative preconditions (`Tool.gate` in `src/proteinrouter/flow/catalog.py`), so export-style steps can require a configured screening endpoint and human sign-off before they run.

Architecture details, the v0.2 roadmap, and a done / not-done list live in [`docs/architecture.md`](docs/architecture.md).

## Install and run

Requires Python 3.11+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
make test
make flow-serve
```

After install you can also use `proteinrouter serve` or `python3 -m proteinrouter.flow serve`.

`make test` runs the offline unit tests. `make flow-serve` starts the runner on `127.0.0.1:8801` by default. Set `FLOW_PUBLIC_URL` in `.env` if you put the service behind a reverse proxy or tunnel.

## What is here now

The runner, the ledger, and the MCP door are in `src/proteinrouter/flow`. Section 9 of the architecture doc lists what is finished. The short version: runs, forks, decisions, stale marks, external scripts, preflight warnings, official panels, admin delete, citation-weighted search, and the ledger dashboard work. The page at `/` is `src/proteinrouter/flow/static/dashboard.html`. `/about` is a short evaluation brief for agents (not the operating skill at `/skill`).

Also included because the runner and its tests already open them: bundled structures `7DJN`, `8Z8V`, and `8OI2`; demo specs under `designs/hsa_replication` and `designs/run_kinds`; `scripts/flow_mock_server.py`; and `scripts/nebius/flow_ctl.sh`.
