"""Fitted scoring model: artifact schema, feature vector, calibration, fit.

``calibrated_rules`` is the deterministic backend. It is a logistic model over
pre-kickoff features (market, strength, matched-rule count, and one indicator
per active spec) fitted on the 2021-2023 development seasons, with a calibration
map selected on 2024. 2025 is never allowed into a fit.

The artifact is deliberately explicit: coefficients, feature order, imputation
values, calibration knots, training window, and git SHA all travel together, so
a score can be reproduced without re-reading the database.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, Literal

import numpy as np
from pydantic import Field, model_validator

from cfb_upset.contracts import ScoreRequest, StrictModel, UTCDateTime
from cfb_upset.domain.stats import fit_logistic
from cfb_upset.errors import ContractError, LeakageError

MODEL_SCHEMA_VERSION = "scorer-v1"

MARKET_LOGIT_FEATURE = "market_logit_favorite"
FAVORITE_IS_HOME_FEATURE = "favorite_is_home"
STRENGTH_FEATURE = "strength_diff"
MATCHED_COUNT_FEATURE = "matched_count"
BASE_RATE_FEATURE = "base_rate"

TEST_SEASONS = frozenset({2025})
_EPS = 1e-6


def sigmoid(value: float) -> float:
    clipped = float(np.clip(value, -35.0, 35.0))
    return float(1.0 / (1.0 + np.exp(-clipped)))


def logit(probability: float) -> float:
    clipped = float(np.clip(probability, _EPS, 1.0 - _EPS))
    return float(np.log(clipped / (1.0 - clipped)))


def spec_feature_name(spec_id: str, version: int) -> str:
    return f"spec:{spec_id}@{version}"


class CalibrationSpec(StrictModel):
    """A monotone map from raw model probability to calibrated probability."""

    method: Literal["identity", "platt", "isotonic"] = "identity"
    platt_a: float = 1.0
    platt_b: float = 0.0
    knots_x: list[float] = Field(default_factory=list)
    knots_y: list[float] = Field(default_factory=list)

    @model_validator(mode="after")
    def _knots_are_valid(self) -> CalibrationSpec:
        if self.method == "isotonic":
            if len(self.knots_x) != len(self.knots_y) or len(self.knots_x) < 2:
                raise ValueError("isotonic calibration needs matching knots (>=2)")
            if any(b < a for a, b in zip(self.knots_x, self.knots_x[1:], strict=False)):
                raise ValueError("isotonic knots must be non-decreasing in x")
            if any(b < a for a, b in zip(self.knots_y, self.knots_y[1:], strict=False)):
                raise ValueError("isotonic knots must be non-decreasing in y")
        return self

    def apply(self, raw_probability: float) -> float:
        if self.method == "identity":
            return float(np.clip(raw_probability, 0.0, 1.0))
        if self.method == "platt":
            return float(
                np.clip(sigmoid(self.platt_a * logit(raw_probability) + self.platt_b), 0.0, 1.0)
            )
        calibrated = float(np.interp(raw_probability, self.knots_x, self.knots_y))
        return float(np.clip(calibrated, 0.0, 1.0))


class ScorerArtifact(StrictModel):
    """A versioned, reproducible logistic scorer plus its calibration."""

    schema_version: str = MODEL_SCHEMA_VERSION
    model_version: str = Field(min_length=1)
    git_sha: str = Field(min_length=1)
    created_at: UTCDateTime
    training_seasons: list[int] = Field(min_length=1)
    calibration_season: int | None = None
    feature_names: list[str] = Field(min_length=1)
    coefficients: list[float] = Field(min_length=2)  # intercept first
    impute_values: dict[str, float] = Field(default_factory=dict)
    calibration: CalibrationSpec = Field(default_factory=CalibrationSpec)
    selection: dict[str, float] = Field(default_factory=dict)
    base_rate: float = Field(default=0.0, ge=0.0, le=1.0)
    n_train: int = Field(ge=0)
    n_calibration: int = Field(ge=0)

    @model_validator(mode="after")
    def _shape_matches(self) -> ScorerArtifact:
        if len(self.coefficients) != len(self.feature_names) + 1:
            raise ValueError("coefficients must hold one intercept plus one value per feature")
        if set(self.training_seasons) & TEST_SEASONS:
            raise ValueError("a scorer artifact may not be fitted on the test season")
        return self

    def raw_probability(self, features: Mapping[str, float]) -> float:
        values = [
            float(features.get(name, self.impute_values.get(name, 0.0)))
            for name in self.feature_names
        ]
        eta = self.coefficients[0] + sum(
            weight * value for weight, value in zip(self.coefficients[1:], values, strict=True)
        )
        return sigmoid(eta)

    def probability(self, features: Mapping[str, float]) -> float:
        return self.calibration.apply(self.raw_probability(features))


def request_features(request: ScoreRequest, *, base_rate: float = 0.0) -> dict[str, float]:
    """Project one scoring request onto the artifact's feature names.

    Only pre-kickoff values reach this function; the monitor payload builder has
    already removed post-kickoff evidence. Missing values are deliberately *not*
    invented here -- the artifact's imputation table handles them.
    """

    market_home = request.market_prob
    if market_home is None:
        context_value = request.context.get("market_prob_home")
        market_home = float(context_value) if context_value is not None else None

    features: dict[str, float] = {}
    if market_home is not None:
        favourite = max(float(market_home), 1.0 - float(market_home))
        features[MARKET_LOGIT_FEATURE] = logit(favourite)
        features[FAVORITE_IS_HOME_FEATURE] = 1.0 if float(market_home) >= 0.5 else 0.0
    strength = request.context.get("strength_diff")
    if strength is not None:
        features[STRENGTH_FEATURE] = float(strength)
    features[MATCHED_COUNT_FEATURE] = float(len(request.matched_specs))
    features[BASE_RATE_FEATURE] = float(base_rate)
    for matched in request.matched_specs:
        features[spec_feature_name(matched.spec_id, matched.version)] = 1.0
    return features


@dataclass(frozen=True)
class TrainingRow:
    """One game's features and outcome (upset = the favourite lost outright)."""

    game_id: str
    season: int
    upset: bool
    features: Mapping[str, float]


