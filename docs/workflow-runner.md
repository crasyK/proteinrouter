# Workflow runner

A planner session (a plain chat window) turns a goal into a JSON **run spec**. A runner on this machine executes it with the keys from `.env`. The spec is the contract between the two: it names tools from a closed catalog and never holds a secret.

```
chat window ── skill.md ──> spec.json ── POST /validate, POST /runs ──> runner API ──> clients in src/proteinrouter
                                                                        (this machine)   (NVIDIA, later Nebius, JapanFold)
```

Code is in `src/proteinrouter/flow/`. Standard library only.

## Use it

```bash
make flow-skill      # writes skill/skill.md from the catalog: hand this one file to the chat
make flow-catalog    # tools, status, cost
make flow-serve      # API on 127.0.0.1:8801, needs FLOW_API_TOKEN or FLOW_API_TOKENS in .env
python3 -m proteinrouter.flow validate spec.json [--inputs inputs.json]
python3 -m proteinrouter.flow run spec.json [--inputs inputs.json]     # foreground, no server
python3 -m proteinrouter.flow token                                    # a new random token
```

`skill/skill.md` is generated. Never edit it by hand; change `catalog.py` or `skillgen.py` and rerun `make flow-skill`. The server also serves it at `/skill.md`, so a chat that can fetch a URL can load it from the runner.

## What a spec can do

