"""Canonical P4 candidate catalog and the seeded-literature provider.

The catalog is the single source of truth for research briefs. It is deliberately
separate from the P3 feature registry: a candidate can be a sound research
question and still be rejected because ``features_v1`` cannot evaluate it. The
gate in :mod:`cfb_upset.research.gate` makes that distinction.

``CatalogResearchProvider`` implements the same ``research(brief)`` seam as the
MCP client, so the orchestrator and its counting tests do not care which
provider answered.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from cfb_upset.contracts import Citation, ResearchBrief, ResearchReport, RuleSpec
from cfb_upset.ids import Clock, SystemClock

DEFAULT_CATALOG_PATH = "configs/preconditions/candidates.yaml"


class Candidate(BaseModel):
    """One researched precondition candidate before the schema/availability gate."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    key: str = Field(min_length=1, pattern=r"^[a-z0-9_]+$")
    title: str = Field(min_length=1)
    definition: str = Field(min_length=1)
    query: str = Field(min_length=1)
    threshold_hints: list[str] = Field(default_factory=list)
    moderators: list[str] = Field(default_factory=list)
    counter_evidence: list[str] = Field(default_factory=list)
    proposed_rule: RuleSpec | None = None
    required_fields: list[str] = Field(default_factory=list)
    min_support: int = Field(default=30, ge=0)
    citations: list[Citation] = Field(default_factory=list)
    reported_effect_sizes: dict[str, Any] = Field(default_factory=dict)
    rejection_hint: str | None = None

    @model_validator(mode="after")
    def _check_operational_shape(self) -> Candidate:
        if self.proposed_rule is not None:
            if self.proposed_rule.field not in self.required_fields:
                raise ValueError("required_fields must include proposed_rule.field")
            if not self.citations:
                raise ValueError("an operational candidate must carry a citation")
        elif not self.rejection_hint:
            raise ValueError("a candidate without a proposed_rule needs rejection_hint")
        return self

    def brief(self) -> ResearchBrief:
        """Return the one-pass research brief sent to the provider."""

        return ResearchBrief(
            candidate_key=self.key,
            title=self.title,
            definition=self.definition,
            threshold_hints=list(self.threshold_hints),
            moderators=list(self.moderators),
            counter_evidence=list(self.counter_evidence),
            query=self.query,
        )

    def seeded_report(
        self,
        *,
        provider: str = "seeded_literature",
        created_at: datetime,
    ) -> ResearchReport:
        """Build a deterministic report for the seeded provider.

        ``created_at`` is supplied by the caller's clock so tests can freeze it.
        A rejected candidate still carries its proposed rule when one exists,
        which lets the gate record the exact proposal it refused.
        """

        return ResearchReport(
            report_id=f"research-{self.key}",
            candidate_key=self.key,
            provider=provider,
            title=self.title,
            summary=self.definition,
            proposed_rule=self.proposed_rule,
            required_fields=list(self.required_fields),
            citations=list(self.citations),
            reported_effect_sizes=dict(self.reported_effect_sizes),
            raw_text=f"Seeded catalog entry {self.key!r}",
            rejection_reason=None if self.proposed_rule is not None else self.rejection_hint,
            created_at=created_at,
        )


class CandidateCatalog(BaseModel):
    """A versioned, strictly validated list of candidates."""

    model_config = ConfigDict(extra="forbid")

    catalog_version: str = Field(min_length=1)
    candidates: list[Candidate] = Field(min_length=1)

    @model_validator(mode="after")
    def _keys_are_unique(self) -> CandidateCatalog:
        keys = [candidate.key for candidate in self.candidates]
        duplicates = sorted({key for key in keys if keys.count(key) > 1})
        if duplicates:
            raise ValueError(f"duplicate candidate keys: {duplicates}")
        return self

    @classmethod
    def from_yaml(cls, path: str | Path = DEFAULT_CATALOG_PATH) -> CandidateCatalog:
        payload = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return cls.model_validate(payload)

    def get(self, key: str) -> Candidate:
        for candidate in self.candidates:
            if candidate.key == key:
                return candidate
        raise KeyError(f"unknown candidate key {key!r}")

    def select(self, only: list[str] | None = None) -> list[Candidate]:
        """Return candidates in catalog order, optionally filtered by key."""

        if not only:
            return list(self.candidates)
        wanted = set(only)
        missing = sorted(wanted - {candidate.key for candidate in self.candidates})
        if missing:
            raise KeyError(f"unknown candidate keys: {missing}")
        return [candidate for candidate in self.candidates if candidate.key in wanted]


class CatalogResearchProvider:
    """Seeded-literature ``ResearchProvider`` backed by ``CandidateCatalog``.

    One ``research`` call per candidate is preserved: the method returns the
    catalog entry's report and never performs per-game work.
    """

    mode = "seeded_literature"

    def __init__(
        self,
        catalog: CandidateCatalog,
        *,
        clock: Clock | None = None,
    ) -> None:
        self.catalog = catalog
        self.clock = clock or SystemClock()

    async def research(self, brief: ResearchBrief) -> ResearchReport:
        candidate = self.catalog.get(brief.candidate_key)
        return candidate.seeded_report(created_at=self.clock.now())


__all__ = [
    "Candidate",
    "CandidateCatalog",
    "CatalogResearchProvider",
    "DEFAULT_CATALOG_PATH",
]
