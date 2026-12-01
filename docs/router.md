# ProteinRouter v1

A researcher (or their Claude agent) says **what to compute**; the runner decides **where** and keeps going when a provider fails. This page describes only what is built and tested in `src/proteinrouter/flow/` (`catalog.py` `ROUTES`, `router.py`, `engine.py`, `spec.py`). Tests: `tests/test_flow_router.py` (offline, fake lanes; no provider was called to write or test any of it).

## What runs today, what does not

| Runs today | Not built |
| --- | --- |
| `capability` steps for `msa`, `fold_monomer`, `fold_complex`, `inverse_fold`, `binder_design` | Any other capability (see "Left out" below) |
| Lane order, per-lane deadline, failover on retryable failures. Order is the catalog, or `FLOW_LANE_ORDER` when that is set, then only lanes whose credential is set on this machine | Choosing lanes by credits left, queue length or live latency |
| Boltz-2 settings sent explicitly, identical on every lane | A decision model (`system1`) or any model-based choice |
| Circuit breaker per lane (3 failures / 10 min opens it for 10 min, one probe) in `runs/_health/lanes.json` | Health probes: a lane's state changes only when a real step uses it |
| `route` provenance in every routed output and in run state | Spread mode (same step on several lanes, merged) |
| `route.decided` and `route.failover` events, dashboard lines | Approval or epitope gate for routed steps (none; lanes needing approval are not routable) |
| Budget cap, call limit, idempotency and resume unchanged | Provider-side idempotency across lanes (see "Known limits") |

## Using it

```json
{"id": "fold", "capability": "fold_monomer", "args": {"sequence": "${inputs.sequence}"}}
{"id": "fold", "capability": "fold_monomer", "route": "pin:sciai.boltz2", "args": {"sequence": "${inputs.sequence}"}}
{"id": "fold", "capability": "fold_complex", "args": {"chains": {"A": "..."}}, "lane_args": {"nvidia.boltz2": {"ligands": [{"ccd": "ZN"}]}}}
```

- A step has exactly one of `tool` and `capability`. `route` and `lane_args` only go with `capability`. Specs with `tool` are untouched and validate exactly as before.
- `route`: `"fast"` (default) or `"pin:<tool name>"`. Pin is today's behaviour for one lane: that tool only, no failover. The tool must be one of the capability's lanes, configured on this machine, and `ok` (an untested or blocked tool is never routed; call it as a plain `tool` step). Pinning a lane that is not configured fails validation with "this machine has no lane for capability `<name>`". The provider is not called.
- `lane_args`: extra arguments for one named lane, checked against that tool's parameters (no `${...}` inside). They reach only that lane: after a failover the next lane runs without them. Pin the lane if they matter.
- The validator collects every error at once and checks `${steps.x.field}` against the capability's **common** returns (plus `route`). Lane-specific fields (for example `structure_files` on `nvidia.boltz2`) are in the output when that lane ran but cannot be referenced.
- Cost estimate at validation: the first lane's cost per call. Warnings name failover lanes that cost money.
- `timeout_s` on a routed step caps **each lane attempt** (as it caps one call of a tool step). It is not a total for the step.

## The lanes

Written by hand in `catalog.ROUTES`; the CSV in `docs/` is not read at run time. A lane was added only after reading both handlers and finding that the capability's arguments translate to the lane's and the lane returns every common field. For folds the catalog order is reliability first, by the owner's decision of 2026-11-28: JapanFold (paid, about $0.01 a call, $1000 credit) leads, then the free NVIDIA and Nebius lanes. JapanFold holds the account to two jobs at a time (`max_inflight`, env `JAPANFOLD_CONCURRENCY`): when both slots are taken, the next call goes to the next lane at once instead of queueing, and the attempt is recorded as `busy` (a `route.failover` event, not a breaker failure). Smoke seconds in `docs/provider_matrix.csv`: nvidia 3 s, JapanFold 17 s, Nebius 65 s warm.

