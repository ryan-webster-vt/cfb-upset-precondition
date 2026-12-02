"""Upset-Scorer agent (P8.1, P8.7).

It turns confirmed flags into validated ``UpsetScore`` objects, attaches spec
citations, and ranks the survivors. Backends are swappable; the agent owns the
fallback policy (a decision-model failure degrades to the deterministic
backend) and the event trail.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cfb_upset.adapters.systemone import SystemOneClient
from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.scoring_backends import (
    CalibratedRulesBackend,
    D3MiniBackend,
    RuleCountBackend,
    ScoringBackend,
)
from cfb_upset.config import Settings, get_settings
from cfb_upset.contracts import (
    Citation,
    ConfirmedFlag,
    PreconditionSpec,
    RankedAlert,
    ScoreRequest,
    ScreenMatch,
    SlateGame,
    UpsetScore,
)
from cfb_upset.domain.scoring import rank_alerts
from cfb_upset.domain.scoring_model import load_artifact
from cfb_upset.errors import ConfigError, ProviderError
from cfb_upset.ids import stable_hash

DEFAULT_BASE_RATE = 0.20


@dataclass
class ScoringOutcome:
    alerts: list[RankedAlert] = field(default_factory=list)
    scores: dict[str, UpsetScore] = field(default_factory=dict)
    failures: dict[str, str] = field(default_factory=dict)
    degraded: bool = False

    @property
    def ok(self) -> bool:
        return bool(self.scores) or not self.failures


class UpsetScorer:
    name = "Upset-Scorer"

    def __init__(
        self,
        context: AgentContext,
        backend: ScoringBackend,
        *,
        specs: Iterable[PreconditionSpec] = (),
        fallback: ScoringBackend | None = None,
        base_rate: float = DEFAULT_BASE_RATE,
    ) -> None:
        self.context = context
        self.backend = backend
        self.fallback = fallback
        self.specs = list(specs)
        self.base_rate = base_rate
        self._citations = {
            (spec.spec_id, spec.version): list(spec.citations) for spec in self.specs
        }

    def bind_specs(self, specs: Iterable[PreconditionSpec]) -> None:
        """Attach the active spec set when the orchestrator resolves it at run time."""

        self.specs = list(specs)
        self._citations = {
            (spec.spec_id, spec.version): list(spec.citations) for spec in self.specs
        }

    # -- requests ----------------------------------------------------------
    def request_for(
        self,
        flag: ConfirmedFlag,
        game: SlateGame,
        context: Mapping[str, Any],
        *,
        request_id: str | None = None,
    ) -> ScoreRequest:
        market_prob = _home_market_probability(game, context)
        return ScoreRequest(
            request_id=request_id
            or f"score-{game.game_id}-{stable_hash([game.game_id, flag.evidence_ids])[:10]}",
            game=game,
            matched_specs=list(flag.matched_specs),
            market_prob=market_prob,
            evidence_ids=list(flag.evidence_ids),
            context=dict(context),
            created_at=self.context.clock.now(),
        )

    # -- scoring -----------------------------------------------------------
    async def score_request(self, request: ScoreRequest) -> UpsetScore:
        backend = self.backend
        degraded_reason: str | None = None
        try:
            score = await backend.score(request)
        except (ProviderError, ConfigError) as exc:
            if self.fallback is None:
                raise
            degraded_reason = f"{backend.name.value}: {exc}"
            self.context.emit(
                self.name,
                "degrade",
                "scoring_degraded",
                {
                    "game_id": request.game.game_id,
                    "from": backend.name.value,
                    "to": self.fallback.name.value,
                    "reason": str(exc),
                },
            )
            backend = self.fallback
            score = await backend.score(request)

        citations = self._citations_for(request)
        score = score.model_copy(
            update={
                "citations": citations,
                "key_signals": list(score.key_signals) or [m.title for m in request.matched_specs],
                "degraded_reason": score.degraded_reason or degraded_reason,
                "backend": (
                    self.fallback.name if degraded_reason and self.fallback else score.backend
                ),
            }
        )
        self.context.emit(
            self.name,
            "score",
            "game_scored",
            {
                "game_id": score.game_id,
                "backend": score.backend.value,
                "model_version": score.model_version,
                "probability": score.probability,
                "raw_probability": score.raw_probability,
                "matched": len(request.matched_specs),
                "degraded": score.degraded_reason is not None,
            },
        )
        return score

    async def score_requests(self, requests: Sequence[ScoreRequest]) -> dict[str, UpsetScore]:
        scores: dict[str, UpsetScore] = {}
        for request in requests:
            scores[request.game.game_id] = await self.score_request(request)
        return scores

    async def score_flags(
        self,
        flags: Sequence[ConfirmedFlag],
        *,
        matches: Sequence[ScreenMatch],
        games: Sequence[SlateGame],
        contexts: Mapping[str, Mapping[str, Any]],
    ) -> ScoringOutcome:
        games_by_id = {game.game_id: game for game in games}
        outcome = ScoringOutcome()
        confirmed_ids = {flag.game_id for flag in flags}
        for flag in flags:
            game = games_by_id.get(flag.game_id)
            if game is None:
                outcome.failures[flag.game_id] = "confirmed flag references an unknown game"
                continue
            request = self.request_for(flag, game, contexts.get(flag.game_id, {}))
            try:
                score = await self.score_request(request)
            except Exception as exc:  # per-game isolation (R22)
                outcome.failures[flag.game_id] = str(exc)
                outcome.degraded = True
                self.context.emit(
                    self.name,
                    "degrade",
                    "scoring_failed",
                    {"game_id": flag.game_id, "error": str(exc)},
                )
                continue
            outcome.scores[flag.game_id] = score
            if score.degraded_reason:
                outcome.degraded = True

        outcome.alerts = rank_alerts(
            [match for match in matches if match.game_id in confirmed_ids],
            games,
            self.specs,
            outcome.scores,
        )
        self.context.emit(
            self.name,
            "rank",
            "alerts_ranked",
            {
                "scored": len(outcome.scores),
                "alerts": len(outcome.alerts),
                "failures": len(outcome.failures),
                "degraded": outcome.degraded,
            },
        )
        return outcome

    def _citations_for(self, request: ScoreRequest) -> list[Citation]:
        citations: list[Citation] = []
        seen: set[str] = set()
        for matched in request.matched_specs:
            for citation in self._citations.get((matched.spec_id, matched.version), []):
                if citation.url not in seen:
                    citations.append(citation)
                    seen.add(citation.url)
        return citations


def _home_market_probability(game: SlateGame, context: Mapping[str, Any]) -> float | None:
    """Return the market's home win probability.

    ``OddsInfo.market_prob`` is the *favourite's* probability (see the features
    builder), while ``ScoreRequest.market_prob`` and the fitted artifact both
    use the home team's probability. Stored feature values win because they
    already applied that conversion.
    """

    stored = context.get("market_prob_home")
    if stored is not None:
        return float(stored)
    if game.odds is None or game.odds.market_prob is None:
        return None
    favourite_probability = float(game.odds.market_prob)
    if game.odds.favorite_team_id == game.home.team_id:
        return favourite_probability
    if game.odds.favorite_team_id == game.away.team_id:
        return 1.0 - favourite_probability
    return None


def build_scorer(
    context: AgentContext,
    specs: Iterable[PreconditionSpec],
    *,
    settings: Settings | None = None,
    base_rate: float = DEFAULT_BASE_RATE,
) -> UpsetScorer:
    """Select the configured backend, with a deterministic fallback.

    ``auto`` prefers d3-mini only when a decision model is actually usable;
    otherwise it uses the fitted artifact when present, then rule-count.
    """

    resolved = settings or get_settings()
    spec_list = list(specs)
    name = (resolved.scorer_backend or "auto").strip().lower()
    artifact_path = Path(resolved.scorer_model_path)
    artifact = load_artifact(artifact_path) if artifact_path.exists() else None
    rule_count = RuleCountBackend(base_rate=base_rate)
    calibrated = (
        CalibratedRulesBackend(artifact, base_rate=base_rate) if artifact is not None else None
    )

    if name in {"stub", "rule_count", "rules"}:
        return UpsetScorer(context, rule_count, specs=spec_list, base_rate=base_rate)
    if name == "calibrated_rules":
        if calibrated is None:
            raise ConfigError(f"SCORER_BACKEND=calibrated_rules but {artifact_path} does not exist")
        return UpsetScorer(context, calibrated, specs=spec_list, base_rate=base_rate)
    if name == "d3_mini":
        return UpsetScorer(
            context,
            _d3_backend(resolved, artifact, artifact_path),
            specs=spec_list,
            fallback=calibrated or rule_count,
            base_rate=base_rate,
        )
    if name != "auto":
        raise ConfigError(f"unknown SCORER_BACKEND {resolved.scorer_backend!r}")

    if _d3_configured(resolved):
        return UpsetScorer(
            context,
            _d3_backend(resolved, artifact, artifact_path),
            specs=spec_list,
            fallback=calibrated or rule_count,
            base_rate=base_rate,
        )
    if calibrated is not None:
        return UpsetScorer(context, calibrated, specs=spec_list, base_rate=base_rate)
    return UpsetScorer(context, rule_count, specs=spec_list, base_rate=base_rate)


def _d3_configured(settings: Settings) -> bool:
    return (
        settings.llm_mode != "off"
        and settings.vt_arc_api_key is not None
        and settings.demo_mode != "offline"
    )


def _d3_backend(
    settings: Settings,
    artifact: Any,
    artifact_path: Path,
) -> D3MiniBackend:
    client = SystemOneClient(
        base_url=settings.vt_arc_base_url,
        api_key=settings.vt_arc_api_key.get_secret_value() if settings.vt_arc_api_key else None,
        model=settings.vt_arc_decision_model,
        endpoint=settings.vt_arc_decision_endpoint,
        max_concurrency=settings.systemone_max_concurrency,
        budgeter=None,
        snapshot_dir=Path(settings.trace_path) / "systemone",
    )
    return D3MiniBackend(
        client,
        calibration=artifact.calibration if artifact is not None else None,
        calibration_tag=artifact.model_version if artifact is not None else None,
    )


__all__ = ["DEFAULT_BASE_RATE", "ScoringOutcome", "UpsetScorer", "build_scorer"]
