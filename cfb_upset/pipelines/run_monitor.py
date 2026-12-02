"""P7.8 CLI: run the monitor pipeline for a date, a game list, or offline.

Offline mode is the reproducible gate path: it uses the demo slate, demo specs,
and snapshotted fixture evidence, with ``LLM_MODE`` forced off. Live mode reads
ESPN + Open-Meteo, loads active specs and stored features, and degrades per game
when Brave/Fetch or the decision model is unavailable.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from cfb_upset.adapters.fetch import FetchAdapter
from cfb_upset.adapters.search import SearchAdapter
from cfb_upset.adapters.slate import SlateReader, fbs_team_ids
from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.monitor_orchestrator import (
    MonitorOptions,
    MonitorOrchestrator,
    MonitorOutcome,
    contexts_from_repositories,
)
from cfb_upset.agents.monitor_worker import MonitorWorker
from cfb_upset.agents.scoring_backends import RuleCountBackend
from cfb_upset.agents.upset_scorer import UpsetScorer, build_scorer
from cfb_upset.config import Settings, get_settings
from cfb_upset.contracts import RunStatus
from cfb_upset.errors import ConfigError
from cfb_upset.fixtures.demo import (
    demo_contexts,
    demo_evidence,
    demo_games,
    demo_specs,
)
from cfb_upset.ids import SystemClock
from cfb_upset.observability.budget import Budget
from cfb_upset.observability.trace import Trace
from cfb_upset.store.db import Database
from cfb_upset.store.evidence import EvidenceStore
from cfb_upset.store.repositories import Repositories


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the P7 monitor pipeline")
    parser.add_argument("--date", type=date.fromisoformat, default=None)
    parser.add_argument("--games", default=None, help="comma-separated ESPN game ids")
    parser.add_argument("--offline", action="store_true", help="use demo slate/specs/evidence")
    parser.add_argument("--db", default="./data/cfb.db")
    parser.add_argument("--report-dir", default="reports")
    parser.add_argument("--feature-version", default="features_v1")
    parser.add_argument("--worker-count", type=int, default=None)
    parser.add_argument("--no-cache", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    try:
        if args.offline:
            outcome = run_offline(args, settings=settings)
        else:
            outcome = run_live(args, settings=settings)
    except Exception as exc:
        print(f"monitor run failed: {exc}", file=sys.stderr)
        return 2

    markdown, payload = write_run_report(outcome, args.report_dir)
    _print_summary(outcome, markdown, payload)
    return (
        0
        if outcome.result.status
        in {
            RunStatus.COMPLETED,
            RunStatus.NO_PRECONDITIONS_MATCHED,
            RunStatus.NO_QUALIFYING_FLAGS,
        }
        else 2
    )


def run_offline(args: argparse.Namespace, *, settings: Settings) -> MonitorOutcome:
    offline_settings = settings.model_copy(update={"llm_mode": "off"})
    database = Database(":memory:")
    database.initialize()
    repositories = Repositories(database)
    now = SystemClock().now()
    for spec in demo_specs():
        repositories.specs.save(spec, created_at=now)
        repositories.specs.activate_only(spec.spec_id, spec.version, notes="P7 offline fixture")
    specs = repositories.specs.list(active_only=True)
    games = demo_games()
    contexts = demo_contexts()
    selected = _selected_ids(args.games)
    return _run(
        repositories,
        settings=offline_settings,
        games=games,
        specs=specs,
        contexts=contexts,
        selected=selected,
        slate_date=games[0].slate_date,
        use_cache=not args.no_cache,
        worker_count=args.worker_count,
        feature_version=args.feature_version,
        evidence_provider=demo_evidence,
    )


def run_live(args: argparse.Namespace, *, settings: Settings) -> MonitorOutcome:
    database = Database(args.db)
    database.initialize()
    repositories = Repositories(database)
    specs = repositories.specs.list(active_only=True)
    fbs_ids = fbs_team_ids(repositories) or None
    reader = SlateReader(settings=settings)
    on = args.date or date.today()
    games = asyncio.run(reader.read(on, fbs_team_ids=fbs_ids))
    contexts = contexts_from_repositories(
        repositories,
        [game.game_id for game in games],
        feature_version=args.feature_version,
    )
    search = SearchAdapter()
    fetch = FetchAdapter(evidence_store=EvidenceStore())
    return _run(
        repositories,
        settings=settings,
        games=games,
        specs=specs,
        contexts=contexts,
        selected=_selected_ids(args.games),
        slate_date=on,
        use_cache=not args.no_cache,
        worker_count=args.worker_count,
        feature_version=args.feature_version,
        search=search,
        fetch=fetch,
    )


def _run(
    repositories: Repositories,
    *,
    settings: Settings,
    games: list[Any],
    specs: list[Any],
    contexts: dict[str, dict[str, Any]],
    selected: list[str] | None,
    slate_date: date,
    use_cache: bool,
    worker_count: int | None,
    feature_version: str,
    evidence_provider: Any = None,
    search: SearchAdapter | None = None,
    fetch: FetchAdapter | None = None,
) -> MonitorOutcome:
    clock = SystemClock()
    trace = Trace(clock=clock)
    context = AgentContext.create(
        repositories,
        trace=trace,
        clock=clock,
        settings=settings,
        budget=Budget(
            name="monitor",
            deadline_s=settings.run_budget_seconds,
            max_fetches=settings.max_pages_per_run,
        ),
        worker_count=worker_count or settings.worker_count,
    )
    worker = MonitorWorker(
        context,
        search=search,
        fetch=fetch,
        evidence_provider=evidence_provider,
    )
    scorer: UpsetScorer | None = None
    if specs:
        try:
            scorer = build_scorer(context, specs, settings=settings)
        except ConfigError as exc:
            context.emit(
                "Monitor-Orchestrator",
                "degrade",
                "scorer_fallback",
                {"reason": str(exc)},
            )
            scorer = UpsetScorer(context, RuleCountBackend(), specs=specs)
    orchestrator = MonitorOrchestrator(
        context,
        worker=worker,
        worker_count=worker_count or settings.worker_count,
        scorer=scorer,
    )
    return orchestrator.run(
        games,
        specs,
        contexts,
        MonitorOptions(
            slate_date=slate_date,
            selected_game_ids=selected,
            feature_version=feature_version,
            use_cache=use_cache,
        ),
    )


def _selected_ids(raw: str | None) -> list[str] | None:
    if not raw:
        return None
    return [part.strip() for part in raw.split(",") if part.strip()] or None


def write_run_report(outcome: MonitorOutcome, report_dir: str | Path) -> tuple[Path, Path]:
    directory = Path(report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = outcome.result.finished_at.strftime("%Y%m%dT%H%M%SZ")
    payload = directory / f"run_{stamp}.json"
    markdown = directory / f"run_{stamp}.md"
    body = {
        "run_id": outcome.result.run_id,
        "slate_date": str(outcome.result.slate_date),
        "status": outcome.result.status.value,
        "reason": outcome.result.reason,
        "degraded": outcome.result.degraded,
        "cache_hits": outcome.cache_hits,
        "failures": outcome.failures,
        "decisions": [attempt.decision.model_dump(mode="json") for attempt in outcome.attempts],
        "confirmed_flags": [flag.model_dump(mode="json") for flag in outcome.confirmed_flags],
        "matches": [match.model_dump(mode="json") for match in outcome.result.matches],
        "events": [event.model_dump(mode="json") for event in outcome.result.events],
    }
    payload.write_text(json.dumps(body, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    lines = [
        f"# Monitor run — {outcome.result.run_id}",
        "",
        f"- slate date: `{outcome.result.slate_date}`",
        f"- status: **{outcome.result.status.value}**",
        f"- selected games: {len(outcome.result.matches)}",
        f"- shortlisted: {sum(1 for match in outcome.result.matches if match.matched_count)}",
        f"- confirmed flags: {len(outcome.confirmed_flags)}",
        f"- cache hits: {outcome.cache_hits}",
        f"- degraded: {outcome.result.degraded}",
    ]
    if outcome.result.reason:
        lines.append(f"- reason: {outcome.result.reason}")
    lines.append("")
    for flag in outcome.confirmed_flags:
        lines.append(
            f"- **{flag.game_id}** — {flag.rationale} "
            f"(evidence: {', '.join(flag.evidence_ids)})"
        )
    if not outcome.confirmed_flags:
        lines.append("_No flag was confirmed._")
    markdown.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return markdown, payload


def _print_summary(outcome: MonitorOutcome, markdown: Path, payload: Path) -> None:
    result = outcome.result
    print(
        f"status: {result.status.value} · selected: {len(result.matches)} · "
        f"shortlisted: {sum(1 for match in result.matches if match.matched_count)} · "
        f"confirmed: {len(outcome.confirmed_flags)} · cache hits: {outcome.cache_hits}"
    )
    if result.reason:
        print(f"reason: {result.reason}")
    print(f"report: {markdown} · {payload}")


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())


__all__ = ["build_parser", "main", "run_live", "run_offline", "write_run_report"]