- Declare `inputs` (typed, with defaults) so the same spec runs again on new data.
- Name a `capability` (`msa`, `fold_monomer`, `fold_complex`, `inverse_fold`) instead of a `tool`: the router picks the provider, sends the same Boltz-2 settings to every lane, and fails over when a lane is rate limited, down or slow. A step has exactly one of `tool` and `capability`; existing tool specs are unchanged. See `docs/router.md`.
- Chain steps with `${steps.<id>.<field>}`; dependencies are inferred from references. A reference must name a field, in args and in `outputs` alike: `${steps.fold.iptm}` is valid, the bare `${steps.fold}` is rejected (`must name an existing step and field`).
- Fan out with `map_over` (up to 200 items, `concurrency` 1 to 4, `on_error: continue`).
- Cap spend with `budget.usd_max`; the runner refuses an over-budget spec and stops a run at the cap. `usd_max` itself may not exceed the server's `FLOW_MAX_RUN_USD` (default 5): a larger value is rejected at validation (`budget.usd_max 10 is over this server's per-run cap of 5`) regardless of the estimated cost. The served skill states the running server's value.
- Pause for a human with `approval: true`, or automatically for tools that spend credits.
- Label the experiment with a top-level `kind` and mark parallel arms with a per-step `arm` (see Run kinds below). Both are display only.

Validation (`POST /validate`, or `validate` on the CLI) runs nothing and returns every error at once, plus a plan with the estimated cost. It checks tool names, argument names and types, that every reference points at a real step and a field that tool returns, cycles, and the budget.

### Run kinds

`kind` (top level, optional) is a slug (`^[a-z][a-z0-9-]{1,39}$`) that says what sort of experiment a run is, so the dashboard can group and filter runs and draw a per-kind graph. Known kinds: `generation-cycle` (design binders, refold against the full target, screen), `validation` (score candidates against known binders: filters, calibration, co-fold controls), `generator-comparison` (two or more design generators side by side from the same target, e.g. RFD4 and RFD3+ProteinMPNN), `metal-site` (arms with and without a metal or hotspots). The list is `KNOWN_KINDS` in `spec.py`. An unknown but well-formed slug is accepted with a validation warning (the dashboard uses its generic view); a non-string or malformed slug is a validation error. `arm` (per step, optional) is a slug (`^[a-z][a-z0-9_-]{0,31}$`, e.g. `rfd4`, `rfd3_mpnn`, `zn_hot`) naming the parallel arm a step belongs to; shared steps (crop, MSA, parse) have none. Neither field affects execution, step order, caching or the idempotency comparison. The run's `kind` is stored in `state.json` and returned by `GET /runs` and `GET /runs/<id>` (`null` for runs without one, including runs created before kinds existed); `arm` stays in the submitted spec (`GET /runs/<id>/spec`).

## Runs on disk

Lane health for the router is shared by all runs in `runs/_health/lanes.json` (see `docs/router.md`). Each run is a directory under `runs/` (gitignored): `spec.json`, `inputs.json`, `state.json`, `run.log`, `outputs.json`, and `steps/<id>/` with outputs and artifacts such as `model_0.cif`. A crashed or restarted server re-queues `queued` and `running` runs (oldest first) and does not repeat finished steps or finished map items; a map item that already failed under `on_error: continue` counts as finished. A step that was in flight at the crash runs again (and is charged again, so budgets stay conservative); handlers get a stable `ctx.idempotency_key` for exactly this. `waiting_approval` runs stay waiting. A `state.json` that is unreadable or malformed (half-written, hand-edited) is skipped in `GET /runs` and at startup and answers 500 on its own id; it never stops the server or hides other runs. On resume the spec is validated again: if the catalog or the limits changed so that it no longer validates, the run fails (`spec is no longer valid`) instead of silently succeeding.

## Demo runs

A demo run is a synthetic, finished run that lives in the real run store so a team can show what the dashboard does with varied runs, without ever being mistaken for real work. `state.json` has `"demo": true` (boolean, default false; a `state.json` without the key reads as false). Nothing that goes through the API can set it: `POST /runs` and `POST /validate` reject a `demo` key in a spec (unknown key) and next to `spec` in a wrapper, and every run the API creates has `"demo": false`. Only `python3 -m proteinrouter.flow demo-seed` writes demo runs, straight to disk.

- `GET /runs` hides demo runs by default; `?demo=include` returns real and demo runs together, `?demo=only` only demo runs; any other value is 400. Every item and `GET /runs/<id>` carry `demo`.
- `GET /stats`: `runs{...}`, `queue_depth`, `spent_usd_total` and `spent_usd_today` leave demo runs out; `demo_runs` is their count. Seeded demos write nothing to the global event log, so tool and provider stats are untouched. A demo run has no `events.jsonl`: `/runs/<id>/events` answers an empty list (or an empty stream); `log`, `spec`, `inputs`, `outputs`, `steps/<sid>` and `files` are plain files and work as usual.
- `POST /runs/<id>/cancel` and `/approve` on a demo run are 409 `{"error": "demo run: ..."}`.
- A demo run keeps its stored status: it is never re-queued at startup and does not count as an open run for the per-token limit. Retention (`FLOW_MAX_KEPT_RUNS`) does not count demo runs and never deletes one.
- `python3 -m proteinrouter.flow demo-seed [--runs-dir DIR] [--clear]` writes the demo runs into the same runs directory `serve` uses (`FLOW_RUNS_DIR`, default `runs/`) and prints one run id per line and a count. `--clear` first deletes the existing demo runs: only directories whose `state.json` is readable, belongs to the directory and has `"demo": true`; real runs and anything unreadable are left alone. The server reads the store live, so no restart is needed.

## Safety

- A spec cannot run shell, read arbitrary files, or call a tool that is not in the catalog. Structures are `pdb:7DJN` style aliases from `data/structures` (7DJN, 8Z8V, 8OI2 in most tools), or files inside the run's own directory. `local.crop_structure` can fetch any other PDB id from RCSB (free) and hands it on as `file:<path>`.
- Tools marked `blocked` or `planned` are rejected at validation with the reason. Tools can declare a `gate` that refuses to start until it holds; none is in use.
- The API needs a bearer token, only in the `Authorization: Bearer <token>` header (never the query string). `FLOW_API_TOKEN=<token>` is one token; `FLOW_API_TOKENS=alice:<token>,bob:<token>` is a list of named tokens (`name` is letters, digits, `. _ -`, at most 32; plain `token` entries also work and are named `token-<6 hex of its hash>`). Tokens are 16 to 256 printable characters without spaces, and a plain token must not contain `:`. The server refuses to start on a short or malformed token, or one listed under two names, and prints the problem without the token. Runs record `submitted_by` (the token's name); idempotency keys are per token. Every token sees and can cancel every run: the tokens are a team, not tenants. Only `/healthz`, `/about`, `/skill.md`, `/skill`, `/schema.json`, `/catalog` and the dashboard page (`/`, `/dashboard`) are public (GET/HEAD), and none of them contain secrets or run data. The server will not start without a token unless `--insecure-no-auth` is given on a loopback address.
- Token comparison is constant time over all tokens. Failed logins are not rate limited by the server; the tokens are long and random, and Cloudflare sits in front.
- No CORS: no `Access-Control-*` header is ever sent and `OPTIONS` carries none, so other origins cannot call the API from a browser (a dashboard must be served from the same origin). Every response has `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cross-Origin-Resource-Policy: same-origin`, `Cache-Control: no-store`, a `default-src 'none'` CSP (not on `text/html`), and HSTS when `FLOW_PUBLIC_URL` is https. Artifacts are always served as `text/plain` with nosniff.
- Logs print `METHOD path -> status name` only: no query string, header or body. Tokens (including each token inside `FLOW_API_TOKENS`) are scrubbed from errors and `run.log`. In `run.log` newlines and other control characters are escaped, so an error message cannot forge a log line.
- Error messages and `run.log` have any env value whose name contains KEY, TOKEN, SECRET or PASSWORD replaced with `[redacted]`.
- `FLOW_MAX_RUN_USD` (default 5) caps any single run's budget. There is no per-day or per-token spend cap yet; the per-token run limits below bound it indirectly.

## HTTP API

All bodies and responses are JSON (artifacts are `text/plain`). A tool may also save a binary artifact (a `bytes` body, e.g. the PAE `.npz` of `japanfold.fold` with `write_pae`); it is stored and served byte for byte, the size limit applies to its raw length. Errors are `{"error": "..."}` with the right status; spec problems are the validation report (`{ok, errors, warnings, plan}`).

| Request | Success | Errors |
| --- | --- | --- |
| `GET /healthz`, `/about`, `/skill.md`, `/skill`, `/schema.json`, `/catalog` | 200, no token | 405 for other methods |
| `POST /validate` | 200 report (`ok` false means the spec is bad) | 400 body, 401 |
| `POST /runs` body `{"spec":..,"inputs":..}` or a bare spec, optional `Idempotency-Key` | 202 `{id, status, created: true}`; 200 `created: false` for a replayed key | 400 bad body or key, 401, 409 key reused with a different body (`id` of the original), 413, 422 report, 429 too many unfinished runs for this token (`Retry-After`) |
| `GET /runs` | 200 newest first, each with `kind`, `demo`, `submitted_by` and progress counts; `?limit=` up to 1000, default 200; `?demo=exclude` (default, demo runs hidden), `include` (both) or `only` (demo runs only) | 400 bad limit or bad `demo` value |
| `GET /runs/<id>` | 200 state | 404 (unknown and malformed ids look the same), 500 unreadable state |
| `GET /runs/<id>/spec`, `/log?tail=N` | 200 the spec as submitted; the last N (default 200, at most 2000) `run.log` lines as text | 404 |
| `GET /runs/<id>/inputs` | 200 `{"inputs": {name: value}}`, the resolved input values the run used (defaults applied) | 404, 500 unreadable inputs |
| `GET /stats`, `/events`, `/runs/<id>/events` | see Telemetry and dashboard | 400 bad `after`/`limit`, 429 too many streams |
| `GET /runs/<id>/outputs` | 200 after success | 409 not succeeded |
| `GET /runs/<id>/steps/<sid>` | 200 step data (map step: `{items, count}`) | 404 |
| `GET /runs/<id>/files`, `/files/<path under steps/>` | 200 | 404 for anything outside `steps/`, `..`, symlinks out of the run, encoded or absolute variants |
| `POST /runs/<id>/approve` body `{"step": sid}` | 200 | 400, 404 no such run or step, 409 run finished, cancel already requested, step already done/failed/skipped, or demo run (`demo run: ...`) |
| `POST /runs/<id>/cancel` | 202 `{status}` (a queued or waiting run is `cancelled` at once; a running one stops at its next check) | 409 already finished, or demo run (`demo run: ...`) |

Other behaviour: `HEAD` works wherever `GET` does; `OPTIONS` answers 204 with `Allow`; a known path with the wrong method is 405 with `Allow`; unknown paths are 404 (after the token check, so an unauthenticated client learns nothing); one trailing slash is ignored, empty segments (`/runs//x`) are 404; request targets over 2048 bytes are 414; 400/408/413/501 and unauthenticated rejections that leave a request body unread close the connection (`Connection: close`) so keep-alive never desynchronises. The body is strict JSON: UTF-8 only, no duplicate keys, no `NaN`/`Infinity`, integers within +-2^63, no NUL or lone surrogates, at most 24 levels deep; `Content-Length` must be one plain number and `Transfer-Encoding: chunked` is accepted (not both, no other coding).

