"""Hosted NVIDIA BioNeMo NIM endpoints (build.nvidia.com free tier).

Base: https://health.api.nvidia.com/v1/biology/<org>/<model>/<action>
Auth: Authorization: Bearer $NVIDIA_CLOUD_API_KEY (an NGC personal key).

ENDPOINTS lists what answered with the account key on 27 Nov 2026 (an empty
POST body returned a validation error, so the route exists and the key is
accepted). It does not mean a model has been used for HSA. The free tier is
rate limited; 429, 503 and 504 are retried with backoff.

Nothing here picks hotspots; `rfdiffusion_binder` takes them if the caller has them.
"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BASE = "https://health.api.nvidia.com/v1/biology"
RETRY_STATUS = (429, 503, 504)

# name -> (path, what it is, status from the 27 Nov probe)
ENDPOINTS: dict[str, tuple[str, str, str]] = {
    "rfd4": ("ipd/rfd4-proteina/generative", "RFD4-Proteina: backbone and sequence together", "ok, smoke-tested"),
    "rfdiffusion": ("ipd/rfdiffusion/generate", "RFdiffusion v1 backbones (contigs, hotspots)", "route ok, not run"),
    "proteinmpnn": ("ipd/proteinmpnn/predict", "ProteinMPNN sequence design from a PDB", "ran on a tiny input"),
    "boltz2": ("mit/boltz2/predict", "Boltz-2 complex prediction and affinity", "ran on a tiny input"),
    "openfold3": ("openfold/openfold3/predict", "OpenFold3 complex prediction", "route ok, not run"),
    "msa": ("colabfold/msa-search/predict", "MSA search (UniRef30, ColabFold env DB)", "ran on a tiny input"),
    "evo2": ("arc/evo2-40b/generate", "Evo 2 40B (DNA language model)", "route ok, not run"),
    "genmol": ("nvidia/genmol/generate", "GenMol small-molecule generation", "answered an empty body with molecules"),
    "diffdock": ("mit/diffdock", "DiffDock docking (path may need a suffix)", "HTTP 500 on empty body, unclear"),
    "molmim": ("nvidia/molmim/generate", "MolMIM molecule optimisation", "HTTP 500 on empty body, unclear"),
}
# Probed and not available to this account (or the path is wrong): ESMFold
# (account not entitled), OpenFold2, Proteina-Complexa, La-Proteina, ESM2.


class NvidiaError(RuntimeError):
    pass


def _key() -> str:
    key = os.environ.get("NVIDIA_CLOUD_API_KEY", "").strip()
    if not key:
        raise NvidiaError(
            "NVIDIA_CLOUD_API_KEY is not set. Add it to .env (see .env.example)."
        )
    return key


def post(path: str, body: dict[str, Any], *, attempts: int = 5, timeout: int = 600) -> Any:
    headers = {
        "Authorization": f"Bearer {_key()}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "NVCF-POLL-SECONDS": "300",
    }
    data = json.dumps(body).encode()
    for attempt in range(1, attempts + 1):
        req = urllib.request.Request(f"{BASE}/{path}", data=data, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode())
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:800]
            if exc.code in RETRY_STATUS and attempt < attempts:
                time.sleep(min(60, 5 * 2 ** (attempt - 1)))
                continue
            raise NvidiaError(f"POST {path} -> HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise NvidiaError(f"POST {path} failed: {exc.reason}") from exc
    raise NvidiaError(f"POST {path}: retries exhausted")


def msa_search(sequence: str, databases: tuple[str, ...] = ("Uniref30_2302",)) -> dict[str, str]:
    """Return {database: a3m text}. The hosted service can take minutes on long chains."""
    result = post(
        ENDPOINTS["msa"][0],
        {
            "sequence": sequence,
            "databases": list(databases),
            "e_value": 0.0001,
            "output_alignment_formats": ["a3m"],
        },
    )
    alignments = result.get("alignments") or {}
    return {db: alignments[db]["a3m"]["alignment"] for db in databases if db in alignments}


def proteinmpnn_design(
    pdb: str | Path,
    num_sequences: int = 8,
    temperature: float = 0.1,
    *,
    soluble: bool = False,
) -> Any:
    """ProteinMPNN on a PDB file path. Returns the raw response (sequences, scores)."""
    return post(
        ENDPOINTS["proteinmpnn"][0],
        {
            "input_pdb": Path(pdb).read_text(),
            "num_seq_per_target": num_sequences,
            "sampling_temp": [temperature],
            "use_soluble_model": soluble,
            "ca_only": False,
        },
    )


def rfdiffusion_binder(
    target_pdb: str | Path,
    contigs: str,
    hotspots: list[str] | None = None,
    diffusion_steps: int = 50,
) -> Any:
    """RFdiffusion v1 binder. `contigs` example: 'A25-300/0 60-100'; hotspots like ['A56','A59'].

    Hotspots are optional; without them the model picks the interface.
    """
    body: dict[str, Any] = {
        "input_pdb": Path(target_pdb).read_text(),
        "contigs": contigs,
        "diffusion_steps": diffusion_steps,
    }
    if hotspots:
        body["hotspot_res"] = hotspots
    return post(ENDPOINTS["rfdiffusion"][0], body)


def boltz2_predict(
    chains: dict[str, str],
    *,
    msas: dict[str, str] | None = None,
    sampling_steps: int = 50,
    recycling_steps: int = 10,
    diffusion_samples: int = 5,
) -> Any:
    """Boltz-2 on {chain_id: protein sequence}. msas maps chain_id -> A3M text.

    Without an MSA the model still runs, with weaker predictions on natural proteins.
    Defaults are the strong settings (diffusion_samples 5, recycling_steps 10) shared by every Boltz-2 flow tool;
    1 and 3 failed to recognise a known binder (ipTM 0.25 vs 0.63).
    """
    polymers = []
    for chain_id, sequence in chains.items():
        polymer: dict[str, Any] = {"id": chain_id, "molecule_type": "protein", "sequence": sequence}
        if msas and chain_id in msas:
            polymer["msa"] = {
                "msa_search": {"a3m": {"alignment": msas[chain_id], "format": "a3m", "rank": 0}}
            }
        polymers.append(polymer)
    return post(
        ENDPOINTS["boltz2"][0],
        {
            "polymers": polymers,
            "recycling_steps": recycling_steps,
            "sampling_steps": sampling_steps,
            "diffusion_samples": diffusion_samples,
        },
    )


def list_endpoints() -> None:
    for name, (path, what, status) in ENDPOINTS.items():
        print(f"{name:12} {what:55} [{status}]  {path}")
