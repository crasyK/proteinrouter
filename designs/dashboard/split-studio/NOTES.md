# split-studio

A quiet ledger page for one open run. The left rail is a narrow list of run names. The right side is a single record: status, submitter, stale state, and the decision. There is no third column, no log, and no catalog.

Sample rows are hardcoded fixtures in the shape of the runner’s ledger (`status`, `submitted_by`, the stale marker, and a citation-checked decision). Names follow the bundled demo runs. Submitters are token labels (`bench`, `site`, `metric`), not people. Nothing here calls a provider.

## References

Three screens, used for composition rather than copied as pages.

**Are.na, Developers** — [are.na](https://are.na) — `are-na--developers-explore`

Split pane. The left column is about a fifth of the width and lists names with a quiet second line (there, an endpoint count). The right column is one document: a small kicker, a sentence-case title, then prose. Cream paper `#f7f3ea` near their `#fcf4e4`, brown ink, and a tan rule `#c0a07c` where the decision begins. No hero and no call to action.

**KKAA, Olive Bay Hotel** — [kkaa.co.jp](https://kkaa.co.jp) — `kkaa-co-jp--en-project-olive-bay-hotel`

One project, then a short stack of facts, then a single paragraph. The page is almost monochrome. Olive `#6a5428` is used only for the word “stale”, the way their olive-gold date label is the only color break. Status, failure, and approval stay words in the same ink.

**Everlane, The Startup Polo** — [everlane.com](https://everlane.com) — `everlane-com--products-mens-cfo-polo-navy`

The right-hand record is a few tracked labels (`Status`, `Submitter`, `Stale`) with one decision under them. Their commerce button, sale color, and photo grid are not part of this page. The decision is a sentence, not an action.

## Type and measure

Grotesk throughout, matching the split-studio genre (system sans: Avenir Next, Segoe UI, Liberation Sans, Helvetica). The run name is 28px; the decision choice is 22px; facts are 17px. The record column stops at 36rem so the reason stays a paragraph. The rail does not become a table.

## Left out

Logs, step lists, spend, catalog, filters, approval buttons, and a third pane. Selecting a name only changes which record is open.