## Engine behaviour

- A step starts as soon as every step it depends on (`needs` plus inferred `${steps.X}` references) is `done`, so independent steps run in parallel: up to 4 per run (env `FLOW_MAX_PARALLEL_STEPS`, 1 to 16), still subject to each provider's own concurrency caps; a chain of dependent steps runs one after another, and ready steps start in spec order. The first failed step stops new steps from starting, steps already running finish, and the run fails with the first error; the rest are `skipped`. A step that needs approval is never started beside others: the run lets what is running finish, then waits (`waiting_approval`); steps after it in spec order do not start until it is approved. In a map step `on_error: continue` turns failed items into `{"_error": ...}` (skipped by `.*.field`), and a run whose items all failed still `succeeded`; read `item_failures`.
- `budget.usd_max` is charged before each call, under a lock, so concurrent items and concurrent steps cannot overspend. Running out of budget, calls or disk stops the run even under `on_error: continue`.
- Input and argument types are never coerced: `"3"` and `3.0` are not integers, `true` is neither integer nor number, `1` is not boolean, strings are not lists, and strings, lists and json values must be non-empty. A `${...}` reference keeps its type; references inside longer text become text; substituted text is never scanned for more `${...}`. Arguments are deep-copied for the handler.
- Each handler runs in its own daemon thread. A handler may raise anything (even `SystemExit`), return junk, or hang: the failure is reported as that step's error and the worker, the store and other runs are unaffected. Data that is not a JSON object, NaN/Infinity (stored as `null`), bad or reserved artifact names (`output.json`, `items`, `.tmp`, slashes, dot files), oversized data or artifacts, and non-`Result` returns fail the step.
- Timeouts and cancel: a step (each item of a map) gets `timeout_s` (spec step key, up to `FLOW_MAX_STEP_TIMEOUT_S`) or the tool's `Tool.timeout_s` or `FLOW_STEP_TIMEOUT_S`. On timeout or cancel `ctx.cancelled()` turns true; a handler that does not stop within `FLOW_CANCEL_GRACE_S` is abandoned (its thread keeps running, its result is discarded, up to 32 such threads before steps are refused until a restart). Cooperative handlers should poll `ctx.cancelled()`.
- Approvals are files under `runs/<id>/approvals/`, so approving a later step while an earlier one runs is not lost.

