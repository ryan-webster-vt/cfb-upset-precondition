"""Prose MCP provider: one call, URL capture, and LLM extraction wiring."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from cfb_upset.adapters.deep_research import McpClient
from cfb_upset.adapters.llm import LlmClient
from cfb_upset.adapters.transport import FixtureTransport
from cfb_upset.config import get_settings
from cfb_upset.contracts import ResearchBrief
from cfb_upset.domain.rules import FIELD_REGISTRY
from cfb_upset.ids import FrozenClock
from cfb_upset.pipelines.build_preconditions import build_parser, build_provider
from cfb_upset.research.catalog import CandidateCatalog
from cfb_upset.research.extraction import LlmResearchExtractor
from cfb_upset.research.mcp_provider import McpProseResearchProvider, result_text

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
CATALOG = CandidateCatalog.from_yaml("configs/preconditions/candidates.yaml")


def _brief() -> ResearchBrief:
    return CATALOG.get("away_short_rest").brief()


def _prose_result(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _rpc_result(result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


async def test_prose_provider_keeps_one_call_and_captures_citations() -> None:
    transport = FixtureTransport().add(
        "/mcp",
        _rpc_result(
            _prose_result(
                "Short rest raises upset risk (RD +4.1pp). "
                "See https://www.espn.com/college-football/ and https://example.org/study. "
                "Truncated: https://www.cell.com/heliyon/fulltext/S2405-8440(22"
            )
        ),
    )
    mcp = McpClient(transport, "http://bridge.local/mcp", clock=FrozenClock(NOW))
    provider = McpProseResearchProvider(mcp, clock=FrozenClock(NOW))

    report = await provider.research(_brief())

    assert len(transport.calls) == 1
    assert report.provider == "mcp_deep_research"
    assert report.rejection_reason is not None  # prose must pass the extractor
    assert [citation.url for citation in report.citations] == [
        "https://www.espn.com/college-football/",
        "https://example.org/study",
    ]
    assert "Short rest raises upset risk" in report.summary


async def test_prose_provider_marks_tool_errors() -> None:
    transport = FixtureTransport().add(
        "/mcp",
        _rpc_result({"content": [{"type": "text", "text": "browser crashed"}], "isError": True}),
    )
    mcp = McpClient(transport, "http://bridge.local/mcp", clock=FrozenClock(NOW))
    provider = McpProseResearchProvider(mcp, clock=FrozenClock(NOW))

    with pytest.raises(Exception, match="browser crashed"):
        await provider.research(_brief())


async def test_prose_report_is_extracted_into_a_rule() -> None:
    draft = {
        "title": "Away short rest",
        "summary": "Teams on five or fewer days rest are worse.",
        "proposed_rule": {
            "field": "rest_days_away",
            "op": "le",
            "value": 5,
            "units": "days",
            "missing_policy": "unknown",
        },
        "required_fields": ["rest_days_away"],
        "citations": [{"title": "ESPN", "url": "https://www.espn.com/college-football/"}],
        "reported_effect_sizes": {"risk_diff": 0.041},
        "rejection_reason": None,
    }
    transport = (
        FixtureTransport()
        .add(
            "/mcp",
            _rpc_result(
                _prose_result(
                    "Prose answer with https://www.espn.com/college-football/ "
                    "and https://example.org/study"
                )
            ),
        )
        .add(
            "/chat/completions",
            {
                "choices": [{"message": {"role": "assistant", "content": json.dumps(draft)}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
            },
        )
    )
    mcp = McpClient(transport, "http://bridge.local/mcp", clock=FrozenClock(NOW))
    prose = await McpProseResearchProvider(mcp, clock=FrozenClock(NOW)).research(_brief())
    llm = LlmClient(
        transport,
        base_url="https://arc.example",
        api_key="test-key",
        model="test-model",
        clock=FrozenClock(NOW),
    )
    extractor = LlmResearchExtractor(llm, allowed_fields=sorted(FIELD_REGISTRY))

    report = await extractor.extract(_brief(), prose)

    assert report.proposed_rule is not None
    assert report.proposed_rule.field == "rest_days_away"
    assert report.rejection_reason is None
    assert report.provider == "mcp_deep_research"
    assert [citation.url for citation in report.citations] == [
        "https://www.espn.com/college-football/",
        "https://example.org/study",
    ]
    assert len(transport.calls) == 2


def test_result_text_reads_content_blocks() -> None:
    assert result_text(_prose_result("hello")) == "hello"
    assert result_text("plain") == "plain"
    assert result_text({"content": []}) == ""


def test_cli_builds_prose_provider_when_endpoint_is_configured(monkeypatch) -> None:
    monkeypatch.setenv("DEEP_RESEARCH_BASE_URL", "http://127.0.0.1:8765/mcp")
    get_settings.cache_clear()
    try:
        provider = build_provider(build_parser().parse_args([]), CATALOG)
        assert isinstance(provider, McpProseResearchProvider)
    finally:
        get_settings.cache_clear()
