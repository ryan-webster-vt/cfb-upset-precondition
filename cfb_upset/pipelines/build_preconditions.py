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
from cfb_upset.adapters.fetch import FetchAdapter
from cfb_upset.adapters.http import RetryConfig
from cfb_upset.adapters.llm import LlmClient
from cfb_upset.adapters.search import SearchAdapter
from cfb_upset.adapters.transport import HttpTransport
from cfb_upset.agents.adjudicator import Adjudicator
from cfb_upset.agents.base import AgentContext
from cfb_upset.agents.research_orchestrator import (
    ResearchOptions,
    ResearchOrchestrator,
    ResearchOutcome,
)
from cfb_upset.config import get_settings
from cfb_upset.contracts import Adjudication, DatasetSplit, LabelAudit, StatResult
from cfb_upset.domain.audit import (
    DEFAULT_AUDIT_SEED,
    DEFAULT_AUDIT_SIZE,
    AuditReport,
    audit_refs_from_analysis_rows,
    metrics_by_spec,
    stratified_sample,
    write_audit_report,
)
from cfb_upset.domain.calibration import AuditCase, audit_metrics
from cfb_upset.domain.labeler import (
    LABELER_VERSION,
    LabelRunResult,
    run_labeler,
    write_label_report,
)
from cfb_upset.domain.promotion import PromotionDecision, promote_spec
from cfb_upset.domain.splits import DEV_SEASONS, TEST_SEASONS, VAL_SEASONS
from cfb_upset.domain.stats import (
    DEFAULT_RESAMPLES,
    DEFAULT_SEED,
    Observation,
    StatsRunResult,
    analyse_spec,
    benjamini_hochberg,
    write_stats_report,
)
from cfb_upset.errors import CFBError, ConfigError
from cfb_upset.ids import SystemClock, stable_hash
from cfb_upset.observability.trace import Trace
from cfb_upset.research.catalog import (
    DEFAULT_CATALOG_PATH,
    CandidateCatalog,
    CatalogResearchProvider,
)
from cfb_upset.research.evidence import CorpusEvidence, HttpLinkChecker
from cfb_upset.research.extraction import Extractor, LlmResearchExtractor, PassThroughExtractor
from cfb_upset.research.gate import OperationalizabilityGate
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
        choices=["research", "label", "validate", "audit"],
        help=(
            "pipeline stage: research (P4), label (P5), validate (P6.1-P6.4), "
            "or audit (P6.5/P6.6)"
        ),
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
        "--keep-active-on-reject",
        action="store_true",
        help=(
            "with --bump, keep the previous version active when a candidate is "
            "rejected, so exploratory live research cannot demote a baseline"
        ),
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
    parser.add_argument("--audit-size", type=int, default=DEFAULT_AUDIT_SIZE)
    parser.add_argument("--audit-seed", type=int, default=DEFAULT_AUDIT_SEED)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="audit stage: draw and report the sample without adjudicating or persisting",
    )
    parser.add_argument(
        "--live-evidence",
        action="store_true",
        help="audit stage: fetch ≤3 whitelisted pages per pair instead of spec citations",
    )
    parser.add_argument(
        "--approve",
        action="store_true",
        help="acknowledge a gated mutation (required when REQUIRE_APPROVAL=1)",
    )
    parser.add_argument(
        "--extract-llm",
        action="store_true",
        help="normalise provider prose through the JSON-only LLM extractor",
    )
    parser.add_argument(
        "--no-evidence-checks",
        action="store_true",
        help=(
            "skip the citation/coverage/direction checks (they need the corpus and the "
            "network; seeded and offline runs default to off automatically)"
        ),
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


def _audit_precision_by_spec(
    repositories: Repositories,
) -> dict[tuple[str, int], tuple[float | None, bool]]:
    """Load persisted P6.7 adjudications and derive per-spec precision.

    Returns ``{(spec_id, version): (precision, all_unknown)}``. ``all_unknown``
    is true when the only audits recorded for a spec were UNKNOWN, which makes
    the precision unmeasured and blocks validation.
    """

    grouped: dict[tuple[str, int], list[AuditCase]] = {}
    for row in repositories.labels.list_audit_cases():
        label = row.get("label")
        if label is None:
            continue
        key = (row["spec_id"], row["spec_version"])
        grouped.setdefault(key, []).append(
            AuditCase(
                label=bool(label),
                adjudication=Adjudication(row["adjudication"]),
                planted_positive=bool(label),
            )
        )
    result: dict[tuple[str, int], tuple[float | None, bool]] = {}
    for key, cases in grouped.items():
        metrics = audit_metrics(cases)
        all_unknown = metrics.unknown > 0 and metrics.considered == 0
        result[key] = (metrics.precision, all_unknown)
    return result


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
            effects.append(effect)

    # P6.2: BH-FDR across every spec tested in the phase, within each split.
    q_values: dict[int, float | None] = {}
    for split in _SPLIT_SEASONS:
        indices = [index for index, effect in enumerate(effects) if effect.split is split]
        adjusted = benjamini_hochberg([effects[index].p_value for index in indices])
        for index, q_value in zip(indices, adjusted):
            q_values[index] = q_value

    stat_results: dict[tuple[str, int, DatasetSplit], StatResult] = {}
    q_by_key: dict[tuple[str, int, DatasetSplit], float | None] = {}
    for index, effect in enumerate(effects):
        q_value = q_values.get(index)
        q_by_key[(effect.spec_id, effect.spec_version, effect.split)] = q_value
        stat = effect.to_stat_result(
            computed_at=computed_at,
            feature_version=args.feature_version,
            q_value=q_value,
        )
        repositories.stats.save_stat(stat)
        stat_results[(effect.spec_id, effect.spec_version, effect.split)] = stat

    result = StatsRunResult(
        generated_at=computed_at,
        feature_version=args.feature_version,
        resamples=args.resamples,
        seed=args.seed,
        effects=effects,
        q_values=q_by_key,
    )
    markdown, payload = write_stats_report(result, args.report_dir)
    _print_stats_summary(result, markdown, payload)

    # P6.4: promote each spec from its per-split evidence and append history.
    # P6.5/P6.7: precision comes from persisted, blinded audits when present.
    promotion_run = f"promo-{computed_at.strftime('%Y%m%dT%H%M%SZ')}"
    audit_precision = _audit_precision_by_spec(repositories)
    promotions: list[PromotionDecision] = []
    for spec in specs:
        precision, all_unknown = audit_precision.get((spec.spec_id, spec.version), (None, False))
        decision = promote_spec(
            spec=spec,
            dev=stat_results.get((spec.spec_id, spec.version, DatasetSplit.DEV)),
            validation=stat_results.get((spec.spec_id, spec.version, DatasetSplit.VALIDATION)),
            test=stat_results.get((spec.spec_id, spec.version, DatasetSplit.TEST)),
            precision=precision,
            audit_all_unknown=all_unknown,
        )
        validated = decision.to_validated_precondition(valid_from=computed_at)
        repositories.stats.save_validated(validated)
        repositories.stats.save_promotion_history(promotion_run, validated, computed_at=computed_at)
        promotions.append(decision)
    _print_promotion_summary(promotions, promotion_run)
    return 0


def _rule_text(spec) -> str:
    rule = spec.rule
    value = "" if rule.value is None else f" {rule.value!r}"
    return f"{rule.field} {rule.op.value}{value}"


def _citation_passages(spec) -> tuple[list[str], list[str]]:
    passages: list[str] = []
    evidence_ids: list[str] = []
    for index, citation in enumerate(spec.citations):
        text = "\n".join(part for part in (citation.title, citation.quote, spec.rationale) if part)
        passages.append(text)
        evidence_ids.append(citation.citation_id or f"citation-{spec.spec_id}-{index}")
    if not passages:
        passages = [spec.rationale]
    return passages, evidence_ids


async def _live_passages(
    search: SearchAdapter,
    fetch: FetchAdapter,
    *,
    spec,
    game,
) -> tuple[list[str], list[str]]:
    query = f"{spec.title} college football"
    try:
        hits = await search.search(query, count=3)
    except Exception as exc:  # agent boundary: degrade to no evidence
        print(f"audit: search failed for {spec.spec_id}: {exc}", file=sys.stderr)
        return [], []
    passages: list[str] = []
    evidence_ids: list[str] = []
    for hit in hits:
        if (
            hit.published_at is not None
            and game is not None
            and game.kickoff_utc is not None
            and hit.published_at >= game.kickoff_utc
        ):
            continue
        try:
            page = await fetch.fetch(
                hit.url,
                published_at=hit.published_at,
                kind="audit_passage",
                title=hit.title,
            )
        except Exception as exc:  # agent boundary: one bad page must not stop the audit
            print(f"audit: fetch failed for {hit.url}: {exc}", file=sys.stderr)
            continue
        passages.append(page.text[:1500])
        if page.evidence_id:
            evidence_ids.append(page.evidence_id)
        if len(passages) >= 3:
            break
    return passages, evidence_ids


async def _audit_stage_async(args: argparse.Namespace) -> int:
    clock = SystemClock()
    database = Database(args.db)
    database.initialize()
    repositories = Repositories(database)
    settings = get_settings()

    specs = repositories.specs.list(active_only=True)
    if not specs:
        print("no active precondition specs; run `--stage research` first", file=sys.stderr)
        return 1
    active_keys = {(spec.spec_id, spec.version) for spec in specs}
    pool = [
        ref
        for ref in audit_refs_from_analysis_rows(
            repositories.stats.analysis_rows(args.feature_version)
        )
        if (ref.spec_id, ref.spec_version) in active_keys
    ]
    sample = stratified_sample(pool, n=args.audit_size, seed=args.audit_seed)
    if not sample:
        print("no evaluable labeled games to audit; run `--stage label` first", file=sys.stderr)
        return 1

    if args.dry_run:
        by_stratum: dict[tuple[str, int, bool], int] = {}
        for ref in sample:
            by_stratum[ref.stratum] = by_stratum.get(ref.stratum, 0) + 1
        print(
            f"audit dry-run: requested {args.audit_size} · realised {len(sample)} · "
            f"seed {args.audit_seed}"
        )
        for (spec_id, version, label), count in sorted(by_stratum.items()):
            print(f"  {spec_id}@{version} label={int(label)}: {count}")
        return 0

    if not settings.has_arc:
        print(
            "audit needs an adjudicator LLM; set VT_ARC_API_KEY or use --dry-run",
            file=sys.stderr,
        )
        return 1

    spec_by_key = {(spec.spec_id, spec.version): spec for spec in specs}
    adjudicator = Adjudicator(
        LlmClient(model=settings.vt_arc_adjudicator_model, clock=clock),
    )
    search = SearchAdapter(clock=clock)
    fetch = FetchAdapter(clock=clock)

    generated_at = clock.now()
    cases: list[AuditCase] = []
    for index, ref in enumerate(sample):
        spec = spec_by_key[(ref.spec_id, ref.spec_version)]
        game = repositories.games.get(ref.game_id)
        if args.live_evidence:
            passages, evidence_ids = await _live_passages(search, fetch, spec=spec, game=game)
        else:
            passages, evidence_ids = _citation_passages(spec)

        try:
            result = await adjudicator.adjudicate(
                claim=spec.title,
                rule_text=_rule_text(spec),
                passages=passages,
                seed=args.audit_seed + index,
            )
            adjudication = result.adjudication
            quote = result.quote
        except Exception as exc:  # agent boundary: an LLM fault is an UNKNOWN, not a crash
            print(
                f"audit: adjudication failed for {ref.spec_id}/{ref.game_id}: {exc}",
                file=sys.stderr,
            )
            adjudication = Adjudication.UNKNOWN
            quote = None

        digest = stable_hash(["audit", ref.spec_id, ref.spec_version, ref.game_id, args.audit_seed])
        repositories.labels.save_audit(
            LabelAudit(
                audit_id=f"audit-{digest[:26]}",
                spec_id=ref.spec_id,
                spec_version=ref.spec_version,
                game_id=ref.game_id,
                sampled=True,
                adjudication=adjudication,
                evidence_ids=evidence_ids,
                quote=quote,
                auditor=adjudicator.name,
                created_at=generated_at,
            )
        )
        cases.append(
            AuditCase(
                label=ref.label,
                adjudication=adjudication,
                planted_positive=ref.label,
            )
        )

    report = AuditReport(
        generated_at=generated_at,
        seed=args.audit_seed,
        requested=args.audit_size,
        sample=sample,
        cases=cases,
        metrics_by_spec=metrics_by_spec(sample, cases),
    )
    markdown, path = write_audit_report(report, args.report_dir)
    print(markdown)
    print(f"report: {path}")
    overall = report.overall
    print(
        f"audit: n={overall.n} unknown={overall.unknown} "
        f"precision={overall.precision} recall={overall.recall}"
    )
    return 0


def build_audit_stage(args: argparse.Namespace) -> int:
    return asyncio.run(_audit_stage_async(args))


def _print_promotion_summary(promotions: list[PromotionDecision], run_id: str) -> None:
    counts = {"validated": 0, "provisional": 0, "rejected": 0}
    for decision in promotions:
        counts[decision.status.value] += 1
    print(
        f"promotions: {counts['validated']} validated · "
        f"{counts['provisional']} provisional · {counts['rejected']} rejected "
        f"(run {run_id})"
    )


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
    if args.stage == "audit":
        return build_audit_stage(args)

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
    gate = None
    if getattr(provider, "needs_extraction", False) and not args.no_evidence_checks:
        # Prose research is only checked against the corpus when it can actually
        # produce a rule; seeded/offline runs stay deterministic and network-free.
        gate = OperationalizabilityGate(
            available,
            evidence=CorpusEvidence(
                repositories,
                feature_version=args.feature_version,
                link_checker=HttpLinkChecker(),
            ),
        )
    orchestrator = ResearchOrchestrator(
        context,
        provider,
        catalog,
        gate=gate,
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
                keep_active_on_reject=args.keep_active_on_reject,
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
