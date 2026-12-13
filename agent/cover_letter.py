"""Cover letter generation.

Writes a letter specific to one company and one role, using only facts from the
verified candidate data and the job description. Every generated letter goes
through :mod:`agent.truthfulness` before it is saved; a letter that fails the
audit is never written to disk as a submittable artifact.

Output is saved twice - ``.txt`` for inspection and ``.pdf`` for upload -
under ``cover_letters/`` keyed by application id.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from core.config import COVER_LETTER_DIR
from core.errors import FabricationError
from core.logging_setup import get_logger
from agent.candidate import CandidateProfile
from agent.claude_client import ClaudeClient, get_claude
from agent.truthfulness import AuditResult, audit_text
from database.models import Job, Resume

log = get_logger(__name__)


@dataclass
class GeneratedLetter:
    """A finished cover letter plus its audit trail."""

    body: str
    txt_path: Optional[Path]
    pdf_path: Optional[Path]
    model: str
    audit: AuditResult

    @property
    def passed_audit(self) -> bool:
        return self.audit.passed


PROMPT = """Write a cover letter for this application.

{candidate_context}

{resume_context}

=== JOB POSTING ===
Company: {company}
Position: {title}
Location: {location}

{description}
=== END JOB POSTING ===

Requirements for the letter:
- Address the specific company and the specific role. Reference what this job
  actually asks for, drawn from the posting above.
- Draw on the candidate's real experience, projects and skills from the
  verified information. Name specific ones that are relevant to this posting.
- 250-350 words. Three or four short paragraphs.
- First person, direct, plain. Write the way a competent person writes when
  they are not trying to impress - concrete over grand.
- No greeting line and no sign-off; those are added separately.

Hard prohibitions - these make the letter unusable:
- Do not invent experience, employers, projects, metrics, coursework or skills.
- Do not claim to have used the company's product, met anyone there, been
  referred, or spoken with anyone at the company.
- Do not assert facts about the company beyond what the job posting states.
- Do not restate the job description back at them.
- Do not use "I am excited to apply", "I am writing to express my interest",
  "perfect fit", "passionate about", "dynamic", "synergy", "leverage my
  skillset", or similar filler.
- If the verified information is too thin to write an honest letter, reply with
  exactly: INSUFFICIENT_INFORMATION

