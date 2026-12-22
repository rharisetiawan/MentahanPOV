"""Shared helpers for Meta Graph API calls (Facebook Page + Instagram).

facebook.py, facebook_story.py, instagram.py, and instagram_story.py all
talk to the same Graph API host under the same GRAPH_API_VERSION — this is
the one place that URL-building and the Instagram container-polling logic
(identical for feed Reels and Stories) live, so a Graph API version bump or
a polling fix only needs to happen once.
"""

from __future__ import annotations

import logging
import time

import requests

from config import config
from core import threads_token
from core.retrying import APIError, is_retryable_status, is_transient

log = logging.getLogger(__name__)


# Graph error codes Meta documents as "temporary issue, wait and retry"
# (1 = API Unknown, 2 = API Service). Rate-limit codes (4, 17, 32, 613) are
# deliberately absent: those windows last up to an hour, so retrying seconds
# later only burns another call against the same limit.
_TRANSIENT_GRAPH_CODES = frozenset({1, 2})
# "Error validating access token": expired, revoked, or the session was
# invalidated (password change). Only a newly generated token helps.
DEAD_TOKEN_CODE = 190
MAX_POLL_FAILURES = 5


class GraphAPIError(APIError):
    """A Graph/Threads API call failed; the message carries Meta's own reason."""


def graph_url(path: str) -> str:
    return f"https://graph.facebook.com/{config.graph_api_version}/{path}"


def _redact(text: str) -> str:
    # Meta doesn't echo tokens back as far as we've seen, but this text lands
    # in state/posts.json, logs and Telegram, so make sure of it.
    for token in (
        getattr(config, "fb_page_access_token", ""),
        getattr(config, "threads_access_token", ""),
        threads_token.stored_token(config),
    ):
        if token and len(token) >= 8:
            text = text.replace(token, "<redacted>")
    return text


def response_error(resp: requests.Response, what: str) -> GraphAPIError:
    """Turn a failed Graph/Threads/rupload response into a readable exception.

    Keeps the reason from the JSON body and drops the URL, which may hold an
    access_token.
    """
    status = resp.status_code
    transient = is_retryable_status(status)
    detail = f"HTTP {status}"
    try:
        body = resp.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        message = str(error.get("message") or "").strip()
        user_msg = str(error.get("error_user_msg") or "").strip()
        if user_msg and user_msg != message:
            message = f"{message} — {user_msg}" if message else user_msg
        codes = [f"code {error['code']}"] if "code" in error else []
        if error.get("error_subcode"):
            codes.append(f"subcode {error['error_subcode']}")
        if message:
            detail += f" — {message}"
        if codes:
            detail += f" ({', '.join(codes)})"
        if error.get("code") == DEAD_TOKEN_CODE:
            detail = f"token sudah tidak berlaku, harus dibuat ulang. {detail}"
        transient = (
            transient
            or error.get("is_transient") is True
            or error.get("code") in _TRANSIENT_GRAPH_CODES
        )
    elif isinstance(body, dict) and isinstance(body.get("debug_info"), dict):
        # rupload.facebook.com answers {"debug_info": {"retriable", "message"}}.
        info = body["debug_info"]
        if info.get("message"):
            detail += f" — {info['message']}"
        transient = transient or info.get("retriable") is True
    elif resp.reason:
        detail += f" {resp.reason}"
    return GraphAPIError(
        _redact(f"{what} failed: {detail}")[:500],
        status_code=status,
        transient=transient,
    )


def check(resp: requests.Response, what: str) -> None:
    """raise_for_status() for Meta APIs: raises GraphAPIError instead."""
    if not resp.ok:
        raise response_error(resp, what)


def poll_status(url: str, *, token: str, fields: str, what: str) -> dict:
    """One status read of a container; raises GraphAPIError, never a URL."""
    try:
        r = requests.get(url, params={"fields": fields, "access_token": token}, timeout=30)
    except requests.RequestException as exc:
        # `exc`'s message embeds the full request URL, access_token included:
        # never let it propagate as-is (it ends up in logs, state/posts.json
        # and Telegram replies). `from None` also drops it from the traceback.
        raise GraphAPIError(
            f"{what} check failed ({type(exc).__name__})", transient=is_transient(exc)
        ) from None
    check(r, f"{what} check")
    try:
        return r.json()
    except ValueError:
        raise GraphAPIError(f"{what} check: reply was not JSON", transient=True) from None


