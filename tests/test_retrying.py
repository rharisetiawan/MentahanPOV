"""What gets retried, and that the real error — never a token — comes out.

Production stored 14 failures as `RetryError[<Future ...>]` and retried dead
tokens three times over (logs/2026-10-12.md). These pin down the policy in
core/retrying.py and the Graph/Threads error formatting in
distributors/meta_graph.py.
"""

from __future__ import annotations

import errno
import http.client
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httplib2
import requests
from google.auth import exceptions as google_auth_exceptions
from googleapiclient.errors import HttpError

from core import retrying
from core.retrying import APIError, is_transient, transient_retry
from distributors import facebook, meta_graph

TOKEN = "EAAB-super-secret-page-token-123"


def _response(
    status: int,
    body: object = None,
    *,
    text: str = "",
    url: str = f"https://graph.facebook.com/v19.0/42?access_token={TOKEN}",
) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = (json.dumps(body) if body is not None else text).encode("utf-8")
    resp.encoding = "utf-8"
    resp.url = url
    resp.reason = http.client.responses.get(status, "")
    return resp


def _http_error(status: int) -> requests.HTTPError:
    return requests.HTTPError(f"{status} Error", response=_response(status))


def _google_error(status: int, reason: str = "") -> HttpError:
    errors = [{"domain": "usageLimits", "reason": reason, "message": "m"}] if reason else []
    content = json.dumps({"error": {"code": status, "message": "m", "errors": errors}})
    return HttpError(httplib2.Response({"status": status}), content.encode("utf-8"))


