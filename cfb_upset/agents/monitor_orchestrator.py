"""Monitor-Orchestrator (Pipeline 3a): screen, partition, decide, aggregate.

The orchestrator is deterministic control flow. It never calls a provider
itself: workers own search/fetch/model calls, which is what makes R12 (only
selected games) and R29 (zero calls on an empty or unmatched slate) observable
in tests.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any

from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.monitor_worker import MonitorAttempt, MonitorWorker
from cfb_upset.agents.scoring_backends import RuleCountBackend
from cfb_upset.agents.upset_scorer import UpsetScorer
from cfb_upset.contracts import (
    ConfirmedFlag,
    MonitorDecision,
    MonitorDecisionType,
    MonitorTask,
    PreconditionSpec,
    RankedAlert,
    RunResult,
    RunStatus,
    ScreenMatch,
    SlateGame,
)
from cfb_upset.domain.features import DEFAULT_FEATURE_VERSION
from cfb_upset.domain.screen import screen_slate
from cfb_upset.errors import BudgetExhausted
from cfb_upset.ids import stable_hash
from cfb_upset.store.cache import (
    decision_from_cache,
    monitor_cache_entry,
    monitor_cache_key,
    spec_set_hash,
)
from cfb_upset.store.repositories import AnalysisRun, Repositories


@dataclass(frozen=True)
class MonitorOptions:
    slate_date: date | None = None
    selected_game_ids: list[str] | None = None
    feature_version: str = DEFAULT_FEATURE_VERSION
    use_cache: bool = True
    score: bool = True


@dataclass
class MonitorOutcome:
    result: RunResult
    attempts: list[MonitorAttempt] = field(default_factory=list)
    confirmed_flags: list[ConfirmedFlag] = field(default_factory=list)
    cache_hits: int = 0
    failures: dict[str, str] = field(default_factory=dict)

    @property
    def decisions(self) -> list[MonitorDecision]:
        return [attempt.decision for attempt in self.attempts]


class MonitorOrchestrator:
    name = "Monitor-Orchestrator"

    def __init__(
        self,
        context: AgentContext,
        *,
        worker: MonitorWorker | None = None,
        worker_count: int | None = None,
        scorer: UpsetScorer | None = None,
    ) -> None:
        self.context = context
        self.worker = worker or MonitorWorker(context)
        self.worker_count = max(1, worker_count or context.worker_count)
        self.scorer = scorer

    def run(
        self,
        games: Iterable[SlateGame],
        specs: Iterable[PreconditionSpec],
        contexts: Mapping[str, Mapping[str, Any]],
        options: MonitorOptions | None = None,
    ) -> MonitorOutcome:
        options = options or MonitorOptions()
        started_at = self.context.clock.now()
        slate = list(games)
        spec_list = list(specs)
        selected = _selected(slate, options.selected_game_ids)
        self.context.emit(
            self.name,
            "screen",
            "monitor_run_started",
            {
                "slate_games": len(slate),
                "selected_games": len(selected),
                "active_specs": len(spec_list),
                "worker_count": self.worker_count,
                "cache": options.use_cache,
            },
        )

        matches = screen_slate(selected, spec_list, contexts) if spec_list and selected else []
        by_game = {match.game_id: match for match in matches}
        shortlist = [game for game in selected if by_game[game.game_id].matched_count > 0]

        if not spec_list or not shortlist:
            reason = (
                "no active preconditions"
                if not spec_list
                else "no games matched an active precondition"
            )
            return self._finish(
                started_at=started_at,
                slate_date=options.slate_date
                or (selected[0].slate_date if selected else date.today()),
                selected=selected,
                matches=matches,
                specs=spec_list,
                attempts=[],
                confirmed=[],
                alerts=[],
                failures={},
                cache_hits=0,
                status=RunStatus.NO_PRECONDITIONS_MATCHED,
                reason=reason,
                options=options,
            )

        self.context.emit(
            self.name,
            "partition",
            "shortlist_ready",
            {
                "shortlisted_games": len(shortlist),
                "matched_game_ids": [game.game_id for game in shortlist],
            },
        )

        tasks: list[MonitorTask] = []
        for index, game in enumerate(shortlist):
            match = by_game[game.game_id]
            worker_id = f"monitor-worker-{(index % self.worker_count) + 1}"
            tasks.append(
                MonitorTask(
                    task_id=f"task-{game.game_id}",
                    game=game,
                    matched_specs=match.matched_specs,
                    context=dict(contexts.get(game.game_id, {})),
                    worker_id=worker_id,
                )
            )

        attempts, failures, cache_hits = asyncio.run(self._run_workers(tasks, spec_list, options))
        confirmed = [
            ConfirmedFlag(
                game_id=attempt.task.game.game_id,
                matched_specs=attempt.task.matched_specs,
                rationale=attempt.decision.rationale,
                evidence_ids=attempt.decision.evidence_ids,
                decision=attempt.decision,
                confirmed_at=self.context.clock.now(),
            )
            for attempt in attempts
            if attempt.decision.decision is MonitorDecisionType.CONFIRMED
        ]

        alerts: list[RankedAlert] = []
        if confirmed and options.score:
            scorer = self.scorer or UpsetScorer(self.context, RuleCountBackend(), specs=spec_list)
            scorer.bind_specs(spec_list)
            scoring = asyncio.run(
                scorer.score_flags(
                    confirmed,
                    matches=matches,
                    games=shortlist,
                    contexts=contexts,
                )
            )
            alerts = scoring.alerts
            for game_id, error in scoring.failures.items():
                failures[game_id] = f"scoring failed: {error}"

        if failures:
            status = RunStatus.DEGRADED
            reason = f"{len(failures)} game(s) could not be evaluated"
        elif confirmed:
            status = RunStatus.COMPLETED
            reason = None
        else:
            status = RunStatus.NO_QUALIFYING_FLAGS
            reason = "no matched flag was confirmed by the retrieved evidence"

        return self._finish(
            started_at=started_at,
            slate_date=options.slate_date or shortlist[0].slate_date,
            selected=selected,
            matches=matches,
            specs=spec_list,
            attempts=attempts,
            confirmed=confirmed,
            alerts=alerts,
            failures=failures,
            cache_hits=cache_hits,
            status=status,
            reason=reason,
            options=options,
        )

    async def _run_workers(
        self,
        tasks: list[MonitorTask],
        specs: list[PreconditionSpec],
        options: MonitorOptions,
    ) -> tuple[list[MonitorAttempt], dict[str, str], int]:
        workers = [
            replace(
                self.worker,
                worker_id=f"monitor-worker-{index + 1}",
                specs_by_key={(spec.spec_id, spec.version): spec for spec in specs},
            )
            for index in range(self.worker_count)
        ]
        buckets: list[list[MonitorTask]] = [[] for _ in range(self.worker_count)]
        for index, task in enumerate(tasks):
            buckets[index % self.worker_count].append(task)

        outcomes = await asyncio.gather(
            *(
                self._run_bucket(workers[index], bucket, specs, options)
                for index, bucket in enumerate(buckets)
            ),
        )
        attempts: list[MonitorAttempt] = []
        failures: dict[str, str] = {}
        cache_hits = 0
        for bucket_attempts, bucket_failures, hits in outcomes:
            attempts.extend(bucket_attempts)
            failures.update(bucket_failures)
            cache_hits += hits
        order = {task.game.game_id: index for index, task in enumerate(tasks)}
        attempts.sort(key=lambda attempt: order[attempt.task.game.game_id])
        return attempts, failures, cache_hits

    async def _run_bucket(
        self,
        worker: MonitorWorker,
        bucket: list[MonitorTask],
        specs: list[PreconditionSpec],
        options: MonitorOptions,
    ) -> tuple[list[MonitorAttempt], dict[str, str], int]:
        attempts: list[MonitorAttempt] = []
        failures: dict[str, str] = {}
        cache_hits = 0
        for task in bucket:
            matched_specs = _matched_specs(task, specs)
            key = monitor_cache_key(
                game=task.game,
                specs=matched_specs,
                context=task.context,
            )
            cached = None
            if options.use_cache:
                entry = self.context.repositories.runs.get_cache(key)
                if entry is not None:
                    try:
                        cached = decision_from_cache(entry)
                        if cached.game_id != task.game.game_id:
                            cached = None
                    except Exception:
                        cached = None
            try:
                attempt = await worker.run(task, cache_key=key, cached_decision=cached)
            except BudgetExhausted as exc:
                failures[task.game.game_id] = f"budget exhausted: {exc}"
                self.context.emit(
                    self.name,
                    "degrade",
                    "monitor_degraded",
                    {"game_id": task.game.game_id, "reason": failures[task.game.game_id]},
                )
                continue
            except Exception as exc:  # per-game isolation (R22)
                failures[task.game.game_id] = str(exc)
                self.context.emit(
                    self.name,
                    "degrade",
                    "monitor_failed",
                    {"game_id": task.game.game_id, "error": str(exc)},
                )
                continue
            attempts.append(attempt)
            cache_hits += int(attempt.cache_hit)
            if options.use_cache and not attempt.cache_hit:
                self.context.repositories.runs.save_cache(
                    monitor_cache_entry(
                        cache_key=key,
                        game=task.game,
                        specs=matched_specs,
                        decision=attempt.decision,
                        created_at=self.context.clock.now(),
                    )
                )
        return attempts, failures, cache_hits

    def _finish(
        self,
        *,
        started_at: Any,
        slate_date: date,
        selected: list[SlateGame],
        matches: list[ScreenMatch],
        specs: list[PreconditionSpec],
        attempts: list[MonitorAttempt],
        confirmed: list[ConfirmedFlag],
        alerts: list[RankedAlert],
        failures: dict[str, str],
        cache_hits: int,
        status: RunStatus,
        reason: str | None,
        options: MonitorOptions,
    ) -> MonitorOutcome:
        finished_at = self.context.clock.now()
        self.context.emit(
            self.name,
            "complete",
            "monitor_run_completed",
            {
                "status": status.value,
                "selected_games": len(selected),
                "shortlisted_games": sum(1 for match in matches if match.matched_count > 0),
                "confirmed": len(confirmed),
                "alerts": len(alerts),
                "cache_hits": cache_hits,
                "failures": len(failures),
                "elapsed_s": round((finished_at - started_at).total_seconds(), 3),
            },
        )
        result = RunResult(
            run_id=self.context.trace.run_id,
            slate_date=slate_date,
            status=status,
            alerts=alerts,
            matches=matches,
            events=list(self.context.trace.events),
            degraded=bool(failures),
            reason=reason,
            started_at=started_at,
            finished_at=finished_at,
        )
        self._persist_run(
            slate_date=slate_date,
            selected=selected,
            specs=specs,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            options=options,
        )
        return MonitorOutcome(
            result=result,
            attempts=attempts,
            confirmed_flags=confirmed,
            cache_hits=cache_hits,
            failures=failures,
        )

    def _persist_run(
        self,
        *,
        slate_date: date,
        selected: list[SlateGame],
        specs: list[PreconditionSpec],
        status: RunStatus,
        started_at: Any,
        finished_at: Any,
        options: MonitorOptions,
    ) -> None:
        try:
            self.context.repositories.runs.save_run(
                AnalysisRun(
                    run_id=self.context.trace.run_id,
                    slate_date=slate_date,
                    game_ids=[game.game_id for game in selected],
                    spec_set_hash=spec_set_hash(specs),
                    config_hash=stable_hash(
                        {
                            "worker_count": self.worker_count,
                            "feature_version": options.feature_version,
                            "llm_mode": self.context.settings.llm_mode,
                        }
                    ),
                    status=status.value,
                    started_at=started_at,
                    finished_at=finished_at,
                )
            )
        except Exception as exc:  # persistence must not erase a completed run
            self.context.emit(
                self.name,
                "persist",
                "run_persist_failed",
                {"error": str(exc)},
            )


def _selected(games: list[SlateGame], selected_ids: list[str] | None) -> list[SlateGame]:
    if selected_ids is None:
        return games
    wanted = set(selected_ids)
    return [game for game in games if game.game_id in wanted]


def _matched_specs(task: MonitorTask, specs: list[PreconditionSpec]) -> list[PreconditionSpec]:
    wanted = {(matched.spec_id, matched.version) for matched in task.matched_specs}
    return [spec for spec in specs if (spec.spec_id, spec.version) in wanted]


def contexts_from_repositories(
    repositories: Repositories,
    game_ids: Iterable[str],
    *,
    feature_version: str = DEFAULT_FEATURE_VERSION,
) -> dict[str, dict[str, Any]]:
    """Project stored pre-kickoff features into screen contexts."""

    contexts: dict[str, dict[str, Any]] = {}
    for game_id in game_ids:
        features = repositories.game_features.get(game_id, feature_version)
        contexts[game_id] = {name: feature.value for name, feature in features.items()}
    return contexts


__all__ = [
    "MonitorOptions",
    "MonitorOrchestrator",
    "MonitorOutcome",
    "contexts_from_repositories",
]