## Limits

Every limit has an env override (restart to apply); a bad value stops the server at startup. Exceeding a spec limit is a 422 report at submit time, a rate limit is 429, a body limit is 413.

| Env var | Default | What |
| --- | --- | --- |
| `FLOW_MAX_RUN_USD` | 5 | budget cap of one run |
| `FLOW_MAX_STEPS` | 50 | steps per spec |
| `FLOW_MAX_MAP_ITEMS` | 200 | items per map step (also `est_items`) |
| `FLOW_MAX_SPEC_BYTES` | 262144 | the spec JSON (large data belongs in `inputs`) |
| `FLOW_MAX_BODY_BYTES` | 2097152 | request body |
| `FLOW_MAX_ARG_BYTES` | 8388608 | one step's arguments after `${...}` expansion (expansion bomb guard) |
| `FLOW_MAX_CALLS_PER_RUN` | 500 | tool calls per run (a map item is a call); protects rate-limited keys even for free tools |
| `FLOW_STEP_TIMEOUT_S` / `FLOW_MAX_STEP_TIMEOUT_S` | 3600 / 21600 | default and ceiling of a step's wall clock |
| `FLOW_CANCEL_GRACE_S` | 15 | how long a handler may ignore cancel or timeout |
| `FLOW_MAX_STEP_DATA_BYTES` | 8388608 | one call's `data` (and `outputs.json`) |
| `FLOW_MAX_ARTIFACT_BYTES` | 67108864 | one artifact |
| `FLOW_MAX_RUN_BYTES` | 536870912 | everything under one run; checked after each call |
| `FLOW_MAX_KEPT_RUNS` | 1000 | finished runs kept; past 110% the oldest finished are deleted when a run is created |
| `FLOW_MAX_OPEN_RUNS_PER_TOKEN` | 20 | queued + running + waiting_approval per token (429) |
| `FLOW_MAX_RUNNING_PER_TOKEN` | 2 | runs executing at once per token; extra runs wait in `queued` while other tokens pass |
| `FLOW_MAX_CONNECTIONS` | 128 | simultaneous connections; more get 503 |
| `FLOW_HEADER_TIMEOUT_S` | 20 | time to finish the request head once its first byte arrived (slowloris) |
| `FLOW_IDLE_TIMEOUT_S` | 75 | idle keep-alive connection |
| `FLOW_BODY_TIMEOUT_S` | 60 | time to send the whole body (408); also the stall limit when writing a response |
| `FLOW_MAX_SSE` | 40 | simultaneous live event streams (429 beyond; polling is not counted) |
| `FLOW_EVENTS_RING` | 5000 | events kept in memory for live streams |
| `FLOW_EVENTS_MAX_BYTES` | 20971520 | size of `runs/_events/events.jsonl` before it rotates (3 rotated files are kept) |
| `FLOW_MAX_LOG_EVENTS_PER_RUN` | 20000 | `log` events one run may emit (the rest stays in `run.log`); lifecycle events are never dropped |

