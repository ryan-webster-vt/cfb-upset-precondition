"""Fit the ``calibrated_rules`` scorer artifact (P8.3).

    python -m cfb_upset.pipelines.fit_scorer --db data/cfb.db \\
        --out data/models/scorer_v1.json

The fit uses the 2021-2023 development seasons, selects a Platt/isotonic
calibration map on 2024 by log loss, and refuses to touch 2025. Every active
spec contributes a binary indicator; market, strength, and matched count are
always present.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cfb_upset.contracts import PreconditionSpec, ScreenState
from cfb_upset.domain.rules import evaluate_rule
from cfb_upset.domain.scoring_model import (
    FAVORITE_IS_HOME_FEATURE,
    MARKET_LOGIT_FEATURE,
    TrainingRow,
    feature_names_for_specs,
    fit_artifact,
    logit,
    save_artifact,
    spec_feature_name,
)
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

DEFAULT_TRAIN = (2021, 2022, 2023)
DEFAULT_CALIBRATION = 2024


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Fit the P8 calibrated_rules scorer")
    parser.add_argument("--db", default="./data/cfb.db")
    parser.add_argument("--feature-version", default="features_v1")
    parser.add_argument("--out", default="./data/models/scorer_v1.json")
    parser.add_argument("--train-seasons", type=int, nargs="+", default=list(DEFAULT_TRAIN))
    parser.add_argument("--calibration-season", type=int, default=DEFAULT_CALIBRATION)
    parser.add_argument(
        "--specs",
        choices=("active", "all"),
        default="active",
        help="which specs contribute indicator features",
    )
    parser.add_argument("--min-rows", type=int, default=300)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    database = Database(args.db)
    database.initialize()
    repositories = Repositories(database)

    specs = _select_specs(repositories, args.specs)
    rows, base_rate, stats = build_training_rows(
        repositories,
        specs,
        feature_version=args.feature_version,
        seasons=tuple(args.train_seasons) + (args.calibration_season,),
    )
    if len(rows) < args.min_rows:
        print(
            f"only {len(rows)} usable games (< {args.min_rows}); "
            "run the features build and check favorite/result fields",
            file=sys.stderr,
        )
        return 1

    created_at = datetime.now(UTC)
    artifact = fit_artifact(
        rows,
        feature_names=feature_names_for_specs(specs),
        training_seasons=args.train_seasons,
        calibration_season=args.calibration_season,
        model_version=f"scorer-v1-{created_at:%Y%m%dT%H%M%SZ}",
        created_at=created_at,
    )
    save_artifact(artifact, args.out)
    summary = {
        "artifact": str(Path(args.out)),
        "model_version": artifact.model_version,
        "git_sha": artifact.git_sha,
        "training_seasons": artifact.training_seasons,
        "calibration_season": artifact.calibration_season,
        "n_train": artifact.n_train,
        "n_calibration": artifact.n_calibration,
        "base_rate": round(base_rate, 4),
        "calibration": artifact.calibration.method,
        "selection": artifact.selection,
        "features": artifact.feature_names,
        "specs": [{"spec_id": spec.spec_id, "version": spec.version} for spec in specs],
        "games": stats,
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


def build_training_rows(
    repositories: Repositories,
    specs: list[PreconditionSpec],
    *,
    feature_version: str,
    seasons: tuple[int, ...],
) -> tuple[list[TrainingRow], float, dict[str, Any]]:
    """Join results, favourites, features, and spec matches into fit rows."""

    favourites = _favourites(repositories)
    games = _games(repositories, seasons)
    features = _features(repositories, feature_version, seasons)
    rows: list[TrainingRow] = []
    matched_by_spec: dict[str, int] = defaultdict(int)
    skipped = 0
    for game_id, season, winner in games:
        favourite = favourites.get(game_id)
        values = features.get(game_id)
        if favourite is None or winner is None or values is None:
            skipped += 1
            continue
        if favourite not in values.get("_teams", ()):
            skipped += 1
            continue
        row_features: dict[str, float] = {}
        context = {name: values[name] for name in values if not name.startswith("_")}
        market_home = context.get("market_prob_home")
        if market_home is not None:
            home_probability = float(market_home)
            favourite_probability = (
                home_probability if favourite == values["_teams"][0] else 1.0 - home_probability
            )
            row_features[MARKET_LOGIT_FEATURE] = logit(favourite_probability)
            row_features[FAVORITE_IS_HOME_FEATURE] = (
                1.0 if favourite == values["_teams"][0] else 0.0
            )
        if context.get("strength_diff") is not None:
            row_features["strength_diff"] = float(context["strength_diff"])
        matched = 0
        for spec in specs:
            evidence = evaluate_rule(spec.rule, context)
            if evidence.state is ScreenState.TRUE:
                row_features[spec_feature_name(spec.spec_id, spec.version)] = 1.0
                matched += 1
                matched_by_spec[spec.spec_id] += 1
        row_features["matched_count"] = float(matched)
        rows.append(
            TrainingRow(
                game_id=game_id,
                season=season,
                upset=winner != favourite,
                features=row_features,
            )
        )
    train = [row for row in rows if row.season in seasons[:-1]]
    base_rate = sum(1 for row in train if row.upset) / len(train) if train else 0.0
    stats = {
        "rows": len(rows),
        "skipped": skipped,
        "seasons": sorted({row.season for row in rows}),
        "upsets": sum(1 for row in rows if row.upset),
        "matched_by_spec": dict(sorted(matched_by_spec.items())),
    }
    return rows, base_rate, stats


def _select_specs(repositories: Repositories, mode: str) -> list[PreconditionSpec]:
    if mode == "active":
        return repositories.specs.list(active_only=True)
    latest: dict[str, PreconditionSpec] = {}
    for spec in repositories.specs.list_all():
        if spec.rule.field == "__rejected__":
            continue
        if spec.spec_id not in latest or spec.version > latest[spec.spec_id].version:
            latest[spec.spec_id] = spec
    return sorted(latest.values(), key=lambda spec: spec.spec_id)


def _favourites(repositories: Repositories) -> dict[str, str]:
    favourites: dict[str, str] = {}
    with repositories.database.session() as connection:
        for game_id, value in connection.execute(
            "SELECT game_id, value_json FROM game_fields WHERE field_name = 'favorite_team_id'"
        ):
            try:
                favourites[game_id] = json.loads(value)
            except (TypeError, json.JSONDecodeError):
                continue
    return favourites


def _games(
    repositories: Repositories, seasons: tuple[int, ...]
) -> list[tuple[str, int, str | None]]:
    placeholders = ",".join("?" for _ in seasons)
    with repositories.database.session() as connection:
        return [
            (row[0], int(row[1]), row[2])
            for row in connection.execute(
                "SELECT game_id, season, winner_team_id FROM games "
                f"WHERE season IN ({placeholders}) AND is_fbs_vs_fbs = 1",
                tuple(seasons),
            )
        ]


def _features(
    repositories: Repositories, feature_version: str, seasons: tuple[int, ...]
) -> dict[str, dict[str, Any]]:
    placeholders = ",".join("?" for _ in seasons)
    features: dict[str, dict[str, Any]] = defaultdict(dict)
    with repositories.database.session() as connection:
        rows = connection.execute(
            "SELECT f.game_id, f.feature_name, f.value, g.home_team_id, g.away_team_id "
            "FROM game_features f JOIN games g ON g.game_id = f.game_id "
            f"WHERE f.feature_version = ? AND g.season IN ({placeholders})",
            (feature_version, *seasons),
        )
        for game_id, name, value, home_id, away_id in rows:
            features[game_id][name] = value
            features[game_id]["_teams"] = (home_id, away_id)
    return dict(features)


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())


__all__ = ["build_parser", "build_training_rows", "main"]
