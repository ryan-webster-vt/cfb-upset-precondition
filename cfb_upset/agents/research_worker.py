"""Research Worker: one provider call per candidate, then optional extraction.

The worker is the only code that invokes a ``ResearchProvider``. It absorbs a
provider failure into a typed attempt so the orchestrator can still persist a
rejection; it never retries the research call, which is what keeps R26's
"exactly one call per candidate" guarantee meaningful.
"""

from __future__ import annotations

from dataclasses import dataclass

from cfb_upset.adapters.deep_research import ResearchProvider
from cfb_upset.agents.base import AgentContext
from cfb_upset.contracts import ResearchReport
from cfb_upset.research.catalog import Candidate
from cfb_upset.research.extraction import Extractor


@dataclass(frozen=True)
class ResearchAttempt:
    """The result of researching one candidate, successful or degraded."""

    candidate: Candidate
    report: ResearchReport | None = None
    error: str | None = None


class ResearchWorker:
    name = "Research-Worker"

    def __init__(
        self,
        context: AgentContext,
        provider: ResearchProvider,
        *,
        extractor: Extractor | None = None,
    ) -> None:
        self.context = context
        self.provider = provider
        self.extractor = extractor

    async def run(self, candidate: Candidate) -> ResearchAttempt:
        brief = candidate.brief()
        self.context.check_budget("research")
        self.context.emit(
            self.name,
            "research",
            "research_started",
            {"candidate_key": candidate.key, "query": candidate.query},
        )
        try:
            report = await self.provider.research(brief)
        except Exception as exc:  # agent boundary: translate provider errors
            message = f"research provider failed: {exc}"
            self.context.emit(
                self.name,
                "research",
                "research_failed",
                {"candidate_key": candidate.key, "error": str(exc)},
            )
            return ResearchAttempt(candidate=candidate, error=message)

        self.context.emit(
            self.name,
            "research",
            "research_completed",
            {
                "candidate_key": candidate.key,
                "provider": report.provider,
                "citations": len(report.citations),
                "has_rule": report.proposed_rule is not None,
            },
        )

        if report.candidate_key != candidate.key:
            message = (
                f"research provider returned candidate {report.candidate_key!r} "
                f"for brief {candidate.key!r}"
            )
            self.context.emit(
                self.name,
                "research",
                "research_failed",
                {"candidate_key": candidate.key, "error": message},
            )
            return ResearchAttempt(candidate=candidate, report=report, error=message)

        if self.extractor is None:
            return ResearchAttempt(candidate=candidate, report=report)

        try:
            report = await self.extractor.extract(brief, report)
        except Exception as exc:  # extraction is allowed to fail closed
            message = f"research extraction failed: {exc}"
            self.context.emit(
                self.name,
                "extract",
                "extraction_failed",
                {"candidate_key": candidate.key, "error": str(exc)},
            )
            return ResearchAttempt(candidate=candidate, report=report, error=message)

        self.context.emit(
            self.name,
            "extract",
            "extraction_completed",
            {
                "candidate_key": candidate.key,
                "provider": report.provider,
                "has_rule": report.proposed_rule is not None,
            },
        )
        return ResearchAttempt(candidate=candidate, report=report)


__all__ = ["ResearchAttempt", "ResearchWorker"]
