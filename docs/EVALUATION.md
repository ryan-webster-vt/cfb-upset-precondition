# Evaluation — P6 validation, audit, promotion, and retrieval

Status: **P6.2–P6.7 and P6.9 implemented**; P6.8 (one tuning round) and the P6 gate
remain open because no live-evidence audit could be run (`.env` has no Brave key).
All numbers below are from the real corpus in `data/cfb.db` (2021–2025, 3,730 games,
16 active specs, 59,680 labels) and the seeded research path (AD-042).

## Data and splits

| split | seasons | role |
| --- | --- | --- |
| dev | 2021, 2022, 2023 | estimation + between-season stability |
| validation | 2024 | effect sign check |
| test | 2025 | held-out report only |

Exposure is the deterministic precondition label (`labeled_games.label`); the outcome
is the game upset, recomputed from the winner and the pre-game favourite, so statistics
do not depend on `data/labels_v1.parquet`.

## P6.1 / P6.3 — effect, interval, and stability

- RD = P(upset | holds) − P(upset | not holds), with a 95% basic bootstrap
  (2,000 resamples, seed `20260101`; season-clustered on dev, game-level on the
  single-season val/test splits).
- Adjusted OR from a logistic model on `holds`, `logit(market_prob)`, and
  `strength_diff`; the LR test compares it with the market+strength-only model.
- Stability is sign agreement across dev seasons: ≥2 of 3. Val/test report
  `n/a (1 season)` because one season cannot show between-season stability.
- Real run: 48 rows (16 specs × 3 splits), 45/48 adjusted models converged,
  **6/48** RD intervals with a positive lower bound, **15/16** dev sign-stable.
  `spec-moderate-market-favorite` is `n/a` because `spread_open_abs` starts in 2023.

## P6.2 — multiplicity control

`benjamini_hochberg` is a hand step-up with a cumulative-minimum pass, applied across
specs **within each split**. It matches
`statsmodels.stats.multitest.multipletests(method="fdr_bh")` on 1,000 random vectors
with max absolute difference `< 1e-12`. A 2,000-corpus × 20-spec null simulation keeps
the family-wise false-discovery proportion near `q = 0.10`. Every `stat_results` row
stores both `p_value` and `q_value`.

## P6.4 — promotion rule (§8.2)

A spec is `validated` only when **all** of the following hold:

- dev RD ≥ +5 pp, CI lower bound > 0, adjusted OR ≥ 1.25, q < 0.10;
- validation-split RD > 0;
- ≥300 evaluable dev games and ≥30 label positives;
- dev sign stability in ≥2 of 3 seasons;
- audit precision ≥ 0.80 (a missing audit is `provisional`, not `validated`);
- at least one citation.

A spec with the core effect but a missing prerequisite is `provisional`; a spec whose
effect fails, whose measured precision is < 0.80, or whose only audits are `UNKNOWN`
is `rejected`. Each run appends to `promotion_history` (migration `0002`).

### Real-corpus result (`promo-20261201T232238Z`)

`0 validated · 0 provisional · 16 rejected`. This is a finding, not a pipeline fault:
the smallest per-split BH q-value on the real corpus is ≈0.51, so no spec survives
§8.2 multiplicity control. Three specs have a positive dev RD and positive CI
(`home-cold-form`, `home-post-bye`, `home-weak-recent-margin`) but still fail q and the
pending audit check.

