"""P6.5 label-audit sampling and reporting (§8.5, R30).

The audit drains a **stratified** sample of ``spec × label`` pairs with a fixed
seed, so the sample is reproducible and both precondition-holds and
precondition-does-not-hold games are represented. Adjudication is done by the
blinded :class:`cfb_upset.agents.adjudicator.Adjudicator`; this module never
sees a model name or the deterministic label while building a prompt, and only
re-attaches the truth when the orchestrator computes precision/recall.

The report states the requested and realised sample size, precision/recall with
Wilson intervals, and the UNKNOWN count. A spec with no usable (non-UNKNOWN)
adjudications has no measured precision and therefore cannot be promoted to
``validated``.
"""

from __future__ import annotations

import json
import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from cfb_upset.domain.calibration import (
    AuditCase,
    AuditMetrics,
    WilsonInterval,
    audit_metrics,
)

DEFAULT_AUDIT_SEED = 20260101
DEFAULT_AUDIT_SIZE = 50


def _utc_iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class AuditCaseRef:
    """One candidate ``(spec, game)`` pair with its deterministic label."""

    spec_id: str
    spec_version: int
    game_id: str
    label: bool

    @property
    def stratum(self) -> tuple[str, int, bool]:
        return self.spec_id, self.spec_version, self.label


def _quotas(groups: dict[tuple[str, int, bool], list[AuditCaseRef]], n: int) -> dict[Any, int]:
    """Allocate ``n`` draws across strata, proportionally with a floor of 1.

    When ``n`` cannot cover every stratum, the largest strata win (ties broken by
    stratum key) so the sample stays deterministic even though it is partial.
    """

    keys = sorted(groups, key=lambda key: (-len(groups[key]), key))
    if n >= len(keys):
        quota = {key: 1 for key in keys}
        remaining = n - len(keys)
        sizes = {key: len(groups[key]) - 1 for key in keys}
        total = sum(sizes.values())
        if remaining > 0 and total > 0:
            exact = {key: remaining * sizes[key] / total for key in keys}
            floors = {key: int(exact[key]) for key in keys}
            leftover = remaining - sum(floors.values())
            # Largest-remainder, with a deterministic tie-break.
            order = sorted(keys, key=lambda key: (-(exact[key] - floors[key]), key))
            for key in order[:leftover]:
                floors[key] += 1
            for key in keys:
                quota[key] += floors[key]
    else:
        quota = {key: 0 for key in keys}
        for key in keys[:n]:
            quota[key] = 1
    # Never draw more than a stratum contains.
    return {key: min(quota[key], len(groups[key])) for key in keys}


def stratified_sample(
    pool: list[AuditCaseRef],
    *,
    n: int = DEFAULT_AUDIT_SIZE,
    seed: int = DEFAULT_AUDIT_SEED,
) -> list[AuditCaseRef]:
    """Return a deterministic ``spec × label`` stratified sample."""

    if n <= 0 or not pool:
        return []

    groups: dict[tuple[str, int, bool], list[AuditCaseRef]] = defaultdict(list)
    for case in pool:
        groups[case.stratum].append(case)

    rng = random.Random(seed)
    for key in sorted(groups):
        groups[key].sort(key=lambda case: case.game_id)
        rng.shuffle(groups[key])

    quota = _quotas(groups, min(n, len(pool)))
    chosen: list[AuditCaseRef] = []
    for key in sorted(groups):
        chosen.extend(groups[key][: quota[key]])
    # The draw inside a stratum is seeded, but present the sample in a stable
    # order so reports and persisted audits diff cleanly between runs.
    chosen.sort(key=lambda case: (case.spec_id, case.spec_version, case.game_id))
    return chosen


@dataclass(frozen=True)
class AuditReport:
    """Everything §8.5 requires the audit report to state."""

    generated_at: datetime
    seed: int
    requested: int
    sample: list[AuditCaseRef]
    cases: list[AuditCase]
    metrics_by_spec: dict[tuple[str, int], AuditMetrics]

    @property
    def overall(self) -> AuditMetrics:
        return audit_metrics(self.cases)

    def as_dict(self) -> dict[str, Any]:
        overall = self.overall
        return {
            "generated_at": _utc_iso(self.generated_at),
            "seed": self.seed,
            "requested": self.requested,
            "sample_size": len(self.sample),
            "unknown": overall.unknown,
            "overall": overall.as_dict(),
            "per_spec": {
                f"{spec_id}@{version}": metrics.as_dict()
                for (spec_id, version), metrics in sorted(self.metrics_by_spec.items())
            },
        }