**Configured lanes.** The machine that starts the server chooses which lanes exist. Planning reads the environment and does not open a network connection (no SSH, no provider call). A lane is configured only when the credential its handler already reads is set to a non-empty value. Empty and unset are the same: the lane is dropped. A lane that is configured but not `ok` stays unroutable.

| Lanes | Credential (the variable the handler already reads) |
| --- | --- |
| `japanfold.*` | `JAPANFOLD_API_KEY` |
| `nvidia.*` | `NVIDIA_CLOUD_API_KEY` |
| `sciai.*` | `SCIAI_API_KEY` |
| `h100.*` | `H100_SSH_HOST` |

`FLOW_LANE_ORDER` is an optional comma-separated list of tool names, for example `japanfold.fold,nvidia.boltz2,sciai.boltz2`. When it is set, that list is the order, and a lane whose tool is not in the list is omitted (a blank value omits every lane). When it is unset, the order is the catalog order in the table below. Either way, a lane that is not configured is dropped. If a capability has no configured lane left, validation fails with "this machine has no lane for capability `<name>`" and names the capability. The provider is not called.

| Capability | Lane (in order) | Deadline | Cancels remote job | Cost per call | Notes |
| --- | --- | --- | --- | --- | --- |
| `msa` | `nvidia.msa_search` | 300 s | no | free | UniRef30 (deep) |
| | `sciai.msa_search` | 600 s | yes | free | PDB70 only: shallow alignments. `route.settings.database` says which ran |
| `fold_monomer`, `fold_complex` | `japanfold.fold` (`model` boltz2) | 300 s | yes | about $0.01 | First, max 2 jobs at once, only runs if it fits `budget.usd_max` (with 0 it is skipped). No `sampling_steps`. Cannot take a supplied alignment: builds its own when `msa`/`msas` was given, none otherwise. Boltz-2 lanes only: `h100.bindcraft` is not a fold lane |
| | `nvidia.boltz2` | 300 s | no | free | Supports ligands via `lane_args` (not common) |
| | `sciai.boltz2` | 600 s | yes | free | Protein only |
| `inverse_fold` | `nvidia.proteinmpnn` | 180 s | no | free | |
| | `sciai.proteinmpnn` | 900 s | yes | free | |
| `binder_design` | `h100.bindcraft` | 7200 s | yes | free | The only binder lane. Present only when the tool is `ok` and `H100_SSH_HOST` is set. One GPU; the handler cancels its remote job |

Common returns: `msa` a3m, a3m_file, depth, database. Folds: structure_file, structure_format, ptm, iptm, plddt, confidence, n_structures. `inverse_fold`: sequences, scores (lower is better), count, native. `binder_design`: sequences, scores (higher is better), count, structure_file, structure_format, binder_chain, iptm, ptm, plddt.

**Settings.** The router applies the capability's defaults itself and sends them on every lane: `diffusion_samples` 5, `recycling_steps` 10, `sampling_steps` 50 (inverse_fold: `num_sequences` 8, `temperature` 0.1). Lane tool defaults therefore do not matter for routed steps. The effective values land in `route.settings`. Known differences that cannot be hidden: JapanFold ignores `sampling_steps`; the three Boltz-2 services are separate deployments and results can still differ run to run.

**Left out, and why.**
- `backbone_design`, and every binder tool other than `h100.bindcraft`: `nvidia.rfdiffusion_binder` and `sciai.rfdiffusion` do not unify honestly. Arguments differ (hotspots optional vs required with a target, contig and chain conventions) and so do outputs (`binder_chain`, `binder_length`, `target_chain` and `chains` as a count map exist only on nvidia; sciai renames the binder chain and returns `chains` as a list). `japanfold.design_rfd4` is a different algorithm. `tamarind.bindcraft`, `inxbio.bindcraft2` and `sciai.bindcraft` are untested or blocked and are not lanes. `binder_design` is only `h100.bindcraft`, and that tool is not on `fold_monomer` or `fold_complex`.
- `free.colabfold_msa`, `free.esmatlas_fold`: keyless public services with no SLA; routing a confidential sequence to them silently would be wrong. Call them as plain tools.
- `sciai.chai1`, `sciai.openfold3`, `rowan.cofold`, `inxbio.*`, `tamarind.*`: different models or untested/credit-metered; not the same capability as Boltz-2.
- Lanes listed in the matrix but `untested`, `blocked` or not in the catalog are never candidates (the router only takes `ok` tools; a test enforces it for every lane).

