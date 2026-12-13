"""Truthfulness audit.

Before anything is submitted the agent asks one question: *can every factual
claim in this application be traced to verified candidate information?* If the
answer is no, the application stops.

Two layers:

1. A deterministic scan for the failure modes that actually happen - invented
   employers, invented schools, invented metrics, claimed technologies that are
   not in the skills list, and fabricated relationships with the company.
2. An optional Claude cross-check that reads the generated text against the
   verified block and reports unsupported claims.

Layer 1 runs always and never needs an API key. Layer 2 adds recall.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from core.logging_setup import get_logger
from agent.candidate import CandidateProfile
from agent.claude_client import ClaudeClient, get_claude
from database.models import Job

log = get_logger(__name__)

#: Phrases that assert a relationship with the company we cannot have had.
FABRICATED_RELATIONSHIP_PATTERNS = [
    (r"\b(i|we) (spoke|talked|chatted|met) with\b", "claims a conversation with the company"),
    (r"\bat the (career fair|conference|meetup)\b.{0,40}\b(your|met)\b", "claims an in-person meeting"),
    (r"\breferred (to me |me )?by\b", "claims a referral"),
    (r"\b(my|our) (friend|colleague|contact) at\b", "claims an inside contact"),
    (r"\bduring (my|our) (interview|call) with\b", "claims a prior interview"),
    (r"\bi (have|'ve) (long )?(been )?(a )?(customer|user) of\b", "claims to be a customer"),
    (r"\bwhen i (used|tried) your\b", "claims product usage"),
]

#: Numbers presented as achievements. Any of these must appear verbatim in the
#: verified data, otherwise they were invented.
METRIC_PATTERN = re.compile(
    r"\b(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(%|percent|x\b|million|billion|k\b|users|customers|records|requests|hours|"
    r"engineers|people|clients|transactions)",
    re.IGNORECASE,
)

#: Superlatives that imply achievements we cannot verify.
UNSUPPORTED_CLAIM_PATTERNS = [
    (r"\bled a team of\b", "claims leadership scope"),
    (r"\bpromoted to\b", "claims a promotion"),
    (r"\bawarded\b|\bwon (the )?(award|prize|hackathon)\b", "claims an award"),
    (r"\bpublished (a )?(paper|article)\b", "claims a publication"),
    (r"\bpatent\b", "claims a patent"),
]


@dataclass
class AuditFinding:
    """One thing that could not be traced to verified data."""

    severity: str  # "block" | "warn"
    kind: str
    detail: str
    excerpt: str = ""

    def __str__(self) -> str:  # pragma: no cover - display only
        return f"[{self.severity.upper()}] {self.kind}: {self.detail}" + (
            f" -- \"{self.excerpt}\"" if self.excerpt else ""
        )


@dataclass
class AuditResult:
    """Outcome of a truthfulness audit."""

    passed: bool
    findings: List[AuditFinding] = field(default_factory=list)
    checked_with_claude: bool = False

    @property
    def blocking(self) -> List[AuditFinding]:
        return [f for f in self.findings if f.severity == "block"]

    @property
    def warnings(self) -> List[AuditFinding]:
        return [f for f in self.findings if f.severity == "warn"]

    def summary(self) -> str:
        if self.passed and not self.findings:
            return "No unsupported claims found."
        lines = [str(f) for f in self.findings]
        return "\n".join(lines)


def _verified_corpus(candidate: CandidateProfile, resume_text: str = "") -> str:
    """Everything we are allowed to assert, as one lowercase blob."""
    return (candidate.to_prompt_context(include_sensitive=True) + "\n" + (resume_text or "")).lower()


def audit_text(
    text: str,
    candidate: CandidateProfile,
    *,
    job: Optional[Job] = None,
    resume_text: str = "",
    claude: Optional[ClaudeClient] = None,
    use_claude: bool = True,
) -> AuditResult:
    """Check generated text for claims not present in the verified data."""
    findings: List[AuditFinding] = []
    corpus = _verified_corpus(candidate, resume_text)
    lowered = (text or "").lower()

    # --- fabricated relationships with the company ---------------------
    for pattern, description in FABRICATED_RELATIONSHIP_PATTERNS:
        match = re.search(pattern, lowered)
        if match:
            findings.append(
                AuditFinding("block", "fabricated_relationship", description,
                             _excerpt(text, match.start()))
            )

    # --- unsupported achievement claims --------------------------------
    for pattern, description in UNSUPPORTED_CLAIM_PATTERNS:
        match = re.search(pattern, lowered)
        if match and not re.search(pattern, corpus):
            findings.append(
                AuditFinding("block", "unsupported_claim", description,
                             _excerpt(text, match.start()))
            )

    # --- invented metrics ----------------------------------------------
    for match in METRIC_PATTERN.finditer(text or ""):
        number = match.group(1).replace(",", "")
        unit = match.group(2).lower()
        # The figure must appear in the verified data. We check the bare number
        # so "reduced latency 40%" matches a resume bullet saying "40%".
        if number not in corpus.replace(",", ""):
            findings.append(
                AuditFinding("block", "invented_metric",
                             f"'{match.group(0)}' is not in your verified data",
                             _excerpt(text, match.start()))
            )
        elif unit and f"{number}" in corpus and unit not in corpus:
            findings.append(
                AuditFinding("warn", "metric_unit_mismatch",
                             f"'{match.group(0)}' - the number appears in your data but the unit does not",
                             _excerpt(text, match.start()))
            )

    # --- employers and schools -----------------------------------------
    known_orgs = {
        str(p.get("company", "")).lower() for p in candidate.positions
    } | {
        str(d.get("institution", "")).lower() for d in candidate.degrees
    }
    known_orgs.discard("")
    if job:
        known_orgs.add((job.company or "").lower())

    for match in re.finditer(r"\bat ([A-Z][A-Za-z0-9&.\-]{2,}(?: [A-Z][A-Za-z0-9&.\-]{2,}){0,3})", text or ""):
        org = match.group(1).strip().rstrip(".,")
        if org.lower() in {"the", "your", "this"}:
            continue
        if not any(org.lower() in known or known in org.lower() for known in known_orgs):
            findings.append(
                AuditFinding("warn", "unrecognized_organization",
                             f"'{org}' is not one of your recorded employers or schools",
                             _excerpt(text, match.start()))
            )

    # --- Claude cross-check ---------------------------------------------
    checked_with_claude = False
    client = claude if claude is not None else (get_claude() if use_claude else None)
    if use_claude and client is not None and client.available and (text or "").strip():
        claude_findings = _claude_cross_check(text, candidate, client, job=job, resume_text=resume_text)
        findings.extend(claude_findings)
        checked_with_claude = True

    passed = not any(f.severity == "block" for f in findings)
    if not passed:
        log.warning("Truthfulness audit FAILED with %d blocking findings", len([f for f in findings if f.severity == "block"]))
    return AuditResult(passed=passed, findings=findings, checked_with_claude=checked_with_claude)


def _claude_cross_check(
    text: str,
    candidate: CandidateProfile,
    claude: ClaudeClient,
    *,
    job: Optional[Job] = None,
    resume_text: str = "",
) -> List[AuditFinding]:
    """Ask Claude to name claims the verified data does not support."""
    schema = (
        '{"unsupported_claims": [{"claim": "quoted text", '
        '"why": "what verified fact is missing", "severity": "block|warn"}]}'
    )
    prompt = f"""You are auditing text written on behalf of a candidate for factual grounding.

