"""Deterministic historical labeler (P5.2/P5.3).

Every active precondition is applied to every game with the same pure evaluator
the monitor screen uses (R29). A precondition label is the rule state:
``1`` = TRUE, ``0`` = FALSE, ``None`` = UNKNOWN (non-evaluable). A referenced
feature must be provably pre-kickoff, so a post-kickoff row raises
``LeakageError`` instead of quietly labelling the game.

The run also emits the canonical content hash the P5 gate repeats three times:
``labeled_at`` and ``label_id`` are excluded so two runs with the same corpus,
specs, and feature version hash identically.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cfb_upset.contracts import LabeledGame, PreconditionSpec, RuleEvidence, ScreenState
from cfb_upset.domain.leakage import admit
from cfb_upset.domain.rules import evaluate_spec, feature_fields, require_field
from cfb_upset.errors import ContractError
from cfb_upset.ids import Clock, stable_hash

LABELER_VERSION = "labeler-p5-v1"


@dataclass(frozen=True)
class SpecLabelCounts:
    """Per-spec coverage, including the UNKNOWN and positive rates."""

    spec_id: str
    spec_version: int
    title: str
    rows: int = 0
    evaluable: int = 0
    unknown: int = 0
    positives: int = 0

    @property
    def evaluable_pct(self) -> float:
        return round(100.0 * self.evaluable / self.rows, 1) if self.rows else 0.0

    @property
    def unknown_pct(self) -> float:
        return round(100.0 * self.unknown / self.rows, 1) if self.rows else 0.0

    @property
    def positive_pct(self) -> float:
        return round(100.0 * self.positives / self.rows, 1) if self.rows else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "spec_id": self.spec_id,
            "spec_version": self.spec_version,
            "title": self.title,
            "rows": self.rows,
            "evaluable": self.evaluable,
            "unknown": self.unknown,
            "positives": self.positives,
            "evaluable_pct": self.evaluable_pct,
            "unknown_pct": self.unknown_pct,
            "positive_pct": self.positive_pct,
        }


@dataclass(frozen=True)
class LabelRunResult:
    """Aggregate evidence for one ``build_preconditions --stage label`` run."""

    generated_at: datetime
    feature_version: str
    labeler_version: str
    games: int
    specs: int
    rows: int
    content_hash: str
    counts: list[SpecLabelCounts] = field(default_factory=list)
    short_circuit_reason: str | None = None

    @property
    def expected_rows(self) -> int:
        return self.games * self.specs

    @property
    def ok(self) -> bool:
        return self.short_circuit_reason is None and self.rows == self.expected_rows

    @property
    def totals(self) -> dict[str, int]:
        return {
            "rows": sum(count.rows for count in self.counts),
            "evaluable": sum(count.evaluable for count in self.counts),
            "unknown": sum(count.unknown for count in self.counts),
            "positives": sum(count.positives for count in self.counts),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "feature_version": self.feature_version,
            "labeler_version": self.labeler_version,
            "games": self.games,
            "specs": self.specs,
            "rows": self.rows,
            "expected_rows": self.expected_rows,
            "short_circuit_reason": self.short_circuit_reason,
            "ok": self.ok,
            "content_hash": self.content_hash,
            "totals": self.totals,
            "counts": [count.as_dict() for count in self.counts],
        }

    def to_markdown(self) -> str:
        totals = self.totals
        status = "PASS" if self.ok else "INCOMPLETE"
        lines = [
            f"# P5 label report — {self.generated_at.strftime('%Y-%m-%d %H:%M UTC')}",
            "",
            f"- feature version: `{self.feature_version}`",
            f"- labeler version: `{self.labeler_version}`",
            f"- games: {self.games}",
            f"- active specs: {self.specs}",
            f"- rows: {self.rows} / expected {self.expected_rows} ({status})",
            f"- positives: {totals['positives']} · UNKNOWN: {totals['unknown']}",
            f"- canonical content hash: `{self.content_hash}`",
            "- leakage guard: every referenced feature was admitted with "
            "`known_at < kickoff`; a violation aborts the run.",
        ]
        if self.short_circuit_reason:
            lines.extend(["", f"**Short-circuit:** {self.short_circuit_reason}"])
        lines.extend(
            [
                "",
                "## Per-spec coverage",
                "",
                "| spec | version | rows | evaluable % | positives | unknown % |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for count in self.counts:
            lines.append(
                f"| `{count.spec_id}` | {count.spec_version} | {count.rows} | "
                f"{count.evaluable_pct} | {count.positives} | {count.unknown_pct} |"
            )
        if not self.counts:
            lines.append("| — | — | 0 | 0.0 | 0 | 0.0 |")
        return "\n".join(lines).rstrip() + "\n"


@dataclass
class _Counts:
    """Mutable accumulator used while streaming rows to SQLite."""

    title: str
    rows: int = 0
    evaluable: int = 0
    unknown: int = 0
    positives: int = 0


def label_id_for(game_id: str, spec_id: str, spec_version: int, labeler_version: str) -> str:
    """Stable id for one ``(game, spec, version)`` label row."""

    digest = stable_hash([labeler_version, game_id, spec_id, spec_version])
    return f"lbl-{digest[:26]}"


def label_content_hash(labels: Sequence[LabeledGame]) -> str:
    """Canonical hash of label content, ignoring ids and wall-clock stamps."""

    payload = [
        {
            "game_id": label.game_id,
            "spec_id": label.spec_id,
            "spec_version": label.spec_version,
            "label": label.label,
            "evaluable": label.evaluable,
            "labeler_version": label.labeler_version,
            "evidence": [item.model_dump(mode="json") for item in label.evidence],
        }
        for label in sorted(
            labels, key=lambda item: (item.game_id, item.spec_id, item.spec_version)
        )
    ]
    return stable_hash(payload)


def label_game(
    game: Any,
    specs: Sequence[PreconditionSpec],
    features: Mapping[str, Any],
    *,
    clock: Clock,
    labeler_version: str = LABELER_VERSION,
) -> list[LabeledGame]:
    """Label one game against every spec; missing fields become UNKNOWN.

    ``features`` maps field name to a ``StoredFeature`` (value + known_at). The
    function is pure apart from the clock stamp and never raises for a missing
    field; it raises ``LeakageError`` if a present feature is post-kickoff and
    ``ContractError`` if a spec names a field outside the registry.
    """

    ordered_specs = sorted(specs, key=lambda spec: (spec.spec_id, spec.version))
    if not ordered_specs:
        return []

    context = {name: feature.value for name, feature in features.items()}
    stamp = clock.now()
    rows: list[LabeledGame] = []
    for spec in ordered_specs:
        evidence = _label_evidence(game, spec, features, context, labeler_version)
        if evidence.state is ScreenState.TRUE:
            label: int | None = 1
        elif evidence.state is ScreenState.FALSE:
            label = 0
        else:
            label = None
        rows.append(
            LabeledGame(
                label_id=label_id_for(game.game_id, spec.spec_id, spec.version, labeler_version),
                game_id=game.game_id,
                spec_id=spec.spec_id,
                spec_version=spec.version,
                label=label,
                evaluable=evidence.state is not ScreenState.UNKNOWN,
                evidence=[evidence],
                labeler_version=labeler_version,
                labeled_at=stamp,
            )
        )
    return rows


def _label_evidence(
    game: Any,
    spec: PreconditionSpec,
    features: Mapping[str, Any],
    context: Mapping[str, Any],
    labeler_version: str,
) -> RuleEvidence:
    known_ats: list[datetime] = []
    referenced = dict.fromkeys([spec.rule.field, *spec.required_fields])
    for name in referenced:
        require_field(name)
        feature = features.get(name)
        if feature is None:
            continue
        # Raises LeakageError (and logs) rather than labelling with future data.
        admit(name, feature.known_at_utc, game.kickoff_utc, source=f"labeler:{labeler_version}")
        known_ats.append(feature.known_at_utc)
    return evaluate_spec(spec, context, known_at=max(known_ats) if known_ats else None)


def run_labeler(
    repositories: Any,
    *,
    feature_version: str = "features_v1",
    labeler_version: str = LABELER_VERSION,
    seasons: Sequence[int] | None = None,
    clock: Clock | None = None,
    chunk_size: int = 2000,
) -> LabelRunResult:
    """Label the stored corpus for every active spec and persist the rows."""

    resolved_clock = clock or repositories.database.clock
    generated_at = resolved_clock.now()
    specs = repositories.specs.list(active_only=True)
    if not specs:
        return _empty_result(
            generated_at,
            feature_version=feature_version,
            labeler_version=labeler_version,
            reason="no active precondition specs; run `--stage research` first",
        )

    allowed = feature_fields(feature_version)
    for spec in specs:
        referenced = dict.fromkeys([spec.rule.field, *spec.required_fields])
        unavailable = [name for name in referenced if name not in allowed]
        if unavailable:
            raise ContractError(
                f"spec {spec.spec_id} v{spec.version} references fields absent from "
                f"{feature_version}: {unavailable}"
            )

    games = repositories.games.list(fbs_only=True)
    if seasons:
        wanted = set(seasons)
        games = [game for game in games if game.season in wanted]
    if not games:
        return _empty_result(
            generated_at,
            feature_version=feature_version,
            labeler_version=labeler_version,
            reason="no games in the corpus for the selected seasons",
        )

    matrix = repositories.game_features.matrix(feature_version)
    counters: dict[tuple[str, int], _Counts] = {
        (spec.spec_id, spec.version): _Counts(title=spec.title) for spec in specs
    }
    all_labels: list[LabeledGame] = []
    buffer: list[LabeledGame] = []

    for game in games:
        rows = label_game(
            game,
            specs,
            matrix.get(game.game_id, {}),
            clock=resolved_clock,
            labeler_version=labeler_version,
        )
        for row in rows:
            counter = counters[(row.spec_id, row.spec_version)]
            counter.rows += 1
            if row.evaluable:
                counter.evaluable += 1
                if row.label == 1:
                    counter.positives += 1
            else:
                counter.unknown += 1
        all_labels.extend(rows)
        buffer.extend(rows)
        if len(buffer) >= chunk_size:
            repositories.labels.save_many(buffer)
            buffer = []
    repositories.labels.save_many(buffer)

    counts = [
        SpecLabelCounts(
            spec_id=spec_id,
            spec_version=spec_version,
            title=counter.title,
            rows=counter.rows,
            evaluable=counter.evaluable,
            unknown=counter.unknown,
            positives=counter.positives,
        )
        for (spec_id, spec_version), counter in sorted(counters.items())
    ]
    return LabelRunResult(
        generated_at=generated_at,
        feature_version=feature_version,
        labeler_version=labeler_version,
        games=len(games),
        specs=len(specs),
        rows=len(all_labels),
        content_hash=label_content_hash(all_labels),
        counts=counts,
    )


def _empty_result(
    generated_at: datetime,
    *,
    feature_version: str,
    labeler_version: str,
    reason: str,
) -> LabelRunResult:
    return LabelRunResult(
        generated_at=generated_at,
        feature_version=feature_version,
        labeler_version=labeler_version,
        games=0,
        specs=0,
        rows=0,
        content_hash=label_content_hash([]),
        counts=[],
        short_circuit_reason=reason,
    )


def write_label_report(
    result: LabelRunResult,
    directory: str | Path = "reports",
    *,
    prefix: str = "label",
) -> tuple[Path, Path]:
    """Write the markdown and JSON evidence files and return their paths."""

    target = Path(directory)
    target.mkdir(parents=True, exist_ok=True)
    stamp = result.generated_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    markdown = target / f"{prefix}_{stamp}.md"
    payload = target / f"{prefix}_{stamp}.json"
    markdown.write_text(result.to_markdown(), encoding="utf-8")
    payload.write_text(
        json.dumps(result.as_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return markdown, payload


__all__ = [
    "LABELER_VERSION",
    "LabelRunResult",
    "SpecLabelCounts",
    "label_content_hash",
    "label_game",
    "label_id_for",
    "run_labeler",
    "write_label_report",
]