Write only the body paragraphs.
"""


class CoverLetterWriter:
    """Generates and persists cover letters."""

    def __init__(
        self,
        candidate: CandidateProfile,
        claude: Optional[ClaudeClient] = None,
        output_dir: Path = COVER_LETTER_DIR,
    ) -> None:
        self.candidate = candidate
        self.claude = claude if claude is not None else get_claude()
        self.output_dir = output_dir
        self.output_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    def generate(
        self,
        job: Job,
        *,
        application_id: int,
        resume: Optional[Resume] = None,
        save: bool = True,
    ) -> GeneratedLetter:
        """Write, audit and (optionally) save a letter for one application."""
        if not self.claude or not self.claude.available:
            raise FabricationError(
                "Cover letter generation needs Claude. Set ANTHROPIC_API_KEY, or "
                "the agent will pause the application for you to supply a letter."
            )

        resume_context = ""
        if resume and resume.extracted_text:
            resume_context = (
                "=== SELECTED RESUME (the letter must stay consistent with this) ===\n"
                + resume.extracted_text[:8000]
                + "\n=== END RESUME ==="
            )

        prompt = PROMPT.format(
            candidate_context=self.candidate.to_prompt_context(),
            resume_context=resume_context,
            company=job.company,
            title=job.title,
            location=job.location or "not stated",
            description=(job.description or "")[:12000],
        )

        response = self.claude.complete(prompt, max_tokens=1400, temperature=0.5)
        body = response.text.strip()

        if "INSUFFICIENT_INFORMATION" in body:
            raise FabricationError(
                f"Not enough verified information to write an honest cover letter for "
                f"{job.summary()}. Add the missing details to candidate/ and retry."
            )

        body = _strip_salutations(body)

        audit = audit_text(
            body,
            self.candidate,
            job=job,
            resume_text=(resume.extracted_text or "" if resume else ""),
            claude=self.claude,
        )
        if not audit.passed:
            log.error(
                "Cover letter for %s failed the truthfulness audit:\n%s",
                job.summary(), audit.summary(),
            )
            return GeneratedLetter(
                body=body, txt_path=None, pdf_path=None,
                model=response.model, audit=audit,
            )

        letter = _assemble(body, self.candidate, job)

        txt_path = pdf_path = None
        if save:
            txt_path, pdf_path = self._save(letter, job, application_id)

        log.info("Cover letter ready for %s (%d words)", job.summary(), len(letter.split()))
        return GeneratedLetter(
            body=letter, txt_path=txt_path, pdf_path=pdf_path,
            model=response.model, audit=audit,
        )

    # ------------------------------------------------------------------ #
    def _save(self, letter: str, job: Job, application_id: int) -> tuple[Path, Optional[Path]]:
        slug = _slugify(f"{job.company}-{job.title}")
        stem = f"app{application_id:05d}_{slug}"

        txt_path = self.output_dir / f"{stem}.txt"
        txt_path.write_text(letter, encoding="utf-8")

        pdf_path = self.output_dir / f"{stem}.pdf"
        try:
            _write_pdf(letter, pdf_path)
        except Exception as exc:  # noqa: BLE001 - the .txt is still usable
            log.warning("Could not render cover letter PDF (%s); .txt saved at %s", exc, txt_path)
            pdf_path = None
        return txt_path, pdf_path


# --------------------------------------------------------------------------- #
# Assembly and rendering
# --------------------------------------------------------------------------- #
def _strip_salutations(body: str) -> str:
    """Remove any greeting/sign-off the model added despite instructions."""
    lines = body.splitlines()
    while lines and re.match(
        r"^\s*(dear\b|to whom it may concern|hi\b|hello\b)", lines[0], re.IGNORECASE
    ):
        lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and re.match(
        r"^\s*(sincerely|regards|best|thank you|yours)\b", lines[-1], re.IGNORECASE
    ):
        lines.pop()
    # A trailing bare name line is a sign-off remnant.
    while lines and lines[-1].strip() and len(lines[-1].split()) <= 4 and not lines[-1].strip().endswith("."):
        lines.pop()
    return "\n".join(lines).strip()


def _assemble(body: str, candidate: CandidateProfile, job: Job) -> str:
    """Wrap the body in a header, greeting and sign-off."""
    header: List[str] = []
    if candidate.full_name:
        header.append(candidate.full_name)
    contact = [v for v in (candidate.email, candidate.phone, candidate.location_string) if v]
    if contact:
        header.append(" | ".join(contact))
    links = [
        candidate.get("profile.linkedin_url"),
        candidate.get("profile.github_url"),
        candidate.get("profile.portfolio_url"),
    ]
    links = [l for l in links if l]
    if links:
        header.append(" | ".join(links))

    parts: List[str] = []
    if header:
        parts.append("\n".join(header))
        parts.append("")
    parts.append(f"Hiring Team, {job.company}")
    parts.append("")
    parts.append(f"Re: {job.title}")
    parts.append("")
    parts.append(body)
    parts.append("")
    parts.append("Sincerely,")
    parts.append(candidate.full_name or "")
    return "\n".join(parts).strip() + "\n"


def _write_pdf(text: str, path: Path) -> None:
    """Render the letter to a simple, ATS-friendly single-column PDF."""
    from fpdf import FPDF

    pdf = FPDF(format="letter", unit="pt")
    pdf.set_auto_page_break(auto=True, margin=54)
    pdf.add_page()
    pdf.set_margins(left=54, top=54, right=54)
    pdf.set_font("Helvetica", size=11)

    usable_width = pdf.w - pdf.l_margin - pdf.r_margin
    for line in text.split("\n"):
        if not line.strip():
            pdf.ln(9)
            continue
        # fpdf2 core fonts are latin-1 only; fold anything outside it.
        safe = line.encode("latin-1", "replace").decode("latin-1")
        pdf.multi_cell(usable_width, 15, safe)
    pdf.output(str(path))


def _slugify(value: str, max_length: int = 60) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", value).strip("-").lower()
    return slug[:max_length] or "application"
