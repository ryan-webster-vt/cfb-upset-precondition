"""The ``d3_mini`` scoring backend (VT ARC decision model).

One ``noul`` question per game asks for P(underdog wins outright). The returned
probability is stored raw and then calibrated with the artifact fitted on 2024
when one is supplied; without a calibration map the score is explicitly labelled
``d3-mini-raw`` so it is never mistaken for a calibrated probability.
"""

from __future__ import annotations

from cfb_upset.adapters.systemone import SystemOneClient, SystemOneQuestion
from cfb_upset.contracts import ScoreBackend, ScoreRequest, UpsetScore
from cfb_upset.domain.scoring_model import CalibrationSpec

D3_MINI_RAW_VERSION = "d3-mini-raw-v1"


class D3MiniBackend:
    name = ScoreBackend.D3_MINI

    def __init__(
        self,
        client: SystemOneClient,
        *,
        calibration: CalibrationSpec | None = None,
        calibration_tag: str | None = None,
        with_score_question: bool = False,
    ) -> None:
        self.client = client
        self.calibration = calibration
        self.with_score_question = with_score_question
        self.model_version = (
            f"d3-mini-cal-{calibration_tag}"
            if calibration and calibration_tag
            else D3_MINI_RAW_VERSION
        )

    async def score(self, request: ScoreRequest) -> UpsetScore:
        underdog = _underdog_name(request)
        questions = [
            SystemOneQuestion(
                name="upset_likely",
                type="noul",
                instructions=f"Will the {underdog} win outright (an upset)?",
            )
        ]
        if self.with_score_question:
            questions.append(
                SystemOneQuestion(
                    name="upset_level",
                    type="score",
                    instructions="How likely is an upset in this game?",
                    criteria=[
                        "very unlikely",
                        "unlikely",
                        "possible",
                        "likely",
                        "very likely",
                    ],
                )
            )
        result = await self.client.ask(
            state="",
            preamble=_state_text(request),
            evidence=_evidence_blocks(request),
            questions=questions,
            snapshot_tag=f"score-{request.game.game_id}",
        )
        answer = result.answer("upset_likely")
        if answer.noul is None:  # pragma: no cover - enforced by the adapter
            raise ValueError("systemone returned no noul probability")
        raw = answer.noul
        probability = self.calibration.apply(raw) if self.calibration else raw
        confidence = 0.5
        score_value = None
        score_legend = None
        if self.with_score_question and "upset_level" in result.answers:
            level = result.answers["upset_level"]
            score_value = level.score
            score_legend = dict(level.legend) if level.legend else None
            if level.confidence is not None:
                confidence = level.confidence
        cal_note = "calibrated" if self.calibration else "uncalibrated raw probability"
        rationale = (
            f"d3-mini P(underdog wins) = {raw:.3f} ({cal_note}); "
            f"{len(request.matched_specs)} matched precondition(s): "
            f"{', '.join(spec.title for spec in request.matched_specs) or 'none'}."
        )
        return UpsetScore(
            game_id=request.game.game_id,
            probability=round(probability, 4),
            raw_probability=round(raw, 4),
            confidence=round(float(confidence), 4),
            key_signals=[spec.title for spec in request.matched_specs],
            backend=self.name,
            model_version=self.model_version,
            rationale=rationale,
            score_value=score_value,
            score_legend=score_legend,
        )


def _underdog_name(request: ScoreRequest) -> str:
    game = request.game
    favourite = game.odds.favorite_team_id if game.odds else None
    if favourite == game.home.team_id:
        return game.away.school
    if favourite == game.away.team_id:
        return game.home.school
    market_home = request.market_prob
    if market_home is None:
        value = request.context.get("market_prob_home")
        market_home = float(value) if value is not None else None
    if market_home is not None and market_home < 0.5:
        return game.away.school
    return game.home.school


def _state_text(request: ScoreRequest) -> str:
    game = request.game
    lines = [
        f"{game.away.school} visits {game.home.school} on {game.slate_date}.",
        f"Kickoff: {game.kickoff_utc.isoformat()}.",
    ]
    if request.market_prob is not None:
        lines.append(f"Market home win probability: {request.market_prob:.3f}.")
    elif request.context.get("market_prob_home") is not None:
        lines.append(f"Market home win probability: {request.context['market_prob_home']}.")
    if game.odds and game.odds.spread is not None:
        lines.append(f"Spread from the favourite's perspective: {game.odds.spread:+.1f}.")
    for spec in request.matched_specs:
        evidence = spec.evidence
        observed = evidence.observed
        lines.append(
            f"Matched precondition: {spec.title} "
            f"({evidence.field} {evidence.op.value} {evidence.threshold}, "
            f"observed {observed})."
        )
    return "\n".join(lines)


def _evidence_blocks(request: ScoreRequest) -> list[tuple[str, str]]:
    raw = request.context.get("evidence")
    if not isinstance(raw, list):
        return []
    blocks: list[tuple[str, str]] = []
    for index, item in enumerate(raw):
        if isinstance(item, str) and item.strip():
            evidence_id = (
                request.evidence_ids[index] if index < len(request.evidence_ids) else f"e{index}"
            )
            blocks.append((evidence_id, item))
        elif isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            if text:
                blocks.append((str(item.get("evidence_id") or f"e{index}"), text))
    return blocks


__all__ = ["D3MiniBackend", "D3_MINI_RAW_VERSION"]
