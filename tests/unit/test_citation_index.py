"""P6.9: citation chunks and top-3 self-retrieval in a tagged collection."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("chromadb")

from cfb_upset.adapters.chroma import ChromaCitationStore
from cfb_upset.adapters.embeddings import HashingEmbedder
from cfb_upset.contracts import Citation, PreconditionSpec, RuleOp, RuleSpec
from cfb_upset.pipelines.build_citation_index import (
    build_citation_index,
    citation_chunks_for_spec,
    query_text_for_spec,
    write_citation_index_report,
)

SPEC_DEFINITIONS = [
    ("spec-short-rest", "Away teams on short rest", "rest days recovery fatigue", "rest"),
    ("spec-travel", "Away teams with long travel", "travel kilometres jetlag distance", "travel"),
    ("spec-hot-form", "Away team in hot scoring form", "scoring form momentum points", "form"),
    (
        "spec-lookahead",
        "Away team looking ahead to a ranked opponent",
        "lookahead ranked trap",
        "lookahead",
    ),
    ("spec-market", "Away team is the market favourite", "market favourite odds implied", "odds"),
    (
        "spec-weekday",
        "Away team playing a weekday game",
        "weekday tuesday mac short week",
        "weekday",
    ),
]


def _specs() -> list[PreconditionSpec]:
    specs: list[PreconditionSpec] = []
    for spec_id, title, rationale, url_slug in SPEC_DEFINITIONS:
        specs.append(
            PreconditionSpec(
                spec_id=spec_id,
                version=1,
                candidate_key=url_slug,
                title=title,
                rationale=rationale,
                rule=RuleSpec(field="rest_days_away", op=RuleOp.LE, value=5),
                required_fields=["rest_days_away"],
                citations=[
                    Citation(
                        title=f"{title} — source",
                        url=f"https://www.espn.com/college-football/{url_slug}",
                        quote=f"Evidence about {rationale}.",
                    )
                ],
            )
        )
    return specs


def test_chunks_carry_spec_and_citation_provenance() -> None:
    spec = _specs()[0]
    chunks = citation_chunks_for_spec(spec)

    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk.spec_id == spec.spec_id
    assert chunk.domain == "www.espn.com"
    assert "Evidence about rest days recovery fatigue." in chunk.text
    assert chunk.chunk_id.startswith("cite-")


async def test_top3_retrieval_hits_the_correct_spec(tmp_path: Path) -> None:
    store = ChromaCitationStore(HashingEmbedder(), path=tmp_path / "chroma")
    specs = _specs()

    result = await build_citation_index(specs, store, top_k=3)

    assert result.total == len(specs)
    assert result.hits >= 5
    assert result.hit_rate >= 0.80
    assert result.passed
    assert result.chunks == len(specs)
    assert result.dim == 256
    assert all(retrieval.hit for retrieval in result.retrievals)
    assert query_text_for_spec(specs[0]) == "Away teams on short rest. rest days recovery fatigue"


async def test_citation_index_report_is_written(tmp_path: Path) -> None:
    store = ChromaCitationStore(HashingEmbedder(), path=tmp_path / "chroma")
    result = await build_citation_index(_specs(), store, top_k=3)

    markdown, path = write_citation_index_report(result, tmp_path)

    assert path.exists()
    assert "PASS" in markdown
    assert "top-3 self-retrieval" in markdown
    assert (tmp_path / path.name.replace(".md", ".json")).exists()
