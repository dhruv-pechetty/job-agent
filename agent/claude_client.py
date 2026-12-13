"""Programmatic Claude access.

The agent calls Claude through the Anthropic SDK at runtime - nothing here
depends on a human pasting prompts anywhere. The API key comes from the
environment only.

Two entry points:

``complete``
    Free-form text generation (cover letters, prose answers).
``complete_json``
    Generation constrained to a JSON object, with a schema hint and a repair
    retry. Used by the matcher and the question engine, which need structure.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from core.config import get_settings
from core.errors import APITimeoutError, ConfigurationError
from core.logging_setup import get_logger

log = get_logger(__name__)

#: Prepended to every request. The truthfulness rule is not negotiable and is
#: restated at the call site for the generative paths as well.
SYSTEM_PREAMBLE = (
    "You are the reasoning engine inside an autonomous job-application agent "
    "acting on behalf of one specific candidate.\n"
    "ABSOLUTE RULES:\n"
    "1. Never invent facts about the candidate. If information is not in the "
    "provided verified data, say UNKNOWN.\n"
    "2. Never invent skills, employers, job titles, dates, degrees, metrics, "
    "achievements, projects or company interactions.\n"
    "3. You may rephrase, reorder and emphasise information that is already "
    "present in the verified data. You may not add to it.\n"
    "4. When you are uncertain, prefer UNKNOWN over a plausible guess. A "
    "human reviews every UNKNOWN, so an honest gap costs nothing and a "
    "fabrication is unrecoverable.\n"
)


@dataclass
class ClaudeResponse:
    """A single completion plus the bookkeeping we log."""

    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    stop_reason: Optional[str] = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


class ClaudeClient:
    """Thin, retrying wrapper over the Anthropic Messages API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        *,
        max_retries: int = 3,
    ) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.anthropic_api_key
        self.model = model or settings.claude_model
        self.max_retries = max_retries
        self._client: Any = None

    # ------------------------------------------------------------------ #
    @property
    def available(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def _supports_temperature(client: Any) -> bool:
        """Whether this SDK build accepts ``temperature`` on ``messages.create``.

        The parameter was removed in newer SDK/API versions (sampling is
        controlled through ``output_config`` there instead), so passing it
        unconditionally raises ``TypeError``. Detect once rather than pinning
        an old SDK.
        """
        import inspect

        try:
            return "temperature" in inspect.signature(client.messages.create).parameters
        except (TypeError, ValueError):  # pragma: no cover - exotic SDK build
            return False

    def _ensure_client(self) -> Any:
        if self._client is not None:
            return self._client
        if not self.api_key:
            raise ConfigurationError(
                "ANTHROPIC_API_KEY is not set. Add it to .env before running the agent."
            )
        try:
            import anthropic  # imported lazily so tests can run without the SDK
        except ImportError as exc:  # pragma: no cover - install-time problem
            raise ConfigurationError(
                "The 'anthropic' package is not installed. Run: pip install -r requirements.txt"
            ) from exc
        self._client = anthropic.Anthropic(api_key=self.api_key)
        return self._client

    def health_check(self) -> tuple[bool, str]:
        """Cheap round-trip used by ``scripts/initialize.py`` and ``/health``."""
        if not self.api_key:
            return False, "ANTHROPIC_API_KEY not set"
        try:
            # Room for thinking tokens: models with adaptive thinking on can spend
            # a small budget before emitting any text, and the truncation guard
            # rightly treats an empty response as a failure.
            resp = self.complete("Reply with exactly: OK", max_tokens=512, temperature=0)
            return ("OK" in resp.text.upper()), resp.text.strip()[:80]
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    # ------------------------------------------------------------------ #
    def complete(
        self,
        prompt: str,
        *,
        system: Optional[str] = None,
        max_tokens: int = 2048,
        temperature: float = 0.2,
        prefill: Optional[str] = None,
        output_config: Optional[Dict[str, Any]] = None,
        cache_system: bool = False,
    ) -> ClaudeResponse:
        """Send one message and return the text response.

        ``prefill`` seeds the assistant turn. Newer models reject that, so if
        the API says so we transparently retry without it rather than failing.
        """
        client = self._ensure_client()
        messages: List[Dict[str, Any]] = [{"role": "user", "content": prompt}]
        if prefill:
            messages.append({"role": "assistant", "content": prefill})

        system_text = system or SYSTEM_PREAMBLE
        # The candidate profile is byte-identical on every job we score, so
        # caching it turns a full-price input on each call into a cache read.
        system_param: Any = (
            [{"type": "text", "text": system_text,
              "cache_control": {"type": "ephemeral"}}]
            if cache_system else system_text
        )

        kwargs: Dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "system": system_param,
            "messages": messages,
        }
        if self._supports_temperature(client):
            kwargs["temperature"] = temperature
        if output_config is not None:
            kwargs["output_config"] = output_config

        last_error: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = client.messages.create(**kwargs)
                text = "".join(
                    block.text for block in resp.content if getattr(block, "type", "") == "text"
                )
                if prefill:
                    text = prefill + text

                stop_reason = getattr(resp, "stop_reason", None)
                if stop_reason == "max_tokens":
                    if not text.strip():
                        # The model spent the whole budget before emitting text.
                        # Returning "" here would let a blank cover letter through
                        # the audit, so fail loudly instead.
                        raise ConfigurationError(
                            f"Claude hit the {max_tokens}-token limit before producing "
                            "any output. Raise max_tokens at this call site."
                        )
                    log.warning(
                        "Claude response was truncated at %d tokens; output may be incomplete",
                        max_tokens,
                    )

                usage = getattr(resp, "usage", None)
                cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
                cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
                if cache_system:
                    log.debug("cache: %d read, %d written", cache_read, cache_write)

                return ClaudeResponse(
                    text=text,
                    model=resp.model,
                    input_tokens=getattr(resp.usage, "input_tokens", 0),
                    output_tokens=getattr(resp.usage, "output_tokens", 0),
                    stop_reason=getattr(resp, "stop_reason", None),
                )
            except ConfigurationError:
                # Already classified as permanent (bad key, no credit, truncated
                # to nothing). Retrying just repeats it.
                raise
            except TypeError as exc:
                # Wrong keyword for this SDK version: retrying cannot help.
                raise ConfigurationError(
                    f"The installed anthropic SDK rejected a parameter: {exc}. "
                    "Update the call site in agent/claude_client.py, or pin the SDK."
                ) from exc
            except Exception as exc:  # noqa: BLE001 - SDK raises a wide family
                # Some models reject a seeded assistant turn. Drop it and retry
                # once; the JSON parser copes with prose-wrapped output.
                if prefill and "assistant message prefill" in str(exc):
                    log.debug("Model rejects prefill; retrying without it")
                    prefill = None
                    kwargs["messages"] = [{"role": "user", "content": prompt}]
                    continue

                # A 4xx (other than rate limiting) will fail identically on every
                # retry - no credit, bad key, malformed request. Fail fast and say
                # what is actually wrong instead of burning three backoffs.
                permanent = _permanent_api_error(exc)
                if permanent is not None:
                    raise ConfigurationError(permanent) from exc
                last_error = exc
                if attempt == self.max_retries:
                    break
                backoff = 2 ** attempt
                log.warning(
                    "Claude call failed (attempt %s/%s): %s - retrying in %ss",
                    attempt, self.max_retries, type(exc).__name__, backoff,
                )
                time.sleep(backoff)

        raise APITimeoutError(f"Claude request failed after {self.max_retries} attempts: {last_error}")

    # ------------------------------------------------------------------ #
    def complete_json(
        self,
        prompt: str,
        *,
        system: Optional[str] = None,
        schema_hint: str = "",
        json_schema: Optional[Dict[str, Any]] = None,
        max_tokens: int = 2048,
        temperature: float = 0.0,
        cache_system: bool = False,
    ) -> Dict[str, Any]:
        """Ask for a JSON object and parse it, with one repair attempt.

        Pass ``json_schema`` for a real JSON Schema and the API constrains the
        output natively. ``schema_hint`` is the looser prose form, which still
        works and is what most call sites use.
        """
        instruction = prompt
        if schema_hint:
            instruction += (
                f"\n\nRespond with a single JSON object matching this shape:\n{schema_hint}\n"
                "Output JSON only. No markdown fence, no commentary."
            )

        # Native structured output where the model supports it; otherwise the
        # instruction plus a tolerant parser. We no longer seed the assistant
        # turn with "{" - newer models reject that outright.
        output_config = (
            {"format": {"type": "json_schema", "schema": json_schema}}
            if json_schema else None
        )
        resp = self.complete(
            instruction, system=system, max_tokens=max_tokens,
            temperature=temperature, output_config=output_config,
            cache_system=cache_system,
        )
        parsed = _extract_json(resp.text)
        if parsed is not None:
            return parsed

        log.warning("Claude returned unparseable JSON; attempting one repair pass")
        repair = self.complete(
            "The following was supposed to be a single valid JSON object but is not. "
            "Return the corrected JSON object and nothing else.\n\n" + resp.text,
            system=system, max_tokens=max_tokens, temperature=0.0,
        )
        parsed = _extract_json(repair.text)
        if parsed is None:
            raise ValueError(f"Claude did not return parseable JSON: {resp.text[:400]}")
        return parsed


