"""Repeatability harness (P8.6).

Runs the scorer N times over one frozen slate and reports flag-set Jaccard,
Kendall tau-b, Spearman rho, probability spread, and rank flips. A deterministic
backend must score 1.0 / 0.0 spread by construction; a decision backend that
disagrees with itself is reported as ``unstable`` rather than hidden.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.scoring_backends import RuleCountBackend
from cfb_upset.agents.upset_scorer import UpsetScorer
from cfb_upset.config import get_settings
from cfb_upset.contracts import ConfirmedFlag, ScoreRequest
from cfb_upset.domain.evaluation import rank_agreement
from cfb_upset.domain.scoring import rank_alerts
from cfb_upset.domain.screen import screen_slate
from cfb_upset.fixtures.demo import demo_contexts, demo_games, demo_specs
from cfb_upset.ids import SystemClock
from cfb_upset.observability.trace import Trace
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

PASS_JACCARD = 0.90
PASS_TAU = 0.80
PASS_SPREAD = 0.03


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the P8 repeatability harness")
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--model", default="./data/models/scorer_v1.json")
    parser.add_argument("--out", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings().model_copy(update={"llm_mode": "off", "scorer_backend": "rule_count"})
    database = Database(":memory:")
    database.initialize()
    repositories = Repositories(database)
    context = AgentContext.create(
        repositories,
        trace=Trace(clock=SystemClock()),
        settings=settings,
    )
    specs = demo_specs()
    games = demo_games()
    matches = screen_slate(games, specs, demo_contexts())
    requests = _requests(context, matches, games, demo_contexts())
    scorer = UpsetScorer(context, RuleCountBackend(base_rate=0.20), specs=specs)

    payload = asyncio.run(
        run_repeatability(scorer, requests, specs, games, matches, runs=args.runs)
    )
    directory = (
        Path(args.out)
        if args.out
        else Path("reports") / (f"repeatability_{datetime.now(UTC):%Y%m%dT%H%M%SZ}")
    )
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "repeatability.json").write_text(
        json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (directory / "report.md").write_text(_render(payload), encoding="utf-8")
    print(json.dumps(payload["agreement"], indent=2, sort_keys=True))
    print(f"report: {directory / 'report.md'}")
    return 0


async def run_repeatability(
    scorer: UpsetScorer,
    requests: list[ScoreRequest],
    specs: list[Any],
    games: list[Any],
    matches: list[Any],
    *,
    runs: int,
) -> dict[str, Any]:
    ranked_runs: list[list[tuple[str, float]]] = []
    per_game: dict[str, list[float]] = {request.game.game_id: [] for request in requests}
    for _ in range(max(1, runs)):
        scores = await scorer.score_requests(requests)
        alerts = rank_alerts(matches, games, specs, scores)
        ranked_runs.append([(alert.game.game_id, alert.score.probability) for alert in alerts])
        for game_id, score in scores.items():
            per_game[game_id].append(score.probability)

    agreement = rank_agreement(ranked_runs)
    spreads = {
        game_id: (max(values) - min(values)) for game_id, values in per_game.items() if values
    }
    max_spread = max(spreads.values()) if spreads else 0.0
    stable = {
        "jaccard_ok": agreement.jaccard >= PASS_JACCARD,
        "tau_ok": agreement.kendall_tau is None or agreement.kendall_tau >= PASS_TAU,
        "spread_ok": max_spread <= PASS_SPREAD,
        "flips": agreement.flips,
    }
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "runs": max(1, runs),
        "scored_games": len(per_game),
        "agreement": {
            "jaccard": agreement.jaccard,
            "kendall_tau": agreement.kendall_tau,
            "spearman_rho": agreement.spearman_rho,
            "max_spread": max_spread,
            "flips": agreement.flips,
        },
        "pass": stable,
        "passed": all(value for key, value in stable.items() if key != "flips"),
        "per_game_spread": spreads,
    }


def _requests(
    context: AgentContext,
    matches: list[Any],
    games: list[Any],
    contexts: dict[str, dict[str, Any]],
) -> list[ScoreRequest]:
    by_game = {game.game_id: game for game in games}
    requests: list[ScoreRequest] = []
    for match in matches:
        if match.matched_count == 0:
            continue
        game = by_game[match.game_id]
        flag = ConfirmedFlag(
            game_id=game.game_id,
            matched_specs=match.matched_specs,
            rationale="repeatability fixture",
            evidence_ids=[f"ev-{game.game_id}"],
            decision=_confirmed_decision(context, game.game_id),
            confirmed_at=context.clock.now(),
        )
        requests.append(
            UpsetScorer(context, RuleCountBackend()).request_for(
                flag, game, contexts.get(game.game_id, {})
            )
        )
    return requests


def _confirmed_decision(context: AgentContext, game_id: str) -> Any:
    from cfb_upset.contracts import MonitorDecision, MonitorDecisionType

    return MonitorDecision(
        game_id=game_id,
        decision=MonitorDecisionType.CONFIRMED,
        rationale="repeatability fixture",
        evidence_ids=[f"ev-{game_id}"],
        created_at=context.clock.now(),
    )


def _render(payload: dict[str, Any]) -> str:
    agreement = payload["agreement"]
    lines = [
        "# P8 repeatability",
        "",
        f"- runs: {payload['runs']} · scored games: {payload['scored_games']}",
        f"- Jaccard: {agreement['jaccard']:.3f} (pass ≥ {PASS_JACCARD})",
        f"- Kendall tau: {_fmt(agreement['kendall_tau'])} (pass ≥ {PASS_TAU})",
        f"- Spearman rho: {_fmt(agreement['spearman_rho'])}",
        f"- max probability spread: {agreement['max_spread']:.4f} (pass ≤ {PASS_SPREAD})",
        f"- rank flips: {agreement['flips']}",
        f"- overall: **{'PASS' if payload['passed'] else 'FAIL'}**",
        "",
    ]
    return "\n".join(lines)


def _fmt(value: Any) -> str:
    return "—" if value is None else f"{float(value):.3f}"


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())


__all__ = ["PASS_JACCARD", "PASS_SPREAD", "PASS_TAU", "build_parser", "main", "run_repeatability"]
