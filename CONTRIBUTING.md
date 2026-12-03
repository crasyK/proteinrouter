# Contributing

Thanks for considering a contribution. ProteinRouter is source-available and
dual licensed: the free Community License plus a paid Commercial License. See
[LICENSE](LICENSE), [COMMERCIAL.md](COMMERCIAL.md), and
[ACCEPTABLE_USE.md](ACCEPTABLE_USE.md).

By opening a pull request you grant the licensor the contribution license in
the `Contributions` section of [LICENSE](LICENSE). That lets your change ship
under both licenses.

## Ground rules

- Keep the project software infrastructure only: workflow runner, provenance ledger, provider routing, local dashboard/MCP. Do not add lab-hardware controllers or autonomous science-agent loops.
- Do not commit secrets, `.env` values, private keys, or anything from `hackdata/` or `runs/`.
- Keep unit tests offline and deterministic. Live provider checks belong only under `tests/live/`.
- Prefer precise software terms in docs and UI copy (`workflow runner`, `provenance record`, `screening gate`).

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env   # add keys only on your machine
make test
make flow-serve
```

`PYTHONPATH=src` is not required after an editable install.

## Making changes

1. Create a branch from the default branch.
2. Keep diffs focused: one concern per PR when practical.
3. Update or add offline tests for behavior changes.
4. If you change the tool catalog or skill text sources, regenerate with `make flow-skill` and commit the result only when the change is intentional.
5. Run `make test` before opening a PR.

## Pull requests

Include:

- what changed and why
- test commands you ran
- any risk notes (auth, deletion, provider spend, screening gates)

Do not ask reviewers to paste production tokens into the PR.
