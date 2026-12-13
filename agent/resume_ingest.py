"""Resume ingestion.

Reads every file in ``candidate/resumes/``, extracts its text, and builds
metadata used later to pick the right resume for a job. Metadata is derived
two ways:

* a dependency-free keyword pass that always runs, and
* an optional Claude pass that adds a category and a topic profile.

Both only ever *describe* the resume. Neither invents content.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List

from core.config import RESUME_DIR
from core.logging_setup import get_logger
from database.database import Database
from database.models import Resume

log = get_logger(__name__)

SUPPORTED_SUFFIXES = {".pdf", ".txt", ".md", ".docx"}

#: Skill vocabulary used by the offline keyword pass. Extend freely - it only
#: affects ranking, never the content of any document.
SKILL_VOCABULARY = [
    # languages
    "python", "java", "javascript", "typescript", "c++", "c#", "go", "rust",
    "r", "sql", "scala", "matlab", "bash", "swift", "kotlin", "php", "ruby",
    # ai / ml
    "machine learning", "deep learning", "neural network", "nlp",
    "natural language processing", "computer vision", "llm", "transformer",
    "pytorch", "tensorflow", "keras", "scikit-learn", "sklearn", "hugging face",
    "langchain", "rag", "retrieval augmented generation", "fine-tuning",
    "generative ai", "genai", "reinforcement learning", "xgboost", "mlops",
    "prompt engineering", "embeddings", "vector database", "openai", "anthropic",
    # data
    "pandas", "numpy", "spark", "hadoop", "airflow", "dbt", "etl", "snowflake",
    "databricks", "bigquery", "redshift", "data warehouse", "data pipeline",
    "statistics", "a/b testing", "regression", "forecasting", "time series",
    # bi / analytics
    "tableau", "power bi", "looker", "excel", "vba", "google analytics",
    "dashboard", "kpi", "business intelligence", "data visualization",
    # engineering
    "react", "node", "django", "flask", "fastapi", "spring", "rest api",
    "graphql", "microservices", "docker", "kubernetes", "terraform",
    "aws", "azure", "gcp", "ci/cd", "git", "jenkins", "linux",
    # databases
    "postgresql", "mysql", "mongodb", "redis", "elasticsearch", "sqlite",
    # process
    "agile", "scrum", "jira", "stakeholder management", "requirements gathering",
    "product management", "user stories", "process improvement",
]

#: Maps a resume filename / content signature to a coarse category. Used as a
#: fallback when Claude is unavailable.
CATEGORY_HINTS = {
    "ai_ml": ["ai", "ml", "machine learning", "deep learning", "llm", "genai"],
    "data_science": ["data scien", "statistic", "modeling", "analytics engineer"],
    "business_analytics": ["business analytics", "bi ", "tableau", "power bi"],
    "business_analyst": ["business analyst", "requirements", "stakeholder"],
    "software_engineering": ["software engineer", "backend", "full stack", "frontend"],
    "data_analyst": ["data analyst", "reporting", "dashboard"],
}


@dataclass
class ExtractedResume:
    """One resume file plus everything we derived from it."""

    name: str
    path: Path
    text: str
    file_hash: str
    page_count: int
    metadata: Dict[str, Any]

    @property
    def category(self) -> str:
        return str(self.metadata.get("category", "general"))


def file_hash(path: Path) -> str:
    """SHA-256 of the file, so re-ingestion can skip unchanged resumes."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def extract_text(path: Path) -> tuple[str, int]:
    """Return ``(text, page_count)`` for a resume file."""
    suffix = path.suffix.lower()

    if suffix in {".txt", ".md"}:
        return path.read_text(encoding="utf-8", errors="replace"), 1

    if suffix == ".pdf":
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - install-time problem
            raise RuntimeError(
                "pypdf is required to read PDF resumes. Run: pip install -r requirements.txt"
            ) from exc
        reader = PdfReader(str(path))
        pages = [(page.extract_text() or "") for page in reader.pages]
        return "\n".join(pages), len(reader.pages)

    if suffix == ".docx":
        try:
            import zipfile
            from xml.etree import ElementTree
        except ImportError:  # pragma: no cover
            return "", 0
        # Read document.xml directly - avoids a python-docx dependency.
        with zipfile.ZipFile(path) as zf:
            xml = zf.read("word/document.xml")
        ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
        root = ElementTree.fromstring(xml)
        paragraphs = [
            "".join(node.text or "" for node in para.iter(f"{{{ns['w']}}}t"))
            for para in root.iter(f"{{{ns['w']}}}p")
        ]
        return "\n".join(paragraphs), 1

    raise ValueError(f"Unsupported resume format: {path.suffix}")


