"""Retry only what a second attempt can actually fix — and keep the real error.

Every network step in distributors/ and core/gdrive.py used to carry a bare
`@retry(stop=..., wait=...)`. Production (logs/2026-10-12.md) showed two
problems with that:

1. Without `reraise=True`, tenacity raises its own `RetryError` once the
   attempts run out. That is what main.py stored: 14 entries in
   state/posts.json read `RetryError[<Future at 0x... raised HTTPError>]`,
   so neither the state file nor the Telegram reply said what went wrong.
2. Everything was retried, including errors no second attempt can fix — an
   expired/revoked Google refresh token (RefreshError), an invalid Meta
   token, an empty FB_PAGE_ID. That only pushed the failure back by up to a
   minute and made a dead credential look like a flaky network.

`transient_retry()` is the one decorator those modules use instead. It
retries only what is plausibly gone a few seconds later — dropped
connections, timeouts, HTTP 5xx and 429, Google's 403 rate-limit reasons,
an `APIError` that says it is transient — and always re-raises the original
exception. core/gemini.py keeps its own retry policy (Gemini upload/quota
behaviour is different enough to be handled there).
"""

from __future__ import annotations

import errno
import http.client
import json
import logging
import ssl
from collections.abc import Callable
from typing import Any, TypeVar

import requests
from tenacity import (
    RetryCallState,
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential,
)

log = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable[..., Any])

# Google APIs answer some rate limits with 403 instead of 429. These two are
# the reasons Google documents as "back off and retry" (googleapiclient's own
# retry logic uses the same pair). quotaExceeded / dailyLimitExceeded are
# deliberately absent: YouTube's upload quota resets daily, not in 30 s.
_GOOGLE_RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})

# Socket errors httplib2 (used by the Google clients) lets through as a plain
# OSError rather than ConnectionError/TimeoutError. Matched by name because
# the numbers differ per platform (WSAE* on Windows). ENETUNREACH is this
# box's old IPv6 failure — see the `sysctls:` comment in docker-compose.yml.
_TRANSIENT_ERRNO_NAMES = frozenset(
    prefix + name
    for prefix in ("", "WSA")
    for name in (
        "ECONNABORTED",
        "ECONNREFUSED",
        "ECONNRESET",
        "EHOSTUNREACH",
        "ENETDOWN",
        "ENETUNREACH",
        "EPIPE",
        "ETIMEDOUT",
    )
)


