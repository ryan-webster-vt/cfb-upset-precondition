"""P6.9 citation index: embed accepted citations and verify top-3 retrieval.

The index lives in a Chroma collection tagged with the embedding space
(``model``, ``dim``, ``instruction_template``, ``normalized``). The default
space is local Ollama ``qwen3-embedding:8b`` (4096-d). If Ollama is unavailable
the CLI fails loudly instead of silently mixing vector spaces (§8.5 / D8).

Verification embeds each active spec's title+rationale, retrieves its top-3
chunks, and reports whether a chunk tagged with that spec is present. The P6
acceptance target is ≥80% of specs hit in the top 3.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from cfb_upset.adapters.chroma import ChromaCitationStore, CitationChunk
from cfb_upset.adapters.embeddings import EmbeddingsClient, HashingEmbedder
from cfb_upset.contracts import PreconditionSpec, ResearchReport
from cfb_upset.ids import Clock, SystemClock, stable_hash
from cfb_upset.store.db import Database
from cfb_upset.store.repositories import Repositories

MIN_TOP3_HIT_RATE = 0.80
DEFAULT_TOP_K = 3


@dataclass(frozen=True)
class SpecRetrieval:
    spec_id: str
    spec_version: int
    query: str
    hit: bool
    retrieved_spec_ids: tuple[str, ...]
    top_chunk_id: str | None = None


@dataclass(frozen=True)
class CitationIndexResult:
    generated_at: datetime
    model: str
    dim: int
    collection: str
    chunks: int
    top_k: int
    retrievals: tuple[SpecRetrieval, ...]

    @property
    def hits(self) -> int:
        return sum(1 for retrieval in self.retrievals if retrieval.hit)

    @property
    def total(self) -> int:
        return len(self.retrievals)

    @property
    def hit_rate(self) -> float:
        return self.hits / self.total if self.total else 0.0

    @property
    def passed(self) -> bool:
        return self.total > 0 and self.hit_rate >= MIN_TOP3_HIT_RATE

    def as_dict(self) -> dict[str, Any]:
        return {
            "generated_at": _utc_iso(self.generated_at),
            "embedding": {"model": self.model, "dim": self.dim},
            "collection": self.collection,
            "chunks": self.chunks,
            "top_k": self.top_k,
            "hits": self.hits,
            "total": self.total,
            "hit_rate": self.hit_rate,
            "passed": self.passed,
            "per_spec": [
                {
                    "spec_id": retrieval.spec_id,
                    "spec_version": retrieval.spec_version,
                    "query": retrieval.query,
                    "hit": retrieval.hit,
                    "retrieved_spec_ids": list(retrieval.retrieved_spec_ids),
                    "top_chunk_id": retrieval.top_chunk_id,
                }
                for retrieval in self.retrievals
            ],
        }


def _utc_iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def _domain(url: str) -> str:
    return (urlparse(url).hostname or "").lower() or "unknown"


def query_text_for_spec(spec: PreconditionSpec) -> str:
    return f"{spec.title}. {spec.rationale}".strip()


def citation_chunks_for_spec(
    spec: PreconditionSpec,
    *,
    report: ResearchReport | None = None,
) -> list[CitationChunk]:
    """Turn a spec's accepted citations into retrieval chunks.

    Chunks are built from the citation title/quote plus the spec rationale, and
    carry the citation's domain and timestamps so a retrieval hit is auditable
    without trusting the embedding.
    """

    chunks: list[CitationChunk] = []
    for index, citation in enumerate(spec.citations):
        parts = [citation.title, spec.title, spec.rationale]
        if citation.quote:
            parts.insert(1, citation.quote)
        text = "\n".join(part.strip() for part in parts if part and part.strip())
        evidence_id = citation.citation_id or f"citation-{spec.spec_id}-{index}"
        digest = stable_hash([spec.spec_id, spec.version, citation.url, citation.title, index])
        chunks.append(
            CitationChunk(
                chunk_id=f"cite-{digest[:26]}",
                text=text,
                spec_id=spec.spec_id,
                evidence_id=evidence_id,
                domain=_domain(citation.url),
                published_at=citation.published_at,
            )
        )
    if report is not None and report.summary:
        digest = stable_hash([spec.spec_id, spec.version, "summary"])
        chunks.append(
            CitationChunk(
                chunk_id=f"cite-{digest[:26]}",
                text=f"{spec.title}\n{report.summary}",
                spec_id=spec.spec_id,
                evidence_id=f"research-{spec.spec_id}",
                domain=_domain(spec.citations[0].url) if spec.citations else "research",
            )
        )
    return chunks


async def build_citation_index(
    specs: list[PreconditionSpec],
    store: ChromaCitationStore,
    *,
    reports: dict[tuple[str, int], ResearchReport] | None = None,
    top_k: int = DEFAULT_TOP_K,
    generated_at: datetime | None = None,
) -> CitationIndexResult:
    """Upsert accepted citations and measure top-k self-retrieval."""

    stamp = generated_at or datetime.now(UTC)
    chunks: list[CitationChunk] = []
    for spec in specs:
        report = (reports or {}).get((spec.spec_id, spec.version))
        chunks.extend(citation_chunks_for_spec(spec, report=report))
    await store.upsert(chunks)

    retrievals: list[SpecRetrieval] = []
    for spec in sorted(specs, key=lambda item: (item.spec_id, item.version)):
        query = query_text_for_spec(spec)
        found = await store.query(query, n_results=top_k)
        retrieved_spec_ids = tuple(str(item.metadata.get("spec_id", "")) for item in found)
        retrievals.append(
            SpecRetrieval(
                spec_id=spec.spec_id,
                spec_version=spec.version,
                query=query,
                hit=spec.spec_id in retrieved_spec_ids,
                retrieved_spec_ids=retrieved_spec_ids,
                top_chunk_id=found[0].chunk_id if found else None,
            )
        )
    return CitationIndexResult(
        generated_at=stamp,
        model=store.model,
        dim=store.dim,
        collection=store.collection_name,
        chunks=len(chunks),
        top_k=top_k,
        retrievals=tuple(retrievals),
    )


def write_citation_index_report(
    result: CitationIndexResult,
    report_dir: str | Path = "reports",
    *,
    prefix: str = "citation_index",
) -> tuple[str, Path]:
    directory = Path(report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = result.generated_at.strftime("%Y%m%dT%H%M%SZ")
    payload_path = directory / f"{prefix}_{stamp}.json"
    markdown_path = directory / f"{prefix}_{stamp}.md"
    payload_path.write_text(
        json.dumps(result.as_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    status = "PASS" if result.passed else "FAIL"
    lines = [
        f"# Citation index — {stamp}",
        "",
        f"- embedding: `{result.model}` ({result.dim}-d)",
        f"- collection: `{result.collection}`",
        f"- chunks upserted: **{result.chunks}**",
        f"- top-{result.top_k} self-retrieval: **{result.hits}/{result.total}** "
        f"({result.hit_rate:.1%}) — {status} (target ≥{MIN_TOP3_HIT_RATE:.0%})",
        "",
        "| spec | version | hit | top chunk | retrieved spec ids |",
        "| --- | ---: | :---: | --- | --- |",
    ]
    for retrieval in result.retrievals:
        mark = "yes" if retrieval.hit else "no"
        lines.append(
            f"| {retrieval.spec_id} | {retrieval.spec_version} | {mark} | "
            f"{retrieval.top_chunk_id or '—'} | "
            f"{', '.join(retrieval.retrieved_spec_ids) or '—'} |"
        )
    lines.extend(["", f"JSON payload: `{payload_path.name}`", ""])
    markdown = "\n".join(lines)
    markdown_path.write_text(markdown, encoding="utf-8")
    return markdown, markdown_path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Build and verify the citation index (P6.9)")
    parser.add_argument("--db", default=None, help="SQLite path (defaults to SQLITE_PATH)")
    parser.add_argument("--chroma-path", default=None, help="Chroma persistent directory")
    parser.add_argument("--top-k", type=int, default=DEFAULT_TOP_K)
    parser.add_argument("--report-dir", default="reports")
    parser.add_argument(
        "--hashing",
        action="store_true",
        help="use the deterministic hashing embedder (offline smoke test only)",
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    clock: Clock = SystemClock()
    database = Database(args.db)
    database.initialize()
    repositories = Repositories(database)
    specs = repositories.specs.list(active_only=True)
    if not specs:
        print("no active specs; run `--stage research` first", file=sys.stderr)
        return 1

    embedder = HashingEmbedder() if args.hashing else EmbeddingsClient()
    store = ChromaCitationStore(embedder, path=args.chroma_path)
    reports = {
        (spec.spec_id, spec.version): report
        for spec in specs
        if (report := repositories.specs.research_report(spec.spec_id, spec.version)) is not None
    }
    result = await build_citation_index(
        specs,
        store,
        reports=reports,
        top_k=args.top_k,
        generated_at=clock.now(),
    )
    markdown, path = write_citation_index_report(result, args.report_dir)
    print(markdown)
    print(f"report: {path}")
    return 0 if result.passed else 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(_run(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