def metrics_by_spec(
    sample: list[AuditCaseRef],
    cases: list[AuditCase],
) -> dict[tuple[str, int], AuditMetrics]:
    """Group adjudicated cases by spec and compute each spec's metrics."""

    if len(sample) != len(cases):
        raise ValueError("each sampled case must have exactly one adjudication")
    grouped: dict[tuple[str, int], list[AuditCase]] = defaultdict(list)
    for ref, case in zip(sample, cases, strict=True):
        grouped[(ref.spec_id, ref.spec_version)].append(case)
    return {key: audit_metrics(value) for key, value in grouped.items()}


def _fmt(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def _fmt_ci(interval: WilsonInterval | None) -> str:
    if interval is None:
        return "n/a"
    return f"[{interval.low:.3f}, {interval.high:.3f}]"


def write_audit_report(
    report: AuditReport,
    report_dir: str | Path = "reports",
    *,
    prefix: str = "label_audit",
) -> tuple[str, Path]:
    """Write ``label_audit_<ts>.{md,json}`` and return the markdown + path."""

    directory = Path(report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = report.generated_at.strftime("%Y%m%dT%H%M%SZ")
    payload_path = directory / f"{prefix}_{stamp}.json"
    markdown_path = directory / f"{prefix}_{stamp}.md"
    payload = report.as_dict()
    payload_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    overall = report.overall
    lines = [
        f"# Label audit — {stamp}",
        "",
        "Blinded adjudication of a stratified `spec × label` sample (§8.5, R30).",
        "",
        f"- requested: **{report.requested}** · realised: **{len(report.sample)}**",
        f"- seed: `{report.seed}`",
        f"- UNKNOWN adjudications: **{overall.unknown}** of {overall.n}",
        f"- overall precision: **{_fmt(overall.precision)}** " f"{_fmt_ci(overall.precision_ci)}",
        f"- overall recall: **{_fmt(overall.recall)}** {_fmt_ci(overall.recall_ci)}",
        f"- planted-positive recall: **{_fmt(overall.planted_recall)}** "
        f"({overall.planted_recalled}/{overall.planted_positive})",
        "",
        "## Per spec",
        "",
        "| spec | version | n | unknown | precision | precision 95% CI | recall | recall 95% CI |",
        "| --- | ---: | ---: | ---: | ---: | --- | ---: | --- |",
    ]
    for (spec_id, version), metrics in sorted(report.metrics_by_spec.items()):
        lines.append(
            f"| {spec_id} | {version} | {metrics.n} | {metrics.unknown} | "
            f"{_fmt(metrics.precision)} | {_fmt_ci(metrics.precision_ci)} | "
            f"{_fmt(metrics.recall)} | {_fmt_ci(metrics.recall_ci)} |"
        )
    lines.extend(
        [
            "",
            "A spec with precision < 0.80 (or no non-UNKNOWN adjudications) is "
            "ineligible for `validated` regardless of its statistics.",
            "",
            f"JSON payload: `{payload_path.name}`",
            "",
        ]
    )
    markdown = "\n".join(lines)
    markdown_path.write_text(markdown, encoding="utf-8")
    return markdown, markdown_path


def audit_refs_from_analysis_rows(rows: list[Any]) -> list[AuditCaseRef]:
    """Adapt ``StatsRepository.analysis_rows`` to the audit candidate pool."""

    refs: list[AuditCaseRef] = []
    seen: set[tuple[str, int, str]] = set()
    for row in rows:
        key = (row.spec_id, row.spec_version, row.game_id)
        if key in seen:
            continue
        seen.add(key)
        refs.append(
            AuditCaseRef(
                spec_id=row.spec_id,
                spec_version=row.spec_version,
                game_id=row.game_id,
                label=bool(row.holds),
            )
        )
    return refs


__all__ = [
    "DEFAULT_AUDIT_SEED",
    "DEFAULT_AUDIT_SIZE",
    "AuditCaseRef",
    "AuditReport",
    "audit_refs_from_analysis_rows",
    "metrics_by_spec",
    "stratified_sample",
    "write_audit_report",
]
