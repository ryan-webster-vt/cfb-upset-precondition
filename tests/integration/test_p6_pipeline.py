"""P6 acceptance: a planted +12 pp effect is promoted, a null spec is not.

This is the synthetic end-to-end check from the P6 acceptance criteria: the
same ``analyse_spec`` → BH → ``promote_spec`` path used by the validate stage,
with a strong planted effect and a deliberately null one.
"""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from cfb_upset.contracts import (
    Citation,
    DatasetSplit,
    PreconditionSpec,
    PreconditionStatus,
    RuleOp,
    RuleSpec,
)
from cfb_upset.domain.promotion import promote_spec
from cfb_upset.domain.splits import DEV_SEASONS, TEST_SEASONS, VAL_SEASONS
from cfb_upset.domain.stats import Observation, analyse_spec, benjamini_hochberg

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
SPLITS = (
    (DatasetSplit.DEV, DEV_SEASONS),
    (DatasetSplit.VALIDATION, VAL_SEASONS),
    (DatasetSplit.TEST, TEST_SEASONS),
)


def _observations(
    *,
    spec_id: str,
    seasons: tuple[int, ...],
    effect: float,
    per_season: int = 240,
    seed: int = 99,
) -> list[Observation]:
    rng = np.random.default_rng(seed)
    rows: list[Observation] = []
    for season in seasons:
        for index in range(per_season):
            holds = index % 2 == 0
            market_prob = float(np.clip(rng.normal(0.5, 0.15), 0.05, 0.95))
            strength_diff = float(rng.normal(0.0, 10.0))
            base = 0.28 + (0.5 - market_prob) * 0.20 + (effect if holds else 0.0)
            upset = bool(rng.random() < base)
            rows.append(
                Observation(
                    game_id=f"{spec_id}-{season}-{index}",
                    season=season,
                    holds=holds,
                    upset=upset,
                    market_prob=market_prob,
                    strength_diff=strength_diff,
                )
            )
    return rows


def _spec(spec_id: str) -> PreconditionSpec:
    return PreconditionSpec(
        spec_id=spec_id,
        version=1,
        candidate_key=spec_id,
        title=f"Synthetic {spec_id}",
        rationale="Synthetic planted/null effect for the P6 acceptance test.",
        rule=RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5),
        required_fields=["rest_days_away"],
        citations=[Citation(title="Synthetic source", url="https://example.com/source")],
    )


def test_planted_effect_is_promoted_and_null_is_not() -> None:
    planted, null = "spec-planted", "spec-null"

    effects = {}
    for index, (spec_id, effect) in enumerate(((planted, 0.12), (null, 0.0))):
        for split, seasons in SPLITS:
            observations = _observations(
                spec_id=spec_id,
                seasons=seasons,
                effect=effect,
                seed=20260101 + index * 10 + list(DatasetSplit).index(split),
            )
            effects[(spec_id, split)] = analyse_spec(
                observations,
                spec_id=spec_id,
                spec_version=1,
                split=split,
                resamples=300,
                seed=20260101,
            )

    # BH across the two specs, per split, exactly as the validate stage does.
    q_values = {}
    for split, _ in SPLITS:
        keys = [(planted, split), (null, split)]
        adjusted = benjamini_hochberg([effects[key].p_value for key in keys])
        for key, q in zip(keys, adjusted, strict=True):
            q_values[key] = q

    stats = {
        key: effect.to_stat_result(computed_at=NOW, q_value=q_values[key])
        for key, effect in effects.items()
    }

    planted_decision = promote_spec(
        spec=_spec(planted),
        dev=stats[(planted, DatasetSplit.DEV)],
        validation=stats[(planted, DatasetSplit.VALIDATION)],
        test=stats[(planted, DatasetSplit.TEST)],
        precision=0.90,
    )
    null_decision = promote_spec(
        spec=_spec(null),
        dev=stats[(null, DatasetSplit.DEV)],
        validation=stats[(null, DatasetSplit.VALIDATION)],
        test=stats[(null, DatasetSplit.TEST)],
        precision=0.90,
    )

    assert planted_decision.status is PreconditionStatus.VALIDATED, planted_decision.reasons
    assert null_decision.status is PreconditionStatus.REJECTED, null_decision.reasons
    assert stats[(planted, DatasetSplit.DEV)].q_value is not None
    assert stats[(planted, DatasetSplit.DEV)].q_value < 0.10
