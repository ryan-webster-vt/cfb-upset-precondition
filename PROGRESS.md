# PROGRESS — CFB Upset Condition Profiler

**Persistent state for implementation.** Read `IMPLEMENTATION_PLAN.md` first; this file records
what is actually done, what is next, what is blocked, and why decisions were made.
**Plan version:** 1.3 (2026-11-22); P4 progress recorded 2026-12-01.
**Status:** `P4 IN PROGRESS` (2026-12-01) — the research stack is implemented and offline-tested in
the working tree: the 20-candidate catalog, `Research Worker`, JSON-only LLM extractor, the
operationalizability gate, canonical-hash dedupe, versioned spec store, the
`build_preconditions --stage research` CLI, and the local Deep Research stdio→HTTP bridge
(AD-039/AD-040). Live Deep Research was verified in pieces (two real tool calls, 5 citations, and a
valid extracted rule), but the owner stopped the live smoke loop (AD-042), so **the P4 gate run will
use `--provider seeded`**. **The real-corpus research run has not been executed**, so `precondition_spec`
and `spec_store` still hold **0** rows and no `reports/research_*` evidence exists; the P4 gate
(≥12 operational specs, exactly one call per candidate, versioning intact) is therefore
**unproven**. `P3 COMPLETE` remains the last *gated* phase: **212,610** feature rows with **0**
admissible values at/after kickoff, splits **2,216/752/762**, labels **1,140** upsets, offline
parquet rebuild bit-identical. `P2`, `P1`, and `P0` remain complete.
Current suite: **364 passed · 11 skipped** (375 collected) for the **P4 change set** (session 12) in the
canonical `ads_5984` env (Python 3.12.13, `chromadb==1.1.1`; live tests skip unless `RUN_LIVE=1`);
`ruff` + `black --check` clean on the P4 paths (116 files); `store.db --verify` → `status: OK` (3,730
games, 212,610 feature rows, 79,737 field rows, 856 venues, 0 spec rows). The tree also contains
in-progress P5 labeler files (uncommitted, session 12 note); 2 of their tests currently fail and the
whole-suite count moves with that work.
**Owner approval (2026-12-01):** P4 work was explicitly authorised (AD-039/AD-040); the earlier
"do not start P4" hold is lifted. Remaining P4 work is the gate run plus close-out, not
implementation.
Capability matrix: **36 PASS · 1 PARTIAL · 5 SKIP · 0 FAIL**, regenerated during P0 in the same
env. Pre-flight and live capability capture are recorded in §5; generated evidence is in
`docs/CAPABILITIES.md`.
**Feature freeze:** 2026-12-01 · **Showcase:** 2026-12-03 17:00

---

## 0. Operating rules for every session

1. Open this file first. Find **§3 Resume here**. Do not rely on conversational history.
2. Work only on the current phase. Do not start the next phase with the current one failing.
3. A task is checked only when its acceptance evidence is recorded in §7 Session log
   (command run + result).
4. Never edit `tests/`, fixtures, acceptance thresholds, or this file's gate criteria to make a
   run pass. If a threshold is wrong, raise it in §4 Decisions log and get sign-off.
5. Every deviation from `IMPLEMENTATION_PLAN.md` gets an `AD-###` entry **before** the code lands.
6. End each session: update checkboxes, session log, blockers, and Resume here.

**Status legend:** `[ ]` not started · `[~]` in progress · `[x]` done & verified · `[!]` blocked ·
`[-]` intentionally skipped (decision logged)

---

## 1. Phase status board

| Phase | Scope | Status | Gate evidence |
| --- | --- | --- | --- |
| P0 | Probe, scaffold, walking skeleton | `[x]` | capability matrix + fixture e2e |
| P1 | Contracts, SQLite, adapters, provenance | `[x]` | 0001 schema init/verify + 301 tests + adapter parity |
| P2 | Historical corpus ingestion | `[x]` | 3,730 games (732–762/season), 0 leaked fields, dedupe PASS, coverage reports, fault isolation + R6 timing |
| P3 | Leakage-safe features, favourite, splits | `[x]` | 212,610 rows / 0 leaked, CFBD→ESPN→proxy market, disjoint splits, availability + sentinel/delete audits |
| P4 | Precondition research + spec store | `[~]` | code + 30 offline tests done; real-DB run and ≥12-operational-spec gate evidence **pending** |
| P5 | Deterministic labeler + screen | `[~]` | labeler/screen/report/hash code + 43 offline tests done; real-corpus labeling and the ×3-hash gate **blocked on P4 specs** |
| P6 | Stats validation, audit, Chroma | `[ ]` | FDR table + promotions + precision/recall |
| P7 | Daily slate + monitor pipeline | `[ ]` | cached, parallel, cited run |
| P8 | Upset-Scorer + backtest harness | `[ ]` | model artifact + metrics on 2025 |
| P9 | Streamlit application | `[ ]` | AppTest e2e + offline demo |
| P10 | Evaluation + coverage reports | `[ ]` | `reports/eval_*/report.md` |
| P11 | Reliability hardening + UML + docs | `[ ]` | `make check` green, UML PDF |
| P12 | Freeze, rehearse, package, submit | `[ ]` | zip verified, offline demo <60s |

---

## 2. Current blockers

| ID | Blocker | Impact | Owner action | Status |
| --- | --- | --- | --- | --- |
| B1 | ~~`.env` empty; no VT ARC credentials~~ **Resolved 2026-11-22**: `.env` (untracked, git-ignored) now holds `OPEN_AI_API_KEY`, `OPEN_AI_ENDPOINT`, `OLLAMA_ENDPOINT`, `EMBED_MODEL`, `CFBD_API_KEY`; ARC `/models` and Ollama both return 200 | none for P0.1 | keep `.env` out of git; `Settings` accepts `OPEN_AI_API_KEY`/`OPEN_AI_ENDPOINT` as aliases | `[x]` |
| B2 | ~~`systemone` wire schema/auth not captured~~ **Resolved 2026-11-22**: contract captured for `noul`/`choice`/`score`; identical `noul` ×3 and long payload ×2 deterministic; 400/404/413/429 observed; near-8k input 200 with 6,091 tokens. Residual: live 503 queue-timeout not held (shared window) | P8 can proceed from the §4.9.1 contract and fixtures | P8.2b: exercise 503 retry/degrade with mock transport; one controlled live hold only if the window is idle | `[~]` |
| B3 | ~~No MCP servers configured (Brave/Fetch/Deep Research)~~ **Resolved 2026-12-01**: Deep Research is reachable through the local stdio→HTTP bridge (`scripts/deep_research_bridge.py`, `127.0.0.1:8765/mcp`, AD-040); Brave/Fetch remain unconfigured and are only needed from P7 | P4 live research path is unblocked but not used for the gate (AD-042); P7 search/fetch still depends on D9 | `make bridge` for a live call, otherwise use `--provider seeded` (the gate path); bridge is **not** running now | `[x]` |
| B4 | ~~Embedding width/normalisation unknown~~ **Resolved 2026-11-22**: Ollama `qwen3-embedding:8b` = 4096-d/norm 1.0; ARC `Qwen3-Embedding-4B` = 2560-d/norm 1.0; batch 32 OK. `chromadb==1.1.1` is importable in the canonical `ads_5984` env (P0 rerun) | The embedding stack is verified; only the adapter code remains | P1.11: wrap Chroma with width/metadata assertions (no install needed) | `[x]` |
| B5 | Showcase night (2026-12-03) may have no FBS slate | live demo risk | approve D12 + pre-warm a real slate | `[~]` (planned) |
| B6 | ~~CFBD academic key present, but 2021 `spreadOpen` null rate and provider mix are unverified~~ **Resolved 2026-11-22**: 2021 week 1 has 353 lines, **268 (75.9%) `spreadOpen` null**, providers Bovada/Caesars/William Hill/consensus/numberfire/teamrankings; 2025 week 1 is 11.5% null. `/venues` has lat/lon 94.4%, dome 99.6%, elevation 44.4%, timezone 42.6% | The D4 strength-proxy fallback is mandatory for 2021 | P1.4 seeds venues with a CSV fallback for missing geo/altitude/tz | `[x]` |
| B7 | The ARC gateway exposes **no machine-readable schema**: `GET /api/v1/openapi.json` returns the Open WebUI HTML shell (HTTP 200, `text/html`); `/openapi.json` and `/docs` are 404 | Contract discovery costs live calls and cannot be automated from a spec | mitigated by the captured §4.9.1 fixture + golden responses; re-check after any gateway upgrade | `[x]` |
| B8 | **P4 gate run not executed.** `precondition_spec` and `spec_store` are empty and no `reports/research_*` file exists, so the ≥12-spec / one-call-per-candidate / versioning evidence is unproven | P4 cannot be marked complete; P5 has nothing to label | run `make research` (seeded or live MCP) and `--bump --only` on the real `data/cfb.db`, then record the report | `[!]` |
| B9 | **P5 real-corpus label run and gate blocked by B8.** `labeled_games=0` and no `reports/label_*` file exists because `run_labeler` short-circuits with "no active precondition specs" | P5.3/P5.7 evidence and the P5 gate (rows = games × specs, identical hashes ×3) cannot be produced | after B8, run `make labels` / `--stage label --db data/cfb.db`, record the report, then run it twice more for the identical-hash check | `[!]` |

---

## 3. Resume here

**Next action:** **run the P4 gate (B8) with `--provider seeded`.** All P4 code, the catalog, and 32
P4 tests are in the working tree but uncommitted. Live Deep Research is wired and was verified in
pieces (real tool calls + extraction), but a full live run is minutes-to-hours per candidate and the
owner stopped the live smoke loop (AD-042), so the gate uses the deterministic seeded provider: run
`make research` (or `--provider seeded`), inspect `reports/research_<ts>.md|json`, and confirm
active ≥12, `research calls == candidates`, and every candidate either active or rejected with a
reason. Then prove versioning with `--bump --only <key>`, record the gate evidence in §7, update
§1/§6, and commit P4.

