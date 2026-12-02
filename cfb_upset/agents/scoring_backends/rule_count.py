"""The deterministic rule-count backend.

This preserves the Phase 0 walking-skeleton score as an explicit, named backend
so an offline run never needs a network call. It is *not* a trained
probability; the rationale says so and ``model_version`` identifies it.
"""

from __future__ import annotations

from cfb_upset.contracts import ScoreBackend, ScoreRequest, UpsetScore

RULE_COUNT_VERSION = "rule-count-p0-v1"


class RuleCountBackend:
    name = ScoreBackend.CALIBRATED_RULES

    def __init__(self, *, base_rate: float = 0.20) -> None:
        if not 0.0 <= base_rate <= 1.0:
            raise ValueError("base_rate must be in [0, 1]")
        self.base_rate = base_rate
        self.model_version = RULE_COUNT_VERSION

    async def score(self, request: ScoreRequest) -> UpsetScore:
        matched = len(request.matched_specs)
        probability = min(0.95, self.base_rate + 0.06 * matched)
        confidence = min(0.90, 0.35 + 0.12 * matched)
        titles = [spec.title for spec in request.matched_specs]
        rationale = (
            f"Matched {matched} precondition(s): {', '.join(titles)}. "
            "This is the deterministic rule-count fallback, not a trained probability."
        )
        return UpsetScore(
            game_id=request.game.game_id,
            probability=round(probability, 4),
            raw_probability=round(probability, 4),
            confidence=round(confidence, 4),
            key_signals=titles,
            backend=self.name,
            model_version=self.model_version,
            rationale=rationale,
        )


__all__ = ["RULE_COUNT_VERSION", "RuleCountBackend"]
