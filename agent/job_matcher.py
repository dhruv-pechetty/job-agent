"""Job matching engine.

Produces a 0-100 match score across eight weighted dimensions, plus two lists
that matter more than the score itself:

``hard_fails``
    Reasons we must not apply regardless of score. A 98% match with a missing
    required degree is still a no.
``unknowns``
    Things we could not determine. These do not sink the score, but they block
    autonomous submission and route to a human.

Claude does the qualitative dimension scoring; the hard-requirement gate is
deterministic Python, so a persuasive job description cannot talk the agent
into applying to something it does not qualify for.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from core.config import Settings, get_settings
from agent.h1b_sponsors import check_sponsor
from core.logging_setup import get_logger
from agent.candidate import CandidateProfile
from agent.claude_client import ClaudeClient, get_claude
from database.models import Job, MatchBreakdown

log = get_logger(__name__)

DIMENSIONS = [
    "technical_skills",
    "experience",
    "role_alignment",
    "education",
    "project_alignment",
    "location_preferences",
    "work_authorization",
    "other_qualifications",
]

# --------------------------------------------------------------------------- #
# Hard-requirement detection
# --------------------------------------------------------------------------- #

CLEARANCE_PATTERNS = [
    r"security clearance", r"\bts/sci\b", r"top secret", r"\bsecret clearance\b",
    r"public trust", r"\bpolygraph\b",
]

CITIZENSHIP_PATTERNS = [
    r"must be a? ?u\.?s\.? citizen", r"u\.?s\.? citizenship (is )?required",
    r"citizens? only", r"must be a united states citizen",
]

#: Ways a posting says it will not sponsor. Missing one of these means applying
#: to a job that will reject the candidate on work authorization, so the list
#: errs towards catching phrasings rather than being minimal.
#: One of these in a job title means it is plausibly in the candidate's field.
#: Used only to avoid paying to score obviously unrelated postings - it never
#: decides a match, it only decides whether asking is worth the money.
DOMAIN_TITLE_WORDS = re.compile(
    r"\b(analyst|analytics|analysis|scientist|science|data|"
    r"ai|a\.i\.|ml|mlops|machine[ -]learning|deep[ -]learning|llm|genai|"
    r"generative|intelligence|\bbi\b|insight|report(ing)?|statistic|"
    r"quantitative|quant|model(l)?ing|forecast|research|"
    r"business[ -]systems|decision|econometric|visuali[sz]ation)\b",
    re.IGNORECASE,
)

NO_SPONSORSHIP_PATTERNS = [
    # "will not / are not / do not ... sponsor"
    r"(will|are|do|can|would) ?n[o']t (be able to )?(provide|offer|sponsor)[^.]{0,40}sponsor",
    # "to" is optional: "cannot sponsor" and "unable to sponsor" both appear.
    r"(cannot|can ?not|can'?t|will ?not|won'?t|unable|not able)\s+(to\s+)?sponsor",
    r"(cannot|can ?not|can'?t|will ?not|won'?t|unable|not able)[^.]{0,30}sponsorship",
    r"do(es)? not (sponsor|provide sponsorship|offer sponsorship)",
    r"will not (sponsor|provide|offer)[^.]{0,30}(visa|sponsorship|immigration|h-?1b)",

    # "no sponsorship" in its various forms
    r"no (visa |immigration |employment )?sponsorship",
    r"sponsorship (is )?not (available|offered|provided|possible)",
    r"(visa )?sponsorship (is )?unavailable",
    r"not (currently )?(sponsoring|offering sponsorship)",
    r"without (the need for )?(current or future )?sponsorship",
    r"not eligible for (visa |employment )?sponsorship",
    r"ineligible for sponsorship",

    # Framed as a requirement on the candidate
    r"must be (legally )?authorized to work[^.]{0,60}without sponsorship",
    r"must (not )?require sponsorship",
    r"authorized to work[^.]{0,40}without[^.]{0,20}sponsorship",
    r"(us|u\.s\.) (citizens?|persons?) only",
    r"no (c2c|corp to corp|third.?party|h-?1b) ",
    r"we do not (file|sponsor|support)[^.]{0,30}(h-?1b|visa|petition)",
]

DEGREE_REQUIRED_PATTERNS = [
    (r"(ph\.?d|doctorate)[^.]{0,40}(required|must have)", "PhD"),
    (r"(master'?s?|m\.?s\.?)[^.]{0,40}(required|must have)", "Master's"),
    (r"required[^.]{0,30}(ph\.?d|doctorate)", "PhD"),
]

CLOSED_PATTERNS = [
    r"no longer accepting applications", r"this (job|position|posting) (is|has been) closed",
    r"applications? (are )?closed", r"position (has been )?filled",
]

DEGREE_RANK = {
    "high school": 1, "associate": 2, "bachelor": 3, "b.s": 3, "b.a": 3, "bs": 3, "ba": 3,
    "master": 4, "m.s": 4, "ms": 4, "mba": 4, "meng": 4,
    "phd": 5, "ph.d": 5, "doctorate": 5,
}


def _degree_rank(text: str) -> int:
    lowered = (text or "").lower()
    best = 0
    for key, rank in DEGREE_RANK.items():
        if key in lowered:
            best = max(best, rank)
    return best


#: Phrases that say the role is open to people with no experience at all.
ENTRY_LEVEL_PATTERNS = [
    r"\bentry[ -]level\b", r"\bnew ?grad(uate)?\b", r"\brecent graduate\b",
    r"no (prior |previous )?experience (is )?(required|necessary|needed)",
    r"\b0\s*[-–to]+\s*\d\s*(years?|yrs?)", r"\bearly career\b",
    r"\bjunior\b", r"\bgraduate (program|scheme|role)\b",
    r"\bintern(ship)?\b", r"\bapprentice(ship)?\b",
    r"students? (are )?(welcome|encouraged)",
]

#: A stated floor the candidate must clear, e.g. "minimum 5 years".
_HARD_MINIMUM = re.compile(
    r"(?:minimum(?: of)?|at least|must have|requires?)\s*(\d{1,2})\s*\+?\s*"
    r"(?:years?|yrs?)",
    re.IGNORECASE,
)

#: Any "N years experience" mention, including the low end of a range.
_ANY_YEARS = re.compile(
    r"(\d{1,2})\s*\+?\s*(?:[-–]\s*\d{1,2}\s*)?(?:years?|yrs?)[^.]{0,30}experience",
    re.IGNORECASE,
)


#: Countries and regions outside the US. The candidate's work authorization is
#: US-only (F-1 with CPT/OPT), so a posting elsewhere is not a weak match - it
#: is one they legally cannot take, and scoring it wastes money to reach an
#: answer the location already gave.
NON_US_LOCATION = re.compile(
    r"\b(canada|toronto|vancouver|montreal|ottawa|calgary|"
    r"united kingdom|london|manchester|edinburgh|\buk\b|"
    r"ireland|dublin|germany|berlin|munich|france|paris|"
    r"netherlands|amsterdam|spain|madrid|barcelona|portugal|lisbon|"
    r"poland|warsaw|krakow|romania|bucharest|switzerland|zurich|"
    r"sweden|stockholm|norway|oslo|denmark|copenhagen|finland|helsinki|"
    r"india|bangalore|bengaluru|hyderabad|mumbai|delhi|pune|chennai|gurgaon|noida|"
    r"singapore|japan|tokyo|china|beijing|shanghai|shenzhen|hong kong|"
    r"australia|sydney|melbourne|new zealand|auckland|"
    r"brazil|sao paulo|mexico city|argentina|buenos aires|"
    r"israel|tel aviv|\buae\b|dubai|abu dhabi|"
    r"south africa|cape town|johannesburg|"
    r"korea|seoul|taiwan|taipei|philippines|manila|vietnam|hanoi|"
    r"indonesia|jakarta|thailand|bangkok|malaysia|kuala lumpur)\b",
    re.IGNORECASE,
)

#: Signals that override the above - a US city named alongside a foreign one,
#: or an explicit US-remote posting.
US_LOCATION = re.compile(
    r"\b(united states|\busa\b|\bu\.s\.?a?\b|remote[ ,-]*(us|usa|united states)|"
    r"[A-Z][a-z]+,\s*(AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|"
    r"MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|"
    r"VA|WA|WV|WI|WY|DC)\b)",
    re.IGNORECASE,
)


def _years_required(description: str) -> Optional[int]:
    """The lowest experience bar the posting actually sets.

    Previously this took the *maximum* of every figure mentioned, so a posting
    reading "0-3 years experience; candidates with 7+ years also considered"
    came back as 7 and was hard-failed - rejecting exactly the junior role the
    candidate wants. The bar to clear is the lowest stated requirement, not the
    highest number anywhere in the text.

    An explicit floor ("minimum 5 years") still wins, since that is a stated
    requirement rather than an upper bound.
    """
    text = (description or "").lower()
    if not text:
        return None

    # An explicit floor wins outright - "minimum 8 years" is a requirement,
    # not an upper bound.
    minimums = [int(m) for m in _HARD_MINIMUM.findall(text)]
    if minimums:
        return min(minimums)

    # Otherwise the lowest figure stated is the bar to clear, because a range
    # ("0-3 years") and an alternative senior track ("7+ also considered") both
    # leave the door open at the bottom.
    numbers = [int(m) for m in _ANY_YEARS.findall(text)]
    if numbers:
        return min(numbers)

    # Only when no figure is given at all does an entry-level phrase decide it.
    # Checking this earlier let the word "intern" in a posting override an
    # explicit "10+ years of experience" stated right beside it.
    if any(re.search(p, text) for p in ENTRY_LEVEL_PATTERNS):
        return 0
    return None


def check_hard_requirements(
    job: Job, candidate: CandidateProfile, settings: Settings
) -> Tuple[List[str], List[str]]:
    """Deterministic gate. Returns ``(hard_fails, unknowns)``.

    A *hard fail* means we provably do not qualify or must not apply.
    An *unknown* means we cannot tell, which blocks autonomous submission.
    """
    text = f"{job.title or ''}\n{job.description or ''}".lower()
    fails: List[str] = []
    unknowns: List[str] = []

    # --- posting is not open ------------------------------------------
    if not job.is_active:
        fails.append("Job posting is marked inactive/closed")
    if any(re.search(p, text) for p in CLOSED_PATTERNS):
        fails.append("Posting says it is closed or no longer accepting applications")

    # --- explicit exclusions from settings -----------------------------
    company_lower = (job.company or "").lower()
    for excluded in settings.excluded_companies:
        if excluded.lower() in company_lower:
            fails.append(f"Company '{job.company}' is on your excluded list")
    title_lower = (job.title or "").lower()
    for excluded in settings.excluded_roles:
        if excluded.lower() in title_lower:
            fails.append(f"Role matches your excluded role '{excluded}'")

    # Cheap domain gate. Discovery casts a wide net per employer, so a search
    # for "Data Analyst" at a company also returns its backend and frontend
    # openings. Requiring one domain word in the title rejects those for free.
    # Deliberately generous - anything with a hint of the field passes through
    # to the real scorer, which is the component qualified to judge.
    if title_lower and not DOMAIN_TITLE_WORDS.search(title_lower):
        fails.append(
            f"Title '{job.title}' contains no analytics, data or AI/ML term"
        )

    # --- security clearance --------------------------------------------
    if any(re.search(p, text) for p in CLEARANCE_PATTERNS):
        holds = candidate.get("work_authorization.security_clearance")
        if holds is None:
            fails.append("Requires a security clearance; none recorded for you")
        elif str(holds).strip().upper() == "UNKNOWN":
            unknowns.append("Security clearance requirement - your clearance status is UNKNOWN")

    # --- citizenship ----------------------------------------------------
    if any(re.search(p, text) for p in CITIZENSHIP_PATTERNS):
        citizenship = candidate.get("work_authorization.citizenship")
        if citizenship is None:
            unknowns.append("Requires US citizenship - your citizenship is UNKNOWN")
        elif not re.search(r"\bu\.?s\.?\b|united states|american", str(citizenship), re.I):
            fails.append(f"Requires US citizenship; recorded citizenship is '{citizenship}'")

    # --- sponsorship ----------------------------------------------------
    if any(re.search(p, text) for p in NO_SPONSORSHIP_PATTERNS):
        needs_future = candidate.requires_sponsorship_future
        needs_now = candidate.requires_sponsorship_now
        if needs_future is None or needs_now is None:
            unknowns.append(
                "Posting excludes sponsorship and your sponsorship status is UNKNOWN"
            )
        elif needs_future or needs_now:
            fails.append(
                "Employer states they do not sponsor, and your verified record says "
                "you require sponsorship"
            )

    # --- location must be somewhere the candidate can legally work -----
    location = (job.location or "").strip()
    if location and NON_US_LOCATION.search(location) and not US_LOCATION.search(location):
        fails.append(
            f"Location '{job.location}' is outside the US; your work "
            "authorization (F-1, CPT/OPT) does not cover it"
        )

    # --- H-1B sponsorship history --------------------------------------
    # Only consulted when the candidate actually needs future sponsorship, and
    # only when the posting has not already said no above.
    policy = str(candidate.get("preferences.h1b_policy") or "balanced").lower()
    if candidate.requires_sponsorship_future and policy != "off" and job.company:
        verdict = check_sponsor(job.company)
        if verdict.is_known_sponsor:
            log.debug("H-1B: %s", verdict.reason)
        elif policy == "strict":
            fails.append(
                f"{job.company} is not in the H-1B sponsor dataset and h1b_policy "
                "is 'strict'. Note this means 'unproven', not 'refuses' - most "
                "sponsors are too small to appear in any dataset."
            )
        else:
            unknowns.append(
                f"No H-1B filing history on record for {job.company}. Worth "
                "confirming before you invest time in the application."
            )

    # --- work authorization known at all -------------------------------
    if not candidate.work_authorization_known:
        unknowns.append("Work authorization / sponsorship answers are not fully recorded")

    # --- degree ---------------------------------------------------------
    candidate_rank = max((_degree_rank(str(d.get("degree", ""))) for d in candidate.degrees), default=0)
    for pattern, label in DEGREE_REQUIRED_PATTERNS:
        if re.search(pattern, text):
            required_rank = _degree_rank(label)
            if candidate_rank == 0:
                unknowns.append(f"Requires a {label}; no degree recorded for you")
            elif candidate_rank < required_rank:
                fails.append(
                    f"Requires a {label}; your highest recorded degree does not meet it"
                )
            break

    # --- years of experience -------------------------------------------
    required_years = _years_required(job.description or "")
    if required_years is not None:
        actual = candidate.years_of_experience
        # "Substantially exceeds" - we allow a reasonable stretch, and only fail
        # when the gap is large enough that the application would be wasted.
        if required_years >= 5 and actual + 2 < required_years:
            fails.append(
                f"Requires ~{required_years} years of experience; your recorded "
                f"experience is {actual} years"
            )
        elif required_years > actual + 1:
            unknowns.append(
                f"Requires ~{required_years} years; you have {actual} recorded"
            )

    return fails, unknowns


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #

SCORING_SCHEMA = (
    '{"technical_skills": 0-100, "experience": 0-100, "role_alignment": 0-100,'
    ' "education": 0-100, "project_alignment": 0-100, "location_preferences": 0-100,'
    ' "work_authorization": 0-100, "other_qualifications": 0-100,'
    ' "reasoning": "3-5 sentences explaining the scores",'
    ' "concerns": ["specific gaps or risks"],'
    ' "unknowns": ["things the job asks for that the verified data does not cover"]}'
)


def label_for(score: float) -> str:
    """Map a score onto the configured bands."""
    if score >= 90:
        return "EXCELLENT"
    if score >= 85:
        return "VERY_STRONG"
    if score >= 75:
        return "GOOD"
    return "SKIP"


def _heuristic_dimensions(job: Job, candidate: CandidateProfile, settings: Settings) -> Dict[str, float]:
    """Offline fallback used when Claude is unavailable.

    Deliberately conservative: it will not push a job over the threshold on its
    own unless the overlap is genuinely strong.
    """
    text = f"{job.title or ''} {job.description or ''}".lower()
    skills = [s.lower() for s in candidate.all_skills]
    matched = [s for s in skills if s in text]
    technical = min(len(matched) / 10.0, 1.0) * 100 if skills else 0.0

    title_lower = (job.title or "").lower()
    role = 0.0
    for target in settings.target_roles or candidate.preferences.get("target_roles", []):
        target_words = set(re.findall(r"[a-z]+", target.lower()))
        title_words = set(re.findall(r"[a-z]+", title_lower))
        if target_words and target_words <= title_words:
            role = 100.0
            break
        overlap = len(target_words & title_words) / max(len(target_words), 1)
        role = max(role, overlap * 90)

    required_years = _years_required(job.description or "")
    actual = candidate.years_of_experience
    if required_years is None:
        experience = 70.0
    elif actual >= required_years:
        experience = 100.0
    else:
        experience = max(0.0, 100.0 - (required_years - actual) * 20)

    education = 70.0 if candidate.degrees else 0.0
    projects = min(len(candidate.projects) / 3.0, 1.0) * 80 if candidate.projects else 0.0

    location = 60.0
    job_loc = (job.location or "").lower()
    for pref in settings.preferred_locations:
        if pref.lower() in job_loc or "remote" in job_loc:
            location = 100.0
            break

    authorization = 100.0 if candidate.work_authorization_known else 0.0
    other = 50.0

    return {
        "technical_skills": round(technical, 1),
        "experience": round(experience, 1),
        "role_alignment": round(role, 1),
        "education": education,
        "project_alignment": round(projects, 1),
        "location_preferences": location,
        "work_authorization": authorization,
        "other_qualifications": other,
    }


class JobMatcher:
    """Scores jobs against the verified candidate profile."""

    def __init__(
        self,
        candidate: CandidateProfile,
        settings: Optional[Settings] = None,
        claude: Optional[ClaudeClient] = None,
    ) -> None:
        self.candidate = candidate
        self.settings = settings or get_settings()
        if claude is not None:
            self.claude = claude
        else:
            # Scoring runs on its own (cheaper) model - see Settings.scoring_model.
            # Every job discovered gets scored, so this is the highest-volume
            # call in the system by a wide margin.
            self.claude = ClaudeClient(model=self.settings.scoring_model)

    # ------------------------------------------------------------------ #
    def score(self, job: Job) -> MatchBreakdown:
        """Return the full breakdown for one job."""
        hard_fails, unknowns = check_hard_requirements(job, self.candidate, self.settings)

        # A hard failure is a refusal, so the score cannot change the outcome -
        # paying for a full model scoring to confirm a foregone conclusion is
        # pure waste. At ~$0.004 and ~10s each across hundreds of postings,
        # that is most of the run.
        if hard_fails:
            log.info(
                "Skipped %s without scoring - %s", job.summary(), hard_fails[0]
            )
            return MatchBreakdown(
                total=0.0,
                dimensions={dim: 0.0 for dim in DIMENSIONS},
                label="SKIP",
                reasoning="Hard requirement not met; not scored.",
                hard_fails=hard_fails,
                unknowns=unknowns,
            )

        dimensions, reasoning, extra_unknowns = self._score_dimensions(job)
        unknowns = list(dict.fromkeys([*unknowns, *extra_unknowns]))

        weights = self.settings.match_weights
        total = sum(dimensions.get(dim, 0.0) * weights.get(dim, 0.0) for dim in DIMENSIONS)
        total = round(min(max(total, 0.0), 100.0), 1)

        # A hard failure is not a low score - it is a refusal. We keep the
        # computed score for the record but force the label to SKIP so nothing
        # downstream can read a passing band off it.
        label = "SKIP" if hard_fails else label_for(total)

        breakdown = MatchBreakdown(
            total=total,
            dimensions={dim: round(dimensions.get(dim, 0.0), 1) for dim in DIMENSIONS},
            label=label,
            reasoning=reasoning,
            hard_fails=hard_fails,
            unknowns=unknowns,
        )
        log.info(
            "Scored %s -> %.1f (%s)%s",
            job.summary(), total, label,
            f" HARD FAILS: {'; '.join(hard_fails)}" if hard_fails else "",
        )
        return breakdown

    # ------------------------------------------------------------------ #
    def _score_dimensions(self, job: Job) -> Tuple[Dict[str, float], str, List[str]]:
        if not self.claude or not self.claude.available:
            log.warning("Claude unavailable - falling back to heuristic scoring for %s", job.summary())
            dims = _heuristic_dimensions(job, self.candidate, self.settings)
            return dims, "Heuristic scoring (no Claude API key configured).", [
                "Scored without Claude; treat this score as approximate"
            ]

        system_prompt, prompt = self._build_prompt(job)
        try:
            result = self.claude.complete_json(
                prompt, system=system_prompt, schema_hint=SCORING_SCHEMA,
                max_tokens=2000, temperature=0.0,
                # The system half is byte-identical across every job, so it is
                # billed once per cache window instead of once per job.
                cache_system=True,
            )
        except Exception as exc:  # noqa: BLE001 - fall back rather than crash the run
            log.error("Claude scoring failed for %s: %s", job.summary(), exc)
            dims = _heuristic_dimensions(job, self.candidate, self.settings)
            return dims, f"Heuristic scoring (Claude error: {exc}).", ["Claude scoring failed"]

        dims: Dict[str, float] = {}
        for dim in DIMENSIONS:
            try:
                dims[dim] = max(0.0, min(100.0, float(result.get(dim, 0))))
            except (TypeError, ValueError):
                dims[dim] = 0.0

        reasoning = str(result.get("reasoning", "")).strip()
        concerns = [str(c) for c in result.get("concerns", []) if c]
        if concerns:
            reasoning += "\nConcerns: " + "; ".join(concerns)
        unknowns = [str(u) for u in result.get("unknowns", []) if u]
        return dims, reasoning.strip(), unknowns

    # ------------------------------------------------------------------ #
    def _build_prompt(self, job: Job) -> Tuple[str, str]:
        """Split the scoring prompt into a cacheable half and a per-job half.

        Everything that does not change between jobs - the candidate profile,
        the weights, the scoring rubric - goes in the system prompt behind a
        cache breakpoint. Only the posting itself varies, so repeat jobs pay
        for the posting and a cache read rather than the whole profile again.
        """
        weights = self.settings.match_weights
        weight_lines = "\n".join(
            f"  {dim}: {weights.get(dim, 0) * 100:.0f}%" for dim in DIMENSIONS
        )
        prefs = self.candidate.preferences

        system_prompt = f"""You score job postings against one specific candidate.
