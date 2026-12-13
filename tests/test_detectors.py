"""Page detection: CAPTCHA, login, confirmation, closed postings, form fields."""

from __future__ import annotations

import pytest

from browser.detectors import (
    PageKind, classify_page, detect_captcha, detect_errors, extract_confirmation_id,
)
from browser.form_fields import FormField, _clean_label


class TestCaptchaDetection:
    """Detection exists so the agent stops. Nothing here solves anything."""

    @pytest.mark.parametrize("text", [
        "Please verify you are human before continuing.",
        "I'm not a robot",
        "Complete the security verification to continue",
        "Checking your browser before accessing the site",
        "We have detected unusual traffic from your network",
        "Press and hold to confirm you are human",
    ])
    def test_text_signatures(self, text: str) -> None:
        assert detect_captcha(text).kind is PageKind.CAPTCHA

    @pytest.mark.parametrize("selector", [
        "iframe[src*='recaptcha']", "div.g-recaptcha", "div.h-captcha",
        "div.cf-turnstile", "#px-captcha",
    ])
    def test_dom_signatures(self, selector: str) -> None:
        assert detect_captcha("normal page", [selector]).kind is PageKind.CAPTCHA

    def test_captcha_wins_over_a_form(self) -> None:
        text = "Apply for this job. Upload your resume. Please verify you are human."
        assert classify_page(text, captcha_selectors=["div.g-recaptcha"]).kind is PageKind.CAPTCHA

    def test_ordinary_page_is_not_flagged(self) -> None:
        assert detect_captcha("Apply for this job today").kind is not PageKind.CAPTCHA


class TestConfirmationDetection:
    @pytest.mark.parametrize("text", [
        "Thank you for applying!",
        "Your application has been submitted",
        "We have received your application",
        "Application submitted successfully",
    ])
    def test_confirmation_signatures(self, text: str) -> None:
        assert classify_page(text).kind is PageKind.CONFIRMATION

    @pytest.mark.parametrize("text,expected", [
        ("Your application ID is APP-2026-88431.", "APP-2026-88431"),
        ("Confirmation number: R-99213-A", "R-99213-A"),
        ("Thank you! Reference #4471820", "4471820"),
        ("Requisition ID JR-0092841", "JR-0092841"),
    ])
    def test_id_extraction(self, text: str, expected: str) -> None:
        assert extract_confirmation_id(text) == expected

    def test_no_id_returns_none(self) -> None:
        assert extract_confirmation_id("Thank you for applying. We'll be in touch.") is None

    def test_confirmation_beats_a_stray_sign_in_link(self) -> None:
        text = "Thank you for applying! Sign in to track your application."
        assert classify_page(text).kind is PageKind.CONFIRMATION


class TestLoginAndClosed:
    def test_login_page(self) -> None:
        result = classify_page("Please sign in to continue", login_selectors=["input[type='password']"])
        assert result.kind is PageKind.LOGIN
        assert result.is_blocked

    def test_a_form_that_mentions_sign_in_is_still_a_form(self) -> None:
        text = "Apply for this job. Upload your resume. Or sign in to autofill."
        assert classify_page(text).kind is PageKind.APPLICATION_FORM

    @pytest.mark.parametrize("text", [
        "This position is closed",
        "No longer accepting applications",
        "This posting has expired",
        "Position has been filled",
    ])
    def test_closed_postings(self, text: str) -> None:
        assert classify_page(text).kind is PageKind.CLOSED


class TestValidationErrors:
    def test_detects_required_field_errors(self) -> None:
        assert detect_errors("This field is required")

    def test_detects_generic_failures(self) -> None:
        assert detect_errors("Something went wrong. Please try again.")

    def test_clean_page_has_no_errors(self) -> None:
        assert detect_errors("Everything looks great") == []


class TestFormFieldModel:
    def test_resume_upload_is_recognized(self) -> None:
        field = FormField(index=0, tag="input", field_type="file", label="Resume/CV",
                          name="resume")
        assert field.is_file_upload
        assert field.wants_resume()
        assert not field.wants_cover_letter()

    def test_cover_letter_upload_is_recognized(self) -> None:
        field = FormField(index=1, tag="input", field_type="file", label="Cover Letter",
                          name="cover_letter")
        assert field.wants_cover_letter()
        assert not field.wants_resume()

    def test_question_text_falls_back_through_label_placeholder_name(self) -> None:
        assert FormField(0, "input", "text", "Email").question_text == "Email"
        assert FormField(0, "input", "text", "", placeholder="you@x.com").question_text == "you@x.com"
        assert FormField(0, "input", "text", "", name="email").question_text == "email"

    def test_choice_fields_are_flagged(self) -> None:
        assert FormField(0, "select", "select", "Degree", options=["BS", "MS"]).is_choice
        assert not FormField(0, "input", "text", "Name").is_choice

    @pytest.mark.parametrize("raw,clean", [
        ("First Name *", "First Name"),
        ("  Email   Address  ", "Email Address"),
        ("Phone (required)", "Phone"),
        ("Website (optional)", "Website"),
    ])
    def test_label_cleaning(self, raw: str, clean: str) -> None:
        assert _clean_label(raw) == clean
