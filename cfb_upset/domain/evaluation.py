"""Predictive-evaluation metrics for P8.5 and ranking diagnostics for P8.6.

Everything here is pure: arrays in, numbers out. The backtest and repeatability
pipelines own I/O; this module owns the maths, which is unit-tested against
scikit-learn/scipy references.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

_EPS = 1e-12


def brier(probabilities: Sequence[float], outcomes: Sequence[int]) -> float | None:
    p, y = _arrays(probabilities, outcomes)
    if p.size == 0:
        return None
    return float(np.mean((p - y) ** 2))


def log_loss(probabilities: Sequence[float], outcomes: Sequence[int]) -> float | None:
    p, y = _arrays(probabilities, outcomes)
    if p.size == 0:
        return None
    clipped = np.clip(p, _EPS, 1.0 - _EPS)
    return float(-np.mean(y * np.log(clipped) + (1.0 - y) * np.log(1.0 - clipped)))


@dataclass(frozen=True)
class ReliabilityBin:
    lower: float
    upper: float
    count: int
    mean_probability: float | None
    observed_rate: float | None


def reliability(
    probabilities: Sequence[float], outcomes: Sequence[int], *, bins: int = 10
) -> list[ReliabilityBin]:
    p, y = _arrays(probabilities, outcomes)
    edges = np.linspace(0.0, 1.0, bins + 1)
    result: list[ReliabilityBin] = []
    for index in range(bins):
        lower, upper = float(edges[index]), float(edges[index + 1])
        if index == bins - 1:
            mask = (p >= lower) & (p <= upper)
        else:
            mask = (p >= lower) & (p < upper)
        count = int(mask.sum())
        result.append(
            ReliabilityBin(
                lower=lower,
                upper=upper,
                count=count,
                mean_probability=float(p[mask].mean()) if count else None,
                observed_rate=float(y[mask].mean()) if count else None,
            )
        )
    return result


def expected_calibration_error(
    probabilities: Sequence[float], outcomes: Sequence[int], *, bins: int = 10
) -> float | None:
    p, _ = _arrays(probabilities, outcomes)
    if p.size == 0:
        return None
    total = 0.0
    for item in reliability(probabilities, outcomes, bins=bins):
        if item.count and item.mean_probability is not None and item.observed_rate is not None:
            total += (item.count / p.size) * abs(item.observed_rate - item.mean_probability)
    return float(total)


def auc(probabilities: Sequence[float], outcomes: Sequence[int]) -> float | None:
    """Rank-based AUC (Mann-Whitney U), tie-aware."""

    p, y = _arrays(probabilities, outcomes)
    positives = int(y.sum())
    negatives = int(y.size - positives)
    if positives == 0 or negatives == 0:
        return None
    ranks = _average_ranks(p)
    rank_sum = float(ranks[y == 1].sum())
    return (rank_sum - positives * (positives + 1) / 2.0) / (positives * negatives)


def precision_at_k(probabilities: Sequence[float], outcomes: Sequence[int], k: int) -> float | None:
    p, y = _arrays(probabilities, outcomes)
    if p.size == 0 or k <= 0:
        return None
    order = np.argsort(-p, kind="mergesort")[: min(k, p.size)]
    return float(y[order].mean())


def brier_skill_score(system: float | None, baseline: float | None) -> float | None:
    if system is None or baseline is None or baseline <= 0:
        return None
    return float(1.0 - system / baseline)


def paired_bootstrap_difference(
    system: Sequence[float],
    baseline: Sequence[float],
    outcomes: Sequence[int],
    *,
    metric: str = "brier",
    resamples: int = 2000,
    seed: int = 0,
) -> tuple[float, float, float] | None:
    """95% CI for ``metric(system) - metric(baseline)`` over game resamples."""

    p_sys, y = _arrays(system, outcomes)
    p_base, _ = _arrays(baseline, outcomes)
    if p_sys.size == 0 or p_sys.shape != p_base.shape:
        return None
    function = brier if metric == "brier" else log_loss
    rng = np.random.default_rng(seed)
    differences = np.empty(resamples, dtype=float)
    for index in range(resamples):
        sample = rng.integers(0, p_sys.size, size=p_sys.size)
        system_value = function(p_sys[sample], y[sample]) or 0.0
        baseline_value = function(p_base[sample], y[sample]) or 0.0
        differences[index] = system_value - baseline_value
    point = (function(p_sys, y) or 0.0) - (function(p_base, y) or 0.0)
    low, high = np.percentile(differences, [2.5, 97.5])
    return float(low), float(high), float(point)


@dataclass(frozen=True)
class RankingAgreement:
    jaccard: float
    kendall_tau: float | None
    spearman_rho: float | None
    max_spread: float | None
    flips: int


def jaccard(left: Sequence[str], right: Sequence[str]) -> float:
    a, b = set(left), set(right)
    if not a and not b:
        return 1.0
    return len(a & b) / len(a | b)


def kendall_tau(left: Sequence[float], right: Sequence[float]) -> float | None:
    """Kendall tau-b over paired values (ties handled)."""

    x, y = _arrays(left, right)
    if x.size != y.size or x.size < 2:
        return None
    concordant = discordant = tie_x = tie_y = 0
    for i in range(x.size):
        for j in range(i + 1, x.size):
            dx = np.sign(x[i] - x[j])
            dy = np.sign(y[i] - y[j])
            if dx == 0 and dy == 0:
                continue
            if dx == 0:
                tie_x += 1
            elif dy == 0:
                tie_y += 1
            elif dx == dy:
                concordant += 1
            else:
                discordant += 1
    denominator = np.sqrt((concordant + discordant + tie_x) * (concordant + discordant + tie_y))
    if denominator == 0:
        return None
    return float((concordant - discordant) / denominator)


def spearman_rho(left: Sequence[float], right: Sequence[float]) -> float | None:
    x, y = _arrays(left, right)
    if x.size != y.size or x.size < 2:
        return None
    rx = _average_ranks(x)
    ry = _average_ranks(y)
    if rx.std() == 0 or ry.std() == 0:
        return None
    return float(np.corrcoef(rx, ry)[0, 1])


def rank_agreement(
    runs: Sequence[Sequence[tuple[str, float]]],
) -> RankingAgreement:
    """Agreement across repeated ranked runs of ``(game_id, probability)``."""

    if not runs:
        return RankingAgreement(1.0, None, None, None, 0)
    reference = runs[0]
    ref_ids = [game_id for game_id, _ in reference]
    ref_by_id = dict(reference)
    jaccards: list[float] = []
    taus: list[float] = []
    rhos: list[float] = []
    spreads: list[float] = []
    flips = 0
    for run in runs[1:]:
        ids = [game_id for game_id, _ in run]
        jaccards.append(jaccard(ref_ids, ids))
        common = [game_id for game_id in ref_ids if game_id in set(ids)]
        if common:
            run_by_id = dict(run)
            a = [ref_by_id[game_id] for game_id in common]
            b = [run_by_id[game_id] for game_id in common]
            tau = kendall_tau(a, b)
            rho = spearman_rho(a, b)
            if tau is not None:
                taus.append(tau)
            if rho is not None:
                rhos.append(rho)
            spreads.extend(abs(x - y) for x, y in zip(a, b, strict=True))
        ref_order = [game_id for game_id in ref_ids if game_id in set(ids)]
        run_order = [game_id for game_id in ids if game_id in set(ref_ids)]
        flips += sum(1 for a, b in zip(ref_order, run_order, strict=True) if a != b)
    return RankingAgreement(
        jaccard=float(np.mean(jaccards)) if jaccards else 1.0,
        kendall_tau=float(np.mean(taus)) if taus else None,
        spearman_rho=float(np.mean(rhos)) if rhos else None,
        max_spread=float(np.max(spreads)) if spreads else 0.0,
        flips=flips,
    )


def _arrays(left: Sequence[float], right: Sequence[float]) -> tuple[np.ndarray, np.ndarray]:
    x = np.asarray(list(left), dtype=float)
    y = np.asarray(list(right), dtype=float)
    if x.shape != y.shape:
        raise ValueError("paired metric inputs must have the same length")
    if not np.all(np.isfinite(x)) or not np.all(np.isfinite(y)):
        raise ValueError("metric inputs must be finite")
    return x, y


def _average_ranks(values: np.ndarray) -> np.ndarray:
    order = np.argsort(values, kind="mergesort")
    ranks = np.empty(values.size, dtype=float)
    sorted_values = values[order]
    index = 0
    while index < values.size:
        end = index + 1
        while end < values.size and sorted_values[end] == sorted_values[index]:
            end += 1
        rank = (index + 1 + end) / 2.0
        ranks[order[index:end]] = rank
        index = end
    return ranks


__all__ = [
    "RankingAgreement",
    "ReliabilityBin",
    "auc",
    "brier",
    "brier_skill_score",
    "expected_calibration_error",
    "jaccard",
    "kendall_tau",
    "log_loss",
    "paired_bootstrap_difference",
    "precision_at_k",
    "rank_agreement",
    "reliability",
    "spearman_rho",
]
