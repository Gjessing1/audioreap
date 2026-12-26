"""Acquisition job state machine and failure classifier."""
from __future__ import annotations

from typing import Literal

# Failure classifications
FailureClass = Literal["transient", "permanent", "match"]

# YouTube turning *us* away, whatever the video: "throttle" is a warning, "block" is the
# "not a bot" check or a session it has shut out. See ratelimit.py for what follows.
RefusalKind = Literal["throttle", "block"]

_BLOCK_PATTERNS: list[str] = [
    "not a bot",
    "rate-limited by youtube",
    "unusual traffic",
]

# 403 on the audio itself: the first thing to appear when it goes too fast (2026-12-26: seven
# of them in one album, and then the bot check).
_THROTTLE_PATTERNS: list[str] = [
    "http error 429",
    "http error 403",
    "too many requests",
    "rate limit",
    "rate-limit",
]

BLOCKED_MESSAGE = (
    "YouTube wants proof that this is not a bot, so it refuses downloads from this server for now"
)


def refusal_kind(message: str) -> RefusalKind | None:
    """Whether an error means that YouTube is turning us away, and how firmly."""
    msg = message.lower()
    if any(p in msg for p in _BLOCK_PATTERNS):
        return "block"
    if any(p in msg for p in _THROTTLE_PATTERNS):
        return "throttle"
    return None

_PERMANENT_PATTERNS: list[str] = [
    "video unavailable",
    "has been removed",
    "private video",
    "this video is not available",
    "account has been terminated",
    "geo-blocked",
    "geographic",
    "not available in your country",
    "copyright",
    "age-restricted",
    "sign in to confirm your age",
    "who can watch this video",
    "no video formats found",
    "unable to extract",
]

_TRANSIENT_PATTERNS: list[str] = [
    "http error 503",
    "http error 502",
    "connection reset",
    "connection refused",
    "timed out",
    "timeout",
    "temporary",
    "try again later",
    "network",
]


# Age-gate: YouTube refuses the streams without an age-verified login. Distinct from
# the generic permanent class because the pipeline can auto-substitute a non-gated
# source when no usable cookies are configured. "Sign in to confirm" alone is not enough: the
# bot check starts the same way, and looking for another video then only makes it worse.
_AGE_GATE_PATTERNS: list[str] = [
    "confirm your age",
    "age-restricted",
    "inappropriate for some users",
]


def is_age_gate_error(exc: Exception) -> bool:
    """True when the failure is YouTube's age-confirmation wall."""
    msg = str(exc).lower()
    return any(p in msg for p in _AGE_GATE_PATTERNS)


def classify_failure(exc: Exception) -> tuple[FailureClass, str]:
    """Map an exception to (failure_class, human-readable message).

    Rules:
    - YouTube refusing us → transient, checked first: its wording overlaps with the rest
    - DownloadError with permanent message → permanent (no auto-retry)
    - DownloadError with transient message → transient (backoff retry)
    - Unknown DownloadError → permanent (safer than retrying forever)
    - Network / OS errors → transient
    - Internal logic errors (TypeError, KeyError, …) → permanent (a bug
      never succeeds on retry; retrying only burns worker slots)
    - Everything else → transient (retries are capped by _MAX_RETRIES)
    """
    import yt_dlp.utils as yt_utils

    msg = str(exc).lower()
    error_str = str(exc)

    if isinstance(exc, (yt_utils.DownloadError, yt_utils.ExtractorError)):
        kind = refusal_kind(msg)
        if kind:
            # yt-dlp's own text advises signing in, which would put the account at risk too.
            return "transient", BLOCKED_MESSAGE if kind == "block" else error_str
        for pattern in _PERMANENT_PATTERNS:
            if pattern in msg:
                return "permanent", error_str
        for pattern in _TRANSIENT_PATTERNS:
            if pattern in msg:
                return "transient", error_str
        return "permanent", error_str

    if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
        return "transient", error_str

    if isinstance(
        exc,
        (TypeError, KeyError, AttributeError, IndexError, ValueError,
         AssertionError, NotImplementedError),
    ):
        return "permanent", error_str

    return "transient", error_str
