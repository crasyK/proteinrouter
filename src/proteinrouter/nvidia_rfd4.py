"""Client for NVIDIA's hosted RFD4-Proteina endpoint (build.nvidia.com free tier).

POST https://health.api.nvidia.com/v1/biology/ipd/rfd4-proteina/generative
Authorization: Bearer $NVIDIA_CLOUD_API_KEY (an NGC personal key).

`smoke` sends one small unconditioned monomer to prove the key and the endpoint
work. The free tier is rate limited; 429, 503 and 504 are retried with backoff.
"""

from __future__ import annotations

import json
import time
from typing import Any

from . import nvidia_nim
from .nvidia_nim import NvidiaError

ENDPOINTS_PATH = nvidia_nim.ENDPOINTS["rfd4"][0]

_CIF_HEADER = (
    "data_structure\n#\nloop_\n"
    "_atom_site.group_PDB \n_atom_site.type_symbol \n_atom_site.label_atom_id \n"
    "_atom_site.label_alt_id \n_atom_site.label_comp_id \n_atom_site.label_asym_id \n"
    "_atom_site.label_entity_id \n_atom_site.label_seq_id \n"
    "_atom_site.pdbx_PDB_ins_code \n_atom_site.auth_seq_id \n"
    "_atom_site.auth_comp_id \n_atom_site.auth_asym_id \n_atom_site.auth_atom_id \n"
    "_atom_site.Cartn_x \n_atom_site.Cartn_y \n_atom_site.Cartn_z \n"
    "_atom_site.pdbx_PDB_model_num \n_atom_site.id \n"
)


def glycine_backbone_cif(length: int) -> str:
    """Poly-glycine placeholder. For `generation` only the token count is used."""
    rows = []
    atom_id = 1
    for res in range(1, length + 1):
        x0 = (res - 1) * 3.8
        for name, element, dx in (("N", "N", 0.0), ("CA", "C", 1.5), ("C", "C", 3.0), ("O", "O", 3.6)):
            rows.append(
                f"ATOM {element} {name} . GLY A 1 {res} . {res} GLY A {name} "
                f"{x0 + dx:.1f} 0.0 0.0 1 {atom_id}"
            )
            atom_id += 1
    return _CIF_HEADER + "\n".join(rows) + "\n"


def monomer_request(length: int, replicates: int = 1) -> dict[str, Any]:
    return {
        "task": "generation",
        "input": {
            "format": "annotated_cif",
            "example_id": f"monomer_{length}",
            "file": {"filename": "backbone.cif", "content": glycine_backbone_cif(length)},
        },
        "sampling": {"num_replicates": replicates, "recycle_strategy": "thinking_low"},
    }


def generate(body: dict[str, Any], *, attempts: int = 5) -> dict[str, Any]:
    return nvidia_nim.post(ENDPOINTS_PATH, body, attempts=attempts)


def smoke(length: int = 60) -> int:
    started = time.time()
    result = generate(monomer_request(length))
    designs = result.get("designs", [])
    print(f"ok in {time.time() - started:.1f}s: task={result.get('task')} designs={len(designs)}")
    for key in ("model", "warnings"):
        if result.get(key):
            print(f"{key}: {json.dumps(result[key])[:300]}")
    for design in designs:
        print(f"{design.get('design_id')}: {design.get('sequence', '')[:80]}")
    return 0 if designs else 1
