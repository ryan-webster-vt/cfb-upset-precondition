"""P4 CLI: seeded research writes active specs, rejections, and reports."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from cfb_upset.pipelines.build_preconditions import main
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories, StoredFeature

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
CATALOG = Path(__file__).resolve().parents[2] / "configs" / "preconditions" / "candidates.yaml"


def _seed_features(path: Path, names: list[str]) -> None:
    database = Database(str(path))
    database.initialize()
    Repositories(database).game_features.record_many(
        [
            StoredFeature(
                game_id=f"game-{index}",
                feature_name=name,
                value=1.0,
                known_at_utc=NOW,
                feature_version="features_v1",
            )
            for index, name in enumerate(names)
        ]
    )


def test_cli_seeded_run_persists_active_specs_and_rejections(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cfb.db"
    _seed_features(db_path, ["rest_days_away", "post_bye_home", "travel_km_away"])
    report_dir = tmp_path / "reports"

    code = main(
        [
            "--db",
            str(db_path),
            "--provider",
            "seeded",
            "--catalog",
            str(CATALOG),
            "--only",
            "away_short_rest",
            "home_post_bye",
            "away_long_travel",
            "revenge_game",
            "--report-dir",
            str(report_dir),
        ]
    )

    assert code == 0
    output = capsys.readouterr().out
    assert "candidates: 4" in output
    assert "active: 3" in output
    assert "rejected: 1" in output
    assert "research calls: 4 (1 per candidate)" in output
    assert len(list(report_dir.glob("research_*.md"))) == 1
    assert len(list(report_dir.glob("research_*.json"))) == 1

    repositories = Repositories(Database(str(db_path)))
    assert len(repositories.specs.list(active_only=True)) == 3
    assert repositories.specs.count() == 4
    rows = repositories.specs.list_all()
    assert {row.candidate_key for row in rows if row.rejection_reason} == {"revenge_game"}


def test_cli_refuses_to_research_without_p3_features(tmp_path: Path, capsys) -> None:
    db_path = tmp_path / "cfb.db"
    Database(str(db_path)).initialize()

    code = main(
        [
            "--db",
            str(db_path),
            "--provider",
            "seeded",
            "--catalog",
            str(CATALOG),
            "--only",
            "away_short_rest",
            "--report-dir",
            str(tmp_path / "reports"),
        ]
    )

    assert code == 1
    assert "run the P3 features build first" in capsys.readouterr().err
