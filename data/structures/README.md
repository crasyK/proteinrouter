# Reference structures

Public RCSB copies fetched on 27 November 2026, before the official starter bundle arrived. If the hackathon files differ, replace these and keep their residue numbering. The brief says to use the numbering in the supplied file.

| File | What it is | Chains |
| --- | --- | --- |
| `7DJN.pdb` | Apo HSA, 2.04 Å. Crystallographic dimer: both chains are albumin. Use **chain A**. | A, B |
| `8Z8V.pdb` | HSA bound to the ALB8 VHH from ozoralizumab. The example to learn from, not to copy. | A = HSA, B = ALB8 VHH (115 aa) |
| `8OI2.pdb` | HSA bound to the ALB1 megabody. The brief describes the binding module as a domain-II nanobody. | A = HSA, B = ALB1 megabody |

On these three files, HSA chain A author residue numbers match mature albumin (UniProt P02768 residue 25 = mature residue 1). The files are missing some disordered residues, so a residue number can be absent even when the numbering scheme matches. Domain ranges in mature numbering are in `data/sequences/domains.tsv`.

JapanFold can fetch the same entries itself with `"structure": "pdb:7DJN"`. These local copies are for looking at the structures and for jobs that name them by alias.
