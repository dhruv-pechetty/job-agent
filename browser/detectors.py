"""Page-state detection.

Pure functions over page text/HTML plus a few DOM probes, so the detection
rules are unit-testable without a live browser.

The CAPTCHA detector exists to make the agent *stop*. There is deliberately no
solving, bypassing or evasion anywhere in this project - a detected challenge
raises, the application is parked in ``CAPTCHA_REQUIRED``, and the human is
notified.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, List, Optional, Sequence


class PageKind(str, Enum):
    """What the current page appears to be."""

    APPLICATION_FORM = "APPLICATION_FORM"
    JOB_DESCRIPTION = "JOB_DESCRIPTION"
    LOGIN = "LOGIN"
    CAPTCHA = "CAPTCHA"
    CONFIRMATION = "CONFIRMATION"
    ERROR = "ERROR"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"


# --------------------------------------------------------------------------- #
# Signatures
# --------------------------------------------------------------------------- #
CAPTCHA_TEXT_PATTERNS = [
    r"\bcaptcha\b",
    r"i'?m not a robot", r"verify (you are|you're) human", r"are you a human",
    r"security check", r"unusual traffic", r"prove you'?re not a robot",
    r"complete the security verification", r"press and hold",
    r"checking (your|if the site) (browser|connection)",
    r"access denied.{0,40}(bot|automat)",
    r"enable javascript and cookies to continue",
]

CAPTCHA_DOM_SELECTORS = [
    "iframe[src*='recaptcha']",
    "iframe[src*='hcaptcha']",
    "iframe[title*='challenge' i]",
    "iframe[src*='turnstile']",
    "iframe[src*='arkoselabs']",
    "iframe[src*='funcaptcha']",
    "div.g-recaptcha",
    "div.h-captcha",
    "div.cf-turnstile",
    "#px-captcha",
    "[data-sitekey]",
]

#: Phrases that only a real login wall uses. A bare "Sign in" is NOT here -
#: it is the header button on nearly every site on the web, and treating it as
#: a wall silently killed any source whose pages carry one.
LOGIN_TEXT_PATTERNS = [
    r"please (sign|log) ?in",
    r"session (has )?expired",
    r"you (must|need to|have to) (be )?(sign|log) ?(ed)? ?in",
    r"(sign|log) ?in (to|before you can) (continue|view|access|apply)",
    r"authentication required",
    r"access denied",
    r"two-factor", r"verification code (was )?sent",
    r"forgot (your )?password",
    r"create an account to (continue|view|apply)",
    r"members? only",
]

#: Weak signals: real on a login page, but also present in ordinary headers.
#: Only counted when something structural agrees - see ``detect_login``.
LOGIN_WEAK_TEXT_PATTERNS = [
    r"\bsign in\b", r"\blog ?in\b",
    r"continue with (google|linkedin|github)",
]

LOGIN_DOM_SELECTORS = [
    "input[type='password']",
    "form[action*='login' i]",
    "form[action*='signin' i]",
]

CONFIRMATION_PATTERNS = [
    r"thank you for (applying|your application|your interest)",
    r"application (has been )?(successfully )?(submitted|received|completed|sent)",
    r"we('| ha)ve received your application",
    r"your application (is|was) (complete|submitted|received)",
    r"submission (successful|complete|received)",
    r"application id\b", r"confirmation (number|id|code)\b",
    r"reference (number|id)\b",
    r"you('ll| will) hear from us",
    r"we'll be in touch",
]

ERROR_PATTERNS = [
    r"(this field|these fields) (is|are) required",
    r"please (correct|fix|complete|fill|review) the (error|following|required)",
    r"something went wrong", r"an error (has )?occurred",
    r"invalid (email|phone|input|format|file)",
    r"upload failed", r"file (is )?too large",
    r"we couldn'?t (process|submit)",
]

CLOSED_PATTERNS = [
    r"no longer (accepting|available)",
    r"this (job|position|posting|requisition) (is|has been) (closed|filled|expired|removed)",
    r"applications? (are )?closed",
    r"position (has been )?filled",
    r"job not found", r"posting (has )?expired",
]

APPLICATION_FORM_PATTERNS = [
    r"apply (for|to) this (job|position|role)",
    r"submit (your )?application",
    r"application form",
    r"(upload|attach) (your )?(resume|cv)",
    r"personal information",
    r"work (experience|history)",
    r"voluntary self-?identification",
]

CONFIRMATION_ID_PATTERNS = [
    # "Application ID: APP-123", "Confirmation number is R-99213-A", "Ref #12345"
    r"(?:application|confirmation|reference|requisition|tracking)\s*"
    r"(?:id|number|no\.?|#|code)?"
    r"(?:\s+(?:is|was))?\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9\-_]{4,24})",
    r"\b(?:ref|id)\s*[:#]\s*([A-Za-z0-9][A-Za-z0-9\-_]{4,24})",
]


# --------------------------------------------------------------------------- #
@dataclass
class DetectionResult:
    """What we concluded about the page, and why."""

    kind: PageKind
    signals: List[str] = field(default_factory=list)
    confirmation_id: Optional[str] = None

    @property
    def is_blocked(self) -> bool:
        """True when a human has to intervene before anything else happens."""
        return self.kind in {PageKind.CAPTCHA, PageKind.LOGIN}


def _matches(text: str, patterns: Sequence[str]) -> List[str]:
    lowered = (text or "").lower()
    return [p for p in patterns if re.search(p, lowered)]


def detect_captcha(text: str, present_selectors: Sequence[str] = ()) -> DetectionResult:
    """Detect a CAPTCHA or bot-check.

    ``present_selectors`` is the subset of :data:`CAPTCHA_DOM_SELECTORS` that
    the caller confirmed exist in the DOM.
    """
    signals = [f"text:{p}" for p in _matches(text, CAPTCHA_TEXT_PATTERNS)]
    signals += [f"dom:{s}" for s in present_selectors]
    return DetectionResult(
        kind=PageKind.CAPTCHA if signals else PageKind.UNKNOWN, signals=signals
    )


def detect_login(text: str, present_selectors: Sequence[str] = ()) -> DetectionResult:
    """Decide whether the page is a login wall.

    A header "Sign in" button is not a wall. Classification therefore needs
    either unambiguous wall language, or a structural signal (a password field
    or a login form) - a weak phrase on its own is not enough, or every site
    with a sign-in link in its nav would be treated as gated.
    """
    strong = [f"text:{p}" for p in _matches(text, LOGIN_TEXT_PATTERNS)]
    dom = [f"dom:{s}" for s in present_selectors]
    weak = [f"weak:{p}" for p in _matches(text, LOGIN_WEAK_TEXT_PATTERNS)]

    if strong or dom:
        signals = strong + dom + weak
    else:
        signals = []  # weak evidence alone does not make a login wall

    return DetectionResult(
        kind=PageKind.LOGIN if signals else PageKind.UNKNOWN, signals=signals
    )


def extract_confirmation_id(text: str) -> Optional[str]:
    """Pull an application/confirmation id out of a success page."""
    for pattern in CONFIRMATION_ID_PATTERNS:
        match = re.search(pattern, text or "", re.IGNORECASE)
        if match:
            candidate = match.group(1).strip()
            # Reject matches that are just a word like "REQUIRED".
            if re.search(r"\d", candidate):
                return candidate
    return None


def detect_confirmation(text: str) -> DetectionResult:
    signals = _matches(text, CONFIRMATION_PATTERNS)
    return DetectionResult(
        kind=PageKind.CONFIRMATION if signals else PageKind.UNKNOWN,
        signals=signals,
        confirmation_id=extract_confirmation_id(text) if signals else None,
    )


def detect_errors(text: str) -> List[str]:
    """Return the validation-error signatures present on the page."""
    return _matches(text, ERROR_PATTERNS)


def classify_page(
    text: str,
    *,
    captcha_selectors: Sequence[str] = (),
    login_selectors: Sequence[str] = (),
    url: str = "",
) -> DetectionResult:
    """Decide what kind of page this is.

    Precedence matters: a CAPTCHA on an application form is still a CAPTCHA,
    and a confirmation page that also mentions "sign in" is still a
    confirmation.
    """
    captcha = detect_captcha(text, captcha_selectors)
    if captcha.kind is PageKind.CAPTCHA:
        return captcha

    confirmation = detect_confirmation(text)
    if confirmation.kind is PageKind.CONFIRMATION:
        return confirmation

    closed_signals = _matches(text, CLOSED_PATTERNS)
    if closed_signals:
        return DetectionResult(PageKind.CLOSED, closed_signals)

    # A password field is only a login page if we are not already mid-form;
    # some application forms ask you to create an account inline.
    form_signals = _matches(text, APPLICATION_FORM_PATTERNS)
    login = detect_login(text, login_selectors)
    if login.kind is PageKind.LOGIN and not form_signals:
        return login

    if form_signals:
        return DetectionResult(PageKind.APPLICATION_FORM, form_signals)

    error_signals = detect_errors(text)
    if error_signals:
        return DetectionResult(PageKind.ERROR, error_signals)

    if re.search(r"/jobs?/|/careers?/|/positions?/", (url or "").lower()):
        return DetectionResult(PageKind.JOB_DESCRIPTION, ["url pattern"])

    return DetectionResult(PageKind.UNKNOWN, [])


async def probe_selectors(page: Any, selectors: Sequence[str]) -> List[str]:
    """Return the subset of ``selectors`` present on a live page."""
    present: List[str] = []
    for selector in selectors:
        try:
            if await page.locator(selector).count() > 0:
                present.append(selector)
        except Exception:  # noqa: BLE001 - a bad selector must not break detection
            continue
    return present


async def inspect_page(page: Any) -> DetectionResult:
    """Classify a live Playwright page."""
    try:
        text = await page.inner_text("body")
    except Exception:  # noqa: BLE001 - page may be mid-navigation
        text = ""
    captcha_selectors = await probe_selectors(page, CAPTCHA_DOM_SELECTORS)
    login_selectors = await probe_selectors(page, LOGIN_DOM_SELECTORS)
    return classify_page(
        text,
        captcha_selectors=captcha_selectors,
        login_selectors=login_selectors,
        url=page.url,
    )
