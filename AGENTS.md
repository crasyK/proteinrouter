# AGENTS.md — Repository Context & Engineering Rules

## Project Scope (Software Infrastructure Only)

`proteinrouter` is a **pure-Python workflow runner, provenance ledger, and multi-provider job router** for small computational structural-biology teams and their coding agents (similar in role to Nextflow, MLflow, and LiteLLM).

- **What this codebase does:** Validates declarative JSON workflow specs (`src/proteinrouter/flow/spec.py`), dispatches compute steps to standard structure/sequence APIs or local geometry/statistics routines (`src/proteinrouter/flow/engine.py`, `src/proteinrouter/flow/router.py`), records event telemetry (`src/proteinrouter/flow/events.py`), and serves a local read/control web dashboard (`src/proteinrouter/flow/server.py`, `static/dashboard.html`).
- **What this codebase does NOT do:** It is not lab-hardware automation and not an autonomous science agent. Bundled fixtures under `data/structures/` are ordinary public PDB benchmarks (human serum albumin `7DJN` / `8OI2` / `8Z8V`, plus ubiquitin sequences in tests).
- **Terminology & framing:** Prefer software-engineering terms (`workflow runner`, `substrate datastore`, `multi-agent coordination`, `provenance record`, `screening gate`). Stay on infrastructure work unless the user explicitly asks for science content.

## License

Dual licensed. The Community License in `LICENSE` is free for individuals, academic and non-profit groups, student and competition teams, and organizations under 10 people and EUR 1M in revenue plus funding, including shared team deployments. Larger organizations and anyone hosting it for outside users need a Commercial License (`COMMERCIAL.md`). Usage limits are in `ACCEPTABLE_USE.md`.

## Workspace Hygiene & Secrets

1. **Do not read, unpack, or grep `hackdata/`:** The gitignored `hackdata/` directory holds archived post-mortem zip bundles containing unredacted hackathon API tokens and personal contact info. Never access `hackdata/` unless the user explicitly asks and provides an isolated scratchpad path. `.gitignore` is the working-tree control; never push non-master checkpoint refs from machines that once staged that material.
2. **Never print or echo `.env` values:** Secrets live exclusively in `.env` (gitignored). Use `.env.example` to inspect variable names.
3. **Generated skill file:** `skill/skill.md` is generated from `catalog.py` and `skillgen.py` via `make flow-skill`. Do not edit `skill/skill.md` by hand.

## Governance & Safety Controls in Code

- Cost-bearing or sensitive steps use `Tool.requires_approval = True` (pauses execution in `waiting_approval` until a human approves) and `Tool.gate` (`catalog.GATES`, e.g. `biosecurity_screen_configured` when an export-style tool needs a configured screening endpoint).
- Keep all unit tests offline and deterministic: run `make test` (`PYTHONPATH=src python3 -m unittest discover -s tests -v`). Live provider smoke tests belong only in `tests/live/`.
