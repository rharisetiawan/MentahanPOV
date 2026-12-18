"""Facebook Page Reels uploader (Graph API `/{page}/video_reels`).

Why Reels and not `/{page}/videos`: checked 2026-12-17, the bot's last
`/videos` upload (23 Nov) sat at video_status "error", length 0,
publishing "not_started" even though the API had returned an id, so it was
recorded as posted and never shown. Older `/videos` uploads no longer exist
at all. The Doctor Idol series hit the same thing on 9 Nov and its reels
through this endpoint published fine (logs/2026-11-09.md).

Flow (three phases, each retried on its own, never the whole upload: a
"finish" whose reply got lost may already have published the reel):
1. start  -> video_id
2. upload -> bytes to rupload.facebook.com (local file, no public URL needed)
3. finish -> video_state=PUBLISHED + description

Success is reported only once Facebook says the reel is ready, so a broken
upload shows up as a failed post instead of a silent "ok".
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import requests
from tenacity import retry, stop_after_attempt, wait_exponential

from config import config
from distributors.meta_graph import check, describe_http_error, graph_url

log = logging.getLogger(__name__)
PLATFORM = "facebook"

RUPLOAD = "https://rupload.facebook.com/video-upload"
# Facebook processes a short reel in well under a minute; this is the ceiling.
WAIT_TIMEOUT_S = 600
POLL_S = 10

_retry = retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=2, min=2, max=30))


@_retry
def _start(endpoint: str, token: str) -> str:
    resp = requests.post(
        endpoint, data={"upload_phase": "start", "access_token": token}, timeout=60
    )
    check(resp, "Facebook reel start")
    video_id = resp.json().get("video_id")
    if not video_id:
        raise RuntimeError(f"Facebook reel start gave no video_id: {resp.text[:200]}")
    return str(video_id)


@_retry
def _upload(video_id: str, video_path: Path, token: str) -> None:
    # Sending the whole file again from offset 0 before "finish" is harmless.
    size = video_path.stat().st_size
    with video_path.open("rb") as fh:
        resp = requests.post(
            f"{RUPLOAD}/{config.graph_api_version}/{video_id}",
            headers={
                "Authorization": f"OAuth {token}",
                "offset": "0",
                "file_size": str(size),
            },
            data=fh,
            timeout=600,
        )
    check(resp, "Facebook reel upload")
    if not resp.json().get("success", False):
        raise RuntimeError(f"Facebook reel upload not accepted: {resp.text[:200]}")


def _status(video_id: str, token: str) -> dict[str, Any]:
    resp = requests.get(
        graph_url(video_id),
        params={"fields": "status", "access_token": token},
        timeout=30,
    )
    if not resp.ok:
        return {}
    try:
        return resp.json().get("status") or {}
    except ValueError:
        return {}


def _phase(status: dict[str, Any], phase: str) -> str | None:
    return (status.get(phase) or {}).get("status")


def _wait(video_id: str, token: str, phase: str) -> dict[str, Any]:
    """Poll until `phase` is complete (and, for publishing, the reel is ready)."""
    deadline = time.monotonic() + WAIT_TIMEOUT_S
    status: dict[str, Any] = {}
    while True:
        status = _status(video_id, token)
        state = _phase(status, phase)
        if status.get("video_status") == "error" or state == "error":
            raise RuntimeError(
                f"Facebook reel {video_id} error at {phase}: {json.dumps(status)[:300]}"
            )
        if state == "complete" and (
            phase != "publishing_phase" or status.get("video_status") == "ready"
        ):
            return status
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"Facebook reel {video_id} still not done with {phase} after "
                f"{WAIT_TIMEOUT_S}s: {json.dumps(status)[:200]}"
            )
        time.sleep(POLL_S)


def _finish(endpoint: str, video_id: str, caption: str, token: str) -> None:
    problem = ""
    for attempt in range(1, 4):
        try:
            resp = requests.post(
                endpoint,
                data={
                    "upload_phase": "finish",
                    "video_id": video_id,
                    "video_state": "PUBLISHED",
                    "description": caption,
                    "access_token": token,
                },
                timeout=60,
            )
            resp.raise_for_status()
            if resp.json().get("success", True):
                return
            problem = f"reply: {resp.text[:200]}"
        except requests.RequestException as exc:
            problem = describe_http_error(exc)
        except ValueError:
            problem = "reply was not JSON"
        # A lost reply may still have started publishing: never finish twice.
        if _phase(_status(video_id, token), "publishing_phase") not in (None, "not_started"):
            log.warning(
                "[facebook] finish reply lost (%s) but reel %s is publishing; not retrying",
                problem,
                video_id,
            )
            return
        log.warning("[facebook] finish attempt %d/3 failed: %s", attempt, problem)
        if attempt < 3:
            time.sleep(5 * attempt)
    raise RuntimeError(f"Facebook reel finish failed: {problem}")


def post(video_path: Path, caption: str, **_: Any) -> dict[str, str]:
    if not config.fb_page_id or not config.fb_page_access_token:
        raise RuntimeError("FB_PAGE_ID / FB_PAGE_ACCESS_TOKEN missing.")

    token = config.fb_page_access_token
    endpoint = graph_url(f"{config.fb_page_id}/video_reels")
    log.info(
        "[facebook] reel %s (%.1f MB) to page %s",
        video_path.name,
        video_path.stat().st_size / 1048576,
        config.fb_page_id,
    )

    video_id = _start(endpoint, token)
    _upload(video_id, video_path, token)
    _wait(video_id, token, "uploading_phase")
    _finish(endpoint, video_id, caption, token)
    _wait(video_id, token, "publishing_phase")

    return {"id": video_id, "url": f"https://www.facebook.com/reel/{video_id}"}
