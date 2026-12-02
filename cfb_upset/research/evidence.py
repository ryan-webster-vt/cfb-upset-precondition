"""Evidence checks that a well-formed rule is also *supported* and *usable*.

The operationalizability gate only answers "can this rule be encoded over a field
P3 materialised?". That is necessary but not sufficient: a rule can be perfectly
well-formed and still stand on a soccer study, cite a DOI that does not exist, or
fire on seven games. This module supplies the three missing checks.

* **Source audit** — classify every citation as college football, NFL, another
  sport, or unknown, and resolve the URL (``404``/``410`` means the source is
  gone; a timeout is *not* evidence of that).
* **Coverage** — how many dev-season games the rule can actually decide, and how
  many it fires on.
* **Direction** — the risk difference measured on the dev seasons. A rule whose
  premise points the other way is rejected before it reaches validation.

The module is deliberately network- and database-backed but injectable: the gate
takes an object with these methods, so unit tests use a stub and the CLI wires the
real ``CorpusEvidence``.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from cfb_upset.contracts import Citation, ResearchReport, RuleSpec, ScreenState
from cfb_upset.domain.rules import evaluate_rule
from cfb_upset.domain.splits import DEV_SEASONS

#: Leagues whose evidence may support a precondition. "other" is rejected,
#: "unknown" is tolerated (the source may be a dataset without a league word).
AMERICAN_FOOTBALL = frozenset({"cfb", "nfl"})

_OTHER_SPORT = (
    r"\bnba\b",
    r"\bwnba\b",
    r"\bbasketball\b",
    r"\bsoccer\b",
    r"\bpremier league\b",
    r"\bepl\b",
    r"football-data\.co\.uk",
    r"\bmlb\b",
    r"\bbaseball\b",
    r"\bnhl\b",
    r"\bhockey\b",
    r"\btennis\b",
    r"\brugby\b",
    r"\bcricket\b",
    r"\bgolf\b",
    r"\bmls\b",
)
_COLLEGE_FOOTBALL = (
    r"college football",
    r"college-football",
    r"\bcfb\b",
    r"\bncaa\b",
    r"\bfbs\b",
    r"collegepollarchive",
)
_NFL = (
    r"\bnfl\b",
    r"nflfastr",
    r"nflscrapy",
    r"nfl_elo",
    r"pro-football-reference",
)


def classify_league(url: str, title: str = "") -> str:
    """Return ``cfb``, ``nfl``, ``other`` or ``unknown`` for one source.

    Order matters: another sport wins over a generic football word (an NBA URL
    that happens to say "football" in its title is still not football evidence),
    then college football, then the NFL.
    """

    text = f"{url} {title}".lower()
    for pattern in _OTHER_SPORT:
        if re.search(pattern, text):
            return "other"
    for pattern in _COLLEGE_FOOTBALL:
        if re.search(pattern, text):
            return "cfb"
    for pattern in _NFL:
        if re.search(pattern, text):
            return "nfl"
    return "unknown"


@dataclass(frozen=True)
class CitationCheck:
    url: str
    league: str
    resolves: bool | None  # None = not checked, or a transient failure


@dataclass(frozen=True)
class RuleEvidence:
    """Dev-season support for one rule."""

    total_games: int
    known_games: int
    fires: int
    upset_rate_fires: float | None
    upset_rate_not: float | None
    risk_difference: float | None

    @property
    def known_share(self) -> float:
        return self.known_games / self.total_games if self.total_games else 0.0


class EvidenceProvider(Protocol):
    """What the gate needs from an evidence source (stubbed in tests)."""

    def audit(self, citations: Sequence[Citation]) -> list[CitationCheck]: ...

    def rule_evidence(self, rule: RuleSpec) -> RuleEvidence: ...


class HttpLinkChecker:
    """Resolve a URL once; 404/410 is "gone", everything else is "unknown"."""

    def __init__(
        self,
        *,
        timeout_s: float = 10.0,
        status_for: Callable[[str], int | None] | None = None,
    ) -> None:
        self.timeout_s = timeout_s
        self._status_for = status_for or self._http_status
        self._cache: dict[str, bool | None] = {}

    def resolves(self, url: str) -> bool | None:
        if url not in self._cache:
            status = self._status_for(url)
            self._cache[url] = None if status is None else 200 <= status < 400
        return self._cache[url]

    def _http_status(self, url: str) -> int | None:
        for method in ("HEAD", "GET"):
            request = urllib.request.Request(
                url, method=method, headers={"User-Agent": "cfb-upset-precondition/1.0"}
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                    return int(response.status)
            except urllib.error.HTTPError as exc:
                if exc.code in {404, 410} or method == "GET":
                    return int(exc.code)
                continue  # a HEAD the server refuses says nothing about the page
            except Exception:  # DNS, TLS, timeouts: not evidence that the page is gone
                return None
        return None


class CorpusEvidence:
    """Coverage and dev-season direction for a rule, plus citation auditing."""

    def __init__(
        self,
        repositories: Any,
        *,
        feature_version: str,
        seasons: Iterable[int] = DEV_SEASONS,
        link_checker: HttpLinkChecker | None = None,
    ) -> None:
        self._repositories = repositories
        self._feature_version = feature_version
        self._seasons = tuple(seasons)
        self._link_checker = link_checker
        self._outcomes: dict[str, bool] | None = None
        self._fields: dict[str, dict[str, Any]] = {}

    # -- sources -----------------------------------------------------------
    def audit(self, citations: Sequence[Citation]) -> list[CitationCheck]:
        checks: list[CitationCheck] = []
        for citation in citations:
            resolved = (
                self._link_checker.resolves(citation.url)
                if self._link_checker is not None
                else None
            )
            checks.append(
                CitationCheck(
                    url=citation.url,
                    league=classify_league(citation.url, citation.title),
                    resolves=resolved,
                )
            )
        return checks

    # -- corpus ------------------------------------------------------------
    def rule_evidence(self, rule: RuleSpec) -> RuleEvidence:
        outcomes = self._outcomes_for_seasons()
        values = self._field_values(rule.field)
        known = fires = upsets_true = upsets_false = 0
        for game_id, upset in outcomes.items():
            evidence = evaluate_rule(rule, {rule.field: values.get(game_id)})
            if evidence.state is ScreenState.UNKNOWN:
                continue
            known += 1
            if evidence.state is ScreenState.TRUE:
                fires += 1
                upsets_true += int(upset)
            elif upset:
                upsets_false += 1
        not_fires = known - fires
        rate_true = upsets_true / fires if fires else None
        rate_false = upsets_false / not_fires if not_fires else None
        risk_difference = (
            rate_true - rate_false if rate_true is not None and rate_false is not None else None
        )
        return RuleEvidence(
            total_games=len(outcomes),
            known_games=known,
            fires=fires,
            upset_rate_fires=rate_true,
            upset_rate_not=rate_false,
            risk_difference=risk_difference,
        )

    def _outcomes_for_seasons(self) -> dict[str, bool]:
        if self._outcomes is not None:
            return self._outcomes
        outcomes: dict[str, bool] = {}
        with self._repositories.database.session() as connection:
            favourites = {
                row[0]: json.loads(row[1])
                for row in connection.execute(
                    "SELECT game_id, value_json FROM game_fields WHERE field_name = ?",
                    ("favorite_team_id",),
                )
            }
            for game_id, season, winner in connection.execute(
                "SELECT game_id, season, winner_team_id FROM games"
            ):
                favourite = favourites.get(game_id)
                if season in self._seasons and favourite and winner:
                    outcomes[game_id] = winner != favourite
        self._outcomes = outcomes
        return outcomes

    def _field_values(self, field_name: str) -> Mapping[str, Any]:
        if field_name not in self._fields:
            with self._repositories.database.session() as connection:
                self._fields[field_name] = {
                    row[0]: row[1]
                    for row in connection.execute(
                        "SELECT game_id, value FROM game_features "
                        "WHERE feature_version = ? AND feature_name = ?",
                        (self._feature_version, field_name),
                    )
                }
        return self._fields[field_name]


def audit_from_report(
    provider: EvidenceProvider, report: ResearchReport
) -> tuple[list[CitationCheck], RuleEvidence | None]:
    """Convenience wrapper: audit sources and measure the rule (if any)."""

    checks = provider.audit(report.citations)
    rule = report.proposed_rule
    return checks, (provider.rule_evidence(rule) if rule is not None else None)


__all__ = [
    "AMERICAN_FOOTBALL",
    "CitationCheck",
    "CorpusEvidence",
    "EvidenceProvider",
    "HttpLinkChecker",
    "RuleEvidence",
    "audit_from_report",
    "classify_league",
]
