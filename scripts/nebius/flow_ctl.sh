#!/bin/bash
# flow_ctl.sh: the ONLY remote entry point the proteinrouter workflow runner uses on the H100 box.
# Installed to /data/bindcraft/flow/flow_ctl.sh by src/proteinrouter/flow/tools/h100.py (it compares sha256 and re-uploads
# when this file changes). Usage: flow_ctl.sh COMMAND [RUN_ID [NAME]]
# RUN_ID must be fl-<12 hex>; every parameter of a job is read from RUN_ID/settings.json, never from argv.
# Commands: box | put ID NAME | launch ID | status ID | kill ID | cleanup ID | logtail ID | ranked ID | get ID KIND | getpdb ID NAME | gc
# FLOW_CTL_VERSION=1
set -u
ROOT=/data/bindcraft
RUNS=$ROOT/runs
BC=$ROOT/BindCraft
cmd=${1:-}
id=${2:-}
arg3=${3:-}

need_id() {
  [[ "$id" =~ ^fl-[0-9a-f]{12}$ ]] || { echo "bad run id" >&2; exit 64; }
  d=$RUNS/$id
}
fname_ok() { [[ "$1" =~ ^[A-Za-z0-9_.-]{1,200}$ && "$1" != *..* ]]; }

case "$cmd" in
  box)
    echo "gpu=$(nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -d ' ')"
    echo "disk_free_gb=$(df -BG --output=avail /data 2>/dev/null | tail -1 | tr -dc 0-9)"
    echo "tmux=$(tmux ls -F '#{session_name}' 2>/dev/null | head -20 | tr '\n' ',')"
    echo "bindcraft_procs=$(pgrep -fc 'bindcraft.py --settings' 2>/dev/null)"
    echo "bindcraft_runs=$(pgrep -af 'bindcraft.py --settings' 2>/dev/null | sed -n 's#.*--settings /data/bindcraft/runs/\(fl-[0-9a-f]*\)/.*#\1#p;t;s#.*--settings .*#other#p' | head -10 | tr '\n' ',')"
    echo "flow_dirs=$(cd $RUNS 2>/dev/null && for x in fl-*; do [ -d "$x" ] && echo "$x:$(( ($(date +%s) - $(stat -c %Y "$x")) / 60 ))m"; done | head -30 | tr '\n' ',')"
    ;;
  put)
    need_id
    case "$arg3" in
      settings.json) cap=65536 ;;
      target.pdb) cap=4194304 ;;
      *) echo "bad name" >&2; exit 64 ;;
    esac
    [ -f "$d/launched" ] && { echo "already launched" >&2; exit 65; }
    mkdir -p "$d" || exit 66
    head -c "$cap" > "$d/$arg3.part" && mv "$d/$arg3.part" "$d/$arg3" && echo stored
    ;;
  launch)
    need_id
    [ -f "$d/settings.json" ] && [ -f "$d/target.pdb" ] || { echo "not staged" >&2; exit 65; }
    mkdir -p $RUNS
    exec 9>$RUNS/.launch.lock
    flock 9
    if [ -f "$d/launched" ]; then echo already; exit 0; fi
    # one GPU: refuse to start on top of any BindCraft job or a flow tmux session (anyone's)
    if [ "$(pgrep -fc 'bindcraft.py --settings' 2>/dev/null)" != "0" ] || tmux ls -F '#{session_name}' 2>/dev/null | grep -q '^fl-'; then
      echo busy; exit 0
    fi
    mem=$(nvidia-smi --query-gpu=memory.used --format=csv,noheader,nounits 2>/dev/null | head -1 | tr -dc 0-9)
    if [ -n "$mem" ] && [ "$mem" -gt 40000 ]; then echo "busy gpu memory $mem"; exit 0; fi
    touch "$d/launched"
    tmux new-session -d -s "$id" "bash $ROOT/flow/flow_ctl.sh exec $id" || { rm -f "$d/launched"; echo "tmux failed" >&2; exit 67; }
    echo launched
    ;;
  exec)  # runs inside the tmux session
    need_id
    cd "$d" || exit 66
    rm -f rc
    python3 - "$d" "$BC" <<'PY' > prepare.log 2>&1
import json, re, sys
d, bc = sys.argv[1], sys.argv[2]
s = json.load(open(d + "/settings.json"))
def ival(k, lo, hi):
    v = s[k]
    assert type(v) is int and lo <= v <= hi, k
    return v
