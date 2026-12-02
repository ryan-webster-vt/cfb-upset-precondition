"""Normalise a provider answer into the ``ResearchReport`` contract.

The research provider is responsible for *finding* material; the extractor is
responsible for *shaping* it into the one contract the orchestrator accepts. A
seeded provider already returns structured JSON, so it uses the deterministic
pass-through. An MCP/LLM provider can use ``LlmResearchExtractor``, which is
constrained to ``ResearchDraft`` and gets exactly one repair attempt through the
existing JSON-only LLM adapter.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any, Protocol

from pydantic import Field, model_validator

from cfb_upset.contracts import (
    Citation,
    ResearchBrief,
    ResearchReport,
    RuleSpec,
    StrictModel,
)
from cfb_upset.errors import ContractError
from cfb_upset.research.mcp_provider import url_is_truncated


class ResearchDraft(StrictModel):
    """The JSON shape an LLM extractor must return.

    It is a draft, not a report: the orchestrator supplies the immutable
    metadata (report id, candidate key, provider, timestamp) so the model cannot
    rename the candidate or claim a different provider.
    """

    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    proposed_rule: RuleSpec | None = None
    required_fields: list[str] = Field(default_factory=list)
    citations: list[Citation] = Field(default_factory=list)
    reported_effect_sizes: dict[str, Any] = Field(default_factory=dict)
    rejection_reason: str | None = None

    @model_validator(mode="after")
    def _rule_or_rejection(self) -> ResearchDraft:
        if self.proposed_rule is None and not self.rejection_reason:
            raise ValueError("an extraction must include a rule or a rejection_reason")
        if self.proposed_rule is not None:
            if self.proposed_rule.field not in self.required_fields:
                # Implied by the rule itself; normalise instead of punishing a
                # model that copied the schema example verbatim.
                self.required_fields = [self.proposed_rule.field, *self.required_fields]
        return self


class Extractor(Protocol):
    """A pure-ish step from provider report to final report."""

    async def extract(self, brief: ResearchBrief, report: ResearchReport) -> ResearchReport: ...


class PassThroughExtractor:
    """Deterministic extractor for providers that already return the contract."""

    async def extract(self, brief: ResearchBrief, report: ResearchReport) -> ResearchReport:
        return report


class LlmResearchExtractor:
    """Constrain a prose answer to ``ResearchDraft`` with one repair attempt."""

    def __init__(self, llm: Any, *, allowed_fields: Iterable[str]) -> None:
        self.llm = llm
        self.allowed_fields = sorted(set(allowed_fields))

    async def extract(self, brief: ResearchBrief, report: ResearchReport) -> ResearchReport:
        system = (
            "You normalise college-football research into one deterministic rule. "
            "Return ONLY a JSON object matching the requested schema. Do not explain "
            "your reasoning. Use only the allowed field names. A numeric operator "
            "(gt, ge, lt, le, between) needs a finite numeric threshold and units. "
            "Every citation title must name the league it covers (CFB, NFL, or other). "
            "Put any reported numeric effect on upset probability in reported_effect_sizes "
            "as a signed risk_diff, and prefer the threshold measured in college football. "
            "If the material cannot be encoded as one rule over an allowed field, "
            "set proposed_rule to null and give a specific rejection_reason."
        )
        user = json.dumps(
            {
                "brief": brief.model_dump(mode="json"),
                "provider_report": report.model_dump(mode="json"),
                "allowed_fields": self.allowed_fields,
                "operators": [
                    "gt",
                    "ge",
                    "lt",
                    "le",
                    "eq",
                    "ne",
                    "in",
                    "not_in",
                    "between",
                    "is_true",
                    "is_false",
                ],
                "schema": {
                    "title": "string",
                    "summary": "string",
                    "proposed_rule": {
                        "field": "one allowed field",
                        "op": "one operator",
                        "value": "number/list/boolean as appropriate",
                        "value2": "number for between, else null",
                        "units": "string",
                        "missing_policy": "unknown|false",
                    },
                    "required_fields": ["the same value as proposed_rule.field"],
                    "citations": [{"title": "string", "url": "https://...", "source": "string"}],
                    "reported_effect_sizes": {},
                    "rejection_reason": "string|null",
                },
            },
            sort_keys=True,
        )
        draft = await self.llm.chat_json(
            system=system,
            user=user,
            response_model=ResearchDraft,
            max_tokens=1500,
            temperature=0.0,
            repair=True,
        )
        rule = draft.proposed_rule
        required = [
            field
            for field in draft.required_fields
            if field in self.allowed_fields or (rule is not None and field == rule.field)
        ]
        if rule is not None and rule.field not in required:
            required.insert(0, rule.field)
        # The extractor may legitimately add citations, but it must not delete
        # the sources the research provider actually found.
        citations: list[Citation] = []
        seen: set[str] = set()
        for citation in [*draft.citations, *report.citations]:
            if citation.url in seen or url_is_truncated(citation.url):
                continue
            citations.append(citation)
            seen.add(citation.url)
        try:
            return ResearchReport(
                report_id=report.report_id,
                candidate_key=report.candidate_key,
                provider=report.provider,
                title=draft.title,
                summary=draft.summary,
                proposed_rule=rule,
                required_fields=required,
                citations=citations,
                reported_effect_sizes=(draft.reported_effect_sizes or report.reported_effect_sizes),
                raw_text=report.raw_text,
                rejection_reason=draft.rejection_reason,
                created_at=report.created_at,
            )
        except Exception as exc:  # pydantic ValidationError -> typed contract error
            raise ContractError(f"extracted research report is invalid: {exc}") from exc


__all__ = ["Extractor", "LlmResearchExtractor", "PassThroughExtractor", "ResearchDraft"]