Known limits, not fixed: handler threads cannot be killed, only abandoned; a step in flight at a crash is repeated and charged again; `GET /runs` and `/stats` stat every run directory (summaries are cached by state.json mtime and size, about 20 ms warm for 1000 runs); there is no per-IP limit (behind the tunnel every client is `127.0.0.1`), no failed-login throttle, no cap on total disk across runs other than `FLOW_MAX_KEPT_RUNS` and `FLOW_MAX_RUN_BYTES`, and no request-rate limit on `/validate`.

## Tools today

Working, run live on 27 Nov: `local.wait` (free, sleeps up to 60 s, logs progress and honours cancel: use it to demo or health-check telemetry), `local.parse_fasta`, `local.qc`, `local.select_top`, `local.filter`, `local.zip_fields`, `local.to_fasta`, `local.diversity` (returns `redundant_pairs` and `pairs`, every pair compared as `{left, right, identity}` in row order, so a dashboard can draw the full identity matrix), `nvidia.msa_search`, `nvidia.proteinmpnn`, `nvidia.boltz2`, and `nvidia.rfdiffusion_binder` (run on a generic target; it returns a backbone-only binder, so follow it with `nvidia.proteinmpnn`). Listed as unavailable so nobody plans with them: the four blocked Nebius models from `docs/resources.md`, and `sciai.esm2`, `sciai.chai1`, `sciai.nanobodybuilder2`, `japanfold.design` (planned).

To add a tool: write a handler in `catalog.py`, add a `Tool` entry with its params and returns, add a test, rerun `make flow-skill`. Boltz-2 returns mmCIF and ProteinMPNN wants PDB; tools convert mmCIF themselves (`catalog.structure_as_pdb`), so `${steps.fold.structure_file}` feeds ProteinMPNN directly. Chains are tested offline in `tests/test_flow_routing.py` and live in `tests/live/test_nvidia_routing.py`.

## Telemetry and dashboard

The runner reports everything that happens to a run as events, and serves a dashboard that draws them live. Code: `src/proteinrouter/flow/events.py` (the bus), the emit calls in `engine.py`, the routes in `server.py`; the page is `src/proteinrouter/flow/static/dashboard.html`.

**Giving a teammate access.** Mint a named token and add it to `FLOW_API_TOKENS` in `.env`, then restart the service:

```bash
python3 -m proteinrouter.flow token          # prints a fresh random token
# .env:  FLOW_API_TOKENS=alice:<token>,bob:<token>      (name = letters, digits, . _ -)
```

Send them `http://127.0.0.1:8801/?token=<their token>`. The dashboard stores the token in that tab (`sessionStorage`, key `pr_token`) and removes `token` from the address bar with `history.replaceState`. The first page load does put the token in the query string, so that one request can appear in a server or Cloudflare log. After that, the page is public and carries no data, and every API call sends the token in an `Authorization` header. Do not paste the token into chats that others can read; anyone holding it can submit, cancel and read every run. Rotate by replacing the entry and restarting. Runs are marked `submitted_by: <name>`.