| spec | dev RD | dev CI low | dev q | val RD | status |
| --- | ---: | ---: | ---: | ---: | --- |
| `spec-away-hot-form` | 0.023 | -0.050 | 0.514 | 0.056 | rejected |
| `spec-away-long-travel` | -0.029 | -0.097 | 0.670 | 0.037 | rejected |
| `spec-away-lookahead-ranked` | 0.006 | -0.104 | 0.564 | -0.079 | rejected |
| `spec-away-market-favorite` | -0.088 | -0.200 | 0.670 | 0.061 | rejected |
| `spec-away-short-rest` | -0.134 | -0.881 | 0.670 | -0.291 | rejected |
| `spec-away-short-week` | -0.022 | -0.055 | 0.514 | 0.007 | rejected |
| `spec-away-strong-recent-margin` | 0.060 | -0.002 | 0.514 | 0.079 | rejected |
| `spec-away-timezone-shift` | -0.089 | -0.141 | 0.514 | 0.029 | rejected |
| `spec-away-weak-defense` | -0.067 | -0.122 | 0.670 | -0.110 | rejected |
| `spec-high-altitude-home` | -0.011 | -0.060 | 0.514 | 0.148 | rejected |
| `spec-home-cold-form` | 0.085 | 0.016 | 0.514 | 0.046 | rejected |
| `spec-home-lookahead-ranked` | -0.018 | -0.112 | 0.514 | 0.009 | rejected |
| `spec-home-post-bye` | 0.069 | 0.001 | 0.514 | 0.095 | rejected |
| `spec-home-weak-recent-margin` | 0.092 | 0.003 | 0.670 | 0.039 | rejected |
| `spec-home-win-streak-letdown` | -0.111 | -0.160 | 0.670 | -0.067 | rejected |
| `spec-moderate-market-favorite` | -0.035 | -0.104 | 0.670 | 0.009 | rejected |

A synthetic planted-effect corpus (`tests/integration/test_p6_pipeline.py`) confirms the
same path promotes a true +12 pp spec and rejects a null one, so the rule is not
"reject everything by construction".

## P6.5 / P6.6 / P6.7 — label audit

- Sample: 50 `spec × label` pairs, stratified proportionally with a floor of one per
  non-empty stratum, fixed seed `20260101`; reproducible and reported. The real
  dry-run drew 50 pairs across all 16 specs and both labels.
- Evidence: `--live-evidence` searches whitelisted domains (Brave), keeps ≤3 pages
  published before kickoff, snapshots text, and passes anonymised passages to the
  adjudicator. Without live evidence, the spec's accepted citations are used as a
  fallback (clearly weaker; intended for wiring tests).
- `Adjudicator`: separate chat model (`VT_ARC_ADJUDICATOR_MODEL`, default
  `gpt-oss-120b`), fresh context, lettered and shuffled passages, no spec id, label,
  agent name, model name, or worker rationale. `NOT_HOLD` without a contradicting
  quote is downgraded to `UNKNOWN`; an LLM fault is also `UNKNOWN`.
- Metrics: precision/recall with Wilson 95% CIs (parity with `statsmodels` <
  `1e-12`), planted-positive recall, and an explicit `UNKNOWN` count. Precision < 0.80
  blocks validation; an all-`UNKNOWN` spec is rejected.
- Persistence: `label_audits.quote` added by migration `0003`.

**Current limitation:** `.env` has no `BRAVE_API_KEY`, and the Brave endpoint returns
HTTP 422 without one. A live ARC adjudication works, but `--live-evidence` currently
yields `UNKNOWN`, so the real corpus has **no measured audit precision** yet and every
spec remains ineligible for `validated`. Supplying a Brave key (or approving a Serper
adapter, since `.env` already has `SERPER_API_KEY`) is the unblock for P6.8.

## P6.9 — citation index and retrieval

- Space: local Ollama `qwen3-embedding:8b`, **4096-d**, collection tagged
  `{model, dim, instruction_template, normalized}`. The CLI fails loudly if Ollama is
  unavailable and never queries a different-width space.
- Chunks: one per accepted citation (title/quote/rationale) plus the research summary.
- Real run `reports/citation_index_20261201T231746Z.*`: **33 chunks**, **16/16** specs
  retrieved their own chunk in the top 3 (**100%**, target ≥80%).

## Reproduce

```bash
conda activate ads_5984
python -m cfb_upset.pipelines.build_preconditions --stage validate --db data/cfb.db
python -m cfb_upset.pipelines.build_preconditions --stage audit --db data/cfb.db --dry-run
python -m cfb_upset.pipelines.build_citation_index --db data/cfb.db
pytest -q
```

Reports are written to `reports/stats_<ts>.{md,json}`, `label_audit_<ts>.{md,json}`,
and `citation_index_<ts>.{md,json}`.