**Then finish P5 (B9).** The P5 code that does not need specs is already implemented and tested
(labeler, shared evaluator, screen short-circuit, leakage guard, report, deterministic hash). After
P4 produces active specs: run `make labels` (or `--stage label --db data/cfb.db`), check
`rows == games × active specs`, then run it twice more and confirm the three `content_hash` values
are identical. Record the report and gate evidence, then commit P4+P5 together.

**P4 working-state facts (2026-12-01, gate run pending):**
- Catalog `configs/preconditions/candidates.yaml` (`research-v1`): **20** candidates — 16 with a
  `proposed_rule` and 4 with auditable `rejection_hint`s (`revenge_game`, `new_coach`,
  `turnover_luck_regression`, `weather_wind`). `weather_wind` also has a rule, but the gate rejects
  it because `wind_kph` is absent from `features_v1`; the seeded provider therefore tops out at
  **15 active** specs, still above the ≥12 gate.
- CLI: `python -m cfb_upset.pipelines.build_preconditions --stage research [--provider
  auto|seeded|mcp] [--only KEY ...] [--bump] [--worker-count N] [--extract-llm] [--db PATH]
  [--catalog PATH] [--report-dir DIR] [--feature-version features_v1]`; `make research` wraps the
  default (`--db data/cfb.db`). The CLI refuses to run when `game_features` has no rows for the
  requested feature version.
- Provider mode: `RESEARCH_PROVIDER` (default `auto`). `auto` uses `seeded_literature` when
  `DEEP_RESEARCH_BASE_URL` is empty and the MCP prose provider otherwise. MCP answers are prose, so
  they always pass through the LLM extractor (`VT_ARC_EXTRACTOR_MODEL=gpt-oss-120b`, AD-039); MCP
  mode refuses to start when `LLM_MODE=off`.
- R26: exactly one research call per candidate — the MCP transport uses
  `RetryConfig(max_attempts=1)` so a slow call degrades to a rejection instead of a second call;
  the counting fake provider asserts `calls == candidates`.
- Gate rejections are stored, not dropped: `precondition_spec` keeps a `rejection_reason` row that
  is never activated. Duplicate canonical rule hashes keep the better-supported winner, store the
  loser as a duplicate rejection, and appear under "Duplicate merges" in the report (there is no
  separate merge table).
- Versioning: `--bump` writes version *n+1*; `spec_store` holds `is_active`, and older versions
  remain readable. Version 1 + `--bump` → version 2 is covered by an offline test.
- Bridge: `make bridge` exposes the stdio Deep Research server as `POST /mcp` on `127.0.0.1:8765`
  (AD-040). It was listening during the 2026-12-01 check; Ollama is also up on `11434`.
- Reports are written to `reports/research_<timestamp>.md` and `.json`; **none exists yet** because
  the real-corpus run has not been executed.

**P5 working-state facts (2026-12-01, real label run blocked on B8):**
- `cfb_upset/domain/labeler.py` defines `LABELER_VERSION="labeler-p5-v1"`, `label_game`,
  `run_labeler`, `label_content_hash`, `label_id_for`, `SpecLabelCounts`, `LabelRunResult`, and
  `write_label_report`. Labels map `TRUE→1`, `FALSE→0`, `UNKNOWN→None` (`evaluable=False`).
- The labeler and the monitor screen both call `domain.rules.evaluate_spec`, so a rule has one
  meaning in validation and at monitor time (R29). `screen_slate` now returns `[]` without sorting
  or evaluating when no spec is active.
- `FEATURE_V1_FIELDS` (21 names) is the explicit labeler boundary; the 11 legacy P0 demo names stay
  in `FIELD_REGISTRY` for the walking skeleton. `run_labeler` raises `ContractError` if an active
  spec references a field outside the selected feature version.
- Every referenced feature is checked through `domain.leakage.admit` with strict
  `known_at < kickoff`; a post-kickoff row raises `LeakageError` instead of labelling. Missing
  features are not leakage — they become UNKNOWN.
- `label_content_hash` excludes `label_id` and `labeled_at`, so repeated runs over the same corpus,
  specs, and feature version hash identically. `LabelsRepository.save_many` upserts by
  `(game_id, spec_id, spec_version)`, so re-runs do not duplicate rows.
- CLI: `python -m cfb_upset.pipelines.build_preconditions --stage label [--seasons ...]
  [--chunk-size N] [--labeler-version ...] [--db PATH] [--report-dir DIR]`; `make labels` wraps the
  default. It refuses to run without `features_v1` rows and exits 1 when no spec is active.
- `data/cfb.db` still has `precondition_spec=0`, `spec_store=0`, `labeled_games=0`; no
  `reports/label_*` file exists. The real-DB CLI check prints
  `no active precondition specs; run \`--stage research\` first` and exits 1 (expected).

**P3 close-out facts to carry forward:**
- Build with `make features` /
  `python -m cfb_upset.pipelines.build_features --db data/cfb.db`; the command is idempotent and
  replaces only `feature_version=features_v1` rows. Optional enrichment flags are `--live-venues`
  (CFBD `/venues`) and `--cfbd-lines` (CFBD `spreadOpen`); both cache into `game_fields`, so later
  offline rebuilds are bit-identical. `configs/features.yaml` holds the version/tunables.
- `domain/features.py` releases a result into rolling state only when
  `prior.kickoff + game_duration < current.kickoff` (strict). Elo uses the same release queue, so a
  same-slate game can never contaminate an earlier feature. Every feature `known_at` is the latest
  contributing result end (or the 7-day schedule lead) and the audit calls `leakage.admit`.
- Feature set (57 numeric columns): wins/losses/win_pct, point differential, offensive/defensive
  scoring, SOS, last-3 win pct/point diff, pace, rest/short-week/post-bye, travel km, timezone
  delta, altitude, neutral/conference/home-away, poll rank/rank delta/is-ranked, look-ahead
  opponent rank, season game number, Elo/strength, favourite flags, home market probability, open
  spread. `look_ahead_*` uses the future opponent and that opponent's *current-week* rank, both
  pre-game schedule facts; the delete-after-cutoff test removes future results, not the schedule.
- Market policy (D4): CFBD `spreadOpen` → ESPN `spread_open` → strength proxy (`elo_diff` + home
  field). Moneyline probabilities are vig-removed; otherwise a normal-CDF spread map
  (`sigma=13.5`). `market_prob_source=unavailable` is mandatory for every strength-proxy game.
- Corpus reality: CFBD has no usable `spreadOpen` for 2021/2022 in this tier, so those **1,466**
  games are strength proxy; 2023–25 are 2,215 CFBD + 3 ESPN open. Open-line quote used →
  `line_provider` is present. `market_prob_home` is null exactly when the source is unavailable.
- `upset = favourite loses`, `margin = home_score − away_score`. Both live only in
  `data/labels_v1.parquet`; `game_features` is feature-only, so the P3 gate stays literal.
- P3.4 splits are season-based: dev 2021–23 (2,216), val 2024 (752), test 2025 (762). The builder
  runs `assert_disjoint_order`, per-row split membership, and dev < val < test boundary checks.
- CFBD `/lines` requires `year=`, not `season=`; the P1 adapter sent the wrong name, hidden by
  fixtures. Fixed in P3 and covered by the fixture transport assertion (AD-038).

**P2 close-out facts to carry forward:**
- Enumeration is `GET site.api.espn.com/.../scoreboard?dates={season}&week={n}&seasontype={t}&groups=80`;
  FBS membership comes from the core group-80 season endpoint and week numbers from core weeks
  refs (AD-034). Site `/rankings`/`/scoreboard` ignore `season`, so historical polls use core
  `/weeks/{n}/rankings/{poll}`.
- Default corpus is regular season (`season_type=2`) and `FINAL` only; `--include-postseason` opts in.
  Rebuild with `make ingest` / `python -m cfb_upset.pipelines.ingest_corpus --seasons 2021 2022 2023 2024 2025 --db ./data/cfb.db --report-dir reports --resume`.
  Gate with `make verify-corpus` / `python scripts/verify_corpus.py`.
- Corpus: **3,730 games** (2021–2025 = 732/734/750/752/762), dedupe `3730/3730`, 0 quarantined,
  0 leaked admissible fields, 0 provenance gaps; independent per-season recount matches exactly.
- Coverage: `reports/coverage_20261122T212903Z.md`/`.json`. Odds 99.7–100%, venue 100%,
  favourite `espn_open` 3,728 + 2 unavailable, moneyline 2,557 / unavailable 1,173 (spread-only
  games), `weather` explicitly unsupported until P7. 2025 week 1 AP poll is a provider 404; rank
  provenance falls back to identity.
- Box scores are provenance-marked post-game (`source="espn_postgame"`, `known_at=kickoff`) and are
  never policy-admissible; the leakage gate therefore counts only admissible fields (AD-035).
- R6 timing evidence: 40-game batch, `one_worker=1.233s`, `two_workers=0.669s`, ratio **0.54** (<1.5).
- Missing/404 odds are coverage gaps, not quarantine; a game-summary failure quarantines only that
  game, so one bad game cannot abort a batch.

**P1 close-out facts to carry forward:**
- `python -m cfb_upset.store.db --init` applies `0001`; `--verify` prints every §4.7 table count
  and `status: OK`. All DB access goes through `cfb_upset.store.repositories`.
- `cfb_upset.adapters.transport.Transport` has `HttpTransport` (P0 retry/breaker) and
  `FixtureTransport` (offline replay). Every adapter test is fixture-backed; live tests live in
  `tests/live/` and skip unless `RUN_LIVE=1`.
- `domain.leakage` is the only admission gate: `admit` / `is_admitted` / `derive_known_at`.
  Strict comparison means a closing line stamped exactly at kickoff is excluded.
- Evidence snapshots are gzip + SHA-256 under `data/evidence/<hash>.txt.gz`; SQLite stores the
  hash and relative pointer and `EvidenceStore.verify` re-hashes the decompressed bytes.
- Chroma collections are tagged `{model, dim, instruction_template, normalized}` and every
  vector width is asserted; Chroma tests skip cleanly when `chromadb` is absent.
