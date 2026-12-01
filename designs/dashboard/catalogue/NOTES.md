# Catalogue

A quiet, light, monochrome catalogue of candidate ids and official panels for the ProteinRouter ledger. One reading column. Each row is a candidate (`seq_` + 16 hex) or an official panel (`p-` + 12 hex), with the run it came from, a current or stale mark, and the decision that cited it.

The live dashboard stays the three-pane console. This file does not replace it. Sample rows are hardcoded. Nothing on the page polls workers, spends budget, approves a step, or invalidates a run.

## Page

- Masthead is one line: the wordmark and two in-page links. The title sits near body size so the first entries begin in the opening view.
- A dotted rule closes the opening. Hairline rules separate entries. Captions sit under the identifier: label, run, decision.
- Stale is the word “stale”, with a dotted underline, plus the date and reason in the caption. The same ink is used for current and stale.
- Candidates are ordered so rows that share a decision sit together. Panels name the candidate ids they hold and state that controls were scored with the same Boltz-2 settings.
- Two of the eleven rows are stale. The run is described as kept on disk. The citing decision is stale with it.

## References

Composition comes from three screens. Genre evidence from the monochrome / serious / light set pulled toward a grotesk (about three quarters of the measured sites). This page takes that, and keeps the accent neutral.

1. **Emigre**, `emigre-com--essays-magazine-legible` — [emigre.com](https://emigre.com). Catalogue, light, serious. Used: a text page with no hero image, sentence case, a title with the author line directly under it, and a dotted rule as the only ornament between prologue and list. Set aside: cream paper, brown ink, orange links, and the large display face.
2. **NoGood · Shop**, `nogood-studio--shop` — [nogood.studio/shop](https://nogood.studio/shop). Catalogue. Used: a left-aligned sentence-case headline, then items whose caption sits under a thin black rule (identifier, then the line that says what it is). Set aside: the product grid, photography, red covers, and the shop chrome.
3. **Buck**, `buck-co--branding` — [buck.co](https://buck.co). Light, serious, grotesk, white paper. Used: a small masthead, a headline close to body size, no call to action, and open paper around a single column. Set aside: the black hero block and the decorative lettering.

## Type and paper

- Paper `#f7f6f3`, ink `#1c1c1c`, secondary `#3f3f3c`. No second hue.
- Helvetica / Arial for prose. A system monospace for ids only.
- Section gap 96px. The column is centered, max 52rem, with at least 24px of side padding. Captions hold to about 40rem.

## Sample ledger

Ids follow the ledger patterns: `seq_` + 16 hex, `r-` / `d-` / `p-` + 12 hex. Run names follow the bundled demo specs (HSA validation, site I cycle, generator comparison, zinc site, ipSAE collapse). Panel names are slugs. The copy treats ipTM and ipSAE as model outputs recorded in a decision, not as measured binding.
