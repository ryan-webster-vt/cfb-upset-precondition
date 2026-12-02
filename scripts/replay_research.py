"""Replay stored Deep Research answers through extraction, the gate, and the spec store.

Deep Research costs 7-20 minutes per candidate, so a failed *downstream* step
(extraction prompt, gate, persistence) must be re-runnable without paying for
the web research again. This script reads the ``ResearchReport`` rows that a
previous run persisted in ``precondition_spec.research_report_json`` and gives
them back to the normal pipeline as if a provider had just returned them: same
extractor, same gate, same versioning, same report writer.

Usage::

    # store answers once (any provider mode)
    python -m cfb_upset.pipelines.build_preconditions --db data/cfb.db --provider mcp

    # re-run extraction/gate/persistence on those answers, into a fresh DB
    cp data/cfb.db /tmp/replay.db
    python scripts/replay_research.py --from-db data/cfb.db --db /tmp/replay.db \
        --only away_short_rest --report-dir /tmp/replay_reports

The provider mode is recorded as ``replay_stored_report`` so a report never
claims to be fresh research.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cfb_upset.contracts import ResearchBrief, ResearchReport  # noqa: E402
from cfb_upset.errors import PermanentProviderError  # noqa: E402
from cfb_upset.pipelines.build_preconditions import build_parser, build_preconditions  # noqa: E402
from cfb_upset.store.db import Database  # noqa: E402
from cfb_upset.store.repositories import Repositories  # noqa: E402


class StoredReportProvider:
    """Answer each brief from the newest report already stored for its candidate."""

    mode = "replay_stored_report"
    needs_extraction = True

    def __init__(self, source_db: str, *, provider: str | None = "mcp_deep_research") -> None:
        repositories = Repositories(Database(source_db))
        self.reports: dict[str, ResearchReport] = {}
        for row in repositories.specs.list_all():
            report = repositories.specs.research_report(row.spec_id, row.version)
            if report is None:
                continue
            if provider is not None and report.provider != provider:
                continue  # a seeded fixture must never masquerade as live research
            current = self.reports.get(report.candidate_key)
            if current is None or report.created_at >= current.created_at:
                self.reports[report.candidate_key] = report
        if not self.reports:
            raise SystemExit(f"no stored {provider or ''} research reports found in {source_db}")

    async def research(self, brief: ResearchBrief) -> ResearchReport:
        report = self.reports.get(brief.candidate_key)
        if report is None:
            raise PermanentProviderError(
                f"no stored research report for {brief.candidate_key!r} in the source database",
                provider=self.mode,
            )
        return report


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.add_argument(
        "--from-db",
        required=True,
        help="database holding previously stored research reports",
    )
    parser.add_argument(
        "--from-provider",
        default="mcp_deep_research",
        help=(
            "only replay reports from this provider mode (default: mcp_deep_research); "
            "pass 'any' to include seeded fixtures"
        ),
    )
    args = parser.parse_args(argv)
    provider = StoredReportProvider(
        args.from_db, provider=None if args.from_provider == "any" else args.from_provider
    )
    print(f"replaying {len(provider.reports)} stored report(s) from {args.from_db}")
    return build_preconditions(args, provider=provider)


if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())
