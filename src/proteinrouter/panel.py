"""Pairwise identity for the Stage 1 diversity rule.

Identity is the fraction of columns in a Needleman–Wunsch global alignment
that are exact matches. Gap columns count in the denominator, so a short
fragment of a longer sequence does not look 100% identical. A pair at or
above 70% is redundant under the brief.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

IDENTITY_CUTOFF = 0.70


def global_identity(a: str, b: str) -> float:
    if a == b:
        return 1.0 if a else 0.0
    n, m = len(a), len(b)
    if n == 0 or m == 0:
        return 0.0
    dp = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(1, n + 1):
        dp[i][0] = -i
    for j in range(1, m + 1):
        dp[0][j] = -j
    for i in range(1, n + 1):
        ai = a[i - 1]
        prev = dp[i - 1]
        row = dp[i]
        for j in range(1, m + 1):
            diag = prev[j - 1] + (1 if ai == b[j - 1] else -1)
            delete = prev[j] - 1
            insert = row[j - 1] - 1
            row[j] = diag if diag >= delete and diag >= insert else max(delete, insert)
    i, j = n, m
    matches = columns = 0
    while i or j:
        if i and j:
            diag_score = dp[i - 1][j - 1] + (1 if a[i - 1] == b[j - 1] else -1)
            if dp[i][j] == diag_score:
                columns += 1
                matches += a[i - 1] == b[j - 1]
                i -= 1
                j -= 1
                continue
        if i and dp[i][j] == dp[i - 1][j] - 1:
            columns += 1
            i -= 1
            continue
        columns += 1
        j -= 1
    return matches / columns if columns else 0.0


@dataclass(frozen=True)
class RedundantPair:
    left: str
    right: str
    identity: float


def redundant_pairs(
    named: list[tuple[str, str]], cutoff: float = IDENTITY_CUTOFF
) -> list[RedundantPair]:
    flagged: list[RedundantPair] = []
    for i, (name_a, seq_a) in enumerate(named):
        for name_b, seq_b in named[i + 1 :]:
            ident = global_identity(seq_a, seq_b)
            if ident >= cutoff:
                flagged.append(RedundantPair(name_a, name_b, ident))
    return flagged


def read_panel(path: str | Path) -> list[dict[str, str]]:
    with Path(path).open(newline="") as handle:
        return list(csv.DictReader(handle))


def sequences_from_panel(path: str | Path) -> list[tuple[str, str]]:
    rows = []
    for row in read_panel(path):
        seq = "".join((row.get("sequence") or "").split()).upper()
        if not seq:
            continue
        name = row.get("id") or row.get("name") or f"row-{len(rows) + 1}"
        rows.append((name, seq))
    return rows
