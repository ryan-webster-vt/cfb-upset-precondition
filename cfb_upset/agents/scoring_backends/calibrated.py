"""The fitted ``calibrated_rules`` backend.

It reads a versioned ``ScorerArtifact`` (see ``domain.scoring_model``) and
applies it to the request's pre-kickoff features. No network, no randomness.
"""

from __future__ import annotations

from cfb_upset.contracts import ScoreBackend, ScoreRequest, UpsetScore
from cfb_upset.domain.scoring_model import ScorerArtifact, request_features


class CalibratedRulesBackend:
    name = ScoreBackend.CALIBRATED_RULES

    def __init__(self, artifact: ScorerArtifact, *, base_rate: float = 0.0) -> None:
        self.artifact = artifact
        self.base_rate = base_rate
        self.model_version = artifact.model_version

    async def score(self, request: ScoreRequest) -> UpsetScore:
        features = request_features(request, base_rate=self.base_rate)
        raw = self.artifact.raw_probability(features)
        probability = self.artifact.calibration.apply(raw)
        confidence = min(0.95, 0.55 + abs(probability - self.base_rate))
        titles = [spec.title for spec in request.matched_specs]
        rationale = (
            f"Calibrated logistic score ({self.artifact.model_version}) from "
            f"{len(request.matched_specs)} matched precondition(s): "
            f"{', '.join(titles) or 'none'}. Raw {raw:.3f} -> calibrated {probability:.3f}."
        )
        return UpsetScore(
            game_id=request.game.game_id,
            probability=round(probability, 4),
            raw_probability=round(raw, 4),
            confidence=round(confidence, 4),
            key_signals=titles,
            backend=self.name,
            model_version=self.model_version,
            rationale=rationale,
        )


__all__ = ["CalibratedRulesBackend"]
