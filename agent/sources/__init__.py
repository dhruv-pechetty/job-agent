"""Job-source registry."""

from typing import Dict, List, Optional, Type

from core.config import load_job_sources
from core.logging_setup import get_logger
from agent.sources.base import JobSource, SearchQuery, dedupe_jobs  # noqa: F401
from agent.sources.greenhouse import GreenhouseSource
from agent.sources.handshake import HandshakeSource
from agent.sources.jobright import JobRightSource
from agent.sources.indeed import IndeedSource
from agent.sources.lever import LeverSource
from agent.sources.linkedin import LinkedInSource

log = get_logger(__name__)

REGISTRY: Dict[str, Type[JobSource]] = {
    "greenhouse": GreenhouseSource,
    "lever": LeverSource,
    "linkedin": LinkedInSource,
    "indeed": IndeedSource,
    "handshake": HandshakeSource,
    "jobright": JobRightSource,
}


def build_sources(only: Optional[List[str]] = None) -> List[JobSource]:
    """Instantiate every enabled source from ``config/job_sources.json``."""
    sources: List[JobSource] = []
    for entry in load_job_sources():
        adapter = entry.get("adapter", "")
        if only and adapter not in only:
            continue
        # Some entries (Workday) are apply-side adapters with no search API.
        if not entry.get("discovery", True):
            continue
        cls = REGISTRY.get(adapter)
        if cls is None:
            log.warning("No discovery connector implemented for '%s' - skipping", adapter)
            continue
        sources.append(cls(config=entry))
    return sources


__all__ = ["JobSource", "SearchQuery", "REGISTRY", "build_sources", "dedupe_jobs"]