**Endpoints** (all but `/`, `/dashboard`, and `/about` need `Authorization: Bearer <token>`):

| Request | Answer |
| --- | --- |
| `GET /`, `/dashboard` | the dashboard page: public, static, `Content-Security-Policy: default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'`, plus `nosniff`, `no-store`, `Referrer-Policy: no-referrer` |
| `GET /about` | short evaluation brief for agents and humans: public, static HTML, no scripts; CSP `default-src 'self'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'` |
| `GET /runs` | `{"runs": [{id, name, kind, demo, status, created, finished, spent_usd, budget_usd, error, submitted_by, items_done, items_total, steps_done, steps_total}]}`, newest first (`items_done` counts failed items); `demo` is a boolean and the query `?demo=exclude\|include\|only` picks which runs are listed (default `exclude`; see Demo runs) |
| `GET /runs/<id>` | the state, with `kind` (string or null), `demo` (boolean, right after `kind`; false for runs written before it existed), `submitted_by`, `budget_usd`, `est_cost_usd`, `warnings`, `approved` and `steps{sid: {status, tool, map, started, finished, error, items_done, items_total, item_failures, item_failure_count, cost_usd}}`. `item_failures` is the list of the first 20 messages; `item_failure_count` is the real number |
| `GET /runs/<id>/spec`, `/log?tail=200` | the submitted spec; `<iso-ts> message` lines as `text/plain` (tail at most 2000) |
| `GET /runs/<id>/inputs` | `{"inputs": {name: value}}`: the resolved input values the run used, defaults applied (the same values the engine resolved at submit; `inputs.json`). The response is capped at twice the body limit (`FLOW_MAX_BODY_BYTES`); the dashboard's evaluation window uses it to show what a step was given |
| `GET /stats` | `{started, uptime_s, runs{queued,running,waiting_approval,succeeded,failed,cancelled}, spent_usd_total, spent_usd_today (UTC day of creation), queue_depth, demo_runs (int), workers{total,busy}, tools{name: {calls, failures, p50_s, p95_s, last_error, last_used}}, providers{nvidia,sciai,japanfold,local,...: {calls, failures, last_error}}}`. `runs`, `queue_depth` and both `spent_usd_*` leave demo runs out; `demo_runs` counts the demo runs in the store. A provider is the tool name before the dot. Tool and provider numbers are rebuilt from the event log at startup, so they survive restarts (they cover the retained log, about 80 000 events); `last_error` is scrubbed. A cancelled call is neither a call nor a failure |
| `GET /events?after=<seq>` | all events as Server-Sent Events |
| `GET /runs/<id>/events?after=<seq>` | the same for one run (old runs work too: each run keeps its own `events.jsonl`) |

**Events** have the shape `{seq, ts, run_id, type, step, item, data}`; `ts` is ISO 8601 UTC, `seq` is strictly increasing and survives restarts. They never carry tool arguments or outputs, and every string in them is scrubbed like `run.log`.

| `type` | `data` |
| --- | --- |
| `run.queued` | `name`, `submitted_by`, `kind` (string or null) |
| `run.started` | |
| `run.finished` | `status`, `error` |
| `step.started` | `tool`, `map` |
| `step.progress` | `items_done`, `items_total`, `message` (map steps, after every item) |
| `step.finished` | `duration_s`, `tool`, `map` (+ `items_done`, `item_failures` for maps) |
| `step.failed` | `error`, `tool`, `map`, `duration_s` |
| `item.done` | `tool`, `duration_s` (`item` is the index) |
| `item.failed` | `error`, `tool`, `duration_s` |
| `log` | `message`: every `run.log` line and every `ctx.log()` of a handler (then `step` is set) |
| `spend` | `spent_usd`, `delta`, `tool` (only for tools that cost money) |
| `approval.requested` | (`step` is the step waiting) |
| `route.decided` | `capability`, `lanes_ordered` (tool names in the order they will be tried), `skipped` (list of `{lane, reason}`: open breaker or known dead), `reason`. `step` is the envelope field; for a map step one event per item (`item` set) |
| `route.failover` | `from`, `to` (lane tool names), `error` (the scrubbed failure of the lane left), `seconds` (time spent on it). `step`/`item` as above. Only emitted when another lane will be tried |