## Failover rules

A routed call goes through its lanes in order. For each lane started, the engine charges that tool's cost, runs the handler with a timeout of `min(lane deadline, step timeout)`, and then:

- **Retryable** (move to the next lane): HTTP 429, 408, 425, any 5xx, 401/403 (this lane's credentials or grants), rate limit or "too many requests", timeouts, "lane deadline exceeded", connection errors (`[Errno`, refused, reset, unreachable, ssl), "retries exhausted", provider job stuck or failed in a way that names the provider (`still QUEUED after Ns`, `EXECUTION_FAILED`, `SERVERLESS_REQUEST_FAILED`, admission), a missing or invalid API key, "returned no structure/alignment/...". Matching is on the error text (`router.classify_error`); a 4xx status code decides before any words.
- **Not retryable** (the step fails at once, no other lane is tried, the breaker is not touched): bad arguments, HTTP 400/404/409/413/422 and other 4xx, and any error text it does not recognise. An unknown failure never fans out to more lanes and more spend.
- The deadline applies only while another lane can still take over (one that is left in the order and fits the budget). The last possible lane may use the full step timeout. When a deadline hits, `ctx.cancelled()` turns true. Lanes with `can_cancel` (Nebius, JapanFold) cancel their remote job and get the normal grace period (`FLOW_CANCEL_GRACE_S`). The NVIDIA handlers are one blocking HTTP call that cannot be cancelled: the attempt is abandoned after 0.5 s and its thread ends when the request does (at most about 10 minutes). Up to 32 abandoned threads are tolerated, as everywhere else in the engine.
- A user cancel stops the step with no failover.
- All lanes failed: the step fails with `no lane of <cap> succeeded: <lane>: <error>; ...`, naming every lane tried, lanes skipped for budget, and lanes not tried because their breaker was open. A map item then follows `on_error` as today.
- Map steps decide and fail over per item. `route.decided` is emitted per item.
- Resume: finished steps and finished map items (including items that failed under `on_error: continue`) are not run again; the per-step route summary is rebuilt from the finished items. A step in flight at a crash runs again from its first lane and is charged again, as for tool steps.

**Budget.** Each lane actually started is charged at that tool's `cost_usd` (the same model as tool steps) and counts as a call toward `FLOW_MAX_CALLS_PER_RUN`. A lane whose cost does not fit what is left of `budget.usd_max` is skipped (an attempt with status `skipped`). If no lane could start for lack of budget the run stops with `budget exhausted`, even under `on_error: continue`, as today. Routed lanes never need approval (a test enforces it).

**Idempotency.** The key a handler sees is `<run>:<step>:<index>:<lane tool>`, so every lane has its own stable key and a resumed attempt reuses it. Whether a provider honours the key is up to that provider's handler (the Nebius handlers currently send a fresh UUID of their own).

## Lane health (circuit breaker)

State per lane (tool name) in `runs/_health/lanes.json`: recent failure times, `opened_at`, probe marker, last error. Atomic writes (temp file, fsync, replace), one lock per file per process, a corrupt file is treated as empty, a write error never fails a run. Several server processes sharing the file can lose an update; it is advice, not a ledger.

- **Closed.** Retryable failures count. Three within 10 minutes open the lane. (Successes while closed do not reset the count.)
- **Open for 10 minutes.** The lane is skipped by routing and listed under `skipped` in `route.decided`.
- **Half-open.** After 10 minutes the lane is eligible again in its normal place and the next request to it is the one probe: success closes it, failure opens it for another 10 minutes. A probe that never reports back is retried after 10 minutes.
- **Never stuck.** Healthy lanes keep their static order. If no lane is healthy, all of them are tried anyway, open ones first with the shortest remaining time first, then known-dead ones. A step never fails only because every breaker is open. If healthy lanes all fail, open lanes are not tried (the error message names them).
- `KNOWN_DEAD` in `catalog.py` is a static set of tool names treated like open breakers with no end. It currently lists Nebius tools that never scheduled (`sciai.rfd4`, `sciai.mosaic`, `sciai.alphafold3`, `sciai.esmfold2`); none of them is a lane, so today it changes no routing. Add a lane's tool name to switch it off for every routed step (requires a restart).
- A caller's mistake never counts against a lane, and nothing outside real steps updates health: a lane that is down but unused stays "closed" until a step trips it.

## Provenance

Every routed output gets `route`, visible in the step output, in `outputs.json` when referenced, and in `state.json` (`steps.<id>.route`, plus `lane` and `capability`):

```json
{"capability": "fold_monomer", "lane": "sciai.boltz2", "failed_over": true,
 "attempts": [{"lane": "nvidia.boltz2", "status": "failed", "seconds": 61.2, "error": "POST ... HTTP 429 ..."},
              {"lane": "sciai.boltz2", "status": "ok", "seconds": 48.0}],
 "settings": {"diffusion_samples": 5, "recycling_steps": 10, "sampling_steps": 50}}
```

- `attempts[].status` is `ok`, `failed` or `skipped` (budget). Errors are scrubbed like `run.log` and cut at 300 characters. Lanes skipped by the breaker are in `route.decided`, not in `attempts`.
- `failed_over` is true when the answering lane is not the first lane in the order the router chose.
- `settings` are the lane arguments the capability lists as settings, as actually sent (plus `database` for `msa`).
- A failed routed step keeps the partial record (`lane` null) in run state; a failed map item under `on_error: continue` stores it next to `_error`.
- A map step's state record is a summary: `{capability, lanes: {lane: items}, failover_items, attempt_failures}`, plus `busy_items` (items that skipped a lane whose job slots were full) once that has happened. `failover_items` includes those items.

## Events

Persisted to the same JSONL files as the others (`runs/_events/events.jsonl`, `runs/<id>/events.jsonl`) and streamed on `/events`. `step` and `item` are the envelope fields.

| `type` | `data` |
| --- | --- |
| `route.decided` | `capability`, `lanes_ordered`, `skipped` (`[{lane, reason}]`), `reason` |
| `route.failover` | `from`, `to`, `error`, `seconds` |

The dashboard shows each as one line in the live feed and the run's activity (`route fast: a > b (skipped c: circuit open, 300s left)`, `failover a → b after 61s: HTTP 429`), shows capability, lane and route on the step card, and uses the capability name as the node label. `/stats` counts a failed-over attempt against the lane it left.

## Known limits

- Deadlines (300 s, 600 s, 900 s, 180 s; JapanFold 300 s, which includes any wait for a job slot) and the `can_cancel` flags are hand-set from reading the handlers and the matrix, not measured under load. `can_cancel` was checked by reading `sciai_base.wait_for` and `japanfold.run_job`; no live cancel was performed for this work.
- Failure classification is text matching on what the clients raise today. A new provider message that matches nothing is treated as the caller's fault and is not retried elsewhere; a message that happens to contain a retryable phrase is retried.
- The MSA lanes are not equivalent in depth (UniRef30 vs PDB70), and a lane that cannot take a supplied alignment (JapanFold) builds its own. Both are visible in `route.settings`; neither is hidden.
- A lane that rejects an input for its own limits (for example Nebius's 4096-residue chain limit) fails with a message that is treated as a caller error, so the step does not fall through to a lane that might accept it.
- Nothing here was run against a live provider. The first live use will show whether the deadlines and the classifier fit real failures.
