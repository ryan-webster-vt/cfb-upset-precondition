"""Research-Orchestrator for Pipeline 2a (P4).

The orchestrator owns four things and nothing else: partition the catalog,
collect exactly one report per candidate, apply the operationalizability gate,
and persist a versioned spec or an explicit rejection. Dedupe happens before any
write so a run never leaves two active specs with the same canonical rule.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field

from cfb_upset.adapters.deep_research import ResearchProvider
from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.research_worker import ResearchAttempt, ResearchWorker
from cfb_upset.contracts import PreconditionSpec, ResearchReport
from cfb_upset.domain.features import DEFAULT_FEATURE_VERSION
from cfb_upset.research.catalog import Candidate, CandidateCatalog
from cfb_upset.research.extraction import Extractor
from cfb_upset.research.gate import (
    GateDecision,
    OperationalizabilityGate,
    spec_id_for,
)
from cfb_upset.research.report import CandidateResult, ResearchRunReport


@dataclass(frozen=True)
class ResearchOptions:
    only: list[str] | None = None
    bump: bool = False
    feature_version: str = DEFAULT_FEATURE_VERSION
    scope: str = "FBS-vs-FBS"
    min_support: int = 30
    #: Exploratory live research should not demote a validated baseline. When
    #: true, a bumped rejection is still stored for audit but the previous
    #: version stays active. Ignored when the run is not bumped, because the
    #: rejection overwrites the latest row in that case.
    keep_active_on_reject: bool = False


@dataclass
class ResearchOutcome:
    report: ResearchRunReport
    results: list[CandidateResult]
    active_specs: list[PreconditionSpec] = field(default_factory=list)

    @property
    def counts(self) -> dict[str, int]:
        return self.report.counts


class ResearchOrchestrator:
    name = "Research-Orchestrator"

    def __init__(
        self,
        context: AgentContext,
        provider: ResearchProvider,
        catalog: CandidateCatalog,
        *,
        worker: ResearchWorker | None = None,
        gate: OperationalizabilityGate | None = None,
        extractor: Extractor | None = None,
        worker_count: int | None = None,
    ) -> None:
        self.context = context
        self.provider = provider
        self.catalog = catalog
        self.worker = worker or ResearchWorker(context, provider, extractor=extractor)
        self.gate = gate
        self.worker_count = max(1, worker_count or context.worker_count)

    @property
    def provider_mode(self) -> str:
        return str(getattr(self.provider, "mode", "unknown"))

    async def run(self, options: ResearchOptions | None = None) -> ResearchOutcome:
        options = options or ResearchOptions()
        selected = self.catalog.select(options.only)
        available = self.context.repositories.game_features.feature_names(options.feature_version)
        gate = self.gate or OperationalizabilityGate(
            available,
            scope=options.scope,
            min_support=options.min_support,
        )
        started_at = self.context.clock.now()
        self.context.emit(
            self.name,
            "research",
            "research_run_started",
            {
                "candidates": len(selected),
                "worker_count": self.worker_count,
                "provider": self.provider_mode,
                "feature_version": options.feature_version,
                "available_fields": len(gate.available_fields),
                "bump": options.bump,
            },
        )

        attempts = await self._research_all(selected)
        self.context.emit(
            self.name,
            "research",
            "research_run_collected",
            {
                "attempts": len(attempts),
                "errors": sum(1 for attempt in attempts if attempt.error is not None),
            },
        )

        reports: dict[str, ResearchReport | None] = {}
        decisions: dict[str, GateDecision] = {}
        rejected_reasons: dict[str, str] = {}
        provider_failures: set[str] = set()
        for attempt in attempts:
            key = attempt.candidate.key
            reports[key] = attempt.report
            if attempt.report is None:
                rejected_reasons[key] = attempt.error or "research produced no report"
                provider_failures.add(key)
                continue
            if attempt.error is not None:
                rejected_reasons[key] = attempt.error
                provider_failures.add(key)
                continue
            decision = gate.evaluate(attempt.report)
            if decision.accepted and decision.spec is not None:
                decisions[key] = decision
            else:
                rejected_reasons[key] = decision.reason or "operationalizability gate rejected"

        winners, duplicates = self._dedupe(decisions, selected)
        results, active_specs = self._persist(
            selected,
            reports=reports,
            decisions=decisions,
            rejected_reasons=rejected_reasons,
            winners=winners,
            duplicates=duplicates,
            provider_failures=provider_failures,
            options=options,
        )
        finished_at = self.context.clock.now()
        report = ResearchRunReport(
            generated_at=finished_at,
            catalog_version=self.catalog.catalog_version,
            provider_mode=self.provider_mode,
            feature_version=options.feature_version,
            worker_count=self.worker_count,
            bump=options.bump,
            research_calls=len(attempts),
            available_fields=len(gate.available_fields),
            results=results,
        )
        counts = report.counts
        self.context.emit(
            self.name,
            "complete",
            "research_run_completed",
            {
                "candidates": counts["candidates"],
                "active": counts["active"],
                "rejected": counts["rejected"],
                "duplicates": counts["duplicates"],
                "research_calls": len(attempts),
                "elapsed_s": round((finished_at - started_at).total_seconds(), 3),
            },
        )
        return ResearchOutcome(report=report, results=results, active_specs=active_specs)

    async def _research_all(self, selected: list[Candidate]) -> list[ResearchAttempt]:
        buckets = [selected[index :: self.worker_count] for index in range(self.worker_count)]
        gathered = await asyncio.gather(*(self._run_bucket(bucket) for bucket in buckets))
        by_key = {attempt.candidate.key: attempt for bucket in gathered for attempt in bucket}
        return [by_key[candidate.key] for candidate in selected]

    async def _run_bucket(self, bucket: list[Candidate]) -> list[ResearchAttempt]:
        return [await self.worker.run(candidate) for candidate in bucket]

    def _dedupe(
        self,
        decisions: dict[str, GateDecision],
        selected: list[Candidate],
    ) -> tuple[dict[str, str], dict[str, tuple[str, str]]]:
        """Group accepted decisions by canonical rule and choose one winner.

        A winner has the most citations, then the most reported effect sizes,
        then the earliest catalog position. Every loser is returned as
        ``key -> (winner_key, rule_hash)`` so it can be stored as a rejection.
        """

        order = {candidate.key: index for index, candidate in enumerate(selected)}
        grouped: dict[str, list[str]] = defaultdict(list)
        for key, decision in decisions.items():
            assert decision.rule_hash is not None
            grouped[decision.rule_hash].append(key)

        winners: dict[str, str] = {}
        duplicates: dict[str, tuple[str, str]] = {}
        for rule_hash, keys in grouped.items():
            winner = min(
                keys,
                key=lambda key: (
                    -decisions[key].support_score[0],
                    -decisions[key].support_score[1],
                    order[key],
                ),
            )
            winners[winner] = rule_hash
            for key in keys:
                if key != winner:
                    duplicates[key] = (winner, rule_hash)
        return winners, duplicates

    def _persist(
        self,
        selected: list[Candidate],
        *,
        reports: dict[str, ResearchReport | None],
        decisions: dict[str, GateDecision],
        rejected_reasons: dict[str, str],
        winners: dict[str, str],
        duplicates: dict[str, tuple[str, str]],
        provider_failures: set[str],
        options: ResearchOptions,
    ) -> tuple[list[CandidateResult], list[PreconditionSpec]]:
        repositories = self.context.repositories
        now = self.context.clock.now()
        results: list[CandidateResult] = []
        active_specs: list[PreconditionSpec] = []

        for candidate in selected:
            key = candidate.key
            spec_id = spec_id_for(key)
            latest = repositories.specs.latest_version(spec_id)
            version = (latest + 1) if options.bump else (latest or 1)
            report = reports.get(key)
            provider = report.provider if report is not None else self.provider_mode

            if key in winners:
                decision = decisions[key]
                assert decision.spec is not None
                spec = decision.spec.model_copy(
                    update={
                        "version": version,
                        "created_at": now,
                        "min_support": candidate.min_support,
                    }
                )
                repositories.specs.save(spec, research_report=report, created_at=now)
                notes = f"P4 research gate accepted ({decision.rule_hash[:12]})"
                if decision.evidence_note:
                    notes = f"{notes} · {decision.evidence_note}"
                repositories.specs.activate_only(
                    spec_id,
                    version,
                    is_active=True,
                    notes=notes,
                )
                active_specs.append(spec)
                results.append(
                    CandidateResult(
                        candidate_key=key,
                        title=spec.title,
                        status="active",
                        provider=provider,
                        spec_id=spec_id,
                        version=version,
                        rule=spec.rule,
                        citations=list(spec.citations),
                    )
                )
                self.context.emit(
                    self.name,
                    "persist",
                    "spec_activated",
                    {"candidate_key": key, "spec_id": spec_id, "version": version},
                )
                continue

            if key in duplicates:
                winner_key, rule_hash = duplicates[key]
                reason = (
                    f"duplicate canonical rule of {spec_id_for(winner_key)} "
                    f"(hash {rule_hash[:12]}); stored as a rejection"
                )
                status = "duplicate"
                duplicate_of = spec_id_for(winner_key)
            else:
                reason = rejected_reasons.get(key, "not operationalizable")
                status = "rejected"
                duplicate_of = None

            previous_active = repositories.specs.active_version(spec_id)
            repositories.specs.save_rejected(
                spec_id=spec_id,
                version=version,
                candidate_key=key,
                title=report.title if report is not None else candidate.title,
                rationale=report.summary if report is not None else candidate.definition,
                reason=reason,
                source=provider,
                research_report=report,
                scope=options.scope,
                min_support=candidate.min_support,
                created_at=now,
            )
            if key in provider_failures and previous_active is not None:
                # A failed call is not a finding: keep the last good version
                # active and record the failure only as an audit row.
                repositories.specs.activate_only(
                    spec_id,
                    previous_active,
                    is_active=True,
                    notes=f"kept active: research failed at v{version}",
                )
            elif (
                options.keep_active_on_reject
                and previous_active is not None
                and previous_active != version
            ):
                # Exploratory live research is an optional evidence upgrade, not
                # a replacement for the baseline. The rejection is persisted for
                # audit, but the last accepted version remains screenable.
                repositories.specs.activate_only(
                    spec_id,
                    previous_active,
                    is_active=True,
                    notes=f"kept active: research rejected at v{version}",
                )
            else:
                repositories.specs.activate_only(spec_id, None)
            results.append(
                CandidateResult(
                    candidate_key=key,
                    title=report.title if report is not None else candidate.title,
                    status=status,
                    provider=provider,
                    reason=reason,
                    spec_id=spec_id,
                    version=version,
                    rule=report.proposed_rule if report is not None else None,
                    citations=list(report.citations) if report is not None else [],
                    duplicate_of=duplicate_of,
                )
            )
            self.context.emit(
                self.name,
                "persist",
                "candidate_rejected",
                {
                    "candidate_key": key,
                    "spec_id": spec_id,
                    "version": version,
                    "status": status,
                    "reason": reason,
                },
            )

        return results, active_specs


__all__ = ["ResearchOptions", "ResearchOutcome", "ResearchOrchestrator"]
