"""Exception hierarchy for the job agent.

Errors are split into two families that the retry policy treats differently:

* :class:`TransientError` - safe to retry automatically (network blips, slow pages).
* :class:`PermanentError`  - must never be retried blindly; needs a human.

See ``RETRY RULES`` in the README.
"""

from __future__ import annotations


class JobAgentError(Exception):
    """Base class for every error raised by this project."""


# --------------------------------------------------------------------------- #
# Transient - automatic retry is allowed
# --------------------------------------------------------------------------- #
class TransientError(JobAgentError):
    """A failure that is expected to resolve on its own."""


class NetworkError(TransientError):
    """Network timeout / connection reset."""


class PageLoadError(TransientError):
    """A page did not reach a usable state in time."""


class BrowserCrashError(TransientError):
    """The Playwright browser or context died."""


class APITimeoutError(TransientError):
    """An upstream API (Claude, Telegram) timed out."""


# --------------------------------------------------------------------------- #
# Permanent - a human must look at it
# --------------------------------------------------------------------------- #
class PermanentError(JobAgentError):
    """A failure that must not be retried automatically."""


class ConfigurationError(PermanentError):
    """Missing or invalid configuration / credentials."""


class CandidateDataMissing(PermanentError):
    """Required verified candidate information is not available."""


class FabricationError(PermanentError):
    """A generated artifact contained a claim not traceable to verified data."""


class HardRequirementFailure(PermanentError):
    """The job has a hard requirement the candidate provably does not meet."""


class CaptchaDetected(PermanentError):
    """A CAPTCHA or bot-check appeared. We stop; we never attempt to solve it."""


class AuthenticationRequired(PermanentError):
    """The site needs an interactive login that only the human can perform."""


class DuplicateApplication(PermanentError):
    """This job has already been applied to."""


class InvalidStateTransition(PermanentError):
    """An application was asked to move to a state it cannot reach."""
