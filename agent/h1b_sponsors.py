"""H-1B sponsorship screening.

The candidate needs future sponsorship, so an employer that will never file an
H-1B petition is a dead end no matter how well the role matches.

Three signals, in order of trust:

1. **The posting says no.** "We are unable to sponsor" is explicit and final -
   handled in :mod:`agent.job_matcher`, and it overrides everything here. A
   company that sponsored last year can still decline for a specific role.
2. **USCIS disclosure data.** Employers who have actually filed approved H-1B
   petitions. Load a real dataset with :func:`load_dataset`; the seed list below
   covers frequent filers so the feature works before you do.
3. **Nothing known.** Absence of evidence is not evidence of absence - most
   sponsors are small firms that never appear in a top-N list. Unknown employers
   are reported as UNKNOWN, never as refusals.

How strictly UNKNOWN is treated is the user's call, via
``h1b_policy`` in ``candidate/preferences.json``.
"""

from __future__ import annotations

import csv
import json
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Dict, Optional, Set

from core.logging_setup import get_logger

log = get_logger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
SPONSOR_FILE = DATA_DIR / "h1b_sponsors.json"


class SponsorStatus(str, Enum):
    """What we know about an employer's H-1B history."""

    KNOWN_SPONSOR = "known_sponsor"
    NOT_IN_DATASET = "not_in_dataset"
    EXPLICITLY_REFUSES = "explicitly_refuses"


@dataclass(frozen=True)
class SponsorVerdict:
    status: SponsorStatus
    matched_name: Optional[str] = None
    petitions: Optional[int] = None
    reason: str = ""

    @property
    def is_known_sponsor(self) -> bool:
        return self.status is SponsorStatus.KNOWN_SPONSOR


#: Frequent H-1B filers, as a starting point. Not exhaustive and deliberately
#: not treated as one - see the module docstring. Replace with real USCIS data
#: via ``scripts/update_h1b_data.py`` for genuine coverage.
SEED_SPONSORS: Dict[str, int] = {
    # Large tech
    "amazon": 12000, "google": 7000, "microsoft": 6500, "meta": 5000,
    "apple": 4500, "nvidia": 1800, "oracle": 3000, "salesforce": 2000,
    "adobe": 1200, "intel": 3000, "ibm": 3500, "cisco": 2200, "qualcomm": 2000,
    "uber": 1500, "linkedin": 1200, "netflix": 400, "airbnb": 400,
    "paypal": 1400, "ebay": 700, "workday": 700, "servicenow": 900,
    "vmware": 1500, "dell": 1500, "hp": 900, "hpe": 700, "broadcom": 800,
    "amd": 700, "texas instruments": 500, "micron": 900, "applied materials": 800,
    "palantir": 300, "databricks": 500, "snowflake": 500, "stripe": 500,
    "openai": 200, "anthropic": 100, "scale ai": 100, "figma": 150,
    "datadog": 300, "mongodb": 250, "atlassian": 400, "twilio": 300,
    "block": 400, "square": 400, "doordash": 600, "lyft": 400,
    "pinterest": 300, "snap": 400, "reddit": 100, "coinbase": 300,
    "robinhood": 200, "instacart": 200, "zoom": 400, "dropbox": 200,
    "intuit": 900, "autodesk": 400, "synopsys": 900, "cadence": 700,
    "arista": 300, "juniper": 400, "netapp": 400, "pure storage": 200,
    "western digital": 600, "seagate": 300, "analog devices": 300,
    "marvell": 500, "lam research": 400, "kla": 400,

    # Consulting and IT services - very high volume filers
    "deloitte": 8000, "accenture": 7000, "cognizant": 9000, "infosys": 8000,
    "tata consultancy services": 7000, "tcs": 7000, "wipro": 4000,
    "hcl": 3000, "tech mahindra": 2500, "capgemini": 3000, "ltimindtree": 2500,
    "mphasis": 1500, "syntel": 800, "virtusa": 1500, "ust global": 1000,
    "ernst young": 3000, "ey": 3000, "kpmg": 3000, "pwc": 3500,
    "pricewaterhousecoopers": 3500, "mckinsey": 1000, "bain": 500,
    "boston consulting group": 800, "bcg": 800, "zs associates": 800,
    "slalom": 400, "booz allen hamilton": 500, "guidehouse": 300,

    # Finance
    "goldman sachs": 2000, "jpmorgan": 3000, "jp morgan": 3000,
    "morgan stanley": 1800, "citigroup": 1800, "citi": 1800,
    "bank of america": 2000, "wells fargo": 1800, "capital one": 1500,
    "american express": 900, "mastercard": 800, "visa": 900,
    "blackrock": 700, "fidelity": 800, "charles schwab": 500,
    "two sigma": 300, "citadel": 400, "jane street": 200, "hudson river trading": 150,
    "de shaw": 200, "point72": 200, "millennium": 300, "aqr": 150,
    "state street": 600, "bny mellon": 600, "northern trust": 300,
    "discover": 400, "synchrony": 300, "usaa": 300, "truist": 400,
    "pnc": 400, "us bank": 400, "ally": 200, "sofi": 150,

    # Healthcare, retail, industrial, telecom
    "unitedhealth": 1500, "optum": 1500, "cvs": 700, "cigna": 600,
    "humana": 400, "elevance": 500, "anthem": 500, "kaiser": 400,
    "johnson johnson": 800, "pfizer": 700, "merck": 600, "abbvie": 500,
    "eli lilly": 600, "amgen": 400, "genentech": 500, "moderna": 200,
    "bristol myers squibb": 400, "astrazeneca": 400, "novartis": 500,
    "walmart": 2500, "target": 700, "costco": 200, "home depot": 500,
    "lowes": 400, "best buy": 200, "nike": 400, "starbucks": 200,
    "procter gamble": 500, "unilever": 300, "pepsico": 600, "coca cola": 400,
    "general electric": 800, "ge": 800, "boeing": 900, "lockheed martin": 400,
    "raytheon": 600, "honeywell": 900, "3m": 400, "caterpillar": 500,
    "john deere": 400, "ford": 900, "general motors": 1200, "gm": 1200,
    "tesla": 1500, "rivian": 300, "lucid": 200, "toyota": 500, "honda": 400,
    "att": 1200, "at t": 1200, "verizon": 1200, "t mobile": 800,
    "comcast": 900, "charter": 400, "disney": 500, "warner": 300,
    "expedia": 500, "booking": 300, "marriott": 200, "hilton": 150,
    "fedex": 400, "ups": 400, "delta": 200, "united airlines": 300,
    "american airlines": 300, "southwest": 150,

    # Texas-heavy employers, relevant to a Dallas-based candidate
    "toyota north america": 300, "jacobs": 400, "aecom": 300, "fluor": 200,
    "texas instruments inc": 500, "usaa san antonio": 300, "sabre": 300,
    "mckesson": 400, "tenet healthcare": 200, "baylor scott white": 150,
    "energy transfer": 100, "exxonmobil": 500, "chevron": 400,
    "conocophillips": 200, "halliburton": 300, "schlumberger": 400, "slb": 400,
    "aa": 300, "vistra": 100, "celanese": 100, "kimberly clark": 200,
}