class IsTransientTests(unittest.TestCase):
    def test_network_failures_are_transient(self) -> None:
        for exc in (
            requests.ConnectionError("reset"),
            requests.Timeout("read timed out"),
            requests.exceptions.ChunkedEncodingError("broken"),
            ConnectionResetError(),
            TimeoutError(),  # also socket.timeout since Python 3.10
            httplib2.ServerNotFoundError("dns"),
            google_auth_exceptions.TransportError("unreachable"),
            # httplib2 lets these through as plain OSError
            OSError(errno.ENETUNREACH, "Network is unreachable"),
            OSError(errno.EHOSTUNREACH, "No route to host"),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.assertTrue(is_transient(exc))

    def test_server_side_http_errors_are_transient(self) -> None:
        for status in (429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.assertTrue(is_transient(_http_error(status)))
                self.assertTrue(is_transient(_google_error(status)))

    def test_client_side_http_errors_are_permanent(self) -> None:
        for status in (400, 401, 403, 404, 413):
            with self.subTest(status=status):
                self.assertFalse(is_transient(_http_error(status)))
                self.assertFalse(is_transient(_google_error(status)))

    def test_google_403_rate_limit_is_transient_but_quota_is_not(self) -> None:
        self.assertTrue(is_transient(_google_error(403, "userRateLimitExceeded")))
        self.assertTrue(is_transient(_google_error(403, "rateLimitExceeded")))
        # YouTube's daily upload quota: a retry 30 s later can't help.
        self.assertFalse(is_transient(_google_error(403, "quotaExceeded")))

    def test_expired_google_token_is_permanent(self) -> None:
        exc = google_auth_exceptions.RefreshError(
            "invalid_grant: Token has been expired or revoked."
        )
        self.assertFalse(is_transient(exc))
        # ...unless google-auth itself says the token endpoint hiccuped.
        self.assertTrue(
            is_transient(google_auth_exceptions.RefreshError("5xx", retryable=True))
        )

    def test_config_and_local_errors_are_permanent(self) -> None:
        for exc in (
            RuntimeError("FB_PAGE_ID / FB_PAGE_ACCESS_TOKEN missing."),
            FileNotFoundError("video.mp4"),
            PermissionError(errno.EACCES, "read-only mount"),
            requests.exceptions.InvalidURL("no host"),
            ValueError("bad"),
            KeyError("id"),
        ):
            with self.subTest(exc=type(exc).__name__):
                self.assertFalse(is_transient(exc))

    def test_api_error_decides_for_itself(self) -> None:
        self.assertTrue(is_transient(APIError("x", transient=True)))
        self.assertFalse(is_transient(APIError("x", transient=False)))


class TransientRetryTests(unittest.TestCase):
    def _decorated(self, *outcomes: object, attempts: int = 3) -> tuple[object, mock.Mock]:
        calls = mock.Mock(side_effect=list(outcomes))

        def fn() -> object:
            return calls()

        return transient_retry(attempts=attempts, min_wait=0, max_wait=0)(fn), calls

    def test_permanent_error_fails_at_once_with_the_original_exception(self) -> None:
        wrapped, fn = self._decorated(RuntimeError("GDRIVE_FOLDER_ID is empty."))
        with self.assertRaises(RuntimeError) as ctx:
            wrapped()
        self.assertEqual(str(ctx.exception), "GDRIVE_FOLDER_ID is empty.")
        self.assertEqual(fn.call_count, 1)

    def test_transient_errors_are_retried_until_success(self) -> None:
        wrapped, fn = self._decorated(
            requests.ConnectionError(), _http_error(503), "done"
        )
        with self.assertLogs(retrying.log, "WARNING"):
            self.assertEqual(wrapped(), "done")
        self.assertEqual(fn.call_count, 3)

    def test_exhausted_retries_reraise_the_last_real_error_not_retryerror(self) -> None:
        wrapped, fn = self._decorated(_http_error(502), _http_error(503), attempts=2)
        with self.assertLogs(retrying.log, "WARNING"), self.assertRaises(requests.HTTPError) as ctx:
            wrapped()
        self.assertEqual(ctx.exception.response.status_code, 503)
        self.assertEqual(fn.call_count, 2)

    def test_retry_log_line_never_prints_a_request_url(self) -> None:
        exc = requests.ConnectionError(f"Max retries exceeded with url: /x?access_token={TOKEN}")
        wrapped, _ = self._decorated(exc, "ok")
        with self.assertLogs(retrying.log, "WARNING") as logs:
            wrapped()
        self.assertNotIn(TOKEN, "\n".join(logs.output))
        self.assertIn("ConnectionError", "\n".join(logs.output))


class GraphErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        cfg = SimpleNamespace(
            graph_api_version="v19.0",
            fb_page_access_token=TOKEN,
            threads_access_token="",
        )
        p = mock.patch.object(meta_graph, "config", cfg)
        p.start()
        self.addCleanup(p.stop)

    def test_graph_reason_and_code_reach_the_message(self) -> None:
        err = meta_graph.response_error(
            _response(
                400,
                {
                    "error": {
                        "message": "Error validating access token: Session has expired",
                        "type": "OAuthException",
                        "code": 190,
                        "error_subcode": 463,
                        "fbtrace_id": "Abc",
                    }
                },
            ),
            "Facebook upload start",
        )
        msg = str(err)
        self.assertIn("Facebook upload start failed: token sudah tidak berlaku", msg)
        self.assertIn("HTTP 400", msg)
        self.assertIn("Session has expired", msg)
        self.assertIn("code 190, subcode 463", msg)
        self.assertNotIn(TOKEN, msg)  # the URL had it in the query string
        self.assertEqual(err.status_code, 400)
        self.assertFalse(err.transient)

    def test_user_facing_message_is_kept_too(self) -> None:
        err = meta_graph.response_error(
            _response(
                400,
                {
                    "error": {
                        "message": "Invalid parameter",
                        "code": 100,
                        "error_subcode": 2207026,
                        "error_user_msg": "The video format is not supported.",
                    }
                },
            ),
            "IG container creation",
        )
        self.assertIn("Invalid parameter — The video format is not supported.", str(err))

    def test_meta_transient_flag_and_server_errors_are_retryable(self) -> None:
        flagged = meta_graph.response_error(
            _response(400, {"error": {"message": "Try again", "code": 2, "is_transient": True}}),
            "x",
        )
        self.assertTrue(flagged.transient)
        html_502 = meta_graph.response_error(_response(502, text="<html>bad gateway</html>"), "x")
        self.assertTrue(html_502.transient)
        self.assertIn("HTTP 502 Bad Gateway", str(html_502))

    def test_rate_limit_codes_are_not_retried_seconds_later(self) -> None:
        err = meta_graph.response_error(
            _response(400, {"error": {"message": "Application request limit reached", "code": 4}}),
            "x",
        )
        self.assertFalse(err.transient)

    def test_rupload_debug_info_shape(self) -> None:
        err = meta_graph.response_error(
            _response(
                500,
                {"debug_info": {"retriable": False, "type": "ProcessingFailedError",
                                "message": "Request processing failed"}},
            ),
            "FB story byte transfer",
        )
        self.assertIn("Request processing failed", str(err))
        self.assertTrue(err.transient)  # 5xx wins over retriable=false

    def test_a_token_echoed_in_the_body_is_redacted(self) -> None:
        err = meta_graph.response_error(
            _response(400, {"error": {"message": f"Bad token {TOKEN}", "code": 190}}), "x"
        )
        self.assertNotIn(TOKEN, str(err))
        self.assertIn("<redacted>", str(err))

    def test_check_passes_success_through(self) -> None:
        meta_graph.check(_response(200, {"id": "1"}), "x")  # no raise

    def test_poll_network_error_is_transient_and_token_free(self) -> None:
        exc = requests.ConnectionError(f"Max retries exceeded with url: /v19.0/c1?access_token={TOKEN}")
        with (
            mock.patch.object(meta_graph.requests, "get", side_effect=exc) as get,
            mock.patch.object(meta_graph.time, "sleep"),
        ):
            with self.assertRaises(APIError) as ctx:
                meta_graph.wait_container_finished("c1")
        self.assertEqual(get.call_count, meta_graph.MAX_POLL_FAILURES)
        self.assertTrue(ctx.exception.transient)
        self.assertNotIn(TOKEN, str(ctx.exception))
        self.assertIsNone(ctx.exception.__cause__)
        self.assertTrue(ctx.exception.__suppress_context__)

    def test_poll_deadline_is_not_a_retryable_timeout(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            meta_graph.wait_container_finished("c1", timeout=0)
        self.assertNotIsInstance(ctx.exception, TimeoutError)
        self.assertFalse(is_transient(ctx.exception))


class DistributorWiringTests(unittest.TestCase):
    """The real decorated function, not just the predicate in isolation."""

    def test_missing_config_fails_once_with_the_real_message(self) -> None:
        cfg = SimpleNamespace(fb_page_id="", fb_page_access_token="")
        with mock.patch.object(facebook, "config", cfg), self.assertRaises(RuntimeError) as ctx:
            facebook.post(Path("x.mp4"), "caption")
        self.assertIn("FB_PAGE_ID", str(ctx.exception))

    def test_graph_400_is_not_retried_and_says_why(self) -> None:
        cfg = SimpleNamespace(
            fb_page_id="123",
            fb_page_access_token=TOKEN,
            threads_access_token="",
            graph_api_version="v19.0",
        )
        body = {"error": {"message": "(#200) Permissions error", "code": 200}}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        video = Path(tmp.name) / "x.mp4"
        video.write_bytes(b"\0" * 1024)
        with (
            mock.patch.object(facebook, "config", cfg),
            mock.patch.object(meta_graph, "config", cfg),
            mock.patch.object(
                facebook.requests, "post", return_value=_response(400, body)
            ) as post,
            self.assertRaises(meta_graph.GraphAPIError) as ctx,
        ):
            facebook.post(video, "caption")
        self.assertEqual(post.call_count, 1)
        self.assertIn("(#200) Permissions error", str(ctx.exception))
        self.assertNotIn(TOKEN, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
