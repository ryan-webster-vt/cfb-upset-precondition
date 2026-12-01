# Environment

## Canonical environment

Use the course conda environment:

```bash
conda activate ads_5984
python --version        # 3.12.13
make doctor             # verifies chromadb + Streamlit + Pydantic
```

Key packages observed on 2026-11-22:

| Package | Version |
| --- | --- |
| Python | 3.12.13 |
| `chromadb` | 1.1.1 |
| `streamlit` | 1.60.0 |
| `pydantic` | 2.12.5 |
| `pydantic-settings` | 2.14.2 |
| `httpx` | 0.28.1 |
| `pytest` | 8.4.2 |
| `ruff` | 0.17.2 |
| `black` | 25.12.0 |

> **P6 note (2026-12-01):** `statsmodels` is declared in `requirements.txt` but was **not** part of
> the course image (neither was its dependency `patsy`). Install it into `ads_5984` before P6.2:
> `pip install "statsmodels>=0.14,<1"` (verified with `statsmodels` 0.15.0, `patsy` 1.0.3). The rest
> of the P6 stack (`chromadb` 1.1.1, `qwen3-embedding:8b` via Ollama) is already present.

The base Anaconda interpreter (`/opt/anaconda3/bin/python`, Python 3.13.5) can run the offline
tests but does **not** have `chromadb`. Running the capability probe there produces a false
`chromadb import FAIL`; use `ads_5984` for the probe, the app, and any final evidence.

## Commands

```bash
conda activate ads_5984
make doctor          # active interpreter + import check
make test            # offline suite (no network)
make test-cov        # rules.py / screen.py coverage
make lint            # ruff + black
make schemas         # docs/contracts/*.schema.json
make probe           # live capability matrix (network + credentials)
streamlit run app.py # fixture walking skeleton (offline)
```

`python scripts/probe.py --write` is the direct probe entry point. Add `--deep-limits` only when
the shared `systemone` window is idle; it holds four requests for the queue-timeout path.

## Research (P4)

```bash
make bridge     # terminal 1: stdio Deep Research server -> POST /mcp on 127.0.0.1:8765
make research   # terminal 2: research 20 candidates into versioned specs on data/cfb.db

# offline / deterministic alternatives
python -m cfb_upset.pipelines.build_preconditions --stage research --provider seeded
python -m cfb_upset.pipelines.build_preconditions --stage research --only away_short_rest --bump

# re-run extraction/gate/persistence on answers already stored in a database
cp data/cfb.db /tmp/replay.db
python scripts/replay_research.py --from-db data/cfb.db --db /tmp/replay.db \
    --only away_short_rest --report-dir /tmp/replay_reports
```

`RESEARCH_PROVIDER=auto` uses the seeded catalog when `DEEP_RESEARCH_BASE_URL` is empty and the
MCP prose provider otherwise. The MCP path needs `VT_ARC_EXTRACTOR_MODEL` (default
`gpt-oss-120b`) and `LLM_MODE` not set to `off`. The CLI writes
`reports/research_<timestamp>.md`/`.json`. As of 2026-12-01 the code and 32 P4 tests are green,
but the real-corpus gate run has not been executed (`PROGRESS.md`, B8). Live Deep Research is wired
and was verified with real calls; the owner stopped the live smoke loop (AD-042), and smoke 1's
stored answer was replayed into the first active live-sourced spec (AD-043). Use `--provider seeded`
for the gate.

## Credentials

`.env` is git-ignored and never committed. Copy `.env.example` when starting from a fresh clone.
The probe and fixtures never store an `Authorization` header or key.
