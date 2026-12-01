"""P5 rule invariants: the materialised field set and the full operator matrix.

The labeler only ever labels ``features_v1`` fields, so this file pins that
boundary and exercises every operator the labeler can inherit from a spec.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime

import pytest

from cfb_upset.contracts import MissingPolicy, RuleOp, RuleSpec, ScreenState
from cfb_upset.domain.rules import (
    FEATURE_V1_FIELDS,
    FIELD_REGISTRY,
    evaluate_rule,
    feature_fields,
)
from cfb_upset.errors import ContractError
from cfb_upset.research.catalog import DEFAULT_CATALOG_PATH, CandidateCatalog

KNOWN_AT = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)

# Names kept only for the offline P0 walking skeleton. They are registered (so
# the demo app still evaluates) but are deliberately not part of features_v1.
LEGACY_DEMO_FIELDS = frozenset(
    {
        "away_last3_win_pct",
        "favorite_spread",
        "home_last3_win_pct",
        "is_conference_game",
        "is_night_game",
        "is_neutral_site",
        "lookahead_next_rank",
        "rank_diff",
        "temperature_c",
        "timezone_delta_away",
        "wind_kph",
    }
)


def make_rule(
    field: str,
    op: RuleOp,
    *,
    value: object = None,
    value2: object = None,
    missing_policy: MissingPolicy = MissingPolicy.UNKNOWN,
    units: str | None = None,
) -> RuleSpec:
    return RuleSpec(
        field=field,
        op=op,
        value=value,
        value2=value2,
        missing_policy=missing_policy,
        units=units,
    )


# --- field-set boundary ----------------------------------------------------


def test_feature_v1_fields_are_all_registered() -> None:
    assert FEATURE_V1_FIELDS
    assert FEATURE_V1_FIELDS <= FIELD_REGISTRY.keys()
    assert feature_fields("features_v1") == FEATURE_V1_FIELDS


def test_feature_fields_rejects_unknown_version() -> None:
    with pytest.raises(ContractError, match="no field registry"):
        feature_fields("features_v2")


def test_legacy_demo_fields_stay_registered_but_are_not_materialised() -> None:
    # The walking skeleton still names these, so registration must not regress.
    assert LEGACY_DEMO_FIELDS <= FIELD_REGISTRY.keys()
    # ...but a historical label may never reference them.
    assert FEATURE_V1_FIELDS.isdisjoint(LEGACY_DEMO_FIELDS)


def test_catalog_candidates_only_use_materialised_fields_or_predeclare_rejection() -> None:
    catalog = CandidateCatalog.from_yaml(DEFAULT_CATALOG_PATH)
    for candidate in catalog.candidates:
        if candidate.proposed_rule is None:
            assert candidate.rejection_hint
            continue
        referenced = {candidate.proposed_rule.field, *candidate.required_fields}
        outside = referenced - FEATURE_V1_FIELDS
        assert not outside or candidate.rejection_hint, (
            f"{candidate.key} references unmaterialised fields {sorted(outside)} "
            "without a rejection_hint"
        )


# --- every operator --------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "op", "value", "value2", "observed", "expected"),
    [
        ("rest_days_away", RuleOp.GT, 3, None, 4, ScreenState.TRUE),
        ("rest_days_away", RuleOp.GE, 3, None, 2, ScreenState.FALSE),
        ("rest_days_away", RuleOp.LT, 3, None, 2, ScreenState.TRUE),
        ("rest_days_away", RuleOp.LE, 3, None, 4, ScreenState.FALSE),
        ("rest_days_away", RuleOp.EQ, 4, None, 4, ScreenState.TRUE),
        ("rest_days_away", RuleOp.NE, 4, None, 5, ScreenState.TRUE),
        ("rest_days_away", RuleOp.IN, [3, 4, 5], None, 4, ScreenState.TRUE),
        ("rest_days_away", RuleOp.NOT_IN, [3, 4, 5], None, 7, ScreenState.TRUE),
        ("rest_days_away", RuleOp.BETWEEN, 4, 6, 5, ScreenState.TRUE),
        ("post_bye_home", RuleOp.IS_TRUE, None, None, True, ScreenState.TRUE),
        ("post_bye_home", RuleOp.IS_FALSE, None, None, False, ScreenState.TRUE),
    ],
)
def test_every_rule_operator_is_supported(
    field: str,
    op: RuleOp,
    value: object,
    value2: object,
    observed: object,
    expected: ScreenState,
) -> None:
    evidence = evaluate_rule(
        make_rule(field, op, value=value, value2=value2),
        {field: observed},
        known_at=KNOWN_AT,
    )
    assert evidence.state is expected
    assert evidence.known_at == KNOWN_AT


# --- missing and malformed observations ------------------------------------


def test_missing_policy_unknown_is_unknown() -> None:
    evidence = evaluate_rule(make_rule("rest_days_away", RuleOp.LE, value=5), {})
    assert evidence.state is ScreenState.UNKNOWN
    assert evidence.note == "missing value"


def test_missing_policy_false_is_false() -> None:
    evidence = evaluate_rule(
        make_rule(
            "rest_days_away",
            RuleOp.LE,
            value=5,
            missing_policy=MissingPolicy.FALSE,
        ),
        {},
    )
    assert evidence.state is ScreenState.FALSE
    assert evidence.note == "missing value"


@pytest.mark.parametrize("raw", [None, math.nan])
def test_none_and_nan_are_missing(raw: object) -> None:
    evidence = evaluate_rule(
        make_rule("rest_days_away", RuleOp.LE, value=5),
        {"rest_days_away": raw},
        known_at=KNOWN_AT,
    )
    assert evidence.state is ScreenState.UNKNOWN
    assert evidence.note == "missing value"
    assert evidence.known_at == KNOWN_AT


def test_numeric_string_is_coerced() -> None:
    evidence = evaluate_rule(
        make_rule("rest_days_away", RuleOp.LE, value=7),
        {"rest_days_away": "7"},
        known_at=KNOWN_AT,
    )
    assert evidence.state is ScreenState.TRUE
    assert evidence.observed == 7


def test_malformed_threshold_raises() -> None:
    with pytest.raises(ContractError, match="must be numeric"):
        evaluate_rule(
            make_rule("rest_days_away", RuleOp.GT, value="high"),
            {"rest_days_away": 4},
        )


def test_unknown_referenced_field_raises() -> None:
    with pytest.raises(ContractError, match="unknown rule field"):
        evaluate_rule(
            make_rule("not_a_field", RuleOp.GT, value=1),
            {"not_a_field": 2},
        )


# --- evidence metadata -----------------------------------------------------


def test_units_fall_back_to_registry_and_honour_overrides() -> None:
    fallback = evaluate_rule(
        make_rule("rest_days_away", RuleOp.LE, value=5),
        {"rest_days_away": 4},
    )
    overridden = evaluate_rule(
        make_rule("rest_days_away", RuleOp.LE, value=5, units="custom-days"),
        {"rest_days_away": 4},
    )
    assert fallback.units == "days"
    assert overridden.units == "custom-days"


def test_known_at_propagates_to_missing_evidence() -> None:
    evidence = evaluate_rule(
        make_rule("rest_days_away", RuleOp.LE, value=5),
        {},
        known_at=KNOWN_AT,
    )
    assert evidence.known_at == KNOWN_AT
