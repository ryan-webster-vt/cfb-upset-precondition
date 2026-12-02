"""Prose MCP provider: Deep Research text -> a contract-shaped draft report.

The Deep Research tool returns a written answer, not a ``ResearchReport``. This
provider keeps the one-call-per-candidate contract, captures the answer and its
URLs, and marks the report as *needing extraction*. The P4 ``LlmResearchExtractor``
then turns the prose into a rule or a specific rejection.
"""

from __future__ import annotations

import re
from typing import Any

from cfb_upset.adapters.deep_research import McpClient
from cfb_upset.contracts import Citation, ResearchBrief, ResearchReport
from cfb_upset.errors import PermanentProviderError
from cfb_upset.ids import Clock, SystemClock

_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
_MAX_SUMMARY = 2_000
_MAX_RAW = 12_000


def result_text(result: Any) -> str:
    """Extract readable text from an MCP ``tools/call`` result."""

    if isinstance(result, str):
        return result
    if not isinstance(result, dict):
        return ""
    parts: list[str] = []
    content = result.get("content")
    if isinstance(content, list):
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
    if not parts and isinstance(result.get("structuredContent"), dict):
        return str(result["structuredContent"])
    return "\n".join(parts).strip()


def result_is_error(result: Any) -> bool:
    return isinstance(result, dict) and bool(result.get("isError"))


def url_is_truncated(url: str) -> bool:
    """True when a provider clipped the URL (unbalanced parentheses)."""

    return url.count("(") != url.count(")")


def urls_as_citations(text: str, *, limit: int = 10) -> list[Citation]:
    citations: list[Citation] = []
    seen: set[str] = set()
    for match in _URL_RE.finditer(text):
        url = match.group(0).rstrip(".,;:")
        if url in seen:
            continue
        if url_is_truncated(url):
            continue  # truncated by the provider's text, not a resolvable citation
        seen.add(url)
        host = re.sub(r"^https?://(www\.)?", "", url).split("/", 1)[0]
        citations.append(Citation(title=host or url, url=url, source="deep_research"))
        if len(citations) >= limit:
            break
    return citations


class McpProseResearchProvider:
    """One Deep Research call per candidate; prose is shaped by the extractor."""

    mode = "mcp_deep_research"
    # The tool answers in prose, so the pipeline must run the LLM extractor even
    # when the caller did not pass --extract-llm.
    needs_extraction = True

    def __init__(
        self,
        mcp: McpClient,
        *,
        tool_name: str = "deep_research",
        clock: Clock | None = None,
    ) -> None:
        self.mcp = mcp
        self.tool_name = tool_name
        self.clock = clock or SystemClock()

    async def aclose(self) -> None:
        """Close the HTTP transport that owns the bridge connection."""

        close = getattr(self.mcp.transport, "aclose", None)
        if close is not None:
            await close()

    async def research(self, brief: ResearchBrief) -> ResearchReport:
        result = await self.mcp.call_tool(self.tool_name, {"question": self.question(brief)})
        text = result_text(result)
        if result_is_error(result):
            raise PermanentProviderError(
                f"deep research tool failed: {text or 'no detail'}", provider=self.mode
            )
        if not text.strip():
            raise PermanentProviderError(
                "deep research returned an empty answer", provider=self.mode
            )
        return ResearchReport(
            report_id=f"mcp-{brief.candidate_key}",
            candidate_key=brief.candidate_key,
            provider=self.mode,
            title=brief.title,
            summary=text[:_MAX_SUMMARY],
            citations=urls_as_citations(text),
            raw_text=text[:_MAX_RAW],
            rejection_reason="deep research returned prose; extraction is required",
            created_at=self.clock.now(),
        )

    @staticmethod
    def question(brief: ResearchBrief) -> str:
        """Give the agent the brief plus the output contract it must satisfy."""

        lines = [
            "Scope: answer only for American football. Prefer NCAA Division I FBS "
            "college-football studies, or analyses of college-football data for 2021-2025. "
            "NFL studies may support the mechanism, but state the league of every source "
            "and give the threshold as measured in college football. Never cite NBA, WNBA, "
            "soccer or other sports; if no American-football evidence exists, say so "
            "explicitly instead of substituting another sport.",
            brief.query,
            f"Context: {brief.definition}",
        ]
        if brief.threshold_hints:
            lines.append("Threshold hints: " + "; ".join(brief.threshold_hints))
        if brief.moderators:
            lines.append("Moderators: " + "; ".join(brief.moderators))
        if brief.counter_evidence:
            lines.append("Counter-evidence to address: " + "; ".join(brief.counter_evidence))
        lines.append(
            "Report the evidence with numeric effect sizes and source URLs. For every "
            "source, name its league (CFB, NFL, or other). State whether "
            "the effect holds after controlling for team strength and home advantage, and "
            "give one concrete threshold that could be tested on historical games."
        )
        return "\n\n".join(lines)


__all__ = [
    "McpProseResearchProvider",
    "result_is_error",
    "result_text",
    "urls_as_citations",
]