For a routed step `step.started` has `tool: null` and `capability`; `step.finished` and `item.done` carry the lane that answered as `tool` (plus `capability`); `step.failed` and `item.failed` carry the lane tried last (null if none started). `/stats` counts every attempt against its own lane, so a failover shows as one failed call of the lane left and one good call of the lane that answered. In `GET /runs/<id>` a routed step has `tool: null`, `capability`, `lane` and `route` (single call: the provenance record; map step: `{capability, lanes: {lane: items}, failover_items, attempt_failures}`).

**Streams.** With `Accept: text/event-stream` (or none, as `curl` sends) `/events` is an SSE stream: `id: <seq>` and `data: <json>` per event, `retry: 3000` at the start, a `: keepalive` comment every 15 s, chunked, uncompressed, flushed per event, `Cache-Control: no-store`, `X-Accel-Buffering: no`; it works through the Cloudflare tunnel. `after=0` (a fresh client) replays the last 500 events; `after=<seq>` or a `Last-Event-ID` header resumes without gaps from the 5000-event memory ring and, for older cursors, from disk. With `Accept: application/json` the same URL answers `{"events": [...], "next": <seq>}` (`limit` up to 1000, default 500; poll with `after=<next>`). At most `FLOW_MAX_SSE` streams run at once (the 41st gets 429 with `Retry-After`; use polling then). A closed or dead client frees its thread within about two seconds, and shutdown ends open streams cleanly.

Watch from a terminal:

```bash
T=<your token>
curl -N -H "Authorization: Bearer $T" http://127.0.0.1:8801/events
curl -N -H "Authorization: Bearer $T" http://127.0.0.1:8801/runs/<id>/events
curl -s -H "Authorization: Bearer $T" http://127.0.0.1:8801/stats
curl -s -H "Authorization: Bearer $T" "http://127.0.0.1:8801/runs/<id>/log?tail=50"
```

**Storage.** `runs/_events/events.jsonl` (append-only, one JSON event per line, flushed per event, not fsynced) rotates at `FLOW_EVENTS_MAX_BYTES` and keeps `events.jsonl.1` to `.3`; `runs/<id>/events.jsonl` holds one run's events and is deleted with the run. A corrupt or partial line is skipped, never fatal. Telemetry failures (disk full) never fail a run.

**Demo and health check.** `python3 scripts/flow_demo.py [BASE_URL]` submits four free runs (a slow `local.wait` chain with a map, one that fails midway, one that waits for approval, one fast) so every state shows; it reads `FLOW_API_TOKEN` from the environment or `.env` and prints the dashboard URL without the token. `scripts/flow_mock_server.py` is a fake backend for UI work; `tests/test_flow_contract.py` checks that the real server emits every key the mock does.

**Tests.** `tests/test_flow_router.py` covers routing, failover, the breaker and the route events. `tests/test_flow_telemetry.py` (event order, live SSE, resume, polling, replay cap, restart and rotation, corrupt lines, caps, disconnects, secrets, ten runs with three clients, `/stats`, 1000-run speed) and `tests/test_flow_contract.py`.

## Putting it behind a public hostname

Point a reverse proxy or Cloudflare Tunnel at `http://127.0.0.1:8801`, set `FLOW_PUBLIC_URL` to that public origin, and run `proteinrouter serve` (or `make flow-serve`) under a user service or process supervisor. The process serves the ledger page from `src/proteinrouter/flow/static/dashboard.html`. The run store and API tokens stay on the host. The endpoint may front paid and rate-limited provider keys and optional SSH GPU access, so keep tokens private and rotate them (`python3 -m proteinrouter.flow token`, edit `.env`, restart) if one ever lands in a chat transcript you do not control.

## Gotcha: Cloudflare blocks Python's default User-Agent

Through a Cloudflare-fronted public URL, requests with the stock `Python-urllib/3.x` User-Agent get HTTP 403 with body `error code: 1010` from Cloudflare. `curl`, `requests`, node, axios and browsers are fine, and so is anything that sets its own `User-Agent`. With `urllib`, add `headers={"User-Agent": "my-client/1.0"}`. The fix is an honest client string: any descriptive client name. Do not fake a browser User-Agent (`Mozilla/5.0 ...`); it misidentifies the client and is the wrong move. The generated skill tells planner sessions to do this.
