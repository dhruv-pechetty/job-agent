"""The browser worker.

Drives one application form on one page: navigate, read fields, fill, upload,
verify, and (only when explicitly told) submit.

Two invariants hold throughout:

* **Never bypass a challenge.** A detected CAPTCHA or login raises immediately.
* **Never assume submission succeeded.** :meth:`verify_submission` looks for a
  confirmation page, message or id, and reports what it actually found.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional

from core.errors import (
    AuthenticationRequired,
    CaptchaDetected,
    PageLoadError,
)
from core.logging_setup import get_logger
from browser.detectors import DetectionResult, PageKind, detect_errors, inspect_page
from browser.form_fields import (
    NON_FINAL_BUTTON_TEXT,
    FormField,
    discover_fields,
    find_submit_button_selectors,
)

log = get_logger(__name__)


@dataclass
class FillResult:
    """Outcome of filling one field."""

    field: FormField
    value: str
    filled: bool
    verified: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.filled and not self.error


@dataclass
class SubmissionResult:
    """What we observed after clicking submit."""

    submitted: bool
    confirmation_id: Optional[str] = None
    confirmation_text: str = ""
    page_kind: PageKind = PageKind.UNKNOWN
    signals: List[str] = field(default_factory=list)
    screenshot_path: Optional[str] = None

    @property
    def is_ambiguous(self) -> bool:
        """We clicked, but the page did not confirm. A human must check."""
        return self.submitted and self.page_kind is not PageKind.CONFIRMATION


class PlaywrightWorker:
    """Wraps a single Playwright page with application-form operations."""

    def __init__(self, page: Any, *, timeout_ms: int = 30000) -> None:
        self.page = page
        self.timeout_ms = timeout_ms

    # ------------------------------------------------------------------ #
    # Navigation
    # ------------------------------------------------------------------ #
    async def navigate(self, url: str, *, wait_for_network: bool = True) -> DetectionResult:
        """Load a URL and classify what came back.

        Raises on a CAPTCHA or a login wall rather than trying to get past it.
        """
        log.info("Navigating to %s", url)
        try:
            await self.page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            raise PageLoadError(f"Could not load {url}: {exc}") from exc

        if wait_for_network:
            await self.settle()

        result = await inspect_page(self.page)
        log.info("Page classified as %s (%s)", result.kind.value, ", ".join(result.signals[:3]))

        if result.kind is PageKind.CAPTCHA:
            raise CaptchaDetected(
                f"CAPTCHA / bot check detected at {self.page.url}. "
                f"Signals: {', '.join(result.signals[:4])}. Stopping - a human must handle this."
            )
        if result.kind is PageKind.LOGIN:
            raise AuthenticationRequired(
                f"This page requires a login: {self.page.url}. "
                "Run scripts/setup_login.py to sign in manually, then retry."
            )
        return result

    async def settle(self, *, idle_ms: int = 1200) -> None:
        """Wait for dynamic content to stop arriving.

        ``networkidle`` is unreliable on pages with long-polling, so we fall
        back to a short fixed settle after a bounded wait.
        """
        try:
            await self.page.wait_for_load_state("networkidle", timeout=min(self.timeout_ms, 12000))
        except Exception:  # noqa: BLE001 - long-polling pages never go idle
            pass
        await asyncio.sleep(idle_ms / 1000)

    async def inspect(self) -> DetectionResult:
        """Re-classify the current page without navigating."""
        return await inspect_page(self.page)

    async def guard(self) -> None:
        """Raise if the page has become a CAPTCHA or login wall mid-flow."""
        result = await self.inspect()
        if result.kind is PageKind.CAPTCHA:
            raise CaptchaDetected(
                f"CAPTCHA appeared mid-application at {self.page.url}: "
                f"{', '.join(result.signals[:4])}"
            )
        if result.kind is PageKind.LOGIN:
            raise AuthenticationRequired(f"Session expired at {self.page.url}")

    # ------------------------------------------------------------------ #
    # Reading
    # ------------------------------------------------------------------ #
    async def discover(self) -> List[FormField]:
        """List every fillable field on the page."""
        return await discover_fields(self.page)

    async def page_text(self) -> str:
        try:
            return await self.page.inner_text("body")
        except Exception:  # noqa: BLE001
            return ""

    async def validation_errors(self) -> List[str]:
        """Visible validation errors, both by signature and by ARIA."""
        errors = detect_errors(await self.page_text())
        try:
            live = self.page.locator("[aria-invalid='true'], .error:visible, [role='alert']")
            for i in range(min(await live.count(), 10)):
                text = (await live.nth(i).inner_text()).strip()
                if text and text not in errors:
                    errors.append(text[:200])
        except Exception:  # noqa: BLE001
            pass
        return errors

    # ------------------------------------------------------------------ #
    # Writing
    # ------------------------------------------------------------------ #
    async def fill_field(self, form_field: FormField, value: str) -> FillResult:
        """Fill one field and read the value back to confirm it stuck."""
        locator = self._locator(form_field)
        try:
            if form_field.field_type == "select":
                await self._select_option(locator, value)
            elif form_field.field_type == "radio":
                await self._select_radio(form_field, value)
            elif form_field.field_type == "checkbox":
                want = str(value).strip().lower() in {"true", "yes", "1", "on", "checked"}
                await locator.set_checked(want, timeout=self.timeout_ms)
            elif form_field.field_type == "file":
                return FillResult(form_field, value, filled=False,
                                  error="Use upload_file() for file inputs")
            else:
                await locator.fill("", timeout=self.timeout_ms)
                await locator.fill(str(value), timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not fill '%s': %s", form_field.question_text, exc)
            return FillResult(form_field, value, filled=False, error=str(exc)[:200])

        verified = await self.verify_field(form_field, value)
        return FillResult(form_field, value, filled=True, verified=verified)

    async def _select_option(self, locator: Any, value: str) -> None:
        """Choose a <select> option by label, then by value."""
        try:
            await locator.select_option(label=str(value), timeout=self.timeout_ms)
        except Exception:  # noqa: BLE001 - fall back to matching on value
            await locator.select_option(value=str(value), timeout=self.timeout_ms)

    async def _select_radio(self, form_field: FormField, value: str) -> None:
        """Check the radio in this group whose label matches ``value``."""
        group = self.page.locator(f"input[type='radio'][name='{form_field.name}']")
        count = await group.count()
        for i in range(count):
            radio = group.nth(i)
            radio_id = await radio.get_attribute("id")
            label_text = ""
            if radio_id:
                labels = self.page.locator(f"label[for='{radio_id}']")
                if await labels.count():
                    label_text = (await labels.first.inner_text()).strip()
            if not label_text:
                label_text = (await radio.get_attribute("value")) or ""
            if label_text.strip().lower() == str(value).strip().lower():
                await radio.check(timeout=self.timeout_ms)
                return
        raise ValueError(f"No radio option matching '{value}' in group '{form_field.name}'")

    async def verify_field(self, form_field: FormField, expected: str) -> bool:
        """Read the field back and compare against what we wrote."""
        try:
            locator = self._locator(form_field)
            if form_field.field_type == "checkbox":
                actual = str(await locator.is_checked())
                want = str(str(expected).strip().lower() in {"true", "yes", "1", "on", "checked"})
                return actual.lower() == want.lower()
            if form_field.field_type == "radio":
                group = self.page.locator(f"input[type='radio'][name='{form_field.name}']")
                for i in range(await group.count()):
                    if await group.nth(i).is_checked():
                        return True
                return False
            if form_field.field_type == "select":
                # A <select> reports its option's *value* ("ms"), but we chose it
                # by label ("Master's Degree"). Compare against the label too.
                actual_value = await locator.input_value(timeout=5000)
                actual_label = await locator.evaluate(
                    "el => el.selectedIndex >= 0 ? "
                    "(el.options[el.selectedIndex].label || el.options[el.selectedIndex].text) : ''"
                )
                return (
                    _values_equivalent(actual_label, expected)
                    or _values_equivalent(actual_value, expected)
                )
            actual = await locator.input_value(timeout=5000)
        except Exception:  # noqa: BLE001
            return False
        return _values_equivalent(actual, expected)

    async def upload_file(self, form_field: FormField, path: Path) -> FillResult:
        """Attach a file to a file input."""
        path = Path(path)
        if not path.exists():
            return FillResult(form_field, str(path), filled=False,
                              error=f"File does not exist: {path}")
        try:
            await self._locator(form_field).set_input_files(str(path.resolve()),
                                                            timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            log.warning("Upload failed for '%s': %s", form_field.question_text, exc)
            return FillResult(form_field, str(path), filled=False, error=str(exc)[:200])

        await asyncio.sleep(1.0)  # give the page's uploader a moment to register
        log.info("Uploaded %s to '%s'", path.name, form_field.question_text)
        return FillResult(form_field, str(path), filled=True, verified=True)

    def _locator(self, form_field: FormField) -> Any:
        """Build the most robust locator we can for a field."""
        if form_field.element_id:
            return self.page.locator(f"#{_css_escape(form_field.element_id)}")
        if form_field.name:
            return self.page.locator(
                f"{form_field.tag}[name=\"{form_field.name}\"]"
            ).first
        return self.page.locator(form_field.selector).first

    # ------------------------------------------------------------------ #
    # Submission
    # ------------------------------------------------------------------ #
    async def find_submit_button(self) -> Optional[Any]:
        """Locate the final-submit control, ignoring wizard "Next" buttons."""
        for selector in find_submit_button_selectors():
            try:
                locator = self.page.locator(selector)
                count = await locator.count()
            except Exception:  # noqa: BLE001
                continue
            for i in range(min(count, 5)):
                candidate = locator.nth(i)
                try:
                    if not await candidate.is_visible():
                        continue
                    if not await candidate.is_enabled():
                        continue
                    text = ((await candidate.inner_text()) or "").strip().lower()
                    if not text:
                        text = ((await candidate.get_attribute("value")) or "").strip().lower()
                    if any(marker in text for marker in NON_FINAL_BUTTON_TEXT):
                        continue
                    log.info("Submit control found: %r (%s)", text or selector, selector)
                    return candidate
                except Exception:  # noqa: BLE001
                    continue
        log.warning("No submit control found on %s", self.page.url)
        return None

    async def click_submit(self, *, screenshot_dir: Optional[Path] = None) -> SubmissionResult:
        """Click final submit and verify the result.

        Callers must have completed every gate before reaching this method -
        this function does not re-check approval state.
        """
        await self.guard()
        button = await self.find_submit_button()
        if button is None:
            return SubmissionResult(submitted=False, signals=["no submit control found"])

        log.warning("CLICKING FINAL SUBMIT on %s", self.page.url)
        try:
            await button.click(timeout=self.timeout_ms)
        except Exception as exc:  # noqa: BLE001
            return SubmissionResult(submitted=False, signals=[f"click failed: {exc}"])

        await self.settle(idle_ms=2500)
        return await self.verify_submission(screenshot_dir=screenshot_dir)

    async def verify_submission(self, *, screenshot_dir: Optional[Path] = None) -> SubmissionResult:
        """Decide whether the application actually went through.

        A click is not evidence. We only report success on a confirmation
        signal; anything else comes back ambiguous for a human to check.
        """
        result = await inspect_page(self.page)
        text = await self.page_text()

        shot: Optional[str] = None
        if screenshot_dir:
            shot = await self.screenshot(screenshot_dir, name="post-submit")

        if result.kind is PageKind.CONFIRMATION:
            excerpt = _confirmation_excerpt(text)
            log.info("Submission confirmed. id=%s", result.confirmation_id)
            return SubmissionResult(
                submitted=True, confirmation_id=result.confirmation_id,
                confirmation_text=excerpt, page_kind=result.kind,
                signals=result.signals, screenshot_path=shot,
            )

        errors = await self.validation_errors()
        log.warning(
            "No confirmation after submit (page=%s). errors=%s",
            result.kind.value, errors[:3],
        )
        return SubmissionResult(
            submitted=True, page_kind=result.kind,
            signals=[*result.signals, *(f"error:{e}" for e in errors[:5])],
            screenshot_path=shot,
        )

    # ------------------------------------------------------------------ #
    async def screenshot(self, directory: Path, *, name: str = "page") -> Optional[str]:
        """Save a full-page screenshot for the audit trail."""
        try:
            directory = Path(directory)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"{name}-{int(asyncio.get_event_loop().time() * 1000)}.png"
            await self.page.screenshot(path=str(path), full_page=True)
            return str(path)
        except Exception as exc:  # noqa: BLE001 - screenshots are nice to have
            log.debug("Screenshot failed: %s", exc)
            return None


# --------------------------------------------------------------------------- #
def _values_equivalent(actual: str, expected: str) -> bool:
    """Loose comparison for read-back verification.

    Forms reformat what you type - phone masks, date pickers, trimmed
    whitespace - so exact equality would produce constant false negatives.
    """
    import re

    a = re.sub(r"[^a-z0-9@.]", "", str(actual or "").lower())
    b = re.sub(r"[^a-z0-9@.]", "", str(expected or "").lower())
    if not b:
        return True
    return a == b or b in a or a in b


def _css_escape(value: str) -> str:
    import re

    return re.sub(r"([!\"#$%&'()*+,./:;<=>?@\[\\\]^`{|}~])", r"\\\1", value)


def _confirmation_excerpt(text: str, limit: int = 400) -> str:
    """The most informative slice of a confirmation page."""
    import re

    for pattern in (r"thank you[^.]{0,200}\.", r"application[^.]{0,200}(submitted|received)[^.]{0,80}\."):
        match = re.search(pattern, text or "", re.IGNORECASE)
        if match:
            return match.group(0).strip()[:limit]
    return (text or "").strip()[:limit]
