"""Deep research package — recursive lineage discovery across SearXNG & Wikipedia."""
from .providers import get_research_providers, ProviderResult, fetch_wikipedia_full
from .extractor import extract_lineage, LineageClaim
from .orchestrator import ResearchOrchestrator, ResearchRun

__all__ = [
    "get_research_providers",
    "ProviderResult",
    "extract_lineage",
    "LineageClaim",
    "ResearchOrchestrator",
    "ResearchRun",
    "fetch_wikipedia_full",
]
