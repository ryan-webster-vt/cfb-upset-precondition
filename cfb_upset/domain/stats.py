"""P6.1 statistical validation primitives (protocol §8.2).

A precondition label is the **exposure**, not the outcome: ``holds`` is the rule
state (``1`` = TRUE, ``0`` = FALSE). The outcome is the game-level upset flag.
The effect is therefore

    RD = P(upset | precondition holds) - P(upset | precondition does not hold)

The 2x2 table gives the raw odds ratio. The adjusted odds ratio comes from a
logistic model of ``upset`` on the precondition indicator, ``logit(market_prob)``
(the favourite's pre-game win probability) and the pre-game strength
differential. The likelihood-ratio test compares that model with the
market+strength-only model, so a small p-value means the precondition adds
information beyond the market.

The 95% interval for RD is a basic (reverse-percentile) bootstrap that
resamples **seasons** (clusters), as required by §8.2. Single-season splits
(``validation`` and ``test``) fall back to a game-level bootstrap because there
is no between-season variation to resample. The RNG is seeded, so repeated runs
over the same rows produce the same interval. ``benjamini_hochberg`` implements
the §8.2 step-up and is applied across specs per split by the validate stage
(P6.2); ``stat_results`` stores both the raw p-value and the q-value.

P6.3 adds the dev-season stability check: §8.2 requires the RD sign to hold in
at least 2 of the 3 dev seasons. ``dev_season_stability`` computes a per-season
RD and embeds the verdict in ``diagnostics["stability"]``; single-season splits
report it as not applicable rather than unstable.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
from scipy.special import expit
from scipy.stats import chi2, fisher_exact

from cfb_upset.contracts import DatasetSplit, StatResult
from cfb_upset.ids import stable_hash

DEFAULT_RESAMPLES = 2000
DEFAULT_SEED = 20260101
DEFAULT_CONFIDENCE = 0.95
Z_95 = 1.959963984540054

# §8.2: the RD sign must hold in at least 2 of the 3 dev seasons.
STABILITY_REQUIRED_SEASONS = 2

# §8.2 support minimums. These are reported in diagnostics; enforcement belongs
# to the promotion engine (P6.4) so P6.1 can describe underpowered specs.
MIN_EVALUABLE = 300
MIN_POSITIVES = 30
MIN_ADJUSTED = 30


@dataclass(frozen=True)
class Observation:
    """One game/spec pair with a known precondition state and outcome.

    ``holds`` is the precondition state (the label); ``upset`` is the outcome.
    ``market_prob`` is the favourite's pre-game win probability (not the home
    team's), matching the ``logit(market_prob)`` control in §8.2.
    """

    game_id: str
    season: int
    holds: bool
    upset: bool
    market_prob: float | None = None
    strength_diff: float | None = None


@dataclass(frozen=True)
class Contingency:
    """The 2x2 table with the precondition as the exposure."""

    a: int  # holds & upset
    b: int  # holds & no upset
    c: int  # does not hold & upset
    d: int  # does not hold & no upset

    @classmethod
    def from_observations(cls, observations: list[Observation]) -> Contingency:
        a = b = c = d = 0
        for item in observations:
            if item.holds:
                if item.upset:
                    a += 1
                else:
                    b += 1
            elif item.upset:
                c += 1
            else:
                d += 1
        return cls(a=a, b=b, c=c, d=d)

    @property
    def n(self) -> int:
        return self.a + self.b + self.c + self.d

    @property
    def positives(self) -> int:
        """Games where the precondition holds (the §8.2 "label positives")."""

        return self.a + self.b

    @property
    def negatives(self) -> int:
        return self.c + self.d

    @property
    def upsets(self) -> int:
        return self.a + self.c

    @property
    def risk_diff(self) -> float | None:
        if self.positives == 0 or self.negatives == 0:
            return None
        return self.a / self.positives - self.c / self.negatives

    @property
    def odds_ratio(self) -> float | None:
        """Raw 2x2 odds ratio; ``None`` when a zero cell makes it undefined."""

        if self.b == 0 or self.c == 0:
            return None
        return (self.a * self.d) / (self.b * self.c)

    @property
    def odds_ratio_haldane(self) -> float:
        """Haldane-Anscombe corrected OR, defined even with zero cells."""

        return ((self.a + 0.5) * (self.d + 0.5)) / ((self.b + 0.5) * (self.c + 0.5))

    def as_dict(self) -> dict[str, int]:
        return {
            "holds_upset": self.a,
            "holds_no_upset": self.b,
            "not_holds_upset": self.c,
            "not_holds_no_upset": self.d,
        }


@dataclass(frozen=True)
class BootstrapResult:
    """Basic bootstrap interval for the risk difference."""

    ci_low: float | None
    ci_high: float | None
    valid_resamples: int
    resamples: int
    clusters: tuple[int, ...]
    seed: int
    unit: str = "season"

    @property
    def usable(self) -> bool:
        return self.ci_low is not None and self.ci_high is not None


def cluster_bootstrap_risk_difference(
    observations: list[Observation],
    *,
    point: float | None = None,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> BootstrapResult:
    """Bootstrap CI for RD, resampling seasons (clusters) when possible.

    Each season is collapsed to ``(n_holds, upsets_holds, n_not, upsets_not)``
    before resampling, so the loop is O(resamples x seasons) rather than
    O(resamples x games). Resamples with an empty exposure group are skipped.

    A single-season split (``validation`` and ``test``) has no between-season
    variation to resample, so a season bootstrap would return a degenerate
    zero-width interval. Those splits fall back to a game-level bootstrap and
    the ``unit`` field records which scheme was used.

    The interval is the **basic** (reverse-percentile) bootstrap interval
    anchored at the observed RD. With only three seasons, clusters have unequal
    sizes and a plain percentile interval would ignore the bias between the
    cluster-weighted resampling distribution and the game-weighted point
    estimate; the reflected interval is the standard bias-aware correction.
    """

    if resamples <= 0:
        raise ValueError("resamples must be positive")
    if not 0.0 < confidence < 1.0:
        raise ValueError("confidence must be between 0 and 1")

    grouped: dict[int, list[int]] = {}
    holds_values: list[float] = []
    upset_values: list[float] = []
    for item in observations:
        bucket = grouped.setdefault(item.season, [0, 0, 0, 0])
        if item.holds:
            bucket[0] += 1
            bucket[1] += int(item.upset)
        else:
            bucket[2] += 1
            bucket[3] += int(item.upset)
        holds_values.append(1.0 if item.holds else 0.0)
        upset_values.append(1.0 if item.upset else 0.0)

    clusters = tuple(sorted(grouped))
    if not clusters:
        return BootstrapResult(None, None, 0, resamples, clusters, seed)

    if point is None:
        point = Contingency.from_observations(observations).risk_diff

    rng = np.random.default_rng(seed)
    values: list[float] = []
    if len(clusters) >= 2:
        unit = "season"
        counts = np.asarray([grouped[season] for season in clusters], dtype=float)
        for _ in range(resamples):
            picks = rng.integers(0, len(clusters), size=len(clusters))
            n_holds, upsets_holds, n_not, upsets_not = counts[picks].sum(axis=0)
            if n_holds <= 0 or n_not <= 0:
                continue
            values.append(float(upsets_holds / n_holds - upsets_not / n_not))
    else:
        unit = "game"
        holds_array = np.asarray(holds_values, dtype=float)
        upset_array = np.asarray(upset_values, dtype=float)
        size = len(holds_array)
        for _ in range(resamples):
            picks = rng.integers(0, size, size=size)
            resampled_holds = holds_array[picks]
            resampled_upsets = upset_array[picks]
            n_holds = float(resampled_holds.sum())
            n_not = float(size - n_holds)
            if n_holds <= 0 or n_not <= 0:
                continue
            values.append(
                float(
                    resampled_upsets[resampled_holds == 1.0].mean()
                    - resampled_upsets[resampled_holds == 0.0].mean()
                )
            )

    if point is None or len(values) < 2:
        return BootstrapResult(None, None, len(values), resamples, clusters, seed, unit)

    alpha = (1.0 - confidence) / 2.0
    lower_q, upper_q = np.percentile(values, [100.0 * alpha, 100.0 * (1.0 - alpha)])
    return BootstrapResult(
        ci_low=float(2.0 * point - upper_q),
        ci_high=float(2.0 * point - lower_q),
        valid_resamples=len(values),
        resamples=resamples,
        clusters=clusters,
        seed=seed,
        unit=unit,
    )


def benjamini_hochberg(pvalues: Sequence[float | None]) -> list[float | None]:
    """Benjamini–Hochberg step-up q-values (§8.2 multiplicity control).

    ``None`` and non-finite/out-of-range p-values are not tested and map back
    to ``None``; the effective family size is the number of valid p-values. The
    implementation is the textbook step-up with a monotonicity (cumulative
    minimum) pass, and is verified against
    ``statsmodels.stats.multitest.multipletests`` in the unit tests.
    """

    valid = [
        (index, float(value))
        for index, value in enumerate(pvalues)
        if value is not None and np.isfinite(value) and 0.0 <= value <= 1.0
    ]
    result: list[float | None] = [None] * len(pvalues)
    family = len(valid)
    if family == 0:
        return result

    ordered = sorted(valid, key=lambda item: item[1])
    running = 1.0
    for rank in range(family, 0, -1):
        index, value = ordered[rank - 1]
        q_value = min(1.0, value * family / rank)
        running = min(running, q_value)
        result[index] = running
    return result


@dataclass(frozen=True)
class LogisticFit:
    """IRLS logistic fit with the information-matrix standard errors."""

    coefficients: tuple[float, ...]
    standard_errors: tuple[float, ...]
    log_likelihood: float
    converged: bool
    iterations: int
    n: int


def _log_likelihood(design: np.ndarray, outcome: np.ndarray, beta: np.ndarray) -> float:
    eta = np.clip(design @ beta, -35.0, 35.0)
    mu = expit(eta)
    eps = 1e-12
    return float(np.sum(outcome * np.log(mu + eps) + (1.0 - outcome) * np.log(1.0 - mu + eps)))


def fit_logistic(
    design: np.ndarray,
    outcome: np.ndarray,
    *,
    max_iter: int = 100,
    tol: float = 1e-8,
) -> LogisticFit | None:
    """Fit a binary logistic model by iteratively reweighted least squares.

    Returns ``None`` for malformed input. A fit that does not converge (for
    example because a covariate separates the outcome) is returned with
    ``converged=False`` so callers can decline to publish its coefficient.
    """

    x = np.asarray(design, dtype=float)
    y = np.asarray(outcome, dtype=float)
    if x.ndim != 2 or y.ndim != 1 or x.shape[0] != y.shape[0] or x.shape[0] == 0:
        return None
    if x.shape[1] == 0:
        return None

    beta = np.zeros(x.shape[1], dtype=float)
    loglik = _log_likelihood(x, y, beta)
    converged = False
    iterations = 0

    for iterations in range(1, max_iter + 1):
        eta = np.clip(x @ beta, -35.0, 35.0)
        mu = expit(eta)
        weights = np.clip(mu * (1.0 - mu), 1e-10, None)
        working = eta + (y - mu) / weights
        information = x.T @ (weights[:, None] * x)
        score = x.T @ (weights * working)

        try:
            proposal = np.linalg.solve(information, score)
        except np.linalg.LinAlgError:
            proposal = np.linalg.lstsq(information, score, rcond=None)[0]
        # ``proposal`` is the next beta, not an increment: IRLS solves
        # ``X'WX b = X'Wz`` directly. Convert it to a step so step-halving can
        # shorten the move without re-solving.
        step = proposal - beta
        if not np.all(np.isfinite(step)):
            break

        # Step-halving keeps the likelihood monotone when IRLS overshoots.
        scale = 1.0
        accepted = False
        candidate_ll = loglik
        for _ in range(25):
            candidate = beta + scale * step
            candidate_ll = _log_likelihood(x, y, candidate)
            if candidate_ll >= loglik - 1e-10:
                accepted = True
                break
            scale *= 0.5
        if not accepted:
            break

        delta = scale * step
        beta = beta + delta
        loglik = candidate_ll
        if float(np.max(np.abs(delta))) < tol:
            converged = True
            break

    eta = np.clip(x @ beta, -35.0, 35.0)
    mu = expit(eta)
    weights = np.clip(mu * (1.0 - mu), 1e-10, None)
    information = x.T @ (weights[:, None] * x)
    covariance = np.linalg.pinv(information)
    variances = np.clip(np.diag(covariance), 0.0, None)
    standard_errors = np.sqrt(variances)
    if not np.all(np.isfinite(standard_errors)):
        return None

    return LogisticFit(
        coefficients=tuple(float(value) for value in beta),
        standard_errors=tuple(float(value) for value in standard_errors),
        log_likelihood=float(loglik),
        converged=converged,
        iterations=iterations,
        n=int(x.shape[0]),
    )


def _adjusted_design(
    observations: list[Observation],
) -> tuple[np.ndarray, np.ndarray, int] | None:
    """Build the market+strength design matrix on complete cases.

    Columns are ``[intercept, holds, logit(market_prob), strength_diff]``. The
    strength differential is standardised for conditioning; that does not
    change the ``holds`` coefficient or the likelihood-ratio statistic.
    """

    usable = [
        item
        for item in observations
        if item.market_prob is not None
        and 0.0 < item.market_prob < 1.0
        and item.strength_diff is not None
    ]
    if len(usable) < MIN_ADJUSTED:
        return None

    holds = np.asarray([1.0 if item.holds else 0.0 for item in usable], dtype=float)
    outcome = np.asarray([1.0 if item.upset else 0.0 for item in usable], dtype=float)
    if float(holds.min()) == float(holds.max()) or float(outcome.min()) == float(outcome.max()):
        return None

    market = np.asarray([float(item.market_prob) for item in usable], dtype=float)
    logit_market = np.log(market / (1.0 - market))
    strength = np.asarray([float(item.strength_diff) for item in usable], dtype=float)
    scale = float(strength.std())
    if scale > 0.0:
        strength = (strength - float(strength.mean())) / scale

    columns = [
        np.ones(len(usable), dtype=float),
        holds,
        logit_market,
        strength,
    ]
    return np.column_stack(columns), outcome, len(usable)


@dataclass(frozen=True)
class SeasonEffect:
    """Risk difference for one season, used by the §8.2 stability check."""

    season: int
    n: int
    positives: int
    upsets: int
    risk_diff: float | None

    @property
    def sign(self) -> int:
        """+1, -1, or 0 (a zero/undefined RD has no sign)."""

        if self.risk_diff is None or self.risk_diff == 0.0:
            return 0
        return 1 if self.risk_diff > 0.0 else -1

    def as_dict(self) -> dict[str, Any]:
        return {
            "season": self.season,
            "n": self.n,
            "positives": self.positives,
            "upsets": self.upsets,
            "risk_diff": self.risk_diff,
            "sign": self.sign,
        }


@dataclass(frozen=True)
class StabilityResult:
    """§8.2 sign stability across the dev seasons.

    A spec is sign-stable when at least ``required`` seasons share the same
    non-zero RD sign. Validation/test contain a single season, so there is no
    between-season stability to assess: ``applicable`` is ``False`` and
    ``stable`` is ``None`` rather than a misleading ``False``.
    """

    required: int
    seasons: tuple[SeasonEffect, ...]
    positive_seasons: int
    negative_seasons: int
    defined_seasons: int
    stable: bool | None

    @property
    def applicable(self) -> bool:
        return len(self.seasons) >= 2

    @property
    def summary(self) -> str:
        if not self.applicable:
            return f"n/a ({len(self.seasons)} season)"
        if self.stable is None:
            return "n/a (no defined RD)"
        if self.stable:
            if self.positive_seasons >= self.required:
                return f"{self.positive_seasons}/{len(self.seasons)} +"
            return f"{self.negative_seasons}/{len(self.seasons)} -"
        undefined = len(self.seasons) - self.defined_seasons
        detail = f"{self.positive_seasons}+/{self.negative_seasons}-"
        if undefined:
            detail += f"/{undefined}?"
        return f"unstable ({detail})"

    def as_dict(self) -> dict[str, Any]:
        return {
            "applicable": self.applicable,
            "required": self.required,
            "stable": self.stable,
            "summary": self.summary,
            "positive_seasons": self.positive_seasons,
            "negative_seasons": self.negative_seasons,
            "defined_seasons": self.defined_seasons,
            "seasons": [effect.as_dict() for effect in self.seasons],
        }


def dev_season_stability(
    observations: list[Observation],
    *,
    required: int = STABILITY_REQUIRED_SEASONS,
) -> StabilityResult:
    """Compute per-season RD signs and the §8.2 stability verdict.

    Seasons are the resampling unit, so this reuses the same grouping as the
    cluster bootstrap. A season with an empty exposure group has an undefined
    RD and cannot contribute a sign.
    """

    if required <= 0:
        raise ValueError("required must be positive")

    grouped: dict[int, list[Observation]] = {}
    for item in observations:
        grouped.setdefault(item.season, []).append(item)

    seasons = tuple(
        SeasonEffect(
            season=season,
            n=table.n,
            positives=table.positives,
            upsets=table.upsets,
            risk_diff=table.risk_diff,
        )
        for season in sorted(grouped)
        for table in (Contingency.from_observations(grouped[season]),)
    )

    positive = sum(1 for effect in seasons if effect.sign > 0)
    negative = sum(1 for effect in seasons if effect.sign < 0)
    defined = positive + negative
    if len(seasons) < 2:
        stable: bool | None = None
    else:
        stable = positive >= required or negative >= required

    return StabilityResult(
        required=required,
        seasons=seasons,
        positive_seasons=positive,
        negative_seasons=negative,
        defined_seasons=defined,
        stable=stable,
    )


@dataclass(frozen=True)
class SpecEffect:
    """P6.1 effect estimate for one spec version on one split."""

    spec_id: str
    spec_version: int
    split: DatasetSplit
    n: int
    positives: int
    upsets: int
    risk_diff: float | None
    ci_low: float | None
    ci_high: float | None
    odds_ratio_raw: float | None
    odds_ratio_adjusted: float | None
    adjusted_ci_low: float | None
    adjusted_ci_high: float | None
    lr_statistic: float | None
    p_value_lr: float | None
    p_value_raw: float | None
    p_value: float | None
    method: str
    diagnostics: dict[str, Any] = field(default_factory=dict)
    stability: StabilityResult | None = None

    @property
    def odds_ratio(self) -> float | None:
        """The reported OR: adjusted when the model fits, raw otherwise."""

        return (
            self.odds_ratio_adjusted
            if self.odds_ratio_adjusted is not None
            else self.odds_ratio_raw
        )

    def to_stat_result(
        self,
        *,
        computed_at: datetime,
        feature_version: str = "features_v1",
        q_value: float | None = None,
    ) -> StatResult:
        digest = stable_hash(["p6.1-stat", self.spec_id, self.spec_version, self.split.value])
        diagnostics = dict(self.diagnostics)
        diagnostics.update(
            {
                "feature_version": feature_version,
                "odds_ratio_raw": self.odds_ratio_raw,
                "odds_ratio_adjusted": self.odds_ratio_adjusted,
                "adjusted_ci_low": self.adjusted_ci_low,
                "adjusted_ci_high": self.adjusted_ci_high,
                "lr_statistic": self.lr_statistic,
                "p_value_lr": self.p_value_lr,
                "p_value_raw": self.p_value_raw,
                "q_value": q_value,
            }
        )
        return StatResult(
            stat_id=f"stat-{digest[:26]}",
            spec_id=self.spec_id,
            spec_version=self.spec_version,
            split=self.split,
            n=self.n,
            positives=self.positives,
            risk_diff=self.risk_diff,
            ci_low=self.ci_low,
            ci_high=self.ci_high,
            odds_ratio=self.odds_ratio,
            p_value=self.p_value,
            q_value=q_value,
            method=self.method,
            diagnostics=diagnostics,
            computed_at=computed_at,
        )


def analyse_spec(
    observations: list[Observation],
    *,
    spec_id: str,
    spec_version: int,
    split: DatasetSplit,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
    confidence: float = DEFAULT_CONFIDENCE,
) -> SpecEffect:
    """Compute RD, cluster-bootstrap CI, raw/adjusted OR, LR test, and stability."""

    table = Contingency.from_observations(observations)
    stability = dev_season_stability(observations)
    bootstrap = cluster_bootstrap_risk_difference(
        observations,
        point=table.risk_diff,
        resamples=resamples,
        seed=seed,
        confidence=confidence,
    )

    p_value_raw: float | None = None
    if table.n > 0 and table.positives > 0 and table.negatives > 0:
        _, raw = fisher_exact([[table.a, table.b], [table.c, table.d]], alternative="two-sided")
        if np.isfinite(raw):
            p_value_raw = float(raw)

    adjusted_or = adjusted_low = adjusted_high = None
    lr_statistic = lr_p = None
    model_converged = False
    adjusted_n = 0

    design = _adjusted_design(observations)
    if design is not None:
        matrix, outcome, adjusted_n = design
        reduced = matrix[:, [0, 2, 3]]
        full_fit = fit_logistic(matrix, outcome)
        reduced_fit = fit_logistic(reduced, outcome)
        if (
            full_fit is not None
            and reduced_fit is not None
            and full_fit.converged
            and reduced_fit.converged
        ):
            coefficient = full_fit.coefficients[1]
            standard_error = full_fit.standard_errors[1]
            stable = (
                np.isfinite(coefficient)
                and np.isfinite(standard_error)
                and standard_error > 0.0
                and abs(coefficient) <= 50.0
                and standard_error < 100.0
            )
            if stable:
                adjusted_or = float(np.exp(coefficient))
                adjusted_low = float(np.exp(coefficient - Z_95 * standard_error))
                adjusted_high = float(np.exp(coefficient + Z_95 * standard_error))
                lr_statistic = max(
                    0.0, 2.0 * (full_fit.log_likelihood - reduced_fit.log_likelihood)
                )
                lr_p = float(chi2.sf(lr_statistic, df=1))
                model_converged = True

    p_value = lr_p if lr_p is not None else p_value_raw
    method = "cluster_bootstrap_rd+logit_lr" if model_converged else "cluster_bootstrap_rd+fisher"

    diagnostics: dict[str, Any] = {
        "contingency": table.as_dict(),
        "upsets": table.upsets,
        "negatives": table.negatives,
        "odds_ratio_haldane": table.odds_ratio_haldane,
        "bootstrap": {
            "resamples": bootstrap.resamples,
            "valid_resamples": bootstrap.valid_resamples,
            "clusters": list(bootstrap.clusters),
            "seed": bootstrap.seed,
            "confidence": confidence,
            "unit": bootstrap.unit,
        },
        "adjusted_n": adjusted_n,
        "adjusted_model_converged": model_converged,
        "stability": stability.as_dict(),
        "support": {
            "min_evaluable": MIN_EVALUABLE,
            "min_positives": MIN_POSITIVES,
            "evaluable_ok": table.n >= MIN_EVALUABLE,
            "positives_ok": table.positives >= MIN_POSITIVES,
        },
    }

    return SpecEffect(
        spec_id=spec_id,
        spec_version=spec_version,
        split=split,
        n=table.n,
        positives=table.positives,
        upsets=table.upsets,
        risk_diff=table.risk_diff,
        ci_low=bootstrap.ci_low,
        ci_high=bootstrap.ci_high,
        odds_ratio_raw=table.odds_ratio,
        odds_ratio_adjusted=adjusted_or,
        adjusted_ci_low=adjusted_low,
        adjusted_ci_high=adjusted_high,
        lr_statistic=lr_statistic,
        p_value_lr=lr_p,
        p_value_raw=p_value_raw,
        p_value=p_value,
        method=method,
        diagnostics=diagnostics,
        stability=stability,
    )


@dataclass(frozen=True)
class StatsRunResult:
    """Evidence bundle for one ``build_preconditions --stage validate`` run."""

    generated_at: datetime
    feature_version: str
    resamples: int
    seed: int
    effects: list[SpecEffect]
    q_values: dict[tuple[str, int, DatasetSplit], float | None] = field(default_factory=dict)

    @property
    def specs(self) -> int:
        return len({(effect.spec_id, effect.spec_version) for effect in self.effects})

    @property
    def splits(self) -> int:
        return len({effect.split for effect in self.effects})

    @property
    def positive_lower_bounds(self) -> int:
        return sum(
            1 for effect in self.effects if effect.ci_low is not None and effect.ci_low > 0.0
        )

    @property
    def stable_specs(self) -> int:
        """Dev-split specs whose RD sign holds in ≥2 of 3 seasons."""

        return sum(
            1
            for effect in self.effects
            if effect.split is DatasetSplit.DEV
            and effect.stability is not None
            and effect.stability.stable is True
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "feature_version": self.feature_version,
            "resamples": self.resamples,
            "seed": self.seed,
            "specs": self.specs,
            "splits": self.splits,
            "positive_lower_bounds": self.positive_lower_bounds,
            "stable_specs": self.stable_specs,
            "effects": [
                {
                    "spec_id": effect.spec_id,
                    "spec_version": effect.spec_version,
                    "split": effect.split.value,
                    "n": effect.n,
                    "positives": effect.positives,
                    "upsets": effect.upsets,
                    "risk_diff": effect.risk_diff,
                    "ci_low": effect.ci_low,
                    "ci_high": effect.ci_high,
                    "odds_ratio": effect.odds_ratio,
                    "odds_ratio_raw": effect.odds_ratio_raw,
                    "odds_ratio_adjusted": effect.odds_ratio_adjusted,
                    "adjusted_ci_low": effect.adjusted_ci_low,
                    "adjusted_ci_high": effect.adjusted_ci_high,
                    "lr_statistic": effect.lr_statistic,
                    "p_value": effect.p_value,
                    "p_value_lr": effect.p_value_lr,
                    "p_value_raw": effect.p_value_raw,
                    "q_value": self.q_values.get(
                        (effect.spec_id, effect.spec_version, effect.split)
                    ),
                    "stability": effect.stability.as_dict() if effect.stability else None,
                    "method": effect.method,
                    "diagnostics": effect.diagnostics,
                }
                for effect in self.effects
            ],
        }

    def to_markdown(self) -> str:
        lines = [
            f"# P6 stats report — {self.generated_at.strftime('%Y-%m-%d %H:%M UTC')}",
            "",
            f"- feature version: `{self.feature_version}`",
            f"- specs: {self.specs} · splits: {self.splits} · results: {len(self.effects)}",
            f"- RD CI: {int(round(100 * DEFAULT_CONFIDENCE))}% basic bootstrap, "
            f"{self.resamples} resamples, season-clustered (game-level for "
            f"single-season splits), seed `{self.seed}`",
            "- exposure: `holds` = precondition TRUE; outcome: game upset",
            "- positive lower bounds: " f"{self.positive_lower_bounds} / {len(self.effects)}",
            f"- dev sign-stable specs (≥{STABILITY_REQUIRED_SEASONS} of 3 seasons): "
            f"{self.stable_specs} / {self.specs}",
            "- q-values: Benjamini–Hochberg step-up across specs within each split "
            "(§8.2); stored on every `stat_results` row.",
            "",
            "## Results",
            "",
            "| spec | v | split | n | holds | upsets | RD | 95% CI | raw OR | adj OR (95% CI) | q | stability | LR p |",
            "| --- | ---: | --- | ---: | ---: | ---: | ---: | --- | ---: | --- | ---: | --- | ---: |",
        ]
        for effect in self.effects:
            stability = effect.stability.summary if effect.stability is not None else "—"
            q_value = self.q_values.get((effect.spec_id, effect.spec_version, effect.split))
            lines.append(
                f"| `{effect.spec_id}` | {effect.spec_version} | {effect.split.value} | "
                f"{effect.n} | {effect.positives} | {effect.upsets} | "
                f"{_fmt(effect.risk_diff)} | {_interval(effect.ci_low, effect.ci_high)} | "
                f"{_fmt(effect.odds_ratio_raw)} | "
                f"{_fmt(effect.odds_ratio_adjusted)} "
                f"{_interval(effect.adjusted_ci_low, effect.adjusted_ci_high)} | "
                f"{_fmt(q_value)} | {stability} | {_fmt(effect.p_value_lr, digits=4)} |"
            )
        if not self.effects:
            lines.append("| — | — | — | 0 | 0 | 0 | — | — | — | — | — | — | — |")
        return "\n".join(lines).rstrip() + "\n"


def _fmt(value: float | None, *, digits: int = 3) -> str:
    if value is None or not np.isfinite(value):
        return "—"
    return f"{value:.{digits}f}"


def _interval(low: float | None, high: float | None, *, digits: int = 3) -> str:
    if low is None or high is None or not (np.isfinite(low) and np.isfinite(high)):
        return "—"
    return f"[{low:.{digits}f}, {high:.{digits}f}]"


def write_stats_report(
    result: StatsRunResult,
    directory: str | Path = "reports",
    *,
    prefix: str = "stats",
) -> tuple[Path, Path]:
    """Write the markdown and JSON evidence files and return their paths."""

    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    stamp = result.generated_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    markdown = target / f"{prefix}_{stamp}.md"
    payload = target / f"{prefix}_{stamp}.json"
    markdown.write_text(result.to_markdown(), encoding="utf-8")
    payload.write_text(
        json.dumps(result.as_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return markdown, payload


__all__ = [
    "DEFAULT_CONFIDENCE",
    "DEFAULT_RESAMPLES",
    "DEFAULT_SEED",
    "MIN_ADJUSTED",
    "MIN_EVALUABLE",
    "MIN_POSITIVES",
    "STABILITY_REQUIRED_SEASONS",
    "BootstrapResult",
    "Contingency",
    "LogisticFit",
    "Observation",
    "SeasonEffect",
    "SpecEffect",
    "StabilityResult",
    "StatsRunResult",
    "analyse_spec",
    "benjamini_hochberg",
    "cluster_bootstrap_risk_difference",
    "dev_season_stability",
    "fit_logistic",
    "write_stats_report",
]
