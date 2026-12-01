# Nebius H100 box: running BindCraft

The one H100 box, reached with `ssh nebius-h100`. This page is how to use the BindCraft install on it. It is not the Nebius Scientific AI workspace (that is the API in [resources.md](resources.md)); the two are separate machines and budgets.

Set up and smoke-tested on 27 Nov 2026. The install is **original BindCraft** (martinpacesa/BindCraft, commit `7713aa0`), not "BindCraft2". "BindCraft2" is the name on InXBio's tool card; we found no public release under that name.

The smoke test used a blank hotspot on purpose, and its outputs are throwaway.

## The box

| | |
| --- | --- |
| Access | `ssh nebius-h100`: host `195.242.13.188`, port 2201, user `rfd`, key `~/.ssh/nebius_h100` (host entry is in `~/.ssh/config` on the machine that set it up; a teammate needs the same key and entry) |
| Machine | Ubuntu 20.04 container (`/.dockerenv`), 16 cores, 196 GB RAM, one H100 80 GB, driver 580, about 1.1 TB free on `/data` |
| No root | No `sudo`, no `docker`, no `podman`. **Docker images are not an option here.** Everything is user-space conda. |
| tmux | `/usr/bin/tmux` is there; use it for every run so a dropped SSH session does not kill it |
| GPU sharing | One reading late on 27 Nov showed about 57% utilisation and 6.9 GB used with none of our processes running. It may be shared with another container, which would slow trajectories. Not confirmed. |

## What is installed

```
/data/miniforge3/                 conda; env "BindCraft" (python 3.10, JAX 0.6.0 + CUDA 12.4, ColabDesign, PyRosetta 2026.29)
/data/bindcraft/BindCraft/        the repo; AF2 weights in params/
/data/bindcraft/run_bindcraft.sh  launcher (copy in scripts/nebius/)
/data/bindcraft/check_env.sh      environment check (copy in scripts/nebius/)
/data/bindcraft/targets/7DJN_A.pdb  HSA chain A only, protein ATOM records, residues 4-582
/data/bindcraft/smoke/            smoke-test settings, logs, throwaway outputs
```

Keep everything under `/data`; that is where the install, weights and outputs live.

## Check it works

```bash
ssh nebius-h100 /data/bindcraft/check_env.sh
```

Expect `jax 0.6.0 [CudaDevice(id=0)]`, the colabdesign and pyrosetta paths, `matmul ok`, and the AF2 param files.

## Run a design job

1. Write a target JSON from [scripts/nebius/hsa_target.template.json](../scripts/nebius/hsa_target.template.json). The hotspot is a placeholder on purpose, so BindCraft fails instead of running blank on all of HSA. Hotspots are residue numbers of `7DJN_A.pdb` chain A, which match mature albumin numbering (comma separated, for example `"150,153,190"`). Give each run its own `design_path`.
2. Copy it over: `scp my_target.json nebius-h100:/data/bindcraft/runs/` (make the directory first with `ssh nebius-h100 mkdir -p /data/bindcraft/runs`).
3. Launch in tmux:

```bash
ssh nebius-h100 'tmux new-session -d -s hsa1 "bash -lc \"/data/bindcraft/run_bindcraft.sh /data/bindcraft/runs/my_target.json 2>&1 | tee /data/bindcraft/runs/hsa1.log\""'
```

`run_bindcraft.sh TARGET_JSON [ADVANCED_JSON] [FILTERS_JSON]` defaults to `settings_advanced/default_4stage_multimer.json` and `settings_filters/default_filters.json` in the BindCraft repo. Other presets are in those two folders (`betasheet_*`, `peptide_*`, `*_flexible`, `*_hardtarget`, `relaxed_filters.json`, `no_filters.json`).

## Watch, stop, collect

```bash
ssh nebius-h100 'tmux ls; nvidia-smi --query-gpu=utilization.gpu,memory.used --format=csv,noheader'
ssh nebius-h100 'tr "\r" "\n" < /data/bindcraft/runs/hsa1.log | grep -v "^\s*$" | grep -vE "^[0-9]+ models" | tail -20'
ssh nebius-h100 'tmux kill-session -t hsa1'        # stop
scp -r nebius-h100:/data/bindcraft/runs/hsa_RUNNAME/Accepted designs/complexes/   # contents are gitignored
```

Under the run's `design_path`: `Accepted/Ranked/*.pdb` are the passing complexes, `final_design_stats.csv` has sequences and scores, `mpnn_design_stats.csv` and `trajectory_stats.csv` have everything tried, `Trajectory/Clashing` and `Rejected` hold the failures.

Before anything goes into `designs/panel.csv`: run it through `make qc` (no unpaired cysteines; BindCraft omits C by default) and `make diversity` (under 70% identity to the rest of the panel).

## What to expect

From the smoke test (7DJN chain A, 65 to 75 aa binders, blank hotspot):

- A trajectory takes about **14 to 42 minutes** on this 579-residue target. The post-AF2 stage (MPNN, validation, relax, scoring) added about 13 minutes for one trajectory.
- Only about **1 in 4** trajectories got past the initial AF2 confidence check; the others were dropped for low pLDDT or severe clashes. A real hotspot should help. Plan for low yield on one GPU, not the brief's 12.
- `max_trajectories` in the advanced settings counts only trajectories that passed AF2 and were relaxed, so the run keeps going until `number_of_final_designs` is reached or enough pass.
- The smoke test used `no_filters`. Its two accepted designs are plumbing checks, not candidates: one had ipTM 0.82, the other 0.18.

## Gotchas already hit

- **`libgfortran.so.5` for `DAlphaBall.gcc`.** The binary needs the env's lib directory on `LD_LIBRARY_PATH`, or PyRosetta scoring dies with `DALPHABALL output nan` after a design has already passed AF2. `run_bindcraft.sh` appends `$CONDA_PREFIX/lib`. If you launch BindCraft any other way, set it yourself.
- **`set -u` breaks conda activation.** The nvcc activate script uses an unset variable. The launcher runs `set +u` before activating.
- **Open-file limit is 1024.** The launcher raises it.
- **PyRosetta is non-commercial licensed.** Fine for the hackathon; it matters if this work continues commercially. FreeBindCraft is the PyRosetta-free option and is not installed.
- **A container restart would kill tmux sessions** (not observed yet, but the box is a container). `/data` keeps the install and outputs; re-launch from the saved JSON.
