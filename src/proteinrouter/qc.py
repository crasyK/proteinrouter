"""Sequence checks that match the challenge submission rules.

The hard rule is no unpaired cysteine. An odd cysteine count fails that rule.
An even count only means pairing is possible; it does not prove the intended
disulfides. Non-standard letters fail because a nominated sequence has to be
a plain amino-acid string with no tags.
"""

from __future__ import annotations

from dataclasses import dataclass

from proteinrouter.sequences import AMINO_ACIDS, clean_sequence


@dataclass(frozen=True)
class SequenceReport:
    length: int
    cysteines: tuple[int, ...]
    illegal: tuple[str, ...]
    ok: bool
    notes: tuple[str, ...]

    @property
    def cysteine_count(self) -> int:
        return len(self.cysteines)


def inspect_sequence(sequence: str) -> SequenceReport:
    seq = clean_sequence(sequence)
    illegal = tuple(sorted({aa for aa in seq if aa not in AMINO_ACIDS}))
    cysteines = tuple(i + 1 for i, aa in enumerate(seq) if aa == "C")
    notes: list[str] = []
    ok = True
    if not seq:
        ok = False
        notes.append("empty sequence")
    if illegal:
        ok = False
        notes.append("letters outside the 20 standard amino acids: " + "".join(illegal))
    if len(cysteines) % 2 == 1:
        ok = False
        notes.append(
            f"{len(cysteines)} cysteines (odd), so at least one is unpaired"
        )
    elif cysteines:
        notes.append(
            f"{len(cysteines)} cysteines; pairing is not verified, only that the count is even"
        )
    else:
        notes.append("no cysteines")
    return SequenceReport(
        length=len(seq),
        cysteines=cysteines,
        illegal=illegal,
        ok=ok,
        notes=tuple(notes),
    )
