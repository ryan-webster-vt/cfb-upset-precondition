"""P4 catalog: the canonical candidate list is complete and operational enough."""

from __future__ import annotations

from pathlib import Path

import pytest

from cfb_upset.research.catalog import CandidateCatalog

CATALOG = Path(__file__).resolve().parents[2] / "configs" / "preconditions" / "candidates.yaml"


def test_catalog_has_at_least_twelve_operational_candidates() -> None:
    catalog = CandidateCatalog.from_yaml(CATALOG)
    operational = [candidate for candidate in catalog.candidates if candidate.proposed_rule]
    assert len(catalog.candidates) == 20
    assert len(operational) >= 12
    assert len({candidate.key for candidate in catalog.candidates}) == 20


def test_every_candidate_has_a_research_brief() -> None:
    catalog = CandidateCatalog.from_yaml(CATALOG)
    for candidate in catalog.candidates:
        brief = candidate.brief()
        assert brief.candidate_key == candidate.key
        assert brief.query
        assert brief.definition


def test_non_operational_candidates_carry_an_auditable_reason() -> None:
    catalog = CandidateCatalog.from_yaml(CATALOG)
    for candidate in catalog.candidates:
        if candidate.proposed_rule is None:
            assert candidate.rejection_hint


def test_catalog_selection_filters_and_fails_closed() -> None:
    catalog = CandidateCatalog.from_yaml(CATALOG)
    first = catalog.candidates[0]
    assert catalog.select([first.key]) == [first]
    with pytest.raises(KeyError, match="unknown candidate"):
        catalog.select(["does_not_exist"])