Score each dimension 0-100 independently; the weights below are applied by the
caller, not by you.

DIMENSION WEIGHTS (for context only):
{weight_lines}

{self.candidate.to_prompt_context(include_sensitive=True)}

CANDIDATE PREFERENCES:
  Target roles: {prefs.get('target_roles', 'UNKNOWN')}
  Preferred locations: {prefs.get('preferred_locations', 'UNKNOWN')}
  Remote preference: {prefs.get('remote_preference', 'UNKNOWN')}
  Job type: {prefs.get('job_types', 'UNKNOWN')}

Scoring guidance:
- technical_skills: overlap between required technologies and the candidate's
  verified skills. Do not credit skills that are not listed above.
- experience: does the candidate's actual recorded experience meet what the
  posting asks for? An internship posting asking for no experience should score
  high even with little experience.
- role_alignment: do the day-to-day responsibilities match what the candidate
  is targeting?
- education: degree level, field and graduation timing versus requirements.
- project_alignment: do the candidate's recorded projects demonstrate the work
  this job involves?
- location_preferences: location and remote policy versus stated preferences.
- work_authorization: can the candidate legally take this role given the
  verified authorization data? Score 0 if the posting conflicts with it, and
  list it under unknowns if the data does not say.
- other_qualifications: certifications, domain knowledge, languages, anything
  else the posting names.

Put anything the posting requires that the verified data does not cover into
"unknowns". Never assume the candidate has something that is not listed."""

        user_prompt = f"""Score this posting for the candidate described above.

=== JOB POSTING ===
Company: {job.company}
Title: {job.title}
Location: {job.location or 'UNKNOWN'}
Employment type: {job.employment_type or 'UNKNOWN'}
Remote: {job.remote_type or 'UNKNOWN'}
Salary: {job.salary_text or 'not stated'}

Description:
{(job.description or '')[:14000]}
=== END JOB POSTING ==="""

        return system_prompt, user_prompt
