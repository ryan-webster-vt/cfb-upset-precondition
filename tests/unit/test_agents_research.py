"""Research workers and orchestrator: one call, gate, dedupe, versions."""

from __future__ import annotations

import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cfb_upset.adapters.deep_research import DeepResearchAdapter, McpClient
from cfb_upset.adapters.llm import LlmClient
from cfb_upset.adapters.transport import FixtureTransport
from cfb_upset.agents import AgentContext
from cfb_upset.agents.research_orchestrator import ResearchOptions, ResearchOrchestrator
from cfb_upset.agents.research_worker import ResearchWorker
from cfb_upset.contracts import Citation, ResearchBrief, ResearchReport, RuleOp, RuleSpec
from cfb_upset.errors import PermanentProviderError
from cfb_upset.ids import Clock, FrozenClock
from cfb_upset.observability.budget import Budget
from cfb_upset.observability.trace import InMemoryTrace
from cfb_upset.research.catalog import Candidate, CandidateCatalog, CatalogResearchProvider
from cfb_upset.research.extraction import LlmResearchExtractor, PassThroughExtractor
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories, StoredFeature

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def _citation(index: int = 1) -> Citation:
    return Citation(title=f"Source {index}", url=f"https://example.com/source-{index}")


def _candidate(
    key: str,
    field: str,
    *,
    value: int | float = 5,
    citations: int = 1,
) -> Candidate:
    return Candidate(
        key=key,
        title=f"{key} title",
        definition=f"{key} definition",
        query=f"{key} query",
        proposed_rule=RuleSpec(field=field, op=RuleOp.LE, value=value, units="days"),
        required_fields=[field],
        citations=[_citation(index) for index in range(1, citations + 1)],
    )


def _prose_candidate(key: str = "prose_candidate") -> Candidate:
    return Candidate(
        key=key,
        title="Prose only",
        definition="A mechanism with no field in the corpus.",
        query="Can this be operationalized?",
        rejection_hint="No matching feature exists in features_v1.",
    )


def _catalog(*candidates: Candidate) -> CandidateCatalog:
    return CandidateCatalog(catalog_version="test-v1", candidates=list(candidates))


def _make_context(
    tmp_path: Path,
    *,
    worker_count: int = 2,
    feature_names: list[str] | None = None,
) -> tuple[AgentContext, Repositories]:
    database = Database(tmp_path / "cfb.db")
    database.initialize()
    repositories = Repositories(database)
    clock = FrozenClock(NOW)
    if feature_names:
        repositories.game_features.record_many(
            [
                StoredFeature(
                    game_id=f"game-{index}",
                    feature_name=name,
                    value=1.0,
                    known_at_utc=NOW,
                    feature_version="features_v1",
                )
                for index, name in enumerate(feature_names)
            ]
        )
    context = AgentContext.create(
        repositories,
        trace=InMemoryTrace(clock=clock),
        budget=Budget(name="test"),
        clock=clock,
        worker_count=worker_count,
    )
    return context, repositories


class CountingProvider:
    """Return seeded catalog reports and count one call per candidate."""

    mode = "counting_provider"

    def __init__(self, catalog: CandidateCatalog, clock: Clock) -> None:
        self.catalog = catalog
        self.clock = clock
        self.calls: Counter[str] = Counter()

    async def research(self, brief: ResearchBrief) -> ResearchReport:
        self.calls[brief.candidate_key] += 1
        return self.catalog.get(brief.candidate_key).seeded_report(
            provider=self.mode,
            created_at=self.clock.now(),
        )


class FailingProvider:
    mode = "failing_provider"

    async def research(self, brief: ResearchBrief) -> ResearchReport:
        raise PermanentProviderError("provider unavailable", provider=self.mode)


class RejectingProvider:
    """Return a valid report that the gate rejects (no rule)."""

    mode = "rejecting_provider"

    def __init__(self, clock: Clock) -> None:
        self.clock = clock

    async def research(self, brief: ResearchBrief) -> ResearchReport:
        return ResearchReport(
            report_id=f"reject-{brief.candidate_key}",
            candidate_key=brief.candidate_key,
            provider=self.mode,
            title=brief.title,
            summary="No encodable rule was found.",
            proposed_rule=None,
            rejection_reason="no operationalizable rule was found",
            created_at=self.clock.now(),
        )


