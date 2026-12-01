"""FASTA reading and the amino-acid alphabet used by the candidate checks."""

from __future__ import annotations

from pathlib import Path

AMINO_ACIDS = set("ACDEFGHIKLMNPQRSTVWY")


def read_fasta(path: str | Path) -> list[tuple[str, str]]:
    """Return (header, sequence) records. The header has no leading '>'."""
    records: list[tuple[str, str]] = []
    header: str | None = None
    chunks: list[str] = []
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith(">"):
            if header is not None:
                records.append((header, "".join(chunks)))
            header = line[1:].strip() or "unnamed"
            chunks = []
        else:
            if header is None:
                header = Path(path).stem
            chunks.append(line)
    if header is not None:
        records.append((header, "".join(chunks)))
    return records


def clean_sequence(sequence: str) -> str:
    return "".join(sequence.split()).upper()
