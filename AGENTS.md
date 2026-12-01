# AGENTS.md — Repository Context & Engineering Rules

## Project Scope (Software Infrastructure Only)

`proteinrouter` is a **pure-Python workflow runner, provenance ledger, and multi-provider job router** for small structural-biology research teams and their coding agents (similar in role to Nextflow, MLflow, and LiteLLM).

- **What this codebase does:** Validates declarative JSON workflow specs (`src/proteinrouter/flow/spec.py`), dispatches compute steps to standard structural-biology APIs or local geometry/statistics routines (`src/proteinrouter/flow/engine.py`, `src/proteinrouter/flow/router.py`), records event telemetry (`src/proteinrouter/flow/events.py`), and serves a local read/control web dashboard (`src/proteinrouter/flow/server.py`, `static/dashboard.html`).
- **What this codebase does NOT do:** It contains no wet-lab automation, no synthesis protocols, no pathogen/toxin data, and no autonomous biological agent loops. Bundled test/demo structures under `data/structures/` are standard benign public PDB benchmarks: human serum albumin (`7DJN`, `8OI2`, `8Z8V`) and ubiquitin (`1UBQ` sequences in tests).
- **Terminology & framing:** Use precise software-engineering terms (`workflow runner`, `substrate datastore`, `multi-agent coordination`, `provenance record`, `biosecurity screening gate`).

## Workspace Hygiene & Secrets

1. **Do not read, unpack, or grep `hackdata/`:** The gitignored `hackdata/` directory holds archived post-mortem zip bundles containing unredacted hackathon API tokens and personal contact info. Never access `hackdata/` unless the user explicitly asks and provides an isolated scratchpad path.
2. **Never print or echo `.env` values:** Secrets live exclusively in `.env` (gitignored). Use `.env.example` to inspect variable names.
3. **Generated skill file:** `skill/skill.md` is generated from `catalog.py` and `skillgen.py` via `make flow-skill`. Do not edit `skill/skill.md` by hand.

## Governance & Safety Controls in Code

- Cost-bearing or sensitive steps use `Tool.requires_approval = True` (pauses execution in `waiting_approval` until a human approves) and `Tool.gate` (`catalog.GATES`, e.g., `biosecurity_screen_configured` for export/synthesis boundaries).
- Keep all unit tests offline and deterministic: run `make test` (`PYTHONPATH=src python3 -m unittest discover -s tests -v`). Live provider smoke tests belong only in `tests/live/`.