async def test_four_candidates_end_to_end_with_exactly_one_call_each(tmp_path: Path) -> None:
    catalog = _catalog(
        _candidate("away_short_rest", "rest_days_away"),
        _candidate("away_long_travel", "travel_km_away", value=1500),
        _candidate("home_post_bye", "post_bye_home", value=1),
        _prose_candidate(),
    )
    context, repositories = _make_context(
        tmp_path,
        feature_names=["rest_days_away", "travel_km_away", "post_bye_home"],
    )
    provider = CountingProvider(catalog, context.clock)
    orchestrator = ResearchOrchestrator(context, provider, catalog, worker_count=2)

    outcome = await orchestrator.run()

    assert provider.calls == Counter(
        {
            "away_short_rest": 1,
            "away_long_travel": 1,
            "home_post_bye": 1,
            "prose_candidate": 1,
        }
    )
    assert outcome.report.research_calls == 4
    assert outcome.counts == {"candidates": 4, "active": 3, "rejected": 1, "duplicates": 0}
    assert len(outcome.active_specs) == 3
    assert repositories.specs.count() == 4
    assert len(repositories.specs.list()) == 3
    assert len(repositories.specs.list(active_only=True)) == 3
    rejected = [row for row in repositories.specs.list_all() if row.rejection_reason]
    assert len(rejected) == 1
    assert rejected[0].candidate_key == "prose_candidate"
    assert "No matching feature" in rejected[0].rejection_reason
    for spec in repositories.specs.list():
        assert spec.rule.field in spec.required_fields


async def test_mcp_provider_mode_is_recorded_with_the_same_contract_shape(
    tmp_path: Path,
) -> None:
    candidate = _candidate("away_short_rest", "rest_days_away")
    catalog = _catalog(candidate)
    context, repositories = _make_context(tmp_path, feature_names=["rest_days_away"])
    report = candidate.seeded_report(provider="mcp_deep_research", created_at=NOW)
    transport = FixtureTransport().add(
        "/mcp",
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {"structuredContent": report.model_dump(mode="json")},
        },
    )
    mcp = McpClient(transport, "https://mcp.example/rpc", clock=FrozenClock(NOW))
    provider = DeepResearchAdapter(
        provider="mcp",
        mcp=mcp,
        seeded=CatalogResearchProvider(catalog),
    )
    orchestrator = ResearchOrchestrator(context, provider, catalog, worker_count=1)

    outcome = await orchestrator.run()

    assert outcome.report.provider_mode == "mcp"
    assert outcome.counts == {"candidates": 1, "active": 1, "rejected": 0, "duplicates": 0}
    stored = repositories.specs.list_all()
    assert len(stored) == 1
    assert stored[0].source == "mcp_deep_research"
    assert stored[0].spec is not None


async def test_dedupe_keeps_the_better_supported_rule_and_stores_the_loser(
    tmp_path: Path,
) -> None:
    catalog = _catalog(
        _candidate("short_rest_one_citation", "rest_days_away", citations=1),
        _candidate("short_rest_two_citations", "rest_days_away", citations=2),
    )
    context, repositories = _make_context(tmp_path, feature_names=["rest_days_away"])
    provider = CountingProvider(catalog, context.clock)
    orchestrator = ResearchOrchestrator(context, provider, catalog, worker_count=2)

    outcome = await orchestrator.run()

    assert outcome.counts == {"candidates": 2, "active": 1, "rejected": 0, "duplicates": 1}
    active = repositories.specs.list(active_only=True)
    assert len(active) == 1
    assert active[0].candidate_key == "short_rest_two_citations"
    rows = repositories.specs.list_all()
    loser = next(row for row in rows if row.candidate_key == "short_rest_one_citation")
    assert loser.is_active is False
    assert loser.rejection_reason is not None
    assert "duplicate canonical rule" in loser.rejection_reason


async def test_bump_creates_version_two_and_leaves_version_one_readable(
    tmp_path: Path,
) -> None:
    catalog = _catalog(_candidate("away_short_rest", "rest_days_away"))
    context, repositories = _make_context(tmp_path, feature_names=["rest_days_away"])
    provider = CountingProvider(catalog, context.clock)
    orchestrator = ResearchOrchestrator(context, provider, catalog, worker_count=1)

    first = await orchestrator.run()
    assert first.active_specs[0].version == 1
    spec_id = first.active_specs[0].spec_id
    version_one = repositories.specs.get(spec_id, 1)
    assert version_one is not None

    second = await orchestrator.run()
    assert second.active_specs[0].version == 1
    assert repositories.specs.count() == 1

    bumped = await orchestrator.run(ResearchOptions(bump=True))
    assert bumped.active_specs[0].version == 2
    assert repositories.specs.latest_version(spec_id) == 2
    assert repositories.specs.count() == 2
    assert repositories.specs.get(spec_id, 1) == version_one
    version_two = repositories.specs.get(spec_id, 2)
    assert version_two is not None
    assert repositories.specs.is_active(spec_id, 1) is False
    assert repositories.specs.is_active(spec_id, 2) is True


async def test_provider_failure_is_persisted_as_a_rejection(tmp_path: Path) -> None:
    catalog = _catalog(_candidate("away_short_rest", "rest_days_away"))
    context, repositories = _make_context(tmp_path, feature_names=["rest_days_away"])
    orchestrator = ResearchOrchestrator(context, FailingProvider(), catalog, worker_count=1)

    outcome = await orchestrator.run()

    assert outcome.counts["rejected"] == 1
    rows = repositories.specs.list_all()
    assert len(rows) == 1
    assert rows[0].rejection_reason is not None
    assert "provider unavailable" in rows[0].rejection_reason
    assert repositories.specs.list(active_only=True) == []


