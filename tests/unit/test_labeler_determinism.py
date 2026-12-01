"""P5 labeler: state mapping, determinism, leakage, and screen agreement."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cfb_upset.contracts import (
    GameStatus,
    HistoricalGameRecord,
    PreconditionSpec,
    RuleOp,
    RuleSpec,
    SlateGame,
    TeamInfo,
)
from cfb_upset.domain.labeler import (
    LABELER_VERSION,
    label_content_hash,
    label_game,
    run_labeler,
)
from cfb_upset.domain.screen import screen_game
from cfb_upset.errors import ContractError, LeakageError
from cfb_upset.ids import FrozenClock
from cfb_upset.pipelines.build_preconditions import main
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories, StoredFeature

BASE = datetime(2021, 9, 4, 16, 0, tzinfo=UTC)


def make_spec(
    spec_id: str,
    *,
    field: str = "rest_days_away",
    op: RuleOp = RuleOp.LE,
    value: object = 5,
    version: int = 1,
) -> PreconditionSpec:
    return PreconditionSpec(
        spec_id=spec_id,
        version=version,
        candidate_key="rest",
        title=f"Spec {spec_id}",
        rationale="Deterministic test spec.",
        rule=RuleSpec(field=field, op=op, value=value),
        required_fields=[field],
    )


def make_game(game_id: str, kickoff: datetime = BASE, *, season: int = 2021):
    return HistoricalGameRecord(
        game_id=game_id,
        season=season,
        week=1,
        kickoff_utc=kickoff,
        home=TeamInfo(team_id=f"{game_id}-home", school="Home"),
        away=TeamInfo(team_id=f"{game_id}-away", school="Away"),
        status=GameStatus.FINAL,
        home_score=28,
        away_score=7,
        winner_team_id=f"{game_id}-home",
        fetched_at=kickoff + timedelta(hours=4),
    )


def feature(
    game_id: str,
    name: str,
    value: float | bool | None,
    *,
    known_at: datetime,
    version: str = "features_v1",
) -> StoredFeature:
    return StoredFeature(
        game_id=game_id,
        feature_name=name,
        value=value,
        known_at_utc=known_at,
        feature_version=version,
    )


def make_repos(tmp_path: Path) -> Repositories:
    database = Database(tmp_path / "cfb.db")
    database.initialize()
    return Repositories(database)


def activate(repositories: Repositories, spec: PreconditionSpec) -> None:
    repositories.specs.save(spec)
    repositories.specs.activate(spec.spec_id, spec.version)


def slate_game(game: HistoricalGameRecord) -> SlateGame:
    return SlateGame(
        game_id=game.game_id,
        slate_date=game.kickoff_utc.date(),
        kickoff_utc=game.kickoff_utc,
        home=game.home,
        away=game.away,
    )


# --- label mapping ---------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected_label", "evaluable"),
    [
        (4, 1, True),
        (9, 0, True),
        (None, None, False),
    ],
)
def test_label_game_maps_state_to_label(
    value: float | None,
    expected_label: int | None,
    evaluable: bool,
) -> None:
    game = make_game("g1")
    spec = make_spec("spec-rest")
    features = (
        {}
        if value is None
        else {
            "rest_days_away": feature(
                "g1", "rest_days_away", value, known_at=BASE - timedelta(days=1)
            )
        }
    )

    rows = label_game(game, [spec], features, clock=FrozenClock(BASE))

    assert len(rows) == 1
    row = rows[0]
    assert row.label == expected_label
    assert row.evaluable is evaluable
    assert row.labeler_version == LABELER_VERSION
    assert row.label_id
    assert row.labeled_at == BASE


@pytest.mark.parametrize(
    ("value", "expected_label"),
    [(4.875, 1), (5.020833333333333, 0), (None, None)],
)
def test_fractional_rest_days_are_evaluated(
    value: float | None,
    expected_label: int | None,
) -> None:
    game = make_game("g1")
    spec = make_spec("spec-rest")
    features = (
        {}
        if value is None
        else {
            "rest_days_away": feature(
                "g1", "rest_days_away", value, known_at=BASE - timedelta(days=1)
            )
        }
    )

    row = label_game(game, [spec], features, clock=FrozenClock(BASE))[0]

    assert row.label == expected_label
    assert row.evaluable is (value is not None)


@pytest.mark.parametrize(
    ("value", "expected_label", "evaluable"),
    [(0.0, 0, True), (1.0, 1, True), (None, None, False)],
)
def test_float_encoded_boolean_features_are_evaluated(
    value: float | None,
    expected_label: int | None,
    evaluable: bool,
) -> None:
    game = make_game("g1")
    spec = make_spec("spec-week", field="short_week_away", op=RuleOp.EQ, value=1)
    features = (
        {}
        if value is None
        else {
            "short_week_away": feature(
                "g1", "short_week_away", value, known_at=BASE - timedelta(days=1)
            )
        }
    )

    row = label_game(game, [spec], features, clock=FrozenClock(BASE))[0]

    assert row.label == expected_label
    assert row.evaluable is evaluable


def test_label_game_labels_every_spec() -> None:
    game = make_game("g1")
    specs = [
        make_spec("spec-a"),
        make_spec("spec-b", value=3),
        make_spec("spec-c", field="post_bye_home", op=RuleOp.IS_TRUE, value=None),
    ]
    features = {
        "rest_days_away": feature("g1", "rest_days_away", 4, known_at=BASE - timedelta(days=1)),
        "post_bye_home": feature("g1", "post_bye_home", True, known_at=BASE - timedelta(days=1)),
    }

    rows = label_game(game, specs, features, clock=FrozenClock(BASE))

    assert [row.spec_id for row in rows] == ["spec-a", "spec-b", "spec-c"]
    assert [row.label for row in rows] == [1, 0, 1]


def test_label_game_without_specs_returns_nothing() -> None:
    assert label_game(make_game("g1"), [], {}, clock=FrozenClock(BASE)) == []


def test_post_kickoff_feature_is_rejected() -> None:
    game = make_game("g1")
    spec = make_spec("spec-rest")
    features = {
        "rest_days_away": feature("g1", "rest_days_away", 4, known_at=BASE),
    }

    with pytest.raises(LeakageError):
        label_game(game, [spec], features, clock=FrozenClock(BASE))


def test_missing_feature_is_not_leakage() -> None:
    row = label_game(
        make_game("g1"),
        [make_spec("spec-rest")],
        {},
        clock=FrozenClock(BASE),
    )[0]
    assert row.label is None
    assert row.evaluable is False


# --- screen / labeler agreement (R29) --------------------------------------


@pytest.mark.parametrize("value", [4, 9, None])
def test_screen_and_labeler_agree(value: float | None) -> None:
    game = make_game("g1")
    spec = make_spec("spec-rest")
    context = {} if value is None else {"rest_days_away": value}
    features = (
        {}
        if value is None
        else {
            "rest_days_away": feature(
                "g1", "rest_days_away", value, known_at=BASE - timedelta(days=1)
            )
        }
    )

    row = label_game(game, [spec], features, clock=FrozenClock(BASE))[0]
    match = screen_game(slate_game(game), [spec], context)

    if row.label == 1:
        assert match.matched_count == 1
        assert match.unknown_count == 0
    elif row.label == 0:
        assert match.matched_count == 0
        assert match.evaluable_count == 1
    else:
        assert match.matched_count == 0
        assert match.unknown_count == 1


# --- run-level determinism -------------------------------------------------


def test_run_labeler_evaluates_real_encoded_boolean_features(tmp_path: Path) -> None:
    repositories = make_repos(tmp_path)
    for game_id, value in [("g1", 0.0), ("g2", 1.0)]:
        repositories.games.upsert(make_game(game_id, BASE + timedelta(hours=hour(game_id))))
        repositories.game_features.record(
            feature(game_id, "short_week_away", value, known_at=BASE - timedelta(days=1))
        )
    activate(repositories, make_spec("spec-week", field="short_week_away", op=RuleOp.EQ, value=1))

    result = run_labeler(repositories, clock=FrozenClock(BASE))

    assert result.totals == {"rows": 2, "evaluable": 2, "unknown": 0, "positives": 1}
    assert repositories.labels.count() == 2


def test_run_labeler_writes_one_row_per_game_and_spec(tmp_path: Path) -> None:
    repositories = make_repos(tmp_path)
    for game_id in ("g1", "g2"):
        repositories.games.upsert(make_game(game_id, BASE + timedelta(hours=hour(game_id))))
        repositories.game_features.record(
            feature(game_id, "rest_days_away", 4, known_at=BASE - timedelta(days=1))
        )
    activate(repositories, make_spec("spec-a"))
    activate(repositories, make_spec("spec-b", value=3))

    result = run_labeler(repositories, clock=FrozenClock(BASE))

    assert result.short_circuit_reason is None
    assert result.games == 2
    assert result.specs == 2
    assert result.rows == 4
    assert result.expected_rows == 4
    assert result.ok
    assert repositories.labels.count() == 4
    # spec-a (LE 5) is true for 4; spec-b (LE 3) is false for 4.
    assert result.totals == {"rows": 4, "evaluable": 4, "unknown": 0, "positives": 2}


def test_run_labeler_is_deterministic_across_three_runs(tmp_path: Path) -> None:
    repositories = make_repos(tmp_path)
    repositories.games.upsert(make_game("g1"))
    repositories.game_features.record(
        feature("g1", "rest_days_away", 4, known_at=BASE - timedelta(days=1))
    )
    activate(repositories, make_spec("spec-rest"))

    clock = FrozenClock(BASE)
    hashes: list[str] = []
    for _ in range(3):
        hashes.append(run_labeler(repositories, clock=clock, chunk_size=1).content_hash)
        clock.advance(60)

    assert len(set(hashes)) == 1
    # Re-runs upsert on (game, spec, version) rather than duplicating rows.
    assert repositories.labels.count() == 1


def test_content_hash_ignores_ids_and_timestamps() -> None:
    game = make_game("g1")
    spec = make_spec("spec-rest")
    features = {
        "rest_days_away": feature("g1", "rest_days_away", 4, known_at=BASE - timedelta(days=1))
    }
    first = label_game(game, [spec], features, clock=FrozenClock(BASE))
    second = label_game(
        game,
        [spec],
        features,
        clock=FrozenClock(BASE + timedelta(days=1)),
    )

    assert first[0].labeled_at != second[0].labeled_at
    assert label_content_hash(first) == label_content_hash(second)


def test_run_labeler_short_circuits_without_active_specs(tmp_path: Path) -> None:
    repositories = make_repos(tmp_path)

    result = run_labeler(repositories, clock=FrozenClock(BASE))

    assert result.short_circuit_reason is not None
    assert "no active precondition specs" in result.short_circuit_reason
    assert result.rows == 0
    assert not result.ok
    assert result.content_hash == label_content_hash([])
    assert repositories.labels.count() == 0


def test_run_labeler_rejects_fields_outside_feature_version(tmp_path: Path) -> None:
    repositories = make_repos(tmp_path)
    # Registered for the P0 demo, but never materialised in features_v1.
    activate(
        repositories, make_spec("spec-night", field="is_night_game", op=RuleOp.IS_TRUE, value=None)
    )

    with pytest.raises(ContractError, match="absent from features_v1"):
        run_labeler(repositories, clock=FrozenClock(BASE))


def test_seasons_filter_limits_the_corpus(tmp_path: Path) -> None:
    repositories = make_repos(tmp_path)
    repositories.games.upsert(make_game("g1", BASE, season=2021))
    repositories.games.upsert(make_game("g2", BASE + timedelta(days=365), season=2022))
    for game_id in ("g1", "g2"):
        repositories.game_features.record(
            feature(game_id, "rest_days_away", 4, known_at=BASE - timedelta(days=1))
        )
    activate(repositories, make_spec("spec-rest"))

    result = run_labeler(repositories, clock=FrozenClock(BASE), seasons=[2021])

    assert result.games == 1
    assert result.rows == 1


# --- CLI -------------------------------------------------------------------


def test_label_stage_cli_writes_report(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cfb.db"
    database = Database(db_path)
    database.initialize()
    repositories = Repositories(database)
    repositories.games.upsert(make_game("g1"))
    repositories.game_features.record(
        feature("g1", "rest_days_away", 4, known_at=BASE - timedelta(days=1))
    )
    activate(repositories, make_spec("spec-rest"))
    report_dir = tmp_path / "reports"

    code = main(
        [
            "--db",
            str(db_path),
            "--stage",
            "label",
            "--report-dir",
            str(report_dir),
        ]
    )

    assert code == 0
    output = capsys.readouterr().out
    assert "rows: 1/1 (PASS)" in output
    assert "content hash:" in output
    assert len(list(report_dir.glob("label_*.md"))) == 1
    assert len(list(report_dir.glob("label_*.json"))) == 1
    assert Repositories(Database(db_path)).labels.count() == 1


def test_label_stage_cli_fails_without_active_specs(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cfb.db"
    database = Database(db_path)
    database.initialize()
    repositories = Repositories(database)
    repositories.games.upsert(make_game("g1"))
    repositories.game_features.record(
        feature("g1", "rest_days_away", 4, known_at=BASE - timedelta(days=1))
    )

    code = main(
        [
            "--db",
            str(db_path),
            "--stage",
            "label",
            "--report-dir",
            str(tmp_path / "reports"),
        ]
    )

    assert code == 1
    assert "no active precondition specs" in capsys.readouterr().err


def test_label_stage_cli_fails_without_features(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cfb.db"
    Database(db_path).initialize()

    code = main(
        ["--db", str(db_path), "--stage", "label", "--report-dir", str(tmp_path / "reports")]
    )

    assert code == 1
    assert "run the P3 features build first" in capsys.readouterr().err


def hour(game_id: str) -> int:
    """Stagger kickoffs so game ordering is deterministic."""
    return int(game_id[-1])