chain = s["chain"]
assert isinstance(chain, str) and re.fullmatch(r"[A-Za-z0-9]", chain)
hot = s["hotspots"]
item = r"[A-Z][0-9]{1,4}(-[0-9]{1,4})?"
assert isinstance(hot, str) and re.fullmatch(r"|%s(,%s){0,39}" % (item, item), hot)
lo, hi = ival("min_length", 8, 250), ival("max_length", 8, 250)
assert lo <= hi
mt = s["max_trajectories"]
assert mt is None or (type(mt) is int and 1 <= mt <= 500)
assert type(s["reduced"]) is bool
filt = {"default": "default_filters.json", "relaxed": "relaxed_filters.json", "none": "no_filters.json"}[s["filters"]]
target = {
    "design_path": d + "/out", "binder_name": "fl", "starting_pdb": d + "/target.pdb", "chains": chain,
    "target_hotspot_residues": hot, "lengths": [lo, hi], "number_of_final_designs": ival("n_designs", 1, 30),
}
adv = json.load(open(bc + "/settings_advanced/default_4stage_multimer.json"))
adv["max_trajectories"] = mt if mt else False
adv["save_design_animations"] = False
adv["save_design_trajectory_plots"] = False
if s["reduced"]:
    adv.update({"soft_iterations": 45, "temporary_iterations": 30, "hard_iterations": 5, "greedy_iterations": 10,
                "num_seqs": 10, "max_mpnn_sequences": 1})
json.dump(target, open(d + "/target.json", "w"), indent=1)
json.dump(adv, open(d + "/advanced.json", "w"), indent=1)
open(d + "/filters.path", "w").write(bc + "/settings_filters/" + filt)
print("prepared")
PY
    if [ $? -ne 0 ]; then echo "settings rejected: $(tail -3 prepare.log | tr '\n' ' ')" > run.log; echo 65 > rc; exit 65; fi
    $ROOT/run_bindcraft.sh "$d/target.json" "$d/advanced.json" "$(cat filters.path)" >> run.log 2>&1
    echo $? > rc
    ;;
  status)
    need_id
    [ -d "$d" ] || { echo state=missing; exit 0; }
    if [ ! -f "$d/launched" ]; then echo state=staged; exit 0; fi
    if tmux has-session -t "$id" 2>/dev/null; then echo state=running; else echo state=exited; echo "rc=$(cat "$d/rc" 2>/dev/null || echo none)"; fi
    echo "age_s=$(( $(date +%s) - $(stat -c %Y "$d/launched") ))"
    echo "accepted=$(ls "$d"/out/Accepted/*.pdb 2>/dev/null | wc -l)"
    echo "started=$(tr '\r' '\n' < "$d/run.log" 2>/dev/null | grep -c 'Starting trajectory:')"
    echo "passed_af2=$(( $(wc -l < "$d/out/trajectory_stats.csv" 2>/dev/null || echo 1) - 1 ))"
    ;;
  kill)
    need_id
    tmux kill-session -t "$id" 2>/dev/null
    pkill -f "/data/bindcraft/runs/$id/" 2>/dev/null
    echo killed
    ;;
  cleanup)
    need_id
    tmux kill-session -t "$id" 2>/dev/null
    pkill -f "/data/bindcraft/runs/$id/" 2>/dev/null
    sleep 1
    rm -rf -- "$RUNS/$id"
    echo cleaned
    ;;
  logtail)
    need_id
    tr '\r' '\n' < "$d/run.log" 2>/dev/null | grep -v '^\s*$' | grep -vE '^[0-9]+ models' | tail -n 15 | cut -c1-300
    ;;
  ranked)
    need_id
    ls "$d/out/Accepted/Ranked" 2>/dev/null | grep -E '^[A-Za-z0-9_.-]{1,200}\.pdb$' | head -100
    ;;
  get)
    need_id
    case "$arg3" in
      final_stats) f=$d/out/final_design_stats.csv ;;
      traj_stats) f=$d/out/trajectory_stats.csv ;;
      *) echo "bad kind" >&2; exit 64 ;;
    esac
    head -c 5242880 "$f"
    ;;
  getpdb)
    need_id
    fname_ok "$arg3" || { echo "bad name" >&2; exit 64; }
    head -c 3145728 "$d/out/Accepted/Ranked/$arg3"
    ;;
  gc)
    # forget flow run dirs older than 2 days that are not running
    for x in $(cd $RUNS 2>/dev/null && ls -d fl-* 2>/dev/null); do
      [[ "$x" =~ ^fl-[0-9a-f]{12}$ ]] || continue
      tmux has-session -t "$x" 2>/dev/null && continue
      if [ -n "$(find "$RUNS/$x" -maxdepth 0 -mtime +2 2>/dev/null)" ]; then rm -rf -- "$RUNS/$x"; echo "removed $x"; fi
    done
    echo gc done
    ;;
  *)
    echo "unknown command" >&2; exit 64
    ;;
esac
