"""P6.4 promotion engine: §8.2 truth table and append-only history."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from cfb_upset.contracts import (
    Citation,
    DatasetSplit,
    PreconditionSpec,
    PreconditionStatus,
    RuleOp,
    RuleSpec,
    StatResult,
)
from cfb_upset.domain.promotion import promote_spec
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def make_spec(*, citations: bool = True) -> PreconditionSpec:
    return PreconditionSpec(
        spec_id="spec-promo",
        version=1,
        candidate_key="rest",
        title="Short rest",
        rationale="Away teams on short rest upset more often.",
        rule=RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5),
        required_fields=["rest_days_away"],
        citations=([Citation(title="Source", url="https://example.com/rest")] if citations else []),
    )


def make_stat(
    split: DatasetSplit,
    *,
    n: int = 500,
    positives: int = 200,
    risk_diff: float = 0.08,
    ci_low: float = 0.02,
    ci_high: float = 0.15,
    adjusted_or: float | None = 1.6,
    q_value: float | None = 0.03,
    stable: bool | None = True,
) -> StatResult:
    return StatResult(
        stat_id=f"stat-{split.value}",
        spec_id="spec-promo",
        spec_version=1,
        split=split,
        n=n,
        positives=positives,
        risk_diff=risk_diff,
        ci_low=ci_low,
        ci_high=ci_high,
        odds_ratio=adjusted_or,
        p_value=0.01,
        q_value=q_value,
        method="test",
        diagnostics={
            "odds_ratio_adjusted": adjusted_or,
            "stability": {"stable": stable, "summary": "2/3 +"},
        },
        computed_at=NOW,
    )


def _decision(**overrides):
    dev = overrides.pop(
        "dev",
        make_stat(DatasetSplit.DEV),
    )
    validation = overrides.pop(
        "validation",
        make_stat(DatasetSplit.VALIDATION, risk_diff=0.04),
    )
    test = overrides.pop("test", make_stat(DatasetSplit.TEST, risk_diff=0.01))
    spec = overrides.pop("spec", make_spec())
    precision = overrides.pop("precision", 0.90)
    assert not overrides, overrides
    return promote_spec(
        spec=spec,
        dev=dev,
        validation=validation,
        test=test,
        precision=precision,
    )


def test_promotes_when_every_acceptance_clause_holds() -> None:
    decision = _decision()

    assert decision.status is PreconditionStatus.VALIDATED
    assert decision.acceptance["checks"]["support"] is True
    assert decision.acceptance["checks"]["audit_precision"] is True
    assert decision.effect["dev"]["risk_diff"] == 0.08


def test_effect_without_audit_is_provisional() -> None:
    decision = _decision(precision=None)

    assert decision.status is PreconditionStatus.PROVISIONAL
    assert "label audit precision" in decision.reasons[0]


def test_effect_without_stability_is_provisional() -> None:
    decision = _decision(dev=make_stat(DatasetSplit.DEV, stable=False))

    assert decision.status is PreconditionStatus.PROVISIONAL
    assert "dev sign stability" in decision.reasons[0]


def test_effect_without_max_q_is_rejected() -> None:
    decision = _decision(dev=make_stat(DatasetSplit.DEV, q_value=0.5))

    assert decision.status is PreconditionStatus.REJECTED
    assert "q_value" in decision.reasons[0]


def test_small_risk_difference_is_rejected() -> None:
    decision = _decision(dev=make_stat(DatasetSplit.DEV, risk_diff=0.01))

    assert decision.status is PreconditionStatus.REJECTED
    assert "risk_diff" in decision.reasons[0]


def test_low_audit_precision_blocks_validation() -> None:
    decision = _decision(precision=0.70)

    assert decision.status is PreconditionStatus.REJECTED
    assert "precision" in decision.reasons[0]


def test_all_unknown_audit_is_rejected_not_provisional() -> None:
    decision = promote_spec(
        spec=make_spec(),
        dev=make_stat(DatasetSplit.DEV),
        validation=make_stat(DatasetSplit.VALIDATION, risk_diff=0.04),
        test=make_stat(DatasetSplit.TEST, risk_diff=0.01),
        precision=None,
        audit_all_unknown=True,
    )

    assert decision.status is PreconditionStatus.REJECTED
    assert "only UNKNOWN" in decision.reasons[0]
    assert decision.acceptance["observed"]["audit_all_unknown"] is True


def test_missing_dev_stat_is_rejected() -> None:
    decision = promote_spec(
        spec=make_spec(),
        dev=None,
        validation=make_stat(DatasetSplit.VALIDATION),
        test=make_stat(DatasetSplit.TEST),
    )

    assert decision.status is PreconditionStatus.REJECTED
    assert "no dev-split" in decision.reasons[0]


def test_validated_requires_a_citation() -> None:
    # With all checks true but no citation, validation must not be claimed.
    decision = _decision(spec=make_spec(citations=False))

    assert decision.status is PreconditionStatus.PROVISIONAL
    assert "citation" in decision.reasons[0]


def test_promotion_history_is_append_only(tmp_path: Path) -> None:
    database = Database(tmp_path / "cfb.db")
    database.initialize()
    repositories = Repositories(database)
    spec = make_spec()
    repositories.specs.save(spec)

    decision = _decision()
    validated = decision.to_validated_precondition(valid_from=NOW)
    repositories.stats.save_validated(validated)
    repositories.stats.save_promotion_history("run-1", validated, computed_at=NOW)
    repositories.stats.save_promotion_history("run-2", validated, computed_at=NOW)

    current = repositories.stats.get_validated(spec.spec_id)
    assert current is not None and current.status is PreconditionStatus.VALIDATED
    assert len(repositories.stats.list_promotion_history("run-1")) == 1
    assert len(repositories.stats.list_promotion_history("run-2")) == 1
    assert len(repositories.stats.list_promotion_history()) == 2
