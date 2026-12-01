"""P6.5: stratified audit sampling and report contents."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cfb_upset.contracts import Adjudication
from cfb_upset.domain.audit import (
    AuditCaseRef,
    AuditReport,
    metrics_by_spec,
    stratified_sample,
    write_audit_report,
)
from cfb_upset.domain.calibration import AuditCase

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def _pool() -> list[AuditCaseRef]:
    pool: list[AuditCaseRef] = []
    for spec_index, spec_id in enumerate(("spec-a", "spec-b", "spec-c")):
        for game in range(10):
            pool.append(
                AuditCaseRef(
                    spec_id=spec_id,
                    spec_version=1,
                    game_id=f"g-{spec_index}-{game}",
                    label=game % 2 == 0,
                )
            )
    return pool


def test_stratified_sample_is_deterministic_for_a_seed() -> None:
    first = stratified_sample(_pool(), n=12, seed=42)
    second = stratified_sample(_pool(), n=12, seed=42)

    assert first == second
    assert len(first) == 12


def test_stratified_sample_covers_both_labels_per_spec() -> None:
    sample = stratified_sample(_pool(), n=12, seed=42)

    strata = {(ref.spec_id, ref.label) for ref in sample}
    for spec_id in ("spec-a", "spec-b", "spec-c"):
        assert (spec_id, True) in strata
        assert (spec_id, False) in strata


def test_stratified_sample_never_exceeds_the_pool() -> None:
    pool = _pool()
    sample = stratified_sample(pool, n=len(pool) + 100, seed=1)

    assert len(sample) == len(pool)
    assert {(ref.spec_id, ref.game_id) for ref in sample} == {
        (ref.spec_id, ref.game_id) for ref in pool
    }


def test_stratified_sample_handles_empty_and_zero() -> None:
    assert stratified_sample([], n=50) == []
    assert stratified_sample(_pool(), n=0) == []


def test_write_audit_report_states_unknown_and_precision(tmp_path: Path) -> None:
    sample = [
        AuditCaseRef(spec_id="spec-a", spec_version=1, game_id="g1", label=True),
        AuditCaseRef(spec_id="spec-a", spec_version=1, game_id="g2", label=False),
        AuditCaseRef(spec_id="spec-a", spec_version=1, game_id="g3", label=True),
    ]
    cases = [
        AuditCase(label=True, adjudication=Adjudication.HOLD, planted_positive=True),
        AuditCase(label=False, adjudication=Adjudication.HOLD),
        AuditCase(label=True, adjudication=Adjudication.UNKNOWN, planted_positive=True),
    ]
    report = AuditReport(
        generated_at=NOW,
        seed=123,
        requested=50,
        sample=sample,
        cases=cases,
        metrics_by_spec=metrics_by_spec(sample, cases),
    )

    markdown, path = write_audit_report(report, tmp_path)

    assert path.exists()
    assert "UNKNOWN adjudications: **1**" in markdown
    assert "overall precision: **0.500**" in markdown
    payload = json.loads((tmp_path / path.name.replace(".md", ".json")).read_text())
    assert payload["sample_size"] == 3
    assert payload["requested"] == 50
    assert payload["unknown"] == 1
    assert payload["overall"]["precision"] == 0.5
    assert payload["per_spec"]["spec-a@1"]["precision"] == 0.5


def test_metrics_by_spec_requires_one_case_per_sample() -> None:
    sample = [AuditCaseRef(spec_id="s", spec_version=1, game_id="g", label=True)]
    with pytest.raises(ValueError, match="exactly one adjudication"):
        metrics_by_spec(sample, [])