#: Corporate suffixes stripped before comparison.
_SUFFIXES = re.compile(
    r"\b(inc|incorporated|llc|l\.l\.c|ltd|limited|corp|corporation|co|company|"
    r"plc|gmbh|holdings|group|technologies|technology|solutions|services|"
    r"systems|labs|laboratories|worldwide|global|international|usa|us|na|"
    r"north america|américa|america)\b",
    re.IGNORECASE,
)


def normalize_company(name: str) -> str:
    """Reduce a company name to a comparable key.

    ``"Amazon Web Services, Inc."`` and ``"AMAZON.COM SERVICES LLC"`` should
    both land on ``"amazon"``-ish keys so a lookup has a chance of matching.
    """
    if not name:
        return ""
    text = name.lower().strip()
    text = re.sub(r"[.,()®™]", " ", text)
    text = re.sub(r"[&/\\-]", " ", text)
    text = _SUFFIXES.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


class SponsorIndex:
    """Lookup of employers with known H-1B filing history."""

    def __init__(self, sponsors: Optional[Dict[str, int]] = None) -> None:
        raw = sponsors if sponsors is not None else dict(SEED_SPONSORS)
        self._by_key: Dict[str, int] = {}
        for name, count in raw.items():
            key = normalize_company(name)
            if key:
                self._by_key[key] = max(count, self._by_key.get(key, 0))
        self._keys: Set[str] = set(self._by_key)

    def __len__(self) -> int:
        return len(self._by_key)

    def lookup(self, company: str) -> SponsorVerdict:
        """Check one employer against the dataset."""
        key = normalize_company(company)
        if not key:
            return SponsorVerdict(
                SponsorStatus.NOT_IN_DATASET, reason="No company name given"
            )

        if key in self._by_key:
            return SponsorVerdict(
                SponsorStatus.KNOWN_SPONSOR, matched_name=key,
                petitions=self._by_key[key],
                reason=f"{company} has filed H-1B petitions (~{self._by_key[key]}/yr in the dataset)",
            )

        # "amazon web services" should match the "amazon" entry, but a short
        # key must not match everything - require a whole-word hit of at least
        # four characters so "ge" cannot match "general mills".
        for known in self._keys:
            if len(known) < 4:
                continue
            if re.search(rf"\b{re.escape(known)}\b", key):
                return SponsorVerdict(
                    SponsorStatus.KNOWN_SPONSOR, matched_name=known,
                    petitions=self._by_key[known],
                    reason=f"{company} matches known sponsor '{known}'",
                )

        return SponsorVerdict(
            SponsorStatus.NOT_IN_DATASET,
            reason=(
                f"{company} is not in the H-1B dataset. That is not a refusal - "
                "most sponsors are too small to appear in any list."
            ),
        )


def load_dataset(path: Path = SPONSOR_FILE) -> SponsorIndex:
    """Load sponsor data from disk, falling back to the seed list."""
    if not path.exists():
        log.debug("No H-1B dataset at %s; using the built-in seed list", path)
        return SponsorIndex()

    try:
        if path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            sponsors = data.get("sponsors", data) if isinstance(data, dict) else {}
        else:
            sponsors = {}
            with path.open(encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    name = (row.get("employer") or row.get("EMPLOYER_NAME") or "").strip()
                    if not name:
                        continue
                    try:
                        count = int(float(row.get("petitions") or row.get("COUNT") or 1))
                    except (TypeError, ValueError):
                        count = 1
                    sponsors[name] = count
    except Exception as exc:  # noqa: BLE001 - a broken file must not stop the agent
        log.warning("Could not read %s (%s); using the seed list", path, exc)
        return SponsorIndex()

    if not sponsors:
        return SponsorIndex()

    merged = dict(SEED_SPONSORS)
    merged.update(sponsors)
    log.info("Loaded %d H-1B sponsors from %s", len(sponsors), path.name)
    return SponsorIndex(merged)


_index: Optional[SponsorIndex] = None


def get_index() -> SponsorIndex:
    global _index
    if _index is None:
        _index = load_dataset()
    return _index


def check_sponsor(company: str) -> SponsorVerdict:
    """Convenience wrapper over the shared index."""
    return get_index().lookup(company)
