"""Research-side domain and orchestration helpers (P4).

The package keeps three concerns separate:

* ``catalog`` parses the canonical candidate YAML and implements the seeded
  research provider;
* ``extraction`` normalises a provider answer into the ``ResearchReport``
  contract, with one LLM repair attempt when an extractor is used;
* ``gate`` applies the operationalizability and feature-availability rules
  before anything is written to the spec store.
"""

from cfb_upset.research.catalog import (
    DEFAULT_CATALOG_PATH,
    Candidate,
    CandidateCatalog,
    CatalogResearchProvider,
)
from cfb_upset.research.extraction import (
    Extractor,
    LlmResearchExtractor,
    PassThroughExtractor,
    ResearchDraft,
)
from cfb_upset.research.gate import (
    GateDecision,
    OperationalizabilityGate,
    canonical_rule_hash,
    spec_id_for,
)
from cfb_upset.research.mcp_provider import McpProseResearchProvider
from cfb_upset.research.report import (
    CandidateResult,
    ResearchRunReport,
    write_research_report,
)

__all__ = [
    "Candidate",
    "CandidateCatalog",
    "CandidateResult",
    "CatalogResearchProvider",
    "DEFAULT_CATALOG_PATH",
    "Extractor",
    "GateDecision",
    "LlmResearchExtractor",
    "McpProseResearchProvider",
    "OperationalizabilityGate",
    "PassThroughExtractor",
    "ResearchDraft",
    "ResearchRunReport",
    "canonical_rule_hash",
    "spec_id_for",
    "write_research_report",
]