def fit_artifact(
    rows: Sequence[TrainingRow],
    *,
    feature_names: Sequence[str],
    training_seasons: Sequence[int],
    calibration_season: int | None,
    model_version: str,
    git_sha: str | None = None,
    created_at: datetime | None = None,
) -> ScorerArtifact:
    """Fit the logistic model, then select a 2024 calibration map by log loss."""

    train_seasons = set(training_seasons)
    if train_seasons & TEST_SEASONS:
        raise LeakageError("the test season may never be part of a scorer fit")
    if calibration_season in TEST_SEASONS:
        raise LeakageError("the test season may never be used for calibration")

    train = [row for row in rows if row.season in train_seasons]
    calibration = (
        [row for row in rows if row.season == calibration_season]
        if calibration_season is not None
        else []
    )
    forbidden = {row.season for row in rows if row.season in TEST_SEASONS}
    if forbidden:
        # A caller that passes test rows is signalling a leak even if it only
        # meant to slice later; refuse instead of silently ignoring them.
        raise LeakageError(f"training rows include the test season(s) {sorted(forbidden)}")
    if len(train) < 30:
        raise ContractError(f"need at least 30 training rows, got {len(train)}")

    names = list(feature_names)
    if not names:
        raise ContractError("a scorer needs at least one feature")
    impute = _impute_values(train, names)
    design = _design(train, names, impute)
    outcome = np.asarray([1.0 if row.upset else 0.0 for row in train], dtype=float)
    fitted = fit_logistic(design, outcome)
    if fitted is None or not fitted.converged:
        raise ContractError("logistic fit did not converge; refusing to publish a model")

    artifact = ScorerArtifact(
        model_version=model_version,
        git_sha=git_sha or git_sha_short(),
        created_at=created_at or datetime.now(UTC),
        training_seasons=sorted(train_seasons),
        calibration_season=calibration_season,
        feature_names=names,
        coefficients=list(fitted.coefficients),
        impute_values=impute,
        calibration=CalibrationSpec(),
        base_rate=float(outcome.mean()) if outcome.size else 0.0,
        n_train=len(train),
        n_calibration=len(calibration),
    )

    if not calibration:
        return artifact

    raw = np.asarray([artifact.raw_probability(row.features) for row in calibration], dtype=float)
    cal_outcome = np.asarray([1.0 if row.upset else 0.0 for row in calibration], dtype=float)
    calibration_spec, selection = select_calibration(raw, cal_outcome)
    return artifact.model_copy(update={"calibration": calibration_spec, "selection": selection})


def select_calibration(
    raw_probabilities: np.ndarray,
    outcomes: np.ndarray,
) -> tuple[CalibrationSpec, dict[str, float]]:
    """Fit Platt and isotonic maps and keep the lower log-loss option."""

    raw = np.asarray(raw_probabilities, dtype=float)
    y = np.asarray(outcomes, dtype=float)
    if raw.shape != y.shape or raw.size == 0:
        raise ContractError("calibration needs one outcome per raw probability")

    platt = _fit_platt(raw, y)
    isotonic = _fit_isotonic(raw, y)
    candidates: dict[str, tuple[CalibrationSpec, float]] = {
        "platt": (platt, _log_loss(np.asarray([platt.apply(p) for p in raw]), y)),
        "isotonic": (isotonic, _log_loss(np.asarray([isotonic.apply(p) for p in raw]), y)),
    }
    best = min(candidates, key=lambda name: candidates[name][1])
    spec, _ = candidates[best]
    selection = {name: round(value[1], 6) for name, value in candidates.items()}
    return spec, selection