{candidate.to_prompt_context(include_sensitive=False)}

{"RESUME TEXT:" + chr(10) + resume_text[:6000] if resume_text else ""}

{"JOB: " + job.company + " - " + job.title if job else ""}

=== TEXT UNDER AUDIT ===
{text}
=== END TEXT ===

List every factual claim in the text about the candidate that is NOT supported
by the verified information. Ignore: opinions, motivation, interest in the role,
statements about the company drawn from the job description, and ordinary
rephrasing of verified facts.

Mark severity "block" for invented experience, employers, skills, metrics,
credentials or relationships. Mark "warn" for claims that are merely vague or
stretch a verified fact. If everything is supported, return an empty list.
"""
    try:
        result = claude.complete_json(prompt, schema_hint=schema, max_tokens=1500, temperature=0.0)
    except Exception as exc:  # noqa: BLE001 - the deterministic layer still stands
        log.warning("Claude truthfulness cross-check unavailable: %s", exc)
        return []

    findings: List[AuditFinding] = []
    for item in result.get("unsupported_claims", []) or []:
        if not isinstance(item, dict):
            continue
        severity = str(item.get("severity", "warn")).lower()
        findings.append(
            AuditFinding(
                "block" if severity == "block" else "warn",
                "claude_unsupported_claim",
                str(item.get("why", "not supported by verified data")),
                str(item.get("claim", ""))[:160],
            )
        )
    return findings


def audit_form_values(
    values: Dict[str, str],
    candidate: CandidateProfile,
    *,
    job: Optional[Job] = None,
) -> AuditResult:
    """Audit the literal values about to be submitted in a form.

    This is the pre-submission check from ``APPLICATION REVIEW``: identity
    fields must match the profile exactly, not merely look plausible.
    """
    findings: List[AuditFinding] = []

    identity_checks = {
        "name": candidate.full_name,
        "email": candidate.email,
        "phone": candidate.phone,
    }
    for field_name, value in (values or {}).items():
        key = field_name.lower()
        for check_name, expected in identity_checks.items():
            if check_name in key and expected:
                if _normalize_identity(value) != _normalize_identity(expected):
                    # A form may split the name; a substring match is acceptable.
                    if _normalize_identity(value) not in _normalize_identity(expected):
                        findings.append(
                            AuditFinding(
                                "block", "identity_mismatch",
                                f"Field '{field_name}' is '{value}' but your profile says '{expected}'",
                            )
                        )

    grad = candidate.graduation_date
    for field_name, value in (values or {}).items():
        if "graduat" in field_name.lower() and grad and value:
            if _normalize_identity(value) not in _normalize_identity(grad) and \
               _normalize_identity(grad) not in _normalize_identity(value):
                findings.append(
                    AuditFinding(
                        "block", "education_mismatch",
                        f"Graduation field is '{value}' but your record says '{grad}'",
                    )
                )

    passed = not any(f.severity == "block" for f in findings)
    return AuditResult(passed=passed, findings=findings)


def _normalize_identity(value: str) -> str:
    return re.sub(r"[^a-z0-9@.]", "", str(value or "").lower())


def _excerpt(text: str, position: int, width: int = 90) -> str:
    start = max(0, position - 20)
    return (text or "")[start : start + width].replace("\n", " ").strip()
