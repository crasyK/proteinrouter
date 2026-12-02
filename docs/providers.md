# Free and cheap providers beyond the ones we already use

Found on 27 Nov 2026 with Exa (no Firecrawl key in `.env`, so Exa's page fetch did the scraping). "Tested" means we called it from this repo. Everything else is what the provider's own page says, not something we ran. Free tiers change; check the page before relying on a number.

## Already wired in the code

| Provider | Key | What it does | Status |
| --- | --- | --- | --- |
| ESM Atlas | none | ESMFold v1 structure from a sequence, up to about 400 residues | Tested: 76 residues in 0.7 s. `proteinrouter.free_providers.esmatlas_fold` |
| ColabFold public MSA server | none | MSA for a sequence (UniRef, env DB, PDB70 hits) | Tested: 76 residues in 3.8 s. `proteinrouter.free_providers.colabfold_msa` |

Both are shared public services with no SLA, and the ColabFold server keeps queries for a while. Use them for generic or already-public sequences, and keep the NVIDIA and JapanFold routes for anything we care about. The ColabFold upload needs `q` as a file part; a plain form field is rejected with "http: no such file".

## Free with a signup (not tested)

| Provider | What the page says | API | Env var |
| --- | --- | --- | --- |
| [Rowan](https://www.rowansci.com/pricing) | **Key in `.env`, works.** The SDK's `whoami()` shows 0.0 credits but the web UI shows the org balance, and a co-folding job ran (79 s, 3.27 credits). The MSA workflow is refused on this plan. Enabled workflows include `protein_binder_design`, `protein_cofolding`, `msa` and `protein_md`. The page says: free tier 20 credits a week plus 500 on signup. GPU jobs cost 3 credits a minute, so the signup credits are roughly 160 GPU minutes. Boltz-2, Chai-1, co-folding | Free Python API on every account | `ROWAN_API_KEY` |
| [Tamarind Bio](https://www.tamarind.bio/pricing) | Free plan "for academics and individual scientists", all models. The free plan's job cap is not stated on the pricing page | Open API; documented limit 10 requests a second. **Key minted on 27 Nov, stored in `.env` (`TAMARIND_API_KEY`) and claimed the same day**, so it no longer expires. 10 jobs a month, all 404 tools. One esmfold job has run (about 9 minutes, mostly queue) | `TAMARIND_API_KEY` |
| BioLM | **Down.** An open [issue](https://github.com/BioLM/biolm-sdk/issues/28) reports biolm.ai and all its subdomains resolving to a parked-domain page since about 2 Oct 2026, with every client failing at the TLS handshake. Dropped | none | none |
| Hugging Face ZeroGPU Spaces | Dropped (see below) | `gradio_client` | none |
| [Latent Labs](https://www.latentlabs.com/latent-y-research-tier/) | Approved researchers get 250 free Latent-Y designs a day; the platform has a free tier for Latent-X. Access needs an application and review | Platform; API availability not confirmed | none yet |
| [Neurosnap](https://neurosnap.ai/docs/platform/credits) | One free credit for academic use, then $1 a credit. Dropped: the free tier is too small to route work through | Yes | none |

### Tamarind covers models that are blocked elsewhere

`/tools.json` (no key needed) lists tool types such as `proteina-complexa` (blocked on Nebius), `bindcraft`, `bindcraft2`, `boltzgen`, `boltz`, `chai`, `rfdiffusion3`, `rf3`, `openfold3-nim`, `esmfold2`, `proteinmpnn` and `ligandmpnn`. The free plan is 10 jobs a month, so keep them for what no other route offers (Proteina-Complexa, BindCraft2) and check each payload first with `POST /api/validate-job`, which is free and does not use a job. The key goes in an `x-api-key` header. A real run has not been made yet. One dry-run validation of an AlphaFold payload was accepted.

### Hugging Face

Dropped by decision on 27 Nov. For the record: ZeroGPU gives a Pro account 40 GPU minutes a day (5 on a free account), and the RFD4 Space (`nvidia/rfd4-proteina-zerogpu`) requires a Hugging Face token, so it was never callable without one. Nothing in the code uses it.

## Credits and free compute

| Offer | Details | Fit |
| --- | --- | --- |
| [Modal Starter](https://modal.com/pricing) | $30 of compute each month, per-second GPU billing (H100 about $3.95 an hour). [Academics](https://modal.com/academics) can get more, up to $10k per a third-party summary | We would run our own models in functions. Needs a Modal account and code |
| Modal and Anthropic protein-design credits | A [post](https://www.linkedin.com/posts/modal-labs_weve-partnered-with-anthropic-to-contribute-activity-7506762547577143298-uWi1) says up to $250K in Modal credits for researchers doing open protein design. The application route was not on the page | Worth one email or form if we want a GPU back end of our own |
| [Nebius AI Builder Program](https://dev.nebius.com/builders) | $25 of AI Cloud credits, no card; covers an H100 for up to a day on Spot | We already have an H100 box and the Scientific AI workspace; this may be a second pool |
| Free notebook GPUs (Kaggle, Colab, Lightning AI) | Time-capped notebooks, not APIs | Only as manual overflow, or as workers that poll our job queue |

## Not worth wiring

- **Boltz API** ([post](https://boltz.com/boltzmol-boltzprot-api)): about $0.025 a prediction. The launch credits ($100 academic, $2,000 company) ran for two weeks in June 2026, so assume they are gone. Rowan also exposes the closed Boltz 2.1 through the Boltz API.
- **Amazon Bio Discovery, OpenProtein.AI, Diffuse Bio**: free academic or signup credits, but web-first and not checked for an API.
- **EvolutionaryScale Forge**: could not confirm a free tier.

## What would make sense next

1. Tamarind: spend the remaining 9 jobs a month on models no other route has (Proteina-Complexa, BindCraft2), after a free `validate-job` call on each payload.
2. Rowan: rerun co-folding with `max_credits` of 20 or more; try `protein_binder_design` once.
3. The router (built by another agent) should read provider limits from `docs/provider_matrix.csv` rather than from this page. The clients here are plain functions with no state, so they can be registered as routes without changes.