class APIError(RuntimeError):
    """An API refused a call, with the reason already made readable — and safe.

    Raised instead of requests' HTTPError where the response body says more
    than the status line does (Meta's Graph/Threads `error.message`/`code`,
    see distributors/meta_graph.py) and where the request URL, which
    HTTPError's message embeds verbatim, may carry an access_token. The
    message must never contain a credential: it ends up in state/posts.json,
    the logs and the Telegram reply. `transient` is all transient_retry()
    looks at.
    """

    def __init__(
        self, message: str, *, status_code: int | None = None, transient: bool = False
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.transient = transient


def is_retryable_status(status: int | None) -> bool:
    """HTTP 429 and 5xx: the server said "not now", not "never"."""
    return status is not None and (status == 429 or 500 <= status <= 599)


def _google_error_reasons(exc: Any) -> set[str]:
    """The `reason` strings inside a googleapiclient HttpError's JSON body."""
    try:
        content = exc.content
        if isinstance(content, bytes):
            content = content.decode("utf-8", "replace")
        error = json.loads(content)["error"]
    except (AttributeError, KeyError, TypeError, ValueError):
        return set()
    if not isinstance(error, dict):
        return set()
    reasons: set[str] = set()
    for key in ("errors", "details"):
        for item in error.get(key) or []:
            if isinstance(item, dict) and isinstance(item.get("reason"), str):
                reasons.add(item["reason"])
    return reasons


def _google_status(exc: Any) -> int | None:
    try:
        return int(exc.resp.status)
    except (AttributeError, TypeError, ValueError):
        return None


def is_transient(exc: BaseException) -> bool:
    """True when retrying the same call a few seconds later could succeed."""
    if isinstance(exc, APIError):
        return exc.transient
    if isinstance(exc, requests.HTTPError):
        return is_retryable_status(getattr(exc.response, "status_code", None))
    # requests' ConnectionError/Timeout are NOT subclasses of the builtin
    # ConnectionError/TimeoutError checked further down. ChunkedEncodingError
    # is the connection dying mid-response.
    if isinstance(
        exc,
        (
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    ):
        return True

    # Imported here so this module (and its tests) don't drag in the Google
    # client stack just to classify a requests error.
    import httplib2
    from google.auth import exceptions as google_auth_exceptions
    from googleapiclient.errors import HttpError

    if isinstance(exc, HttpError):
        status = _google_status(exc)
        if is_retryable_status(status):
            return True
        return status == 403 and bool(
            _google_error_reasons(exc) & _GOOGLE_RATE_LIMIT_REASONS
        )
    if isinstance(exc, google_auth_exceptions.TransportError):
        # The token endpoint couldn't be *reached* — unlike RefreshError,
        # where Google answered and said no (invalid_grant: re-auth needed).
        return True
    if isinstance(exc, google_auth_exceptions.GoogleAuthError):
        # google-auth flags the few refresh failures worth retrying itself
        # (token endpoint 5xx, "temporarily_unavailable"); invalid_grant and
        # friends come back retryable=False.
        return bool(getattr(exc, "retryable", False))
    if isinstance(exc, httplib2.ServerNotFoundError):
        # DNS lookup failure — what this box's flaky uplink looks like to
        # httplib2, which the Google clients use instead of requests.
        return True

    # Raw socket-level failures, mostly from httplib2. TimeoutError is also
    # socket.timeout since Python 3.10 — which is why the container pollers
    # in distributors/ don't raise TimeoutError for "gave up waiting".
    if isinstance(
        exc,
        (ConnectionError, TimeoutError, ssl.SSLEOFError, http.client.IncompleteRead),
    ):
        return True
    return (
        isinstance(exc, OSError)
        and errno.errorcode.get(exc.errno or 0) in _TRANSIENT_ERRNO_NAMES
    )


def brief(exc: BaseException) -> str:
    """A log-safe one-liner for `exc`.

    APIError messages are built to be safe; anything else is reduced to its
    type and HTTP status, because requests puts the full URL — query-string
    access_token included, for GETs — into its exception messages.
    """
    if isinstance(exc, APIError):
        return f"{type(exc).__name__}: {str(exc)[:200]}"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = _google_status(exc)
    return type(exc).__name__ + (f" (HTTP {status})" if status is not None else "")


def _log_before_sleep(state: RetryCallState) -> None:
    exc = state.outcome.exception() if state.outcome else None
    fn = getattr(state.fn, "__qualname__", "call")
    module = getattr(state.fn, "__module__", "")
    wait = state.next_action.sleep if state.next_action else 0
    log.warning(
        "[retry] %s.%s attempt %d failed with %s — retrying in %.0fs",
        module,
        fn,
        state.attempt_number,
        brief(exc) if exc else "?",
        wait,
    )


def transient_retry(
    *, attempts: int, min_wait: float, max_wait: float = 30, multiplier: float = 2
) -> Callable[[F], F]:
    """`@retry` with the policy above: transient errors only, original error out.

    Retries restart the whole decorated call (for the distributors: the whole
    upload). A 5xx on a publish step can in rare cases mean Meta published
    anyway, so a retry there can double-post — the existing trade-off, kept
    as-is; permanent errors at least no longer go through it.
    """
    return retry(
        stop=stop_after_attempt(attempts),
        wait=wait_exponential(multiplier=multiplier, min=min_wait, max=max_wait),
        retry=retry_if_exception(is_transient),
        reraise=True,
        before_sleep=_log_before_sleep,
    )
