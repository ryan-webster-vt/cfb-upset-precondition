"""CLI for P4: research the candidate catalog and persist versioned specs.

Usage::

    python -m cfb_upset.pipelines.build_preconditions --stage research
    python -m cfb_upset.pipelines.build_preconditions --only away_short_rest --bump

The command reads the P3 ``game_features`` coverage first, then researches one
catalog candidate per provider call, rejects anything that cannot be encoded as
a deterministic rule over an available field, and writes both markdown and JSON
evidence to ``reports/``.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from cfb_upset.adapters.deep_research import McpClient, ResearchProvider
from cfb_upset.adapters.http import RetryConfig
from cfb_upset.adapters.llm import LlmClient
from cfb_upset.adapters.transport import HttpTransport
from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.research_orchestrator import (
    ResearchOptions,
    ResearchOrchestrator,
    ResearchOutcome,
)
from cfb_upset.config import get_settings
from cfb_upset.contracts import DatasetSplit
from cfb_upset.domain.labeler import (
    LABELER_VERSION,
    LabelRunResult,
    run_labeler,
    write_label_report,
)
from cfb_upset.domain.splits import DEV_SEASONS, TEST_SEASONS, VAL_SEASONS
from cfb_upset.domain.stats import (
    DEFAULT_RESAMPLES,
    DEFAULT_SEED,
    Observation,
    StatsRunResult,
    analyse_spec,
    write_stats_report,
)
from cfb_upset.errors import CFBError, ConfigError
from cfb_upset.ids import SystemClock
from cfb_upset.observability.trace import Trace
from cfb_upset.research.catalog import (
    DEFAULT_CATALOG_PATH,
    CandidateCatalog,
    CatalogResearchProvider,
)
from cfb_upset.research.extraction import Extractor, LlmResearchExtractor, PassThroughExtractor
from cfb_upset.research.mcp_provider import McpProseResearchProvider
from cfb_upset.research.report import write_research_report
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Research preconditions and build specs")
    parser.add_argument("--db", default=None, help="SQLite path (defaults to SQLITE_PATH)")
    parser.add_argument(
        "--stage",
        default="research",
        choices=["research", "label", "validate"],
        help="pipeline stage: research (P4), label (P5), or validate (P6.1)",
    )
    parser.add_argument(
        "--provider",
        default=None,
        choices=["auto", "seeded", "seeded_literature", "mcp", "mcp_deep_research"],
        help=(
            "research provider mode; defaults to RESEARCH_PROVIDER, and auto uses "
            "MCP only when an endpoint is configured"
        ),
    )
    parser.add_argument(
        "--only",
        nargs="+",
        default=None,
        metavar="CANDIDATE_KEY",
        help="research only the named candidates",
    )
    parser.add_argument(
        "--bump",
        action="store_true",
        help="write the next spec version instead of upserting the latest",
    )
    parser.add_argument(
        "--catalog",
        default=DEFAULT_CATALOG_PATH,
        help="candidate catalog YAML path",
    )
    parser.add_argument("--feature-version", default="features_v1")
    parser.add_argument("--labeler-version", default=LABELER_VERSION)
    parser.add_argument(
        "--seasons",
        nargs="+",
        type=int,
        default=None,
        help="label only these seasons (default: the whole stored corpus)",
    )
    parser.add_argument("--chunk-size", type=int, default=2000)
    parser.add_argument(
        "--resamples",
        type=int,
        default=DEFAULT_RESAMPLES,
        help="cluster-bootstrap resamples for the risk-difference CI (P6.1)",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=DEFAULT_SEED,
        help="seed for the deterministic cluster bootstrap (P6.1)",
    )
    parser.add_argument("--report-dir", default="reports")
    parser.add_argument("--worker-count", type=int, default=None)
    parser.add_argument(
        "--extract-llm",
        action="store_true",
        help="normalise provider prose through the JSON-only LLM extractor",
    )
    return parser


def build_provider(args: argparse.Namespace, catalog: CandidateCatalog) -> ResearchProvider:
    settings = get_settings()
    mode = (args.provider or settings.research_provider or "auto").lower()
    seeded = CatalogResearchProvider(catalog)
    if mode in {"seeded", "seeded_literature"}:
        return seeded
    if mode == "auto" and not settings.deep_research_base_url:
        return seeded
    endpoint = settings.deep_research_base_url or None
    if endpoint is None:
        raise ConfigError(
            "--provider mcp requires DEEP_RESEARCH_BASE_URL; use --provider seeded offline"
        )
    if settings.llm_mode == "off":
        raise ConfigError(
            "the Deep Research tool returns prose and needs LLM extraction; "
            "set LLM_MODE=required or use --provider seeded"
        )
    mcp = McpClient(
        # One attempt: R26 allows exactly one research call per candidate, so a
        # timeout must degrade rather than silently re-run the expensive tool.
        HttpTransport(
            provider="mcp",
            timeout_s=settings.deep_research_timeout_s,
            retry=RetryConfig(max_attempts=1),
        ),
        endpoint,
        clock=SystemClock(),
    )
    return McpProseResearchProvider(mcp, tool_name=settings.deep_research_tool)


def build_extractor(
    args: argparse.Namespace,
    *,
    available_fields: list[str],
    clock: SystemClock,
    force_llm: bool = False,
) -> Extractor | None:
    if not (args.extract_llm or force_llm):
        return PassThroughExtractor()
    settings = get_settings()
    return LlmResearchExtractor(
        LlmClient(clock=clock, model=settings.vt_arc_extractor_model),
        allowed_fields=available_fields,
    )


def build_label_stage(args: argparse.Namespace) -> int:
    """P5: label every stored game for every active spec."""

    clock = SystemClock()
    database = Database(args.db)
    database.initialize()
    repositories = Repositories(database)
    if repositories.game_features.count_by_version(args.feature_version) == 0:
        print(
            f"no {args.feature_version} feature rows found; run the P3 features build first",
            file=sys.stderr,
        )
        return 1

    result = run_labeler(
        repositories,
        feature_version=args.feature_version,
        labeler_version=args.labeler_version,
        seasons=args.seasons,
        clock=clock,
        chunk_size=args.chunk_size,
    )
    if result.short_circuit_reason is not None:
        print(result.short_circuit_reason, file=sys.stderr)
        return 1

    markdown, payload = write_label_report(result, args.report_dir)
    _print_label_summary(result, markdown, payload)
    return 0


def _print_label_summary(result: LabelRunResult, markdown: Path, payload: Path) -> None:
    totals = result.totals
    status = "PASS" if result.ok else "MISMATCH"
    print(
        f"games: {result.games} · active specs: {result.specs} · "
        f"rows: {result.rows}/{result.expected_rows} ({status})"
    )
    print(f"positives: {totals['positives']} · unknown: {totals['unknown']}")
    print(f"content hash: {result.content_hash} · labeler: {result.labeler_version}")
    print(f"report: {markdown} · {payload}")


_SPLIT_SEASONS: dict[DatasetSplit, tuple[int, ...]] = {
    DatasetSplit.DEV: DEV_SEASONS,
    DatasetSplit.VALIDATION: VAL_SEASONS,
    DatasetSplit.TEST: TEST_SEASONS,
}


def build_validate_stage(args: argparse.Namespace) -> int:
    """P6.1/P6.3: estimate RD/OR/LR and dev stability for every active spec."""

    clock = SystemClock()
    database = Database(args.db)
    database.initialize()
    repositories = Repositories(database)

    specs = repositories.specs.list(active_only=True)
    if not specs:
        print(
            "no active precondition specs; run `--stage research` first",
            file=sys.stderr,
        )
        return 1
    if repositories.labels.count() == 0:
        print("no labeled games; run `--stage label` first", file=sys.stderr)
        return 1

    computed_at = clock.now()
    effects = []
    for spec in specs:
        for split, seasons in _SPLIT_SEASONS.items():
            rows = repositories.stats.analysis_rows(
                args.feature_version,
                spec_id=spec.spec_id,
                spec_version=spec.version,
                seasons=list(seasons),
            )
            observations = [
                Observation(
                    game_id=row.game_id,
                    season=row.season,
                    holds=row.holds,
                    upset=row.upset,
                    market_prob=row.market_prob,
                    strength_diff=row.strength_diff,
                )
                for row in rows
            ]
            effect = analyse_spec(
                observations,
                spec_id=spec.spec_id,
                spec_version=spec.version,
                split=split,
                resamples=args.resamples,
                seed=args.seed,
            )
            repositories.stats.save_stat(
                effect.to_stat_result(
                    computed_at=computed_at,
                    feature_version=args.feature_version,
                )
            )
            effects.append(effect)

    result = StatsRunResult(
        generated_at=computed_at,
        feature_version=args.feature_version,
        resamples=args.resamples,
        seed=args.seed,
        effects=effects,
    )
    markdown, payload = write_stats_report(result, args.report_dir)
    _print_stats_summary(result, markdown, payload)
    return 0


def _print_stats_summary(result: StatsRunResult, markdown: Path, payload: Path) -> None:
    print(
        f"specs: {result.specs} · splits: {result.splits} · "
        f"results: {len(result.effects)} · resamples: {result.resamples}"
    )
    print(
        f"positive RD lower bounds: {result.positive_lower_bounds}/{len(result.effects)}"
        f" · seed: {result.seed}"
    )
    print(f"dev sign-stable specs: {result.stable_specs}/{result.specs}")
    print(f"report: {markdown} · {payload}")


def build_preconditions(
    args: argparse.Namespace,
    *,
    provider: ResearchProvider | None = None,
) -> int:
    if args.stage == "label":
        return build_label_stage(args)
    if args.stage == "validate":
        return build_validate_stage(args)

    clock = SystemClock()
    database = Database(args.db)
    database.initialize()
    repositories = Repositories(database)
    catalog = CandidateCatalog.from_yaml(args.catalog)

    available = repositories.game_features.feature_names(args.feature_version)
    if not available:
        print(
            f"no {args.feature_version} feature rows found; run the P3 features build first",
            file=sys.stderr,
        )
        return 1

    provider = provider or build_provider(args, catalog)
    extractor = build_extractor(
        args,
        available_fields=available,
        clock=clock,
        force_llm=getattr(provider, "needs_extraction", False),
    )
    context = AgentContext.create(
        repositories,
        trace=Trace(clock=clock),
        clock=clock,
        worker_count=args.worker_count,
    )
    orchestrator = ResearchOrchestrator(
        context,
        provider,
        catalog,
        extractor=extractor,
        worker_count=args.worker_count,
    )
    outcome = asyncio.run(
        _run_research(
            orchestrator,
            provider,
            ResearchOptions(
                only=args.only,
                bump=args.bump,
                feature_version=args.feature_version,
            ),
        )
    )
    markdown, payload = write_research_report(outcome.report, args.report_dir)
    _print_summary(outcome, markdown, payload, available=len(available), bump=args.bump)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return build_preconditions(args)
    except CFBError as exc:
        print(f"precondition build failed: {exc}", file=sys.stderr)
        return 1


async def _run_research(
    orchestrator: ResearchOrchestrator,
    provider: ResearchProvider,
    options: ResearchOptions,
) -> ResearchOutcome:
    """Run once and close a provider-owned HTTP transport on every path."""

    try:
        return await orchestrator.run(options)
    finally:
        close = getattr(provider, "aclose", None)
        if close is not None:
            await close()


def _print_summary(
    outcome: ResearchOutcome,
    markdown: Path,
    payload: Path,
    *,
    available: int,
    bump: bool,
) -> None:
    report = outcome.report
    counts = report.counts
    print(
        f"candidates: {counts['candidates']} · active: {counts['active']} · "
        f"rejected: {counts['rejected']} · duplicates: {counts['duplicates']}"
    )
    print(
        f"research calls: {report.research_calls} "
        f"({'1 per candidate' if report.research_calls == counts['candidates'] else 'MISMATCH'})"
    )
    print(
        f"provider: {report.provider_mode} · feature version: {report.feature_version} "
        f"({available} available fields)"
    )
    print(f"stored specs: {counts['active']} active · version bump: {'yes' if bump else 'no'}")
    print(f"report: {markdown} · {payload}")


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())


__all__ = [
    "build_label_stage",
    "build_parser",
    "build_preconditions",
    "build_provider",
    "build_validate_stage",
    "main",
]
