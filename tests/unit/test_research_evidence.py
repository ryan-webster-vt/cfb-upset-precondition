"""Evidence checks: source league, link resolution, coverage, direction."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from cfb_upset.contracts import Citation, ResearchReport, RuleOp, RuleSpec
from cfb_upset.research.evidence import (
    CitationCheck,
    CorpusEvidence,
    HttpLinkChecker,
    RuleEvidence,
    classify_league,
)
from cfb_upset.research.gate import OperationalizabilityGate
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _report(
    citations: list[Citation] | None = None,
    *,
    rule: RuleSpec | None = None,
    key: str = "away_short_rest",
) -> ResearchReport:
    return ResearchReport(
        report_id="r1",
        candidate_key=key,
        provider="mcp_deep_research",
        title="Away short rest",
        summary="Short rest raises upset risk.",
        proposed_rule=rule or RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5, units="days"),
        required_fields=["rest_days_away"],
        citations=citations if citations is not None else [_citation("cfb")],
        created_at=NOW,
    )


def _citation(league: str) -> Citation:
    urls = {
        "cfb": (
            "College football rest study",
            "https://www.sports-reference.com/cfb/years/2023.html",
        ),
        "nfl": ("NFL rest study", "https://www.nfl.com/news/rest"),
        "nba": ("NBA rest study", "https://www.basketball-reference.com/nba/rest"),
        "soccer": ("Premier League rest study", "https://football-data.co.uk/epl"),
    }
    title, url = urls[league]
    return Citation(title=title, url=url, source="deep_research")


class StubEvidence:
    def __init__(
        self,
        *,
        leagues: list[str] | None = None,
        resolves: bool | None = True,
        stats: RuleEvidence | None = None,
    ) -> None:
        self._leagues = leagues
        self._resolves = resolves
        self._stats = stats or RuleEvidence(
            total_games=2000,
            known_games=1800,
            fires=400,
            upset_rate_fires=0.38,
            upset_rate_not=0.29,
            risk_difference=0.09,
        )

    def audit(self, citations: list[Citation]) -> list[CitationCheck]:
        leagues = self._leagues or [classify_league(c.url, c.title) for c in citations]
        return [
            CitationCheck(url=c.url, league=league, resolves=self._resolves)
            for c, league in zip(citations, leagues)
        ]

    def rule_evidence(self, rule: RuleSpec) -> RuleEvidence:
        return self._stats


def _gate(evidence: StubEvidence, **kwargs: float) -> OperationalizabilityGate:
    return OperationalizabilityGate(
        ["rest_days_away"],
        evidence=evidence,
        min_fires=kwargs.get("min_fires", 100),
        min_known_share=kwargs.get("min_known_share", 0.25),
    )


@pytest.mark.parametrize(
    ("url", "title", "expected"),
    [
        ("https://www.sports-reference.com/cfb/years/2023.html", "", "cfb"),
        ("https://www.collegepollarchive.com/ap.csv", "", "cfb"),
        ("https://www.nfl.com/news/rest", "NFL rest", "nfl"),
        ("https://raw.githubusercontent.com/JeffSackmann/nba/master/data/games.csv", "", "other"),
        ("https://football-data.co.uk/mmz4281/E0.csv", "", "other"),
        ("https://www.basketball-reference.com/cbb/", "", "other"),
        ("https://example.org/paper", "Predicting match outcomes", "unknown"),
    ],
)
def test_classify_league(url: str, title: str, expected: str) -> None:
    assert classify_league(url, title) == expected


def test_gate_accepts_cfb_supported_rule_and_records_evidence() -> None:
    decision = _gate(StubEvidence()).evaluate(_report([_citation("cfb")]))

    assert decision.accepted is True
    assert decision.evidence_note is not None
    assert "evidence=cfb" in decision.evidence_note
    assert "RD=+0.090" in decision.evidence_note


def test_gate_rejects_other_sport_only() -> None:
    decision = _gate(StubEvidence(leagues=["other", "other"])).evaluate(
        _report([_citation("nba"), _citation("soccer")])
    )

    assert decision.accepted is False
    assert "no American-football source" in (decision.reason or "")


def test_gate_accepts_nfl_evidence_but_marks_it() -> None:
    decision = _gate(StubEvidence(leagues=["nfl"])).evaluate(_report([_citation("nfl")]))

    assert decision.accepted is True
    assert "evidence=nfl" in (decision.evidence_note or "")


def test_gate_rejects_unreachable_citations() -> None:
    decision = _gate(StubEvidence(resolves=False)).evaluate(_report([_citation("cfb")]))

    assert decision.accepted is False
    assert "404/410" in (decision.reason or "")


def test_gate_rejects_one_dead_link_even_with_good_sources() -> None:
    class PartlyDead(StubEvidence):
        def audit(self, citations):
            return [
                CitationCheck(url=c.url, league="cfb", resolves=index != 1)
                for index, c in enumerate(citations)
            ]

    decision = _gate(PartlyDead()).evaluate(
        _report([_citation("cfb"), _citation("cfb"), _citation("cfb")])
    )

    assert decision.accepted is False
    assert "1 citation(s) returned 404/410" in (decision.reason or "")


def test_gate_rejects_rule_with_too_few_fires() -> None:
    thin = RuleEvidence(
        total_games=2000,
        known_games=1800,
        fires=7,
        upset_rate_fires=0.14,
        upset_rate_not=0.31,
        risk_difference=-0.17,
    )
    decision = _gate(StubEvidence(stats=thin)).evaluate(_report([_citation("cfb")]))

    assert decision.accepted is False
    assert "fires on only 7" in (decision.reason or "")


def test_gate_rejects_rule_whose_field_is_mostly_unknown() -> None:
    sparse = RuleEvidence(
        total_games=2000,
        known_games=300,
        fires=120,
        upset_rate_fires=0.3,
        upset_rate_not=0.28,
        risk_difference=0.02,
    )
    decision = _gate(StubEvidence(stats=sparse)).evaluate(_report([_citation("cfb")]))

    assert decision.accepted is False
    assert "unknown for" in (decision.reason or "")


def test_gate_rejects_rule_that_points_the_wrong_way() -> None:
    reversed_effect = RuleEvidence(
        total_games=2000,
        known_games=1800,
        fires=400,
        upset_rate_fires=0.27,
        upset_rate_not=0.31,
        risk_difference=-0.04,
    )
    decision = _gate(StubEvidence(stats=reversed_effect)).evaluate(_report([_citation("cfb")]))

    assert decision.accepted is False
    assert "premise fails" in (decision.reason or "")


def test_link_checker_caches_and_distinguishes_gone_from_unknown() -> None:
    seen: list[str] = []

    def status_for(url: str) -> int | None:
        seen.append(url)
        return {"https://gone.test/x": 404, "https://slow.test/y": None}.get(url, 200)

    checker = HttpLinkChecker(status_for=status_for)

    assert checker.resolves("https://ok.test/a") is True
    assert checker.resolves("https://gone.test/x") is False
    assert checker.resolves("https://slow.test/y") is None
    assert checker.resolves("https://ok.test/a") is True  # cached
    assert seen.count("https://ok.test/a") == 1


def _seed_corpus(tmp_path: Path) -> Repositories:
    repositories = Repositories(Database(tmp_path / "cfb.db"))
    repositories.database.initialize()
    with repositories.database.session() as connection:
        for index in range(10):
            game_id = f"g{index}"
            connection.execute(
                "INSERT INTO games (game_id, season, week, kickoff_utc, home_team_id, "
                "away_team_id, winner_team_id, status, is_fbs_vs_fbs, ingested_at, source) "
                "VALUES (?, 2021, 1, ?, 'h', 'a', ?, 'final', 1, ?, 'test')",
                (
                    game_id,
                    "2021-09-04T16:00:00Z",
                    "h" if index < 5 else "a",
                    "2021-09-05T00:00:00Z",
                ),
            )
            connection.execute(
                "INSERT INTO game_fields (game_id, field_name, value_json, known_at_utc, "
                "source, source_url, fetched_at_utc) "
                "VALUES (?, 'favorite_team_id', '\"h\"', ?, 'test', 'test', ?)",
                (game_id, "2021-09-04T15:00:00Z", "2021-09-04T15:00:00Z"),
            )
            connection.execute(
                "INSERT INTO game_features (game_id, feature_name, value, known_at_utc, "
                "feature_version) VALUES (?, 'rest_days_away', ?, ?, 'features_v1')",
                (game_id, 5 if index < 5 else 8, "2021-09-04T15:00:00Z"),
            )
    return repositories


def test_corpus_evidence_measures_coverage_and_direction(tmp_path: Path) -> None:
    repositories = _seed_corpus(tmp_path)
    evidence = CorpusEvidence(repositories, feature_version="features_v1", seasons=(2021,))
    rule = RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5, units="days")

    stats = evidence.rule_evidence(rule)

    assert stats.total_games == 10
    assert stats.known_games == 10
    assert stats.fires == 5
    assert stats.upset_rate_fires == pytest.approx(0.0)  # favoured home team won all five
    assert stats.upset_rate_not == pytest.approx(1.0)  # away won the other five
    assert stats.risk_difference == pytest.approx(-1.0)