def wait_finished(
    url: str, *, token: str, fields: str, status_field: str, what: str, timeout: int
) -> None:
    """Poll a container until FINISHED (Instagram and Threads alike).

    A dropped connection while waiting says nothing about the container, so
    up to MAX_POLL_FAILURES transient failures in a row are ridden out
    instead of failing a post whose video was already accepted.
    """
    deadline = time.time() + timeout
    failures = 0
    while time.time() < deadline:
        try:
            payload = poll_status(url, token=token, fields=fields, what=what)
        except GraphAPIError as exc:
            failures += 1
            if not exc.transient or failures >= MAX_POLL_FAILURES:
                raise
            log.warning("[poll] %s; checking again", exc)
            time.sleep(5)
            continue
        failures = 0
        status = payload.get(status_field)
        log.info("[poll] %s status=%s", what, status)
        if status == "FINISHED":
            return
        if status in {"ERROR", "EXPIRED"}:
            raise RuntimeError(f"{what} failed: {payload}")
        time.sleep(5)
    # Not TimeoutError: that is socket.timeout, which core/retrying.py would
    # treat as a dropped connection and start the whole wait over.
    raise RuntimeError(f"{what} not FINISHED after {timeout}s")


def wait_container_finished(creation_id: str, *, timeout: int = 600) -> None:
    """Shared by instagram.py (Reels) and instagram_story.py (Stories)."""
    wait_finished(
        graph_url(creation_id),
        token=config.fb_page_access_token,
        fields="status_code,status",
        status_field="status_code",
        what=f"IG container {creation_id}",
        timeout=timeout,
    )


def describe_http_error(exc: requests.RequestException) -> str:
    """A short, token-free description that keeps Meta's own error message.

    `str(exc)` is unusable twice over: for GETs it embeds the request URL,
    access_token included, and either way it drops the JSON body where
    Meta says what was actually wrong ("media not ready", "invalid token").
    """
    resp = getattr(exc, "response", None)
    if resp is None:
        return type(exc).__name__
    detail = f"HTTP {resp.status_code}"
    try:
        err = resp.json().get("error") or {}
    except ValueError:
        return detail
    msg = err.get("error_user_msg") or err.get("message")
    return f"{detail}: {msg}" if msg else detail


def container_status(status_url: str, token: str, field: str) -> str | None:
    """Best-effort read of a container's status; None if it can't be read."""
    try:
        r = requests.get(
            status_url, params={"fields": field, "access_token": token}, timeout=30
        )
        r.raise_for_status()
        return r.json().get(field)
    except (requests.RequestException, ValueError):
        return None


def publish_container(
    *,
    publish_url: str,
    status_url: str,
    status_field: str,
    creation_id: str,
    token: str,
    label: str,
    attempts: int = 3,
) -> str | None:
    """Publish a FINISHED container without ever publishing it twice.

    Retrying the *whole* post (new container + publish) after a lost reply
    is how a timeout turns into a duplicate Reel/Thread. Here only the
    publish call is retried, always on the same container, and before each
    retry the container is asked whether the last attempt went through.

    Returns the media id, or None when the container says PUBLISHED but
    the reply carrying the id was lost (see find_recent_media()).
    """
    problem = ""
    for attempt in range(1, attempts + 1):
        try:
            r = requests.post(
                publish_url,
                data={"creation_id": creation_id, "access_token": token},
                timeout=120,
            )
            r.raise_for_status()
            media_id = r.json().get("id")
            if media_id:
                return str(media_id)
            problem = "reply had no id"
        except requests.RequestException as exc:
            problem = describe_http_error(exc)
        except ValueError:
            problem = "reply was not JSON"
        if container_status(status_url, token, status_field) == "PUBLISHED":
            log.warning(
                "[%s] publish reply lost (%s) but container %s is PUBLISHED; "
                "not publishing again",
                label,
                problem,
                creation_id,
            )
            return None
        log.warning("[%s] publish attempt %d/%d failed: %s", label, attempt, attempts, problem)
        if attempt < attempts:
            time.sleep(5 * attempt)
    raise RuntimeError(f"{label} publish of container {creation_id} failed: {problem}")


def find_recent_media(
    list_url: str, token: str, text_field: str, text: str
) -> tuple[str, str | None] | None:
    """(id, permalink) of the newest post whose text starts like `text`.

    Only used after publish_container() returned None, to recover the id
    insights need. Best effort: None if nothing matches or the call fails.
    """
    want = text.strip()[:80]
    try:
        r = requests.get(
            list_url,
            params={
                "fields": f"id,permalink,{text_field}",
                "limit": 5,
                "access_token": token,
            },
            timeout=30,
        )
        r.raise_for_status()
        items = r.json().get("data") or []
    except (requests.RequestException, ValueError):
        return None
    for item in items:
        if (item.get(text_field) or "").strip()[:80] == want and item.get("id"):
            return str(item["id"]), item.get("permalink")
    return None