- Weather historical runs record a conservative lead upper bound (≤ `WEATHER_LEAD_HOURS_MAX`,
  hard-clamped to 6 h) because the stitched archive exposes no issue time (AD-032).
- `precondition_spec.rationale` is an additive column beyond the §4.7 list, so a `PreconditionSpec`
  round-trips without dropping its explanation (AD-031).

**P0 facts to carry forward:**
- The app runs fully offline from `cfb_upset.fixtures.demo`; `streamlit run app.py` → Analyze
  shows 2 ranked alerts and a 3-agent timeline.
- `systemone` is decision-only (`/chat/completions` → 404). Use `POST {base}/systemone`, keep the
  process semaphore at 4, and parse `answers.<name>.{noul|choice|score}`.
- `noul` is deterministic for an identical payload; it is **not** a validated upset model.
- Ollama `qwen3-embedding:8b` is the primary 4096-d space; never mix it with ARC 2560-d.
- Run everything with `conda activate ads_5984` (Python 3.12.13). The base env also runs the
  offline tests but lacks `chromadb`; use the course env for probes and the app. See
  `docs/ENVIRONMENT.md` and `make doctor`.
- `docs/CAPABILITIES.md` is the generated matrix; `docs/capabilities.json` is its machine view.
- `.env` is populated and git-ignored. Never print or commit it.

**Working state:** `P3` is the committed baseline at `266ce53`. The entire P4+P5 change set is
**uncommitted**: untracked `cfb_upset/research/`, `agents/research_{worker,orchestrator}`,
`adapters/mcp_bridge.py`, `pipelines/build_preconditions.py`, `domain/labeler.py`,
`scripts/deep_research_bridge.py`, `configs/preconditions/`, and eight test modules (including
`test_rules_matrix.py` and `test_labeler_determinism.py`) plus modified code and docs (config, rules,
screen, repositories, Makefile, README, `.env.example`, `PROGRESS.md`, `IMPLEMENTATION_PLAN.md`,
`docs/{CAPABILITIES,ENVIRONMENT}.md`, `other_media/showcase_summary.md`). The corpus and evidence live
in git-ignored `data/cfb.db` / `reports/`; `docs/contracts/` holds 34 exported schemas. A live Deep
Research endpoint exists via the local bridge, but no spec has been generated against the real corpus
yet (B8), so no real label run exists either (B9).

---

## 4. Decisions log (append-only)