def _fit_platt(raw: np.ndarray, outcome: np.ndarray) -> CalibrationSpec:
    design = np.column_stack([np.ones(raw.size), np.asarray([logit(p) for p in raw])])
    fitted = fit_logistic(design, outcome)
    if fitted is None or not fitted.converged:
        return CalibrationSpec(method="identity")
    return CalibrationSpec(
        method="platt",
        platt_a=float(fitted.coefficients[1]),
        platt_b=float(fitted.coefficients[0]),
    )


def _fit_isotonic(raw: np.ndarray, outcome: np.ndarray) -> CalibrationSpec:
    order = np.argsort(raw, kind="mergesort")
    x = raw[order]
    y = outcome[order]
    fitted = _pava(y)
    # Collapse to unique x knots; np.interp needs strictly increasing x.
    unique_x: list[float] = []
    unique_y: list[float] = []
    for value, fitted_value in zip(x, fitted, strict=True):
        if unique_x and value == unique_x[-1]:
            unique_y[-1] = float(fitted_value)
        else:
            unique_x.append(float(value))
            unique_y.append(float(fitted_value))
    if len(unique_x) < 2:
        return CalibrationSpec(method="identity")
    return CalibrationSpec(method="isotonic", knots_x=unique_x, knots_y=unique_y)


def _pava(values: np.ndarray) -> np.ndarray:
    """Pool-adjacent-violators: the least-squares non-decreasing fit."""

    blocks: list[list[float]] = []  # [sum, weight]
    for value in np.asarray(values, dtype=float):
        blocks.append([float(value), 1.0])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            total, weight = blocks.pop()
            blocks[-1][0] += total
            blocks[-1][1] += weight
    fitted: list[float] = []
    for total, weight in blocks:
        fitted.extend([total / weight] * int(weight))
    return np.asarray(fitted, dtype=float)


def _impute_values(rows: Sequence[TrainingRow], names: Sequence[str]) -> dict[str, float]:
    impute: dict[str, float] = {}
    for name in names:
        values = [float(row.features[name]) for row in rows if name in row.features]
        impute[name] = float(np.median(values)) if values else 0.0
    return impute


def _design(
    rows: Sequence[TrainingRow],
    names: Sequence[str],
    impute: Mapping[str, float],
) -> np.ndarray:
    matrix = [
        [1.0] + [float(row.features.get(name, impute.get(name, 0.0))) for name in names]
        for row in rows
    ]
    return np.asarray(matrix, dtype=float)


def _log_loss(probabilities: np.ndarray, outcomes: np.ndarray) -> float:
    eps = 1e-12
    clipped = np.clip(probabilities, eps, 1.0 - eps)
    return float(-np.mean(outcomes * np.log(clipped) + (1.0 - outcomes) * np.log(1.0 - clipped)))


@lru_cache(maxsize=1)
def git_sha_short() -> str:
    override = os.environ.get("GIT_SHA")
    if override:
        return override[:12]
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except Exception:  # pragma: no cover - git is absent in some sandboxes
        return "unknown"
    value = result.stdout.strip()
    return value or "unknown"


def load_artifact(path: str | os.PathLike[str]) -> ScorerArtifact:
    from pathlib import Path

    return ScorerArtifact.model_validate_json(Path(path).read_text(encoding="utf-8"))


def save_artifact(artifact: ScorerArtifact, path: str | os.PathLike[str]) -> None:
    from pathlib import Path

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(artifact.model_dump_json(indent=2) + "\n", encoding="utf-8")


def feature_names_for_specs(specs: Iterable[Any]) -> list[str]:
    """Stable full-system feature order: market, strength, count, then specs."""

    names = [
        MARKET_LOGIT_FEATURE,
        FAVORITE_IS_HOME_FEATURE,
        STRENGTH_FEATURE,
        MATCHED_COUNT_FEATURE,
    ]
    spec_names = sorted(spec_feature_name(spec.spec_id, spec.version) for spec in specs)
    return names + spec_names


__all__ = [
    "BASE_RATE_FEATURE",
    "CalibrationSpec",
    "FAVORITE_IS_HOME_FEATURE",
    "MARKET_LOGIT_FEATURE",
    "MATCHED_COUNT_FEATURE",
    "MODEL_SCHEMA_VERSION",
    "STRENGTH_FEATURE",
    "ScorerArtifact",
    "TEST_SEASONS",
    "TrainingRow",
    "feature_names_for_specs",
    "fit_artifact",
    "git_sha_short",
    "load_artifact",
    "logit",
    "request_features",
    "save_artifact",
    "select_calibration",
    "sigmoid",
    "spec_feature_name",
]
