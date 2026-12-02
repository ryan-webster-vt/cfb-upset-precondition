"""Backtest harness (P8.5): five baselines, metrics, CIs, calibration.

    python -m cfb_upset.pipelines.backtest --db data/cfb.db \\
        --model data/models/scorer_v1.json --out reports/eval_20261202

The full system is the fitted ``calibrated_rules`` artifact. Baselines are the
constant dev base rate, the market, a market+strength logistic model, and a
matched-count-only logistic model. 2024 is the validation split and 2025 the
untouched test split.

No live decision-model calls are made by default. ``--d3-mini`` is opt-in and
documented in the report when used.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import yaml

from cfb_upset.adapters.systemone import SystemOneClient
from cfb_upset.agents.scoring_backends.d3_mini import D3MiniBackend
from cfb_upset.config import get_settings
from cfb_upset.contracts import PreconditionSpec
from cfb_upset.domain.evaluation import (
    auc,
    brier,
    brier_skill_score,
    expected_calibration_error,
    log_loss,
    paired_bootstrap_difference,
    precision_at_k,
    reliability,
)
from cfb_upset.domain.scoring_model import (
    FAVORITE_IS_HOME_FEATURE,
    MARKET_LOGIT_FEATURE,
    MATCHED_COUNT_FEATURE,
    STRENGTH_FEATURE,
    ScorerArtifact,
    TrainingRow,
    feature_names_for_specs,
    fit_artifact,
    load_artifact,
    save_artifact,
    sigmoid,
)
from cfb_upset.domain.stats import fit_logistic
from cfb_upset.pipelines.fit_scorer import _select_specs, build_training_rows
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

DEV_SEASONS = (2021, 2022, 2023)
VAL_SEASON = 2024
TEST_SEASON = 2025


@dataclass(frozen=True)
class EvalConfig:
    bins: int = 10
    resamples: int = 2000
    seed: int = 0
    precision_k: tuple[int, ...] = (5, 10)
    non_candidates: str = "base_rate"  # base_rate | model


def load_eval_config(path: str | Path | None) -> EvalConfig:
    defaults = EvalConfig()
    if path is None:
        return defaults
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return EvalConfig(
        bins=int(data.get("bins", defaults.bins)),
        resamples=int(data.get("bootstrap_resamples", defaults.resamples)),
        seed=int(data.get("seed", defaults.seed)),
        precision_k=tuple(int(value) for value in data.get("precision_k", defaults.precision_k)),
        non_candidates=str(data.get("non_candidates", defaults.non_candidates)),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the P8 backtest harness")
    parser.add_argument("--db", default="./data/cfb.db")
    parser.add_argument("--feature-version", default="features_v1")
    parser.add_argument("--model", default="./data/models/scorer_v1.json")
    parser.add_argument(
        "--fit", action="store_true", help="fit in memory instead of loading --model"
    )
    parser.add_argument("--out", default=None, help="report directory (default reports/eval_<ts>)")
    parser.add_argument("--config", default="configs/eval.yaml")
    parser.add_argument("--specs", choices=("active", "all"), default="active")
    parser.add_argument("--d3-mini", action="store_true", help="also score candidates with d3-mini")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_eval_config(args.config if Path(args.config).exists() else None)
    database = Database(args.db)
    database.initialize()
    repositories = Repositories(database)
    specs = _select_specs(repositories, args.specs)

    rows, base_rate, stats = build_training_rows(
        repositories,
        specs,
        feature_version=args.feature_version,
        seasons=DEV_SEASONS + (VAL_SEASON, TEST_SEASON),
    )
    if not rows:
        print("no usable games; build features and favourites first", file=sys.stderr)
        return 1
    if any(row.season == TEST_SEASON for row in rows):
        pass  # test rows are deliberately present for reporting, never for fitting

    artifact = _resolve_artifact(args, rows, specs)
    report = run_backtest(rows, artifact, specs, config=config, base_rate=base_rate)
    report["data"] = stats
    report["artifact"] = {
        "model_version": artifact.model_version,
        "git_sha": artifact.git_sha,
        "training_seasons": artifact.training_seasons,
        "calibration": artifact.calibration.method,
        "selection": artifact.selection,
    }

    if args.d3_mini:
        report["d3_mini"] = asyncio.run(_run_d3_mini(rows, artifact, config))

    directory = (
        Path(args.out)
        if args.out
        else Path("reports") / (f"eval_{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
    )
    directory.mkdir(parents=True, exist_ok=True)
    payload = directory / "metrics.json"
    payload.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    markdown = directory / "report.md"
    markdown.write_text(render_report(report), encoding="utf-8")
    _write_calibration_plot(report, directory / "calibration.png")
    print(
        f"backtest: {len(rows)} games · {len(report['splits'])} splits · "
        f"artifact {artifact.model_version}"
    )
    print(f"report: {markdown} · {payload}")
    return 0


def run_backtest(
    rows: Sequence[TrainingRow],
    artifact: ScorerArtifact,
    specs: Sequence[PreconditionSpec],
    *,
    config: EvalConfig,
    base_rate: float,
) -> dict[str, Any]:
    train = [row for row in rows if row.season in DEV_SEASONS]
    if not train:
        raise ValueError("no development-season rows to fit baselines")

    predictions: dict[str, dict[str, list[float]]] = {}
    for season in (VAL_SEASON, TEST_SEASON):
        split = [row for row in rows if row.season == season]
        if not split:
            continue
        predictions[str(season)] = _predictions_for_split(
            split, train, artifact, config=config, base_rate=base_rate
        )

    splits: dict[str, Any] = {}
    for season_text, predicted in predictions.items():
        season = int(season_text)
        split = [row for row in rows if row.season == season]
        outcomes = [1 if row.upset else 0 for row in split]
        market = predicted["market"]
        results = {
            name: _metrics(values, outcomes, config=config) for name, values in predicted.items()
        }
        comparisons = {}
        for name in ("full_system", "market_strength", "matched_count", "constant"):
            for metric_name in ("brier", "log_loss"):
                interval = paired_bootstrap_difference(
                    predicted[name],
                    market,
                    outcomes,
                    metric=metric_name,
                    resamples=config.resamples,
                    seed=config.seed,
                )
                comparisons[f"{name}_vs_market_{metric_name}"] = (
                    None
                    if interval is None
                    else {"low": interval[0], "high": interval[1], "point": interval[2]}
                )
        splits[str(season)] = {
            "n": len(split),
            "upsets": int(sum(outcomes)),
            "base_rate": float(np.mean(outcomes)) if outcomes else None,
            "baselines": results,
            "skill_vs_market": {
                name: brier_skill_score(results[name]["brier"], results["market"]["brier"])
                for name in results
            },
            "comparisons": comparisons,
        }
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "config": {
            "bins": config.bins,
            "bootstrap_resamples": config.resamples,
            "seed": config.seed,
            "precision_k": list(config.precision_k),
            "non_candidates": config.non_candidates,
        },
        "splits": splits,
    }


def _predictions_for_split(
    split: Sequence[TrainingRow],
    train: Sequence[TrainingRow],
    artifact: ScorerArtifact,
    *,
    config: EvalConfig,
    base_rate: float,
) -> dict[str, list[float]]:
    fitted_market = _fit_linear(
        train, [MARKET_LOGIT_FEATURE, FAVORITE_IS_HOME_FEATURE, STRENGTH_FEATURE]
    )
    fitted_count = _fit_linear(train, [MATCHED_COUNT_FEATURE])
    predictions: dict[str, list[float]] = {
        "constant": [base_rate for _ in split],
        "market": [_market_probability(row, base_rate) for row in split],
        "market_strength": [
            value if value is not None else base_rate
            for value in (fitted_market(row) for row in split)
        ],
        "matched_count": [
            value if value is not None else base_rate
            for value in (fitted_count(row) for row in split)
        ],
        "full_system": [
            _system_probability(row, artifact, base_rate, config.non_candidates) for row in split
        ],
    }
    return predictions


def _market_probability(row: TrainingRow, base_rate: float) -> float:
    logit_value = row.features.get(MARKET_LOGIT_FEATURE)
    if logit_value is None:
        return base_rate
    favourite = sigmoid(float(logit_value))
    return float(np.clip(1.0 - favourite, 0.0, 1.0))


def _system_probability(
    row: TrainingRow, artifact: ScorerArtifact, base_rate: float, policy: str
) -> float:
    if policy == "base_rate" and row.features.get(MATCHED_COUNT_FEATURE, 0.0) == 0.0:
        return base_rate
    return artifact.probability(row.features)


def _fit_linear(
    train: Sequence[TrainingRow], names: Sequence[str]
) -> Callable[[TrainingRow], float | None]:
    impute = {}
    for name in names:
        values = [float(row.features[name]) for row in train if name in row.features]
        impute[name] = float(np.median(values)) if values else 0.0
    design = np.asarray(
        [[1.0] + [float(row.features.get(name, impute[name])) for name in names] for row in train],
        dtype=float,
    )
    outcome = np.asarray([1.0 if row.upset else 0.0 for row in train], dtype=float)
    fitted = fit_logistic(design, outcome)

    def predict(row: TrainingRow) -> float | None:
        if fitted is None or not fitted.converged:
            return None
        vector = [1.0] + [float(row.features.get(name, impute[name])) for name in names]
        return float(sigmoid(float(np.dot(fitted.coefficients, vector))))

    return predict


def _metrics(
    values: Sequence[float], outcomes: Sequence[int], *, config: EvalConfig
) -> dict[str, Any]:
    return {
        "brier": brier(values, outcomes),
        "log_loss": log_loss(values, outcomes),
        "ece": expected_calibration_error(values, outcomes, bins=config.bins),
        "auc": auc(values, outcomes),
        "precision_at_k": {str(k): precision_at_k(values, outcomes, k) for k in config.precision_k},
        "mean_probability": float(np.mean(values)) if values else None,
        "reliability": [
            {
                "lower": item.lower,
                "upper": item.upper,
                "count": item.count,
                "mean_probability": item.mean_probability,
                "observed_rate": item.observed_rate,
            }
            for item in reliability(values, outcomes, bins=config.bins)
        ],
    }


def _resolve_artifact(
    args: argparse.Namespace, rows: Sequence[TrainingRow], specs: Sequence[PreconditionSpec]
) -> ScorerArtifact:
    path = Path(args.model)
    if path.exists() and not args.fit:
        return load_artifact(path)
    artifact = fit_artifact(
        [row for row in rows if row.season != TEST_SEASON],
        feature_names=feature_names_for_specs(specs),
        training_seasons=DEV_SEASONS,
        calibration_season=VAL_SEASON,
        model_version=f"scorer-v1-backtest-{datetime.now(UTC):%Y%m%dT%H%M%SZ}",
    )
    if not path.exists() and not args.fit:
        save_artifact(artifact, path)
    return artifact


async def _run_d3_mini(
    rows: Sequence[TrainingRow],
    artifact: ScorerArtifact,
    config: EvalConfig,
) -> dict[str, Any]:
    settings = get_settings()
    client = SystemOneClient(
        base_url=settings.vt_arc_base_url,
        api_key=settings.vt_arc_api_key.get_secret_value() if settings.vt_arc_api_key else None,
        model=settings.vt_arc_decision_model,
        endpoint=settings.vt_arc_decision_endpoint,
        max_concurrency=settings.systemone_max_concurrency,
    )
    backend = D3MiniBackend(
        client, calibration=artifact.calibration, calibration_tag=artifact.model_version
    )
    result: dict[str, Any] = {}
    for season in (VAL_SEASON, TEST_SEASON):
        split = [
            row
            for row in rows
            if row.season == season and row.features.get(MATCHED_COUNT_FEATURE, 0.0) > 0
        ]
        if not split:
            continue
        probabilities = [await _score_row_with_d3(backend, row) for row in split]
        outcomes = [1 if row.upset else 0 for row in split]
        result[str(season)] = {
            "n": len(split),
            "metrics": _metrics(probabilities, outcomes, config=config),
        }
    return result


async def _score_row_with_d3(backend: D3MiniBackend, row: TrainingRow) -> float:
    # The backtest only needs the probability; build the minimal request the
    # backend's noul question needs through a synthetic slate is overkill, so
    # use the client directly with the same instructions.
    favourite_probability = sigmoid(float(row.features.get(MARKET_LOGIT_FEATURE, 0.0)))
    state = (
        f"Historical game {row.game_id}. "
        f"Favourite win probability: {favourite_probability:.3f}. "
        f"Matched preconditions: {int(row.features.get(MATCHED_COUNT_FEATURE, 0.0))}."
    )
    raw = await backend.client.noul(
        instructions="Will the underdog win outright (an upset)?",
        preamble=state,
        snapshot_tag=f"backtest-{row.game_id}",
    )
    probability = backend.calibration.apply(raw) if backend.calibration else raw
    return float(probability)


def render_report(report: dict[str, Any]) -> str:
    lines = [
        "# P8 backtest",
        "",
        f"- artifact: `{report['artifact']['model_version']}` (git `{report['artifact']['git_sha']}`)",
        f"- fitted on {report['artifact']['training_seasons']}; "
        f"calibration: {report['artifact']['calibration']}",
        f"- games: {report['data']['rows']} (skipped {report['data']['skipped']})",
    ]
    if "d3_mini" in report:
        lines.append("- d3-mini sample: included (see metrics.json)")
    lines.append("")
    for season, split in report["splits"].items():
        lines.extend(
            [
                f"## {season} ({split['n']} games, {split['upsets']} upsets)",
                "",
                "| backend | Brier | log loss | ECE | AUC | P@5 | P@10 | skill vs market |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for name, metrics in split["baselines"].items():
            skill = split["skill_vs_market"][name]
            lines.append(
                "| {name} | {brier} | {ll} | {ece} | {auc} | {p5} | {p10} | {skill} |".format(
                    name=name,
                    brier=_fmt(metrics["brier"]),
                    ll=_fmt(metrics["log_loss"]),
                    ece=_fmt(metrics["ece"]),
                    auc=_fmt(metrics["auc"]),
                    p5=_fmt(metrics["precision_at_k"].get("5")),
                    p10=_fmt(metrics["precision_at_k"].get("10")),
                    skill=_fmt(skill),
                )
            )
        lines.append("")
    lines.extend(
        [
            "## Honesty clause",
            "",
            "If the full system does not beat the market baseline, this report says so: "
            "the `skill vs market` column is negative. Beating the market is not a "
            "requirement; calibrated, auditable, ranked upset risk is.",
            "",
        ]
    )
    return "\n".join(lines)


def _fmt(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        if math.isnan(value):
            return "—"
        return f"{value:.3f}"
    return str(value)


def _write_calibration_plot(report: dict[str, Any], path: Path) -> None:
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except Exception:  # pragma: no cover - optional dependency
        return
    splits = list(report["splits"].items())
    if not splits:
        return
    figure, axes = plt.subplots(1, len(splits), figsize=(4 * len(splits), 4), squeeze=False)
    for axis, (season, split) in zip(axes[0], splits, strict=True):
        bins = split["baselines"]["full_system"]["reliability"]
        x = [item["mean_probability"] for item in bins if item["mean_probability"] is not None]
        y = [item["observed_rate"] for item in bins if item["observed_rate"] is not None]
        axis.plot([0, 1], [0, 1], linestyle="--", color="grey")
        axis.plot(x, y, marker="o")
        axis.set_title(str(season))
        axis.set_xlabel("predicted")
        axis.set_ylabel("observed")
    figure.tight_layout()
    figure.savefig(path, dpi=120)
    plt.close(figure)


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())


__all__ = [
    "EvalConfig",
    "build_parser",
    "load_eval_config",
    "main",
    "render_report",
    "run_backtest",
]