async def test_provider_failure_keeps_the_previous_version_active(tmp_path: Path) -> None:
    catalog = _catalog(_candidate("away_short_rest", "rest_days_away"))
    context, repositories = _make_context(tmp_path, feature_names=["rest_days_away"])
    spec_id = "spec-away-short-rest"

    first = await ResearchOrchestrator(
        context, CountingProvider(catalog, context.clock), catalog, worker_count=1
    ).run()
    assert first.active_specs
    assert repositories.specs.is_active(spec_id, 1) is True

    failed = await ResearchOrchestrator(context, FailingProvider(), catalog, worker_count=1).run(
        ResearchOptions(bump=True)
    )

    # The failure is recorded for audit, but a failed call is not a finding:
    # the last good version must stay active.
    assert failed.counts["rejected"] == 1
    assert repositories.specs.latest_version(spec_id) == 2
    failed_row = next(row for row in repositories.specs.list_all() if row.version == 2)
    assert failed_row.rejection_reason is not None
    assert repositories.specs.is_active(spec_id, 1) is True
    assert repositories.specs.is_active(spec_id, 2) is False


async def test_keep_active_on_reject_preserves_the_baseline(tmp_path: Path) -> None:
    catalog = _catalog(_candidate("away_short_rest", "rest_days_away"))
    context, repositories = _make_context(tmp_path, feature_names=["rest_days_away"])
    spec_id = "spec-away-short-rest"

    first = await ResearchOrchestrator(
        context, CountingProvider(catalog, context.clock), catalog, worker_count=1
    ).run()
    assert first.active_specs
    assert repositories.specs.is_active(spec_id, 1) is True

    rejected = await ResearchOrchestrator(
        context, RejectingProvider(context.clock), catalog, worker_count=1
    ).run(ResearchOptions(bump=True, keep_active_on_reject=True))

    # The rejection is auditable, but the accepted baseline still screens.
    assert rejected.counts["rejected"] == 1
    assert repositories.specs.latest_version(spec_id) == 2
    rejected_row = next(row for row in repositories.specs.list_all() if row.version == 2)
    assert rejected_row.rejection_reason is not None
    assert repositories.specs.is_active(spec_id, 1) is True
    assert repositories.specs.is_active(spec_id, 2) is False


async def test_worker_passes_through_a_structured_report(tmp_path: Path) -> None:
    candidate = _candidate("away_short_rest", "rest_days_away")
    catalog = _catalog(candidate)
    context, _repositories = _make_context(tmp_path, feature_names=["rest_days_away"])
    provider = CountingProvider(catalog, context.clock)
    worker = ResearchWorker(context, provider, extractor=PassThroughExtractor())

    attempt = await worker.run(candidate)

    assert attempt.error is None
    assert attempt.report is not None
    assert provider.calls[candidate.key] == 1


def _response(content: str) -> dict[str, Any]:
    return {
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
    }


async def test_llm_extractor_repairs_once_and_returns_a_contract_report(
    tmp_path: Path,
) -> None:
    draft = {
        "title": "Extracted short rest",
        "summary": "Short rest raises upset risk.",
        "proposed_rule": {
            "field": "rest_days_away",
            "op": "le",
            "value": 5,
            "units": "days",
            "missing_policy": "unknown",
        },
        "required_fields": ["rest_days_away"],
        "citations": [{"title": "Source", "url": "https://example.com/extracted"}],
        "reported_effect_sizes": {"risk_diff": 0.03},
        "rejection_reason": None,
    }
    state = {"calls": 0}

    def first_is_bad(method: str, url: str, payload: Any) -> bool:
        state["calls"] += 1
        return state["calls"] == 1

    transport = FixtureTransport()
    transport.add(first_is_bad, _response("not json"))
    transport.add("/chat/completions", _response(json.dumps(draft)))
    client = LlmClient(
        transport,
        base_url="https://arc.example",
        api_key="test-key",
        model="test-model",
        clock=FrozenClock(NOW),
    )
    extractor = LlmResearchExtractor(client, allowed_fields=["rest_days_away"])
    candidate = _candidate("away_short_rest", "rest_days_away")
    brief = candidate.brief()
    original = candidate.seeded_report(created_at=NOW)

    report = await extractor.extract(brief, original)

    assert len(transport.calls) == 2
    assert report.title == "Extracted short rest"
    assert report.proposed_rule is not None
    assert report.proposed_rule.field == "rest_days_away"
    assert report.reported_effect_sizes == {"risk_diff": 0.03}
    assert report.provider == original.provider