def _permanent_api_error(exc: Exception) -> Optional[str]:
    """Return an actionable message if ``exc`` will never succeed on retry.

    Returns ``None`` for anything worth retrying (timeouts, 429, 5xx).
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        response = getattr(exc, "response", None)
        status = getattr(response, "status_code", None)
    if status is None or status in (408, 429) or status >= 500:
        return None

    text = str(exc)
    if "credit balance is too low" in text:
        return (
            "Your Anthropic account has no API credit. The key itself is valid.\n"
            "Add credit at https://console.anthropic.com -> Plans & Billing, "
            "then re-run. (An API balance is separate from a Claude.ai subscription.)"
        )
    if status == 401 or "authentication_error" in text:
        return (
            "Anthropic rejected the API key. Check ANTHROPIC_API_KEY in .env - "
            "it should start with 'sk-ant-' and have no surrounding quotes or spaces."
        )
    if status == 403:
        return "Anthropic denied access to this model with the configured key."
    if status == 404:
        return (
            f"Anthropic does not recognise the model id. Check CLAUDE_MODEL in .env "
            f"(current default: claude-opus-5)."
        )
    return f"Anthropic returned a {status} that will not change on retry: {text[:300]}"


def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    """Pull the first JSON object out of a model response."""
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        pass

    # Fall back to the outermost balanced {...} span.
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    value = json.loads(text[start : i + 1])
                    return value if isinstance(value, dict) else None
                except json.JSONDecodeError:
                    return None
    return None


_client_singleton: Optional[ClaudeClient] = None


def get_claude() -> ClaudeClient:
    """Process-wide Claude client."""
    global _client_singleton
    if _client_singleton is None:
        _client_singleton = ClaudeClient()
    return _client_singleton
