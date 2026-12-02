# Index-first

A light ledger index: one list of runs, and one open record on the same paper. Sample data is hardcoded. Nothing under `src/` is wired up.

## References

Composition only. Branding, photography, and marketing chrome stayed on those sites.

1. [Basic Agency](https://basicagency.com) — capture `basicagency-com--case-studies`. Warm off-white paper, a left-aligned page, and a catalog line: “Showing” on the left, the count on the right, a hairline, then the index. Small, quiet labels. No hero image.
2. [Perplexity](https://perplexity.ai) — capture `perplexity-ai--comet`, the archive’s index-first hit for this brief. Near-white warm paper, sentence case, a small status line above the title, and a lot of air. The orbs, browser mock, and pill button were not used.
3. [Lookback](https://lookback.com) — capture `lookback-com--all-lookbacks-features`. A modest one-line title with a short line under it, and no filled button in the reading block. The mint field, speech-bubble graphic, and floating sign-up bar were not used.

`recommend` also returned an Index archetype: a hand-set table of contents, numbered, monospace, no underlines. That is the run list. Catalogue numbers and decision phase ids are IBM Plex Mono; everything else is IBM Plex Sans, the grotesk the light/calm set actually uses.

## Macrostructure

Index-first. The list is the page. Opening a run keeps the list and adds one reading column: status, name, who submitted it, parent fork, a stale banner when the run is stale, and the latest decision. Approve and Cancel are text, the same weight, with a typed confirm before cancel. Closing the record (`All runs`, or Escape) returns to the list alone, in a single column. On a narrow screen the open record replaces the list until you go back.

The open sample is `hsa-7djn-site-map`: waiting for approval, forked from `hsa-8oi2-baseline`, stale, with a stale decision. Names are public PDB benchmarks (albumin 7DJN, 8OI2, 8Z8V; ubiquitin 1UBQ).

## Left out of the live console

When this study was drawn, the live page was a three-pane ops console: run list, run detail, activity stream, and system stats, under a bar of connection state, view tabs, and key stats. The live page is now the ledger dashboard.

This version leaves out:

- The activity stream and the system pane
- Worker counts and other system stats
- The SSE connection pill and any event-stream internals
- The tool catalog, run-kind chips, and origin chips
- Search, status filters, and the token gate
- Theme switching, toasts, spend, and the step story

Approve and Cancel appear only when the run can take them. A queued or running run can be cancelled. Approve is only there while a run needs approval. Finished runs keep the decision and offer neither action.