| ID | Date | Decision | Rationale | Requirements affected | Approved by |
| --- | --- | --- | --- | --- | --- |
| AD-001 | 2026-11-22 | Plan produced; three pipelines, agents, and stores preserved from the design doc | Requirements are explicit about topology | all | pending |
| AD-002 | 2026-11-22 | Use plain `asyncio` orchestration, not a graph framework | Reliability, auditability, fewer dependencies; no requirement mandates a framework | R6, R22 | plan |
| AD-003 | 2026-11-22 | `d3_mini` is the primary scorer backend, reached via `POST /api/v1/systemone`; `calibrated_rules` is the deterministic baseline and outage/mismatch fallback (D1) | Owner confirmed decision models are API-only at `/api/v1/systemone`; R19 needs a consistency check and Pr10 needs a simple baseline | R14, R19, R25 | owner (endpoint) / plan (fallback) |
| AD-004 | 2026-11-22 | `ResearchProvider` adapter with seeded-literature fallback (D2) | No MCP configured; one pass per candidate preserved | R5, R26 | **needs sign-off if MCP absent** |
| AD-005 | 2026-11-22 | Weather from archived forecast, `known_at = kickoff − 24h` (D3) | ESPN has no weather; observed weather leaks | R10, R24 | plan |
| AD-006 | 2026-11-22 | Prefer open odds; fall back to strength proxy, record `favorite_source` (D4) | Open lines missing in sampled 2021; closing lines violate strict `<` | R10, R24, R25 | plan |
| AD-007 | 2026-11-22 | Four mandated table names kept; side tables added (D5) | Separates immutable candidates from active versions | R8, R15, R27 | plan |
| AD-008 | 2026-11-22 | R25 replay covers the structured path; evidence stage evaluated on a subset (D6) | Full web-evidence replay is not reproducible | R25 | plan |
| AD-009 | 2026-11-22 | Three promotion states incl. `provisional` (D7) | Prevents an empty product if FDR promotes nothing | R9, R29 | plan |
| AD-010 | 2026-11-22 | Blinded `Adjudicator` for label audits (D10) | Independent judge; avoids self-grading | R30 | plan |
| AD-011 | 2026-11-22 | Background-thread run controller for Streamlit (D11) | Streamlit reruns cancel async work | R1, R3 | plan |
| AD-012 | 2026-11-22 | Date selector + offline demo slate (D12) | Showcase-night slate risk | R11 (default unchanged) | plan |
| AD-013 | 2026-11-22 | Corpus extension to 2016–2020 disabled by default (D13) | Power vs. split cleanliness; keep mandated window | R25, R31 | open question |
| AD-014 | 2026-11-22 | Process-wide semaphore of 4 for `systemone`; one active analysis run per process; hard constant | Owner limits: 4 queued/running per user, fair-share scheduling; excess concurrency returns 429 | R1, R14, R19, R22 | plan |
| AD-015 | 2026-11-22 | R25 full replay uses `calibrated_rules`; `d3_mini` evaluated on a stratified 100–150-game 2025 sample (D14) | Shared 4-request service; thousands of historical decisions are neither fair nor necessary | R25 | plan |
| AD-016 | 2026-11-22 | Primary probability = calibrated `noul` `P(yes)`; 5-level `score` is a secondary signal; raw + calibrated values both stored (D15) | `noul` returns a probability directly; calibration on 2024 follows the provider's guidance to fit cutoffs empirically | R14, R19, R25 | plan (confirm field names in P0) |
| AD-017 | 2026-11-22 | Monitor worker confirm/drop uses one d3-mini `choice` question with `{confirmed, contradicted, insufficient}`; thresholds fitted on labelled audits | Distribution scoring is more repeatable than token sampling and reuses one API contract; `contradicted` preserves falsification framing | R12, R13, R19, R30 | plan |
| AD-018 | 2026-11-22 | R30's 50-pair labelled audit also sets `CONFIRM_THRESHOLD`, `DROP_THRESHOLD`, and the optional alert cutoff | Provider guidance: choose cutoffs from labelled examples rather than guessing | R19, R30 | plan |
| AD-019 | 2026-11-22 | Adjudicator uses a chat model from a different family than the monitor worker's decision model | Pr6: the judge must be separate from the author | R30 | plan |
| AD-020 | 2026-11-22 | Embeddings use `qwen3-embedding:8b` at `POST /api/v1/embeddings` with the VT ARC chat credential; the width is measured and pinned (`EMBED_DIM`), never inferred (catalogue says 2560, `:8b` is natively 4096); embeddings are citation-retrieval only, never chat/scoring | Endpoint owner-confirmed; the model card describes an instruction-aware, non-chat embedding model; measuring once prevents a corrupted Chroma collection and makes re-embedding caches invalidate deterministically | R8 | owner (endpoint/model id) / plan (dimension policy) — **provider superseded by AD-023; the measure-and-pin policy stands** |
| AD-021 | 2026-11-22 | Historical odds prefer CFBD `/lines` `spreadOpen`, then ESPN `open`, then strength proxy; CFBD `/venues` replaces the seeded stadium CSV (CSV kept as fallback); `favorite_source`, `line_provider`, `market_prob_source` recorded per game (D4/D17) | CFBD is the only free source with open lines and stadium coordinates across 2021–2025; ESPN alone has 2021 gaps; one favourite definition across seasons avoids feature drift | R10, R24, R25 | plan (owner to obtain academic key) |
| AD-022 | 2026-11-22 | Historical weather uses Open-Meteo Historical Forecast (GFS, 2021+) and records the **actual** effective lead (≤6 h), not a nominal 24 h; live weather uses the forecast API at fetch time; ERA5/reanalysis and CFBD observed weather are never admitted (D3) | The stitched archive has no 24 h lead; labelling it 24 h would be false provenance, while ERA5/observed data leaks post-kickoff conditions | R10, R24 | plan |
| AD-023 | 2026-11-22 | **Primary embedding provider is local Ollama `qwen3-embedding:8b`** (`http://localhost:11434/v1/embeddings`, **4096-d**, L2-normalised, keyless). VT ARC `Qwen3-Embedding-4B` (**2560-d**) is an optional secondary space; the hashing embedder is tests-only. `EMBED_BACKEND` selects exactly one space; each Chroma collection is tagged `{model, dim, instruction_template, normalized}` and the width is asserted on every response. Supersedes AD-020's provider. | Live probe: ARC serves only `Qwen3-Embedding-4B` (200) and 500s on the Ollama-style id; Ollama serves the design's named model at 4096-d. Ollama matches the docs, removes a credential/network dependency, and keeps the demo offline-capable via cached query embeddings. | R8 | owner (chose Ollama 8B 2026-11-22) |
| AD-024 | 2026-11-22 | **`systemone` contract captured and frozen** for P8: `POST {base}/systemone` with `{model, state, questions{<name>:{type,instructions,criteria}}}`, `questions` an object; responses `answers.<name>.{noul\|choice+probabilities+confidence\|score+legend+probabilities+confidence}` + `usage`. `decision.vllm-sr/d3-mini` is listed in `/models` but `/chat/completions` returns 404. Same request 3× → identical `noul`. | Removes the plan's largest schedule risk; P0.1 now verifies fixtures instead of discovering a schema. The gateway has no OpenAPI document (`/api/v1/openapi.json` is the Web UI HTML), so the fixture is the contract of record. | R14, R19 | plan |
| AD-025 | 2026-11-22 | `Settings` accepts the existing `.env` names as aliases: `OPEN_AI_API_KEY` → `VT_ARC_API_KEY`, `OPEN_AI_ENDPOINT` → `VT_ARC_BASE_URL`; canonical names are used everywhere else. `VT_ARC_DECISION_ENDPOINT` is **relative** (`/systemone`) because the base URL already ends in `/api/v1`. `.env` stays untracked and is never committed or printed. | The working credential file uses OpenAI-style names; renaming it risks breaking the user's other tooling. Relative endpoint paths prevent `/api/v1/api/v1` duplication. | R1, R22 | plan |
| AD-026 | 2026-11-22 | **P0.8 chosen backends recorded:** scorer = `d3_mini` via `POST /systemone` with `calibrated_rules` fallback (D1); research = `seeded_literature` until an MCP endpoint exists (D2); weather = Open-Meteo historical forecast with `WEATHER_LEAD_HOURS_MAX=6` and the measured lead recorded (D3); embeddings = Ollama `qwen3-embedding:8b`, `EMBED_BACKEND=ollama`, `EMBED_DIM=4096`, ARC 2560-d optional (D8); odds/venues = CFBD `/lines` + `/venues` primary, ESPN open + strength proxy fallback (D17); MCP = runtime HTTP adapters, no harness-level MCP (D9). | These are the backends that passed the live probe and have fixtures under `tests/fixtures/`; every choice names its fallback so an outage degrades rather than fails. | R5, R8, R10, R14, R19, R24, R25 | plan |
| AD-027 | 2026-11-22 | **The live 503 queue-timeout probe is skipped in P0.** A 5-way burst produced `429 user_concurrent` in two of three runs (the middle run accepted all five); a 4-held-request probe would occupy the shared window for up to 30 s. P0 records 503 as SKIP and P8.2b tests the `503`/`retry_after_s` retry-then-degrade path with a mock transport. The 4-request semaphore is a hard constant regardless. | The shared service is not a load-test target; the failure envelope is already documented and can be exercised deterministically offline. This avoids harming other users while preserving the P8 acceptance path. | R1, R14, R19, R22 | plan |
| AD-028 | 2026-11-22 | **P0 scorer is an explicit stub:** `probability = min(0.95, base_rate + 0.06 × matched_count)`, `confidence = min(0.90, 0.35 + 0.12 × matched_count)`, `model_version = "stub-p0-rule-count"`, backend recorded as `calibrated_rules`. The rationale says it is not a trained probability. P8 replaces the internals, not the `UpsetScore`/`RankedAlert` contract. | The walking skeleton needs a deterministic, testable score to prove the vertical slice; a train/validate claim without calibration would violate R19 and the project's provenance rules. | R14, R19 | plan |
| AD-029 | 2026-11-22 | **Probe and fixture redaction masks only exact secret keys and secret-shaped suffixes**, never usage counters. No `Authorization` header is written to any fixture; `docs/CAPABILITIES.md` and `docs/capabilities.json` carry status codes, counts, field names, widths, and model ids only. | The first redaction pass masked `input_tokens`/`output_tokens`, which destroys the P8 budget evidence. The corrected predicate keeps `input_tokens`/`output_tokens`/`token_ids` while masking `api_key`, `authorization`, `access_token`, `*_api_key`, and `*_secret`. A key scan over `docs/`, `tests/`, `cfb_upset/`, `scripts/`, and `README.md` found no credential. | R1, R22 | plan |
| AD-030 | 2026-11-22 | **Canonical development environment is the `ads_5984` conda env** (`/opt/anaconda3/envs/ads_5984/bin/python`, Python 3.12.13). It already contains `chromadb==1.1.1`, Streamlit 1.60, and every P0 dependency. The base Anaconda Python 3.13.5 also runs the offline tests but lacks `chromadb`; using it produced a false P0 FAIL. All final probe/test evidence is regenerated under `ads_5984`. | The Midterm project used the same env and `chromadb`; the P0 probe must inspect the interpreter that will run the app. Hard-coding an absolute path in `Makefile` would not travel, so the documented workflow is `conda activate ads_5984` before `make check`/`make probe`. | R1, R8, R22 | owner (env) / plan |
| AD-031 | 2026-11-22 | **Additive `precondition_spec.rationale` column.** The §4.7 table list is preserved; one nullable/defaulted text column is added so a `PreconditionSpec` stored and reloaded by `SpecsRepository` keeps its rationale. | `PreconditionSpec.rationale` is required by the P1 contract but absent from the §4.7 column list; dropping it on write would make the repository lossy and break a contract round-trip. | R8, R9, R27 | plan |
| AD-032 | 2026-11-22 | **Historical weather lead is recorded as an upper bound.** `WeatherAdapter.fetch_historical` sets `known_at = kickoff − lead_hours` with `lead_hours = min(requested, WEATHER_LEAD_HOURS_MAX, 6)`. The stitched Open-Meteo historical-forecast archive exposes no forecast issue time, so the adapter never claims a smaller lead than it can prove. Indoor venues short-circuit with `unavailable_reason` instead of inventing weather. | Preserves the AD-022 decision while making the provenance conservative: any admitted historical weather was knowable no later than the recorded `known_at`, and observed/reanalysis weather is never fetched. | R10, R24 | plan |
| AD-033 | 2026-11-22 | **Adapters depend on a tiny `Transport` protocol.** `HttpTransport` wraps the P0 `HttpClient` (timeouts, retries, breaker); `FixtureTransport` replays captured JSON/HTML and records calls, returning a synthetic 404 for unmatched routes. Tests never touch the network; `tests/live/` is opt-in via `RUN_LIVE=1`. | Fixture parity is an explicit P1 acceptance criterion. One transport seam keeps retry logic in one place and makes an adapter test fail at the parse boundary rather than hang. | R1, R22, R25 | plan |
| AD-034 | 2026-11-22 | **P2 enumeration paths.** FBS membership comes from the core season group endpoint (`/seasons/{s}/types/2/groups/80/teams`, team id parsed from each `$ref`); week numbers from `/seasons/{s}/types/{t}/weeks` (the items are `$ref`s, so the number is parsed from the URL); week fixtures from the site scoreboard with `dates={season}&week={n}&seasontype={t}&groups=80`; historical polls from the core `/seasons/{s}/types/2/weeks/{n}/rankings/{poll}` path. The site `/scoreboard` and `/rankings` endpoints **ignore** `season`, so any code path that trusted them would silently serve the current season. | Live probes on 2026-11-22 showed site `rankings?season=2024&week=5` returning `requestedSeason 2026 week 13`, and site `scoreboard?season=2024` returning 2026. The core endpoints pin the season and return the same event shape the P1 scoreboard parser already handles. `groups=80` is required: without it the week payload is a small top-events subset. | R4, R8, R10 | plan |
| AD-035 | 2026-11-22 | **Post-game fields are marked at the provenance layer, not by a schema migration.** Box scores (`home_score`, `away_score`, `winner_team_id`, `team_stats`) are written with `source="espn_postgame"` and `known_at = kickoff`; `domain.leakage.policy_for` already declares them `admissible=False`. The P2 leakage gate counts **policy-admissible** fields with `known_at >= kickoff` (expected 0) and reports the post-game rows separately as label-only evidence. | The P2 task requires box scores to be "explicitly marked post-game so they can never be admitted", while the acceptance line "zero fields with `known_at >= kickoff`" cannot literally include label fields stored at kickoff. Marking at the source plus the existing policy table satisfies both readings without adding a column and invalidating the P1 `applied == ["0001"]` migration evidence. | R10, R24 | plan |
| AD-036 | 2026-11-22 | **Default corpus = regular season, completed games.** `ingest_corpus` defaults to `season_type=2` and stores only `FINAL` games; `--include-postseason` appends type 3, and `--include-unplayed` is deliberately not offered (a corpus for labels needs results). | Keeps the per-season count near the ≈700 FBS-vs-FBS gate and prevents 2025 in-progress weeks from inflating `games` with unlabelled rows. Postseason remains available for the P8 backtest without changing the default. | R4, R8, R24 | plan |
| AD-037 | 2026-11-22 | **P3 releases a result into rolling state only when `prior.kickoff + game_duration < current.kickoff` (strict, 4 h default).** Elo uses the same release queue; every feature row carries an explicit conservative `known_at` and is checked by `leakage.admit`. `upset`/`margin` live only in `data/labels_v1.parquet`. Splits are season-keyed: dev 2021–23, val 2024, test 2025, with disjoint/order/boundary assertions in the builder. Market priority is CFBD `spreadOpen` → ESPN `spread_open` → strength proxy; a proxy game records `market_prob_source=unavailable` instead of inventing a probability. | A same-slate or post-game result must not contaminate an earlier feature; a 4 h allowance covers regulation, halftime, and a small OT delay while keeping `known_at < kickoff` provable. Keeping labels out of `game_features` makes the P3 leakage gate literal. Season-keyed splits prevent row-order shuffles from crossing the dev/val/test boundary. | R10, R24 | plan |
| AD-038 | 2026-11-22 | **CFBD `/lines` takes `year=`, not `season=`.** The P1 adapter sent `season=`; live calls return HTTP 400. P3 fixes the parameter and the fixture-transport test now asserts `year=2025`. | The bug was hidden by fixtures that ignored unknown query names. Open lines are the primary favourite source, so a silent 400 would have forced every game onto the strength proxy and corrupted the market feature. | R10, R24, R25 | plan |
| AD-039 | 2026-12-01 | **The P4 extractor uses `gpt-oss-120b` (`VT_ARC_EXTRACTOR_MODEL`), not `GLM-5.3`.** Live probe: GLM-5.3 returned 17,775 chars of reasoning-only content and was truncated at `max_tokens=4096` without a JSON object, twice; `gpt-oss-120b` returned a valid `ResearchDraft` in 1,654 chars. The prompt now also says "do not explain your reasoning", and `required_fields` is normalised to include the rule field when the model copies the schema example. | A reasoning model that never emits the contract cannot satisfy R7/R27; the extractor model is a separate knob from the agent/scorer model, so switching it does not change scoring. | R7, R26, R27 | plan (live probe 2026-12-01) |
| AD-040 | 2026-12-01 | **Deep Research is connected through a local stdio→HTTP bridge plus prose extraction.** The installed server is a stdio MCP process returning free text; the app's `McpClient` posts JSON-RPC to an HTTP endpoint and the gate needs a `ResearchReport`. `scripts/deep_research_bridge.py` starts the server once, performs the MCP handshake, and exposes `POST /mcp` on `127.0.0.1`; `McpProseResearchProvider` captures the answer + URLs and the LLM extractor shapes the rule. The MCP transport uses `RetryConfig(max_attempts=1)` so a slow call cannot become a second research call. With no endpoint configured, `auto` still uses `seeded_literature`. | Resolves B3 without a harness-level MCP dependency, keeps R26's exactly-one-call-per-candidate guarantee, and leaves the offline demo path intact. | R5, R7, R26 | owner (2026-12-01 request) |
| AD-041 | 2026-12-01 | **The Deep Research per-call timeout is 1800 s, and the bridge kills the child on timeout.** Live measurements for the same question: **7 m 03 s** (15:24:29→15:31:32) and **19 m 03 s** (15:41:47→16:00:50) — the second call exceeded the old 900 s cap and was rejected even though the answer would have been usable. `McpTimeoutError` now marks the expiry, `Bridge.handle` calls `McpStdioProcess.restart()` (kill + fresh handshake) so a timed-out agent stops calling the model, and `_read_stdout`/`_drain_stderr` capture their `Popen`/queue so an old pump thread cannot feed the new child's queue. The signal handler also calls `server.shutdown()` from a helper thread: calling it on the serving thread deadlocked SIGTERM. | A timeout that leaves the agent running spends tokens after the client has given up, and the 900 s default provably rejected a successful 19-minute run. 1800 s covers the observed worst case while still bounding runaway spend; restart keeps the next candidate's call on a clean process. | R5, R26 | live probe 2026-12-01 |
| AD-042 | 2026-12-01 | **The live end-to-end smoke loop is stopped by owner direction; the P4 gate run uses `--provider seeded`.** Live Deep Research was verified in pieces: two real tool calls against `127.0.0.1:8765` (7 m 03 s and 19 m 03 s, 5 citations), and `LlmResearchExtractor` (`gpt-oss-120b`) produced a valid rule (`rest_days_away le 3 days`) from the stored prose of the first call. Both live pipeline runs that were allowed to finish exited cleanly and persisted a rejected spec row — run 1 rejected at extraction because the extractor model was still GLM-5.3 (pre-AD-039), run 2 rejected at the old 900 s cap even though the server logged its answer at 19 m 03 s — but **no live run ended with an active spec**: run 3 (with the fixed extractor) was stopped by the owner at ~4 minutes. Research latency (7–19 min × 20 candidates, serialized on one bridge child) makes a live gate impractical for this deadline. | Live research is an optional enrichment, not a gate requirement: the gate checks spec count, one-call-per-candidate counting, and versioning, all of which the seeded provider exercises deterministically. Recording the limitation here keeps the gate evidence honest instead of implying a live run that did not happen. | R5, R7, R26 | owner 2026-12-01 |
| AD-043 | 2026-12-01 | **The extractor may add citations but never delete the provider's, and a clipped URL is dropped.** `LlmResearchExtractor` previously used `draft.citations or report.citations`, so a model that re-emitted three of the researcher's five sources silently lost two (observed when smoke 1's stored answer became a spec). The merge is now a URL-keyed union (draft first, then provider extras) and both sides are filtered by `url_is_truncated` (unbalanced parentheses), the same rule `urls_as_citations` applies at capture. `scripts/replay_research.py` replays reports stored in `precondition_spec.research_report_json` through the normal extractor/gate/persistence path, so a downstream fix can be re-tested without paying for the web research again. | Citation count is gate evidence: a spec that claims support from 3 sources when the research found 5 misrepresents its basis, and a truncated URL is not resolvable. Replay exists because research is 7–19 min per candidate while extraction/persistence take seconds; without it every prompt or gate change needs a fresh live call. | R7, R26, R27 | live probe 2026-12-01 |

---

## 5. Capability evidence (re-verify in P0)

| Capability | Observed 2026-11-22 | Consequence |
| --- | --- | --- |
| ESPN historical scoreboard | 200, 25–64 events, **no odds/weather** | odds via core endpoint; weather via D3 |
| ESPN future scoreboard | odds present (DraftKings) | daily slate favourite available pre-kickoff |
| ESPN core odds | spread + providers; `open` missing in sampled 2021 | D4 |
| ESPN summary | boxscore/venue/header; no weather | indoor/venue only from ESPN |
| ESPN groups | `80`=FBS, `81`=FCS | FBS filter is deterministic |
| ESPN venue geo | no lat/lon | CFBD `/venues` supplies them (CSV fallback) |
| Open-Meteo forecast archive | keyless, hourly, past dates; GFS from 2021-03-23; stitched lead ≤6 h; Previous Runs full variables only 2024+ | D3 revised: record actual lead |
| CFBD lines | `/lines` exposes `spreadOpen`/`overUnderOpen`/moneylines/provider; academic 3,000 calls/mo; **key present** | D4/D17 primary odds; P0.1 measures the 2021 null rate |
| CFBD venues | `/venues` exposes lat/lon/elevation/dome/timezone; **key present** | replaces seeded stadium CSV |
| VT ARC model list | 14 ids incl. `GLM-5.3`, `gpt-oss-120b`, `claude-on-arc`, `DeepSeek-V4.1-Flash`, `Qwen3-Embedding-4B`, `decision.vllm-sr/d3-mini` | `GET /api/v1/models` 200 with `OPEN_AI_API_KEY`; D1/D8 resolvable |
| VT ARC embeddings | `POST /api/v1/embeddings` `Qwen3-Embedding-4B` → 200, **2560-d**, norm 1.0; `qwen3-embedding:8b` → **500** | optional 2560-d space only (AD-023) |
| Local Ollama embeddings | `qwen3-embedding:8b` at `http://localhost:11434/v1/embeddings` → 200, **4096-d**, norm 1.0 | **primary** embedding space (AD-023) |
| VT ARC decision models | `POST /api/v1/systemone` `{model,state,questions{}}`; `noul`/`choice`/`score` all 200; deterministic ×3; `/chat/completions` → 404 | D1 primary path; contract captured (AD-024) |
| ARC schema discovery | `GET /api/v1/openapi.json` → **HTTP 200 `text/html`** (Open WebUI shell); `/openapi.json` and `/docs` → 404 | fixtures are the contract of record; no automated schema |
| `systemone` limits | 4 concurrent/user, 30 s queue, 8,192 input tokens, 8 MiB body, ≤8 images; 429/502/503 + `retry_after_s` | hard concurrency cap; D14 evaluation; budget fallback |
| `systemone` semantics | `decision.vllm-sr/d3-mini`; `noul`→P(yes), `choice`→option probabilities, `score`→0..n−1 weighted level + legend; confidence; 400 malformed; cost ∝ input × questions | scorer `probability`; monitor confirm/drop; thresholds from audits |
| MCP config | none; Brave endpoint exists but 422 without a key | D2/D9 |
| chromadb | **1.1.1 importable** in the canonical `ads_5984` env (Python 3.12.13); base Anaconda 3.13.5 lacks it | adapter in P1.11; no install needed |
| Consumer Windows PC / demo host | Ollama serves `qwen3-embedding:8b` locally; app health-checks it at startup | demo needs Ollama for fresh runs; caches cover offline |
| Python/toolchain | canonical `ads_5984`: Python 3.12.13, pydantic 2.12.5, streamlit 1.60.0, httpx 0.28.1, pytest 8.4.2, chromadb 1.1.1, ruff 0.17.2, black 25.12; base Anaconda is 3.13.5 and lacks chromadb; 2.8 TB free | use `conda activate ads_5984`; `make doctor` verifies |
| Secret hygiene | `.env` is git-ignored and untracked; no key appears in the repo | never print `Authorization`; redact fixtures |
| quarto/npx/pandoc | present; no LaTeX/Graphviz | UML PDF via Quarto/Typst |

**P0 re-verification (2026-11-22 20:29 UTC, then corrected in `ads_5984`):**
`python scripts/probe.py --write` produced **36 PASS · 1 PARTIAL · 5 SKIP · 0 FAIL** in
`docs/CAPABILITIES.md` / `docs/capabilities.json` when run with the canonical
`/opt/anaconda3/envs/ads_5984/bin/python` (Python 3.12.13). The PARTIAL is ARC 4B over-context
(HTTP 400; Ollama returns 200, likely truncating). The 5-way burst reproduced `429
user_concurrent` in two of three probes; the live 503 hold is still intentionally skipped
(AD-027). ESPN rankings use the site endpoint (`2` poll collections); ARC chat JSON mode returns
`{"ok": true}` with `finish_reason=stop` at `max_tokens=256`.

---

## 6. Phase checklists

### P0 — Probe, scaffold, walking skeleton
- [x] P0.1 `scripts/probe.py` + `docs/CAPABILITIES.md` (re-verify ESPN; ARC `/models`; ARC chat JSON-mode; **`systemone` golden fixtures for `noul`/`choice`/`score` + 400 + 404, 429/413/503 limit probes, long-payload determinism/latency**; **Ollama 4096-d and ARC 2560-d embeddings: batch cap, over-context behaviour, norm ≈ 1.0, instruction prefix**; **CFBD `/lines` 2021 `spreadOpen` null rate + `/venues` fields**; **Open-Meteo historical lead/coverage**; Brave/Fetch/Deep Research, `import chromadb`, disk; PASS/FAIL/SKIP + timestamp + redacted evidence)
- [x] P0.2 Repo scaffold: package tree, `requirements*.txt`, `.env.example`, `Makefile`, lint/test config, `.gitignore` additions
- [x] P0.3 `Settings`, logging, `Clock`, hashing, error taxonomy
- [x] P0.4 `adapters/http.py` (timeout, retry+jitter, circuit breaker) + unit tests
- [x] P0.5 Core contracts (`SlateGame`, `RuleSpec`, `PreconditionSpec`, `ScreenMatch`, `UpsetScore`, `RankedAlert`) + JSON Schema export
- [x] P0.6 Walking skeleton: fixture slate+specs → screen → stub score → Streamlit ranked table + in-memory timeline
- [x] P0.7 `AppTest` e2e for the skeleton
- [x] P0.8 Record chosen backends for D1/D2/D3/D8/D9 in AD log (D1/D8 already captured as AD-024/AD-023); confirm `EMBED_BACKEND=ollama`, `EMBED_DIM=4096`, and `WEATHER_LEAD_HOURS_MAX`
- [x] P0 GATE: capability matrix complete; `make test` green; no secrets; reproducibility check

### P1 — Foundations
- [x] P1.1 Full Pydantic contract catalogue, `extra="forbid"`, enums, timezone validators
- [x] P1.2 SQLite migrations implementing §4.7 (all tables + indexes)
- [x] P1.3 Repositories per aggregate; no raw SQL outside `store/`
- [x] P1.4 `teams`/`venues` seed from CFBD `/venues` (lat/lon/altitude/dome/tz) with a checked-in CSV fallback
- [x] P1.5 Evidence snapshot store (gzip + sha256) and `evidence_links`
- [x] P1.6 ESPN adapter (scoreboard, summary, core odds, rankings, groups) + CFBD adapter (`/lines`, `/venues`) with fixtures
- [x] P1.7 Weather + geocode adapters with fixtures (record actual forecast lead)
- [x] P1.8 Search + Fetch adapters: whitelist, text extraction, snapshot, mock transport
- [x] P1.9 Deep Research adapter (MCP JSON-RPC + seeded provider)
- [x] P1.10 LLM adapter: JSON-only, retries, token ledger, redaction
- [x] P1.11 Embeddings + Chroma adapters: Ollama `qwen3-embedding:8b` (4096, primary) and ARC `Qwen3-Embedding-4B` (2560, optional); hashing embedder for tests; assert width == `EMBED_DIM`; tag collection metadata `{model, dim, instruction_template, normalized}`; never mix spaces
- [x] P1.12 `trace.py` (JSONL + `agent_events`) and `budget.py`
- [x] P1.13 `domain/leakage.py` admission policy as data + violation logging
- [x] P1.14 Contract rejection + adapter parity tests
- [x] P1 GATE: migrations verified; adapters pass offline tests; leakage unit test raises — `301 passed, 9 skipped`; `ruff`/`black` clean; `0001` init/verify OK

### P2 — Historical corpus ingestion
- [x] P2.1 FBS-vs-FBS enumeration via scoreboard + group 80
- [x] P2.2 `Data-Orchestrator` batching/dedupe/aggregate/validate/store
- [x] P2.3 `Historical-Stats Worker` per-game fetch → `HistoricalGameRecord` with `known_at`
- [x] P2.4 Quarantine path (alt branch) with error details
- [x] P2.5 Store `games`, `game_fields`, box scores marked post-game (never admitted)
- [x] P2.6 Coverage report (season/week/team/field non-null %, favourite sources, unsupported fields)
- [x] P2.7 Idempotent CLI with `--resume`; dedupe assertion
- [x] P2.8 Parallelism timing check (1 vs 2 workers)
- [x] P2 GATE: **3,730 games** (732/734/750/752/762; all ≥700), `COUNT(*) = COUNT(DISTINCT game_id)`,
  **0** admissible fields with `known_at >= kickoff`, **0** provenance gaps, coverage report
  `reports/coverage_20261122T212903Z.md`/`.json`, fault-isolation and resume tests green.
  Known data gaps: 2 games without an ESPN market (odds 99.7–100% per season), 2025 week 1 has no
  published AP poll (rankings 404 → rank falls back to identity provenance), moneyline market
  probability 2,557/3,730 (68.6%; the rest are spread-only). `weather` remains P7.

### P3 — Features, favourite, splits
- [x] P3.1 Rolling pre-game features (`wins/losses/win_pct/point_diff/scoring/defensive/sos/last3/pace`,
  `rest_days/short_week/post_bye`, `travel_km/tz_delta/altitude_m`, `rank/rank_delta/look_ahead`,
  `home_away`, `season_game_number`, Elo strength); every row carries `known_at` and `feature_version`
- [x] P3.2 Odds priority CFBD `spreadOpen` → ESPN `open` → strength proxy; moneyline else normal-CDF
  spread map; `favorite_source` / `line_provider` / `market_prob_source` stored in `game_fields`
- [x] P3.3 `upset` + `margin` built for evaluation only in `data/labels_v1.parquet`, never in `game_features`
- [x] P3.4 `domain/splits.py`: dev 2021–23, val 2024, test 2025; disjoint/order/boundary assertions run in the builder
- [x] P3.5 `game_features` (212,610 rows) + `data/features_v1.parquet` (3,730 × 65 incl. split)
- [x] P3.6 Availability report by feature × season and worst team coverage (`reports/features_20261122T213846Z.md`/`.json`)
- [x] P3.7 Leakage tests: same-kickoff exclusion, Elo release ordering, sentinel result, delete-post-cutoff
  recompute, permutation invariance
- [x] P3 GATE: **0** leaked feature rows (SQL + admission audit); splits **2,216/752/762**, disjoint and
  ordered; feature rows **212,610**; offline rebuild of `features_v1.parquet` + labels is bit-identical;
  market CFBD **2,215** / ESPN **3** / proxy **1,512**; moneyline **2,131** / spread-mapped **87** /
  unavailable **1,512**; travel **100%**, timezone **99.6%**, altitude **99.6%**, rank **21.5%**;
  labels **3,730** (1,140 upsets, 0 unavailable).

### P4 — Research + spec store
- [x] P4.1 `configs/preconditions/candidates.yaml` — **20** candidates (16 operational, 4 with
  auditable rejection reasons), each with definition/thresholds/moderators/counter-evidence/citations
- [x] P4.2 `Research Worker` one call per candidate; JSON-only LLM extractor with one repair attempt
  (`research/extraction.py`, AD-039)
- [x] P4.3 Provider adapter modes recorded per report (`seeded_literature` and `mcp_deep_research`;
  `RESEARCH_PROVIDER=auto` picks MCP only when an endpoint is configured)
- [x] P4.4 Operationalizability gate (field available in `features_v1`, op in the DSL, numeric
  threshold with units, required fields present) — `test_research_gate.py`, 11 tests
- [x] P4.5 `precondition_spec` + `spec_store` versioning; rejection reasons persisted and never
  activated
- [x] P4.6 Canonical rule hash dedupe keeps the better-supported winner, stores the loser as a
  duplicate rejection, and lists merges in the report
- [x] P4.7 CLI `python -m cfb_upset.pipelines.build_preconditions --stage research`
  (`--provider`, `--only`, `--bump`, `--worker-count`, `--extract-llm`); `make research`
- [ ] P4 GATE: ≥12 operational specs; exactly 1 research call/candidate; versioning intact —
  **blocked on B8**: needs the real-corpus run; 30 P4 offline tests already pass

### P5 — Labeler + screen
- [x] P5.1 Rule DSL registry with types/units and missing-value semantics (`FEATURE_V1_FIELDS` marks the 21 materialised fields; legacy P0 names stay registered)
- [x] P5.2 Evaluator returning state + evidence (`field`, observed, threshold, `known_at`)
- [~] P5.3 `domain/labeler.py` writes `labeled_games` for every (game, active spec) — **implemented and offline-tested; real run blocked on B8**
- [x] P5.4 Leakage guard raises `LeakageError` (per referenced feature, strict `known_at < kickoff`)
- [x] P5.5 `domain/screen.py` shares evaluator with labeler (and short-circuits with no specs)
- [x] P5.6 Canonical JSON evidence + golden hash determinism test (3 runs identical; `label_id`/`labeled_at` excluded)
- [~] P5.7 Label coverage report (`write_label_report` writes `reports/label_<ts>.md|.json`) — **code done; real report blocked on B8**
- [ ] P5 GATE: row count = games × active specs; identical hashes ×3; zero exceptions — **blocked on B9**

### P6 — Stats, audit, promotion, Chroma
- [ ] P6.1 RD + cluster-bootstrap CI; raw and adjusted OR; LR test
- [ ] P6.2 BH-FDR via statsmodels + cross-check
- [ ] P6.3 Per-split `stat_results` + stability check
- [ ] P6.4 Promotion engine (`validated|provisional|rejected`) with reasons
- [ ] P6.5 Label audit sample (n=50, stratified, seeded), whitelisted fetch, snapshots
- [ ] P6.6 Blinded `Adjudicator` (HOLD/NOT_HOLD/UNKNOWN + quote)
- [ ] P6.7 Precision/recall + Wilson CIs; precision<0.80 blocks validation
- [ ] P6.8 Single tuning round with `--approve` and before/after record
- [ ] P6.9 Embed accepted citations in the active Ollama space (`qwen3-embedding:8b`, 4096) and upsert with model/dim/instruction metadata; fail loudly rather than mixing spaces; top-3 retrieval check per spec
- [ ] P6 GATE: BH parity; null simulation controls FDP; planted effect promoted; report written

### P7 — Monitor pipeline
- [ ] P7.1 Slate reader (date, FBS filter, ESPN live odds, Open-Meteo live weather, explicit `unavailable`)
- [ ] P7.2 `Monitor-Orchestrator` load specs → screen → empty branch → partition → aggregate
- [ ] P7.3 `Monitor Worker` search/fetch/snapshot/anonymise + d3-mini `choice` confirm/drop with calibrated thresholds + dissent
- [ ] P7.4 Deterministic fallback with `LLM_MODE=off`
- [ ] P7.5 Rationale builder + citation verification
- [ ] P7.6 `analysis_cache` with versioned keys + replay
- [ ] P7.7 Failure isolation, budget exhaustion → `degraded`
- [ ] P7.8 CLI `run_monitor --date/--games/--offline`
- [ ] P7 GATE: 0 calls on empty slate; only selected games; 2 workers interleaved; cache byte-identical

### P8 — Scorer + backtest harness
- [ ] P8.1 `Upset-Scorer` agent + strict `UpsetScore` validation
- [ ] P8.2 `d3_mini` backend via `adapters/systemone.py` (captured contract, semaphore 4, local request validation, `noul`/`choice`/`score` builders, payload budgeter ≤8,192 tokens/8 MiB, raw+calibrated probability, retry matrix, snapshots, fallback)
- [ ] P8.2b Limit/contract tests: >4 in-flight → 429 path, 413 shrink-once, 503 retry-then-degrade, golden fixture parse
- [ ] P8.3 `calibrated_rules` backend (fit 2021–23, calibrate 2024, artifact + SHA)
- [ ] P8.4 Total-order ranking with tie-breaks
- [ ] P8.5 `pipelines/backtest.py`: 5 baselines, Brier, log loss, ECE, AUC, precision@k, bootstrap CIs, calibration plot; full replay on `calibrated_rules`; `d3_mini` on all 2024 (calibration) + 2025 (test) candidates, reduced-n fallback if saturated (D14)
- [ ] P8.6 `pipelines/repeatability.py`: Jaccard, Kendall τ, probability spread
- [ ] P8.7 Wire scorer into `RunResult`
- [ ] P8 GATE: ranks contiguous; backend recorded; baselines all present; no test-season leakage in fit

### P9 — Streamlit
- [ ] P9.1 Page shell + navigation
- [ ] P9.2 Slate page: date selector, logos/colors, sort/filter, multiselect (all default)
- [ ] P9.3 Run controller (thread + queue), live per-agent timeline, cancel, budget
- [ ] P9.4 Ranked alert cards: probability, confidence, specs+values, rationale, citation chips
- [ ] P9.5 Exact empty-state messages; degraded banner
- [ ] P9.6 Cache badge + force re-analyze
- [ ] P9.7 Audit page (runs, events, DB browser, evidence viewer, trace download)
- [ ] P9.8 Preconditions page (effects, CIs, q-values, citations, approval)
- [ ] P9.9 Evaluation page (metrics + calibration plot)
- [ ] P9.10 Demo offline mode + pre-warm script
- [ ] P9 GATE: AppTest e2e; 3 runs no state bleed; every score has citations; <2s cached

### P10 — Evaluation & reports
- [ ] P10.1 Full pipeline run on real data; record runtime/usage/cache stats
- [ ] P10.2 Precondition table (RD, CI, OR, p, q, status, reason)
- [ ] P10.3 System metrics for all 5 baselines + calibration plot + CIs
- [ ] P10.4 Coverage/missing-data report (field × season × team)
- [ ] P10.5 `docs/EVALUATION.md` summary + limitations (incl. D6 scope statement)
- [ ] P10.6 Independent hand-check of one season/spec
- [ ] P10 GATE: `make eval` reproducible to 1e-9; every spec accounted for; no silent exclusions

### P11 — Hardening + UML + docs
- [ ] P11.1 Fault-injection suite (timeouts, 429/500, malformed, empty, DNS, disk, DB lock, Chroma down, refusals, budget)
- [ ] P11.2 Leakage suite (ingestion, features, labeler, monitor payload, static score-column test)
- [ ] P11.3 Planted-defect detection suite (100% caught)
- [ ] P11.4 Repeatability wired into `make check`
- [ ] P11.5 `docs/uml/class.mmd` + `seq_phase{1,2,3}.mmd`; render `cfb_upset_uml.pdf`
- [ ] P11.6 `tests/test_docs_consistency.py` (agent classes, tables, env keys)
- [ ] P11.7 `docs/ARCHITECTURE.md` with measured parallelism, fault isolation, provenance walkthrough, ADRs
- [ ] P11.8 README rewrite + clean-venv verification
- [ ] P11.9 Lint/format/docstring/no-secrets sweep
- [ ] P11 GATE: `make check` green; UML PDF opens; fresh clone → offline demo <5 min

### P12 — Freeze, rehearse, submit
- [ ] P12.1 Tag `v1.0-demo`; code freeze 2026-12-01
- [ ] P12.2 `docs/DEMO_SCRIPT.md` + Q&A crib sheet
- [ ] P12.3 Pre-warm demo slate/specs/cache/evidence; verify offline <60s
- [ ] P12.4 Two rehearsals (online, network off)
- [ ] P12.5 `make package` zip (<25 MB, no `.env`, no data); verify contents
- [ ] P12.6 Submit zip + UML PDF before 2026-12-03 17:00
- [ ] P12 GATE: §8 checklist complete

---

## 7. Session log (append-only)

| # | Date | Phase | What was done | Commands / evidence | Next |
| --- | --- | --- | --- | --- | --- |
| 1 | 2026-11-22 | planning | Read all reference docs; probed ESPN, Open-Meteo, VT ARC models, MCP/embedding availability, toolchain; wrote plan | see `IMPLEMENTATION_PLAN.md` App. A | start P0.1 |
| 2 | 2026-11-22 | planning | Owner supplied VT ARC embedding capability; updated D8/D16, §4.9.2 envelope, probe scope, Chroma/cache versioning, and `EMBED_*` env schema; no code written | plan v1.1; provider-catalogue + model-card review | start P0.1 probe |
| 3 | 2026-11-22 | planning | Selected CFBD `/lines` + `/venues` for odds/geodata (D4/D17) and corrected weather provenance (D3: stitched archive, actual lead ≤6 h); updated probes, risk register, env schema, blockers | plan v1.2; CFBD tier docs + Open-Meteo coverage docs 2026-11-22 | obtain CFBD key; start P0.1 |
| 4 | 2026-11-22 | planning | **Pre-flight + live contract capture.** `.env` supplied and verified; ARC `/models` (14 ids), `systemone` `noul`/`choice`/`score` captured with fixtures, determinism ×3, `/chat/completions` 404; Ollama 4096-d + ARC 2560-d embeddings; CFBD/Open-Meteo reachable; ARC has no OpenAPI schema; Python/dep/disk inventory; chose Ollama 8B as primary embedder; updated F1/F3, D8/D16, §4.9.1/§4.9.2, P0.1/P1.11/P6.9, Appendix A/B, blockers, AD-023–AD-025 | commands/evidence in `IMPLEMENTATION_PLAN.md` App. A and §5 above; no code written | **switch agents**, then P0.1 |
| 5 | 2026-11-22 | P0 | **Phase 0 implemented and gated.** Scaffold, settings/logging/ids/errors, tolerant HTTP adapter, Pydantic contracts + 11 schemas, deterministic rule DSL/screen, explicit stub scorer + total ranking, in-memory trace, fixture slate, Streamlit skeleton, probe and docs. Fixed probe redaction (`input_tokens` preserved), ESPN rankings (site endpoint → 2 polls), ARC chat (`content=None` + 256-token reasoning budget). Added golden `systemone`/embedding/ESPN/CFBD/weather fixtures and a contract README. Wrote 152 offline tests incl. AppTest e2e. | `python scripts/probe.py --write` → **34 PASS / 2 PARTIAL / 5 SKIP / 1 FAIL (chromadb, P1.11)**; `make test-cov` → **152 passed**, `rules.py` 97%, `screen.py` 100%; `make lint` / `make schemas` green; AppTest → 2 alerts + 3 agents; 3-run deterministic payload hash `c2981f97…`; `git check-ignore .env` exit 0; credential scan clean | **start P1.1**, then P1.2 migrations; no P1 code yet |
| 6 | 2026-11-22 | P0 correction | **Environment correction.** `chromadb` was reported missing only because the probe ran in base Anaconda Python 3.13.5. The canonical `ads_5984` conda env already has `chromadb==1.1.1` (Python 3.12.13, Streamlit 1.60). Installed the missing dev formatter (`black 25.12`) in that env, regenerated the matrix there, and synced docs/requirements/AD-030. | `/opt/anaconda3/envs/ads_5984/bin/python scripts/probe.py --write` → **36 PASS / 1 PARTIAL / 5 SKIP / 0 FAIL**, incl. `chromadb import PASS` and a reproduced `429`; env pytest → **160 passed**; env ruff/black clean; env coverage `rules.py` 97%, `screen.py` 100% | commit correction; start P1.1 |
| 7 | 2026-11-22 | P1 | **Phase 1 implemented and gated.** Added the full contract catalogue (history/research/labels/tools + monitor/scoring extensions; 34 exported schemas); `0001_init.sql` for every §4.7 table/index plus `precondition_spec.rationale`; typed repositories; content-addressed gzip/SHA-256 evidence store; CFBD/ESPN venue and team seed with checked-in fallback CSV; leakage policy as data; fixture-backed ESPN/CFBD/weather/geocode/search/fetch/Deep Research/LLM/embeddings/Chroma adapters behind a `Transport` seam; JSONL + SQLite trace sinks and run budgets; contract-rejection, leakage, trace/budget, adapter, parity, and live-skipped tests. Fixed CFBD provider matching so `ESPN_BET` matches `ESPN Bet`. | `python -m pytest` → **301 passed, 9 skipped** (live suite); `ruff check` clean; `black --check` → 83 files unchanged; `python -m cfb_upset.store.db --init` → `applied migrations: 0001`, `--verify` → all table counts + `status: OK`; `python -m cfb_upset.contracts.export` → **34 schemas**; Chroma round-trip passes with the 256-d hashing embedder in `ads_5984` | commit P1; start P2.1 |
| 8 | 2026-11-22 | P2 | **Phase 2 implemented and gated.** Added `Data-Orchestrator` (core group-80/week enumeration, dedupe, week contexts, batching, `IngestOptions`) and `Historical-Stats Worker` (summary+odds+poll merge, `known_at`, validation, per-game quarantine); extended the ESPN adapter with historical scoreboard/group/weeks/rankings paths and postgame provenance; added `CoverageRepository`, `domain/coverage.py`, the idempotent `ingest_corpus` CLI, `scripts/verify_corpus.py`, P2 fixtures (2024 week 5), fault-isolation/resume/dedupe/leakage/timing tests, and live smoke tests. Logged AD-034–AD-036. | Live ingest `--seasons 2021 2022 2023 2024 2025 --db ./data/cfb.db --report-dir reports --resume` → **3,730 games** (732/734/750/752/762), 0 quarantined; `python scripts/verify_corpus.py` → per-season recount exact (+0.0%), dedupe PASS, 0 leaked admissible fields, 0 provenance gaps; `reports/coverage_20261122T212903Z.md/.json` (odds 99.7–100%, venue 100%, moneyline 2,557/3,730); timing test 40 games **1.233s vs 0.669s, ratio 0.54**; `store.db --verify` → `status: OK` (3,730 games / 136 teams / 167 venues); offline suite **316 passed, 11 skipped**; ruff + black clean | commit P2; start P3.1 |
| 9 | 2026-11-22 | P3 | **Phase 3 implemented and gated; holding before P4 by owner direction.** Added `domain/features.py` (rolling form/SOS/last-3, rest/short-week/post-bye, travel/tz-delta/altitude, rank + rank-delta + look-ahead, pace, Elo/strength; strict `prior.kickoff + 4h < current.kickoff` release queue), `domain/splits.py` (season-keyed dev/val/test with disjoint/order assertions), `domain/feature_report.py` (availability + leakage report), `pipelines/build_features.py` (idempotent DB load, optional cached CFBD venue/line enrichment, parquet + labels), and `configs/features.yaml`. Extended the leakage policy, `GameFeaturesRepository`/`GameFieldsRepository`, fixed CFBD `/lines` to send `year=` (AD-038), and updated Makefile/README/requirements. Logged AD-037–AD-038. | `python -m cfb_upset.pipelines.build_features --db data/cfb.db` (first run also `--live-venues --cfbd-lines`) → **3,730 games / 212,610 feature rows / 65 columns incl. split**, leakage **PASS** (0 leaked, 0 unknown fields), market `cfbd_open=2215, espn_open=3, strength_proxy=1512`, probabilities `moneyline=2131, spread_mapped=87, unavailable=1512`, labels **3,730** (1,140 upsets, 0 unavailable), splits **2,216 / 752 / 762**; report `reports/features_20261122T213846Z.md/.json`. Offline rebuild from cached `game_fields` (`reports/features_20261122T214030Z.*`) produced **identical SHA-256** for `data/features_v1.parquet` (`ef87689d…`) and `data/labels_v1.parquet` (`27aea816…`). Suite **332 passed, 11 skipped**; ruff + black clean (99 files); `store.db --verify` → `status: OK` (212,610 feature rows / 79,737 field rows / 856 venues). | commit P3; **hold (do not start P4)** |
| 10 | 2026-12-01 | P4 | **P4 code complete and offline-tested; gate run not yet executed.** Added the 20-candidate `configs/preconditions/candidates.yaml`, `research/{catalog,extraction,gate,mcp_provider,report}.py`, `agents/research_{worker,orchestrator}.py`, `pipelines/build_preconditions.py`, `scripts/deep_research_bridge.py` (stdio MCP → HTTP `POST /mcp`), six test modules, `RESEARCH_PROVIDER`/`DEEP_RESEARCH_*`/`VT_ARC_EXTRACTOR_MODEL` settings, `make bridge`/`make research`, and README/env docs. Logged AD-039 (extractor `gpt-oss-120b`) and AD-040 (bridge + prose extraction). | `pytest -q` → **362 passed, 11 skipped** (373 collected), of which **30** are new P4 tests (`agents_research` 7, `build_preconditions` 2, `mcp_bridge` 1, `research_catalog` 4, `research_gate` 11, `research_mcp` 5); `ruff check .` → all passed; `black --check .` → 116 files unchanged; `store.db --verify` → `status: OK` with `precondition_spec=0`, `spec_store=0`; bridge listening on `127.0.0.1:8765`, Ollama on `11434`. No `reports/research_*` file yet. | **run the P4 gate (B8)** with `--provider seeded` or live `mcp`, then `--bump --only`, record evidence, commit P4 |
| 11 | 2026-12-01 | P4 | **Live Deep Research probe: verified in pieces, smoke loop stopped by owner.** Two real `deep_research` calls through the bridge for the same question returned usable prose (5 citations): **7 m 03 s** and **19 m 03 s**; the second finished 4 min after the old 900 s cap, so AD-041 raised the timeout to 1800 s and made the bridge kill + restart the child on expiry (plus fixed a SIGTERM deadlock where `server.shutdown()` ran on the serving thread). `LlmResearchExtractor` with `gpt-oss-120b` turned the stored prose into `rest_days_away le 3 days` with 5 citations (AD-039). Runs 1 and 2 both exited cleanly and persisted a rejected spec row (extraction failure / 900 s timeout rejection) but neither produced an active spec; run 3 with the fixed extractor was stopped by the owner, so the gate run will use `--provider seeded` (AD-042). | `pytest -q` → **364 passed, 11 skipped** (375 collected), incl. 2 new bridge tests (timeout kills the child and the next call uses a fresh process; direct calls report timeouts without restarting); `ruff check .` + `black --check .` clean; bridge `/healthz` 200 and `tools/list` → `deep_research`; live smoke 1 rejection `LLM answer is not valid JSON` (GLM-5.3, pre-AD-039); live smoke 2 rejection `MCP tools/call timed out after 900s` at 20:56:47Z while the server logged the answer at 16:00:50 local; live smoke 3 stopped at ~4 min; processes 3973397/3973402/3973495 terminated, no research processes remain. `data/cfb.db` still 0 spec rows. | run the P4 gate with `--provider seeded` (B8), record evidence, commit P4 |
| 12 | 2026-12-01 | P4 | **Smoke 1 finished from its stored answer: first live-sourced active spec.** Added `scripts/replay_research.py` (feeds `ResearchReport` rows from `precondition_spec.research_report_json` back through the normal extractor/gate/persistence path; provider mode `replay_stored_report`), made `build_preconditions` accept an injected provider, moved the "prose needs extraction" rule onto the provider (`needs_extraction`) instead of an `isinstance` check, and fixed a citation-fidelity bug: the extractor could delete the researcher's sources (AD-043). Replayed smoke 1's 20:32Z answer into a fresh P3 copy. | `cp data/cfb.db /tmp/opencode/p4_smoke1_finish.db && python scripts/replay_research.py --from-db /tmp/opencode/p4_smoke.db --db /tmp/opencode/p4_smoke1_finish.db --only away_short_rest --report-dir /tmp/opencode/p4_smoke1_finish_reports` → **candidates 1 · active 1 · rejected 0 · duplicates 0**, `research calls: 1 (1 per candidate)`, `stored specs: 1 active`; `precondition_spec` `spec-away-short-rest` v1 rule `short_week_away is_true` (`missing_policy=false`), 5 citations (sagepub, metu, cell.com, sloanreview, ssrn), `spec_store` `{spec_id: spec-away-short-rest, version: 1, is_active: 1}`, `rejection_reason` NULL; report `/tmp/opencode/p4_smoke1_finish_reports/research_20261201T212211Z.md`; rule matches 1,170/3,730 games (31.4%, 349 unknown); P4 tests `32 passed`; `ruff`/`black` clean on the P4 paths (the tree also contains in-progress P5 files whose 2 labeler tests fail — not this change set). | run the full 20-candidate gate with `--provider seeded` (B8) |
| 13 | 2026-12-01 | P5 | **P5 implemented as far as the empty spec store allows; stopped before the real run by owner direction.** Added `FEATURE_V1_FIELDS`/`feature_fields` (21 materialised fields; legacy P0 names retained), `domain/labeler.py` (labeler, per-spec coverage, content hash, report writer), `GameFeaturesRepository.matrix`, `LabelsRepository.save_many`, the `screen_slate` no-spec short-circuit, `--stage label` (+`--seasons`, `--chunk-size`, `--labeler-version`) and `make labels`. Added `tests/unit/test_rules_matrix.py` (field boundary + all 11 operators) and `tests/unit/test_labeler_determinism.py` (state mapping, leakage, rows=games×specs, 3-run hash, screen agreement, CLI, no-spec/feature guards). | `pytest -q` → **407 passed, 11 skipped** (418 collected), incl. **43** new P5 tests; `ruff check .` all passed; `black --check .` → 120 files unchanged; real-DB `--stage label --db data/cfb.db` → `no active precondition specs; run \`--stage research\` first`, exit 1 (expected). No `reports/label_*` file; `labeled_games=0`. | run the P4 gate (B8), then `make labels` + 2 repeats for the ×3-hash P5 gate (B9) |

**Template**
```
### Session N — YYYY-MM-DD (phase)
Goal:
Done:
Evidence (command → result):
Tests:
Decisions / deviations:
Blockers:
Next:
```

---

## 8. Final completion checklist

- [ ] P0–P12 gates all pass
- [ ] `make check` green (lint, tests, leakage, repeatability)
- [ ] `systemone` concurrency never exceeds 4 (enforced + tested); 400/413/429/503 paths verified
- [ ] `noul`/`choice`/`score` golden fixtures parse; malformed criteria rejected before a network call
- [ ] `make eval` reproducible; `reports/eval_*/report.md` complete
- [ ] `make demo-offline` < 60s with ≥2 citations
- [ ] Four mandated SQLite tables populated; Chroma collection tagged with `{model, dim, instruction_template, normalized}`; `len(v) == EMBED_DIM` asserted on every response; retrieval verified
- [ ] Embedding space is never mixed: Ollama 4096-d collections are never queried with the 2560-d ARC model, and a backend switch requires a re-index
- [ ] Every scored game records `favorite_source`, `line_provider`, `market_prob_source`; weather rows record the actual forecast lead
- [ ] Real slate → ranked alerts in UI with visible agent activity; rerun consistent + cached
- [ ] UML class + sequence PDF consistent with code (test-enforced)
- [ ] README reproducible on clean venv; `.env` absent; `.env.example` complete
- [ ] Submission zip < 25 MB verified; Canvas upload done
