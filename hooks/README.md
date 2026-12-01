# Shell hook

Registers a Python command that already finished. The hook posts the argv, exit code, and the stdout and stderr already captured. It does not run the script again.

From the repo root, point the agent's shell hook at:

```bash
PYTHONPATH=src python3 -m proteinrouter.flow.hook --server "$FLOW_URL" --token "$FLOW_API_TOKEN"
```

The process reads one JSON object on stdin:

```json
{"command": "python score.py", "stdout": "<captured stdout>", "stderr": "", "exit_code": 0}
```

`--server` and `--token` override `FLOW_URL` and `FLOW_API_TOKEN`.

Stdout is one line: `registered <run id>`, `skipped`, or `offline`. A command is `skipped` when it is empty, is not `python` or `python3` (or a path ending in those names), or already contains `proteinrouter` and `exec`. When the result is `offline`, stderr is this one line:

```text
proteinrouter: the run was not registered; POST /runs/external when the server is up
```