def keyword_metadata(text: str, filename: str) -> Dict[str, Any]:
    """Offline metadata: matched skills, section titles, coarse category."""
    lowered = text.lower()

    skills = sorted({s for s in SKILL_VOCABULARY if s in lowered})

    # Job titles that appear as standalone-ish lines.
    titles: List[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if 3 < len(stripped) < 80 and re.search(
            r"\b(engineer|analyst|scientist|developer|intern|manager|consultant|researcher)\b",
            stripped, re.IGNORECASE,
        ):
            titles.append(stripped)

    haystack = f"{filename.lower()} {lowered[:3000]}"
    scores = {
        cat: sum(1 for hint in hints if hint in haystack)
        for cat, hints in CATEGORY_HINTS.items()
    }
    best = max(scores, key=lambda k: scores[k])
    category = best if scores[best] > 0 else "general"

    words = re.findall(r"[a-zA-Z][a-zA-Z+#.\-]{2,}", lowered)
    stop = {
        "the", "and", "for", "with", "from", "that", "this", "was", "were",
        "using", "used", "into", "over", "across", "their", "have", "has",
    }
    freq: Dict[str, int] = {}
    for word in words:
        if word not in stop and len(word) > 3:
            freq[word] = freq.get(word, 0) + 1
    keywords = [w for w, _ in sorted(freq.items(), key=lambda kv: -kv[1])[:60]]

    return {
        "skills": skills,
        "titles": titles[:12],
        "category": category,
        "keywords": keywords,
        "word_count": len(words),
        "source": "keyword",
    }


def enrich_with_claude(text: str, base: Dict[str, Any]) -> Dict[str, Any]:
    """Optional Claude pass that adds a category and a topical profile.

    Failures are non-fatal - the keyword metadata already works on its own.
    """
    from agent.claude_client import get_claude

    claude = get_claude()
    if not claude.available:
        return base

    schema = (
        '{"category": "ai_ml|data_science|business_analytics|business_analyst|'
        'software_engineering|data_analyst|general",'
        ' "primary_focus": "one short phrase",'
        ' "skills": ["skills that literally appear in the resume"],'
        ' "role_titles": ["titles this resume targets well"],'
        ' "strength_summary": "2 sentences, factual, no embellishment"}'
    )
    try:
        result = claude.complete_json(
            "Classify this resume. Only list skills that literally appear in the text. "
            "Do not infer or add anything.\n\n=== RESUME ===\n" + text[:12000],
            schema_hint=schema,
            max_tokens=1200,
        )
    except Exception as exc:  # noqa: BLE001 - enrichment is best-effort
        log.warning("Claude resume enrichment failed (%s); using keyword metadata", exc)
        return base

    merged = dict(base)
    merged.update(
        {
            "category": result.get("category", base.get("category", "general")),
            "primary_focus": result.get("primary_focus"),
            "role_titles": result.get("role_titles", []),
            "strength_summary": result.get("strength_summary"),
            "source": "keyword+claude",
        }
    )
    # Union the two skill lists, keeping only skills present in the text.
    lowered = text.lower()
    claude_skills = [s for s in result.get("skills", []) if str(s).lower() in lowered]
    merged["skills"] = sorted({*base.get("skills", []), *claude_skills})
    return merged


def ingest_resume(path: Path, *, use_claude: bool = True) -> ExtractedResume:
    """Extract and describe a single resume file."""
    text, pages = extract_text(path)
    if len(text.strip()) < 100:
        log.warning(
            "%s produced almost no text (%d chars). If it is a scanned image, "
            "export a text-based PDF instead.",
            path.name, len(text.strip()),
        )
    metadata = keyword_metadata(text, path.name)
    if use_claude:
        metadata = enrich_with_claude(text, metadata)
    return ExtractedResume(
        name=path.stem,
        path=path,
        text=text,
        file_hash=file_hash(path),
        page_count=pages,
        metadata=metadata,
    )


def ingest_all(
    db: Database,
    directory: Path = RESUME_DIR,
    *,
    use_claude: bool = True,
    force: bool = False,
) -> List[Resume]:
    """Ingest every resume in ``directory`` into the database.

    Unchanged files (same hash) are skipped unless ``force`` is set.
    """
    directory.mkdir(parents=True, exist_ok=True)
    existing = {r.name: r for r in db.list_resumes()}
    stored: List[Resume] = []

    files = sorted(
        p for p in directory.iterdir()
        if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES and not p.name.startswith(".")
    )
    if not files:
        log.warning("No resumes found in %s", directory)
        return []

    for path in files:
        prior = existing.get(path.stem)
        current_hash = file_hash(path)
        if prior and prior.file_hash == current_hash and not force:
            log.info("Resume unchanged, skipping: %s", path.name)
            stored.append(prior)
            continue

        log.info("Ingesting resume: %s", path.name)
        extracted = ingest_resume(path, use_claude=use_claude)
        stored.append(
            db.upsert_resume(
                Resume(
                    name=extracted.name,
                    file_path=str(path.resolve()),
                    file_hash=extracted.file_hash,
                    category=extracted.category,
                    extracted_text=extracted.text,
                    metadata=json.dumps(extracted.metadata),
                    page_count=extracted.page_count,
                )
            )
        )
        db.record_event(
            "RESUME_INGESTED",
            f"{path.name} -> {extracted.category}",
            metadata={"skills": len(extracted.metadata.get("skills", []))},
        )
    return stored
