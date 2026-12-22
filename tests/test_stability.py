"""2026-12-22: dead Threads token, frozen bot during runs, late button taps."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import requests
from google.genai import errors as genai_errors
from telegram import error as telegram_error

import telegram_bot as bot
from core import gemini, health, threads_token
from distributors import meta_graph, threads

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import set_threads_token  # noqa: E402

DEAD = {"error": {"message": "The session has been invalidated", "code": 190}}


def _resp(status: int, body: dict) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body).encode()
    r.url = "https://graph.threads.net/x?access_token=SECRETSECRET"
    return r


class ThreadsTokenTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = SimpleNamespace(
            threads_token_file=Path(tmp.name) / "t.json",
            threads_access_token="old-env",
            threads_user_id="42",
            threads_api_version="v1.0",
            token_warn_days=7,
        )
        for mod in (threads_token, health):
            p = mock.patch.object(mod, "config", self.cfg)
            p.start()
            self.addCleanup(p.stop)

    def test_new_env_token_beats_the_stored_one(self) -> None:
        threads_token._save("stored", 9e9)
        self.assertEqual(threads_token.current(), "stored")
        self.cfg.threads_access_token = "new-env"
        self.assertEqual(threads_token.current(), "new-env")
        self.assertIsNone(threads_token.days_left())

    def test_file_from_before_the_fingerprint_still_wins(self) -> None:
        self.cfg.threads_token_file.write_text('{"access_token": "stored"}')
        self.assertEqual(threads_token.current(), "stored")

    def test_dead_token_is_told_apart_from_a_hiccup(self) -> None:
        with mock.patch.object(threads_token.requests, "get", return_value=_resp(400, DEAD)):
            with self.assertRaises(threads_token.TokenDeadError):
                threads_token.refresh()
            result = health.check_threads()
        self.assertEqual(result.status, "error")
        self.assertIn("dibuat ulang", result.detail)
        with mock.patch.object(threads_token.requests, "get", return_value=_resp(500, {})):
            with self.assertRaises(RuntimeError) as ctx:
                threads_token.refresh()
        self.assertNotIsInstance(ctx.exception, threads_token.TokenDeadError)

    def test_post_fails_once_with_metas_reason(self) -> None:
        cfg = SimpleNamespace(**vars(self.cfg), fb_page_access_token="")
        with (
            mock.patch.object(threads, "config", cfg),
            mock.patch.object(meta_graph, "config", cfg),
            mock.patch.object(threads.requests, "post", return_value=_resp(400, DEAD)) as post,
            self.assertRaises(meta_graph.GraphAPIError) as ctx,
        ):
            threads.post(Path("v.mp4"), "cap", post_url="https://u")
        self.assertEqual(post.call_count, 1)
        self.assertIn("harus dibuat ulang", str(ctx.exception))
        self.assertNotIn("SECRET", str(ctx.exception))

    def test_script_output_is_what_the_bot_reads(self) -> None:
        set_threads_token.save(self.cfg.threads_token_file, "fresh", 9e9, "old-env")
        self.assertEqual(threads_token.current(), "fresh")

    def test_script_rejects_dead_and_foreign_tokens(self) -> None:
        self.assertIn("menolak", set_threads_token.check("t", "42", lambda *_: (400, DEAD))[0])
        self.assertIn("akun", set_threads_token.check("t", "42", lambda *_: (200, {"id": "7"}))[0])
        ok = set_threads_token.check("t", "42", lambda *_: (200, {"id": "42"}))
        self.assertIsNone(ok[0])


class PollTests(unittest.TestCase):
    def test_a_dropped_connection_while_waiting_is_ridden_out(self) -> None:
        replies = [requests.ConnectionError(), _resp(200, {"status": "FINISHED"})]
        with (
            mock.patch.object(meta_graph.requests, "get", side_effect=replies),
            mock.patch.object(meta_graph.time, "sleep"),
        ):
            meta_graph.wait_finished(
                "u", token="t", fields="status", status_field="status", what="c", timeout=60
            )


class GeminiRetryTests(unittest.TestCase):
    def test_only_hopeless_client_errors_are_not_retried(self) -> None:
        def err(code: int):
            return genai_errors.ClientError(code, {"error": {"message": "m"}})

        self.assertFalse(gemini._worth_retrying(err(404)))
        self.assertTrue(gemini._worth_retrying(err(429)))
        self.assertTrue(gemini._worth_retrying(genai_errors.ServerError(503, {"error": {}})))
        self.assertTrue(gemini._worth_retrying(ValueError("bad JSON")))


class ButtonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        bot._BUSY_TAPS.clear()
        self.tasks: list[asyncio.Task] = []
        self.video = Path(__file__)
        for target, name, value in (
            (bot, "_allowed", lambda _uid: True),
            (bot, "_clear_schedule", mock.AsyncMock()),
            (bot, "_selected_platforms", lambda _e: {"youtube"}),
            (bot.pipeline_state, "video_path_for_key", lambda *_: self.video),
            (bot.pipeline_state, "get", lambda *_: {}),
        ):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def _create_task(self, coro, update=None):
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task

    def _tap(self, data: str, answer_error: Exception | None = None):
        query = mock.MagicMock(data=data)
        query.answer = mock.AsyncMock(side_effect=answer_error)
        query.edit_message_text = mock.AsyncMock()
        query.edit_message_reply_markup = mock.AsyncMock()
        query.message.reply_text = mock.AsyncMock()
        update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=1))
        context = SimpleNamespace(application=SimpleNamespace(create_task=self._create_task))
        return query, bot.handle_confirm_callback(update, context)

    async def test_post_does_not_block_the_bot_and_stop_works_meanwhile(self) -> None:
        release = asyncio.Event()

        async def hold(*_):
            await release.wait()

        runs = mock.AsyncMock(side_effect=hold)
        proc = object()
        with (
            mock.patch.object(bot, "_execute_post", runs),
            mock.patch.object(bot, "_kill_run") as kill,
            mock.patch.object(bot, "_ACTIVE_RUN", {"key": "k", "proc": proc}),
        ):
            _, tap = self._tap("post:k")
            await asyncio.wait_for(tap, 2)  # returns while the post still runs
            again, tap = self._tap("post:k")
            await asyncio.wait_for(tap, 2)
            self.assertIn("Udah jalan", again.message.reply_text.call_args.args[0])
            _, tap = self._tap("stop:k")
            await asyncio.wait_for(tap, 2)
            kill.assert_called_once_with(proc)
            self.assertFalse(self.tasks[0].done())
            release.set()
            await asyncio.gather(*self.tasks)
        self.assertEqual(runs.await_count, 1)
        self.assertEqual(bot._BUSY_TAPS, set())

    async def test_late_tap_is_still_carried_out(self) -> None:
        stale = telegram_error.BadRequest("Query is too old and response timeout expired")
        with mock.patch.object(bot, "_execute_post", mock.AsyncMock()) as run:
            _, tap = self._tap("post:k", stale)
            await tap
            await asyncio.gather(*self.tasks)
        run.assert_awaited_once()

    async def test_crash_frees_the_button(self) -> None:
        with mock.patch.object(bot, "_execute_post", mock.AsyncMock(side_effect=OSError("x"))):
            _, tap = self._tap("post:k")
            await tap
            await asyncio.gather(*self.tasks, return_exceptions=True)
        self.assertEqual(bot._BUSY_TAPS, set())

    async def test_videos_are_processed_one_at_a_time(self) -> None:
        active = peak = 0

        async def process(*_):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1

        update = SimpleNamespace(
            message=mock.MagicMock(reply_text=mock.AsyncMock()),
            effective_user=SimpleNamespace(id=1),
        )
        with mock.patch.object(bot, "_process_video", process):
            await asyncio.gather(*(bot.handle_video(update, None) for _ in range(3)))
        self.assertEqual(peak, 1)


if __name__ == "__main__":
    unittest.main()
