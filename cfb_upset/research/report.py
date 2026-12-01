"""P4 gate evidence: per-candidate research outcomes and their citations.

The report is written next to the P2/P3 reports so the phase can be audited
without reading the database. It is deliberately explicit about the three
possible outcomes: ``active`` (a persisted, promoted spec), ``rejected`` (a
stored row with a reason), and ``duplicate`` (a stored rejection merged into a
better-supported identical rule).
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cfb_upset.contracts import Citation, RuleSpec

_ACTIVE = "active"
_REJECTED = "rejected"
_DUPLICATE = "duplicate"


@dataclass(frozen=True)
class CandidateResult:
    """The persisted outcome for exactly one catalog candidate."""

    candidate_key: str
    title: str
    status: str
    provider: str
    reason: str | None = None
    spec_id: str | None = None
    version: int | None = None
    rule: RuleSpec | None = None
    citations: list[Citation] = field(default_factory=list)
    duplicate_of: str | None = None

    @property
    def active(self) -> bool:
        return self.status == _ACTIVE

    def as_dict(self) -> dict[str, Any]:
        return {
            "candidate_key": self.candidate_key,
            "title": self.title,
            "status": self.status,
            "provider": self.provider,
            "reason": self.reason,
            "spec_id": self.spec_id,
            "version": self.version,
            "rule": self.rule.model_dump(mode="json") if self.rule is not None else None,
            "citations": [citation.model_dump(mode="json") for citation in self.citations],
            "duplicate_of": self.duplicate_of,
        }


@dataclass(frozen=True)
class ResearchRunReport:
    """Aggregate evidence for one ``build_preconditions`` run."""

    generated_at: datetime
    catalog_version: str
    provider_mode: str
    feature_version: str
    worker_count: int
    bump: bool
    research_calls: int
    available_fields: int
    results: list[CandidateResult]

    @property
    def counts(self) -> dict[str, int]:
        counter = Counter(result.status for result in self.results)
        return {
            "candidates": len(self.results),
            "active": counter.get(_ACTIVE, 0),
            "rejected": counter.get(_REJECTED, 0),
            "duplicates": counter.get(_DUPLICATE, 0),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "catalog_version": self.catalog_version,
            "provider_mode": self.provider_mode,
            "feature_version": self.feature_version,
            "worker_count": self.worker_count,
            "bump": self.bump,
            "research_calls": self.research_calls,
            "available_fields": self.available_fields,
            "counts": self.counts,
            "results": [result.as_dict() for result in self.results],
        }

    def to_markdown(self) -> str:
        counts = self.counts
        lines = [
            f"# P4 research report — {self.generated_at.strftime('%Y-%m-%d %H:%M UTC')}",
            "",
            f"- catalog: `{self.catalog_version}`",
            f"- provider mode: `{self.provider_mode}`",
            f"- feature version: `{self.feature_version}` (`{self.available_fields}` fields available)",
            f"- workers: {self.worker_count}",
            f"- bump: {'yes' if self.bump else 'no'}",
            f"- research calls: {self.research_calls} "
            f"(exactly 1 per candidate: {'PASS' if self.research_calls == counts['candidates'] else 'FAIL'})",
            "",
            (
                f"**{counts['candidates']} candidates** · "
                f"{counts['active']} active · {counts['rejected']} rejected · "
                f"{counts['duplicates']} duplicate"
            ),
            "",
            "## Candidates",
            "",
            "| candidate | status | spec | rule | citations | reason |",
            "| --- | --- | --- | --- | ---: | --- |",
        ]
        for result in self.results:
            spec = (
                f"`{result.spec_id}` v{result.version}"
                if result.spec_id and result.version is not None
                else "—"
            )
            lines.append(
                "| {candidate} | {status} | {spec} | {rule} | {citations} | {reason} |".format(
                    candidate=_cell(result.candidate_key),
                    status=result.status,
                    spec=spec,
                    rule=_cell(_rule_text(result.rule)),
                    citations=len(result.citations),
                    reason=_cell(result.reason or ""),
                )
            )

        duplicates = [result for result in self.results if result.status == _DUPLICATE]
        lines.extend(["", "## Duplicate merges", ""])
        if duplicates:
            for result in duplicates:
                lines.append(
                    f"- `{result.candidate_key}` → `{result.duplicate_of or 'unknown'}`: "
                    f"{result.reason or 'identical canonical rule'}"
                )
        else:
            lines.append("No duplicate canonical rules were found.")

        lines.extend(["", "## Citations", ""])
        for result in self.results:
            lines.append(f"### `{result.candidate_key}`")
            if result.citations:
                for citation in result.citations:
                    lines.append(f"- {citation.title} — {citation.url}")
            else:
                lines.append("- (none reported)")
            lines.append("")

        return "\n".join(lines).rstrip() + "\n"


def write_research_report(
    report: ResearchRunReport,
    directory: str | Path = "reports",
    *,
    prefix: str = "research",
) -> tuple[Path, Path]:
    """Write the markdown and JSON evidence files and return their paths."""

    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    stamp = report.generated_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    markdown = target / f"{prefix}_{stamp}.md"
    payload = target / f"{prefix}_{stamp}.json"
    markdown.write_text(report.to_markdown(), encoding="utf-8")
    payload.write_text(
        json.dumps(report.as_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return markdown, payload


def _rule_text(rule: RuleSpec | None) -> str:
    if rule is None:
        return "—"
    if rule.op.value == "between":
        text = f"{rule.field} {rule.op.value} {rule.value}–{rule.value2}"
    elif rule.op.value in {"is_true", "is_false", "in", "not_in"}:
        text = (
            f"{rule.field} {rule.op.value} {rule.value if rule.value is not None else ''}".strip()
        )
    else:
        text = f"{rule.field} {rule.op.value} {rule.value}"
    if rule.units:
        text += f" {rule.units}"
    return text


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ")


__all__ = [
    "CandidateResult",
    "ResearchRunReport",
    "write_research_report",
]
