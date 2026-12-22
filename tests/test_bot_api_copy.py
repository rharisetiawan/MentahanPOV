"""The Local Bot API Server keeps its own copy of every video. Once the bot
has copied it into incoming/, that second copy only eats disk."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock

from telegram import File

import telegram_bot as bot

# The real folder is "<id>:<secret>"; Windows (where tests also run) forbids ":".
FAKE_TOKEN = "123456789_FAKE-token-for-tests-only-abcdefghij"


class DiscardBotApiCopyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.data = root / "bot-api"
        self.source = self.data / FAKE_TOKEN / "documents" / "file_1.mp4"
        self.source.parent.mkdir(parents=True)
        self.source.write_bytes(b"v" * 1000)
        self.local = root / "incoming" / "a.mp4"
        self.local.parent.mkdir()
        self.local.write_bytes(b"v" * 1000)
        p = mock.patch.object(bot, "BOT_API_DATA_DIR", self.data)
        p.start()
        self.addCleanup(p.stop)

    def test_duplicate_is_deleted_and_the_download_kept(self) -> None:
        bot._discard_bot_api_copy(str(self.source), self.local)
        self.assertFalse(self.source.exists())
        self.assertTrue(self.local.exists())

    def test_incomplete_download_keeps_the_source(self) -> None:
        self.local.write_bytes(b"v" * 999)
        bot._discard_bot_api_copy(str(self.source), self.local)
        self.assertTrue(self.source.exists())

    def test_missing_download_keeps_the_source(self) -> None:
        self.local.unlink()
        bot._discard_bot_api_copy(str(self.source), self.local)
        self.assertTrue(self.source.exists())

    def test_file_outside_the_bot_api_folder_is_never_touched(self) -> None:
        other = self.data.parent / "footage.mp4"
        other.write_bytes(b"v" * 1000)
        bot._discard_bot_api_copy(str(other), self.local)
        sneaky = self.data / ".." / "footage.mp4"
        bot._discard_bot_api_copy(str(sneaky), self.local)
        self.assertTrue(other.exists())

    def test_cloud_api_url_or_nothing_is_ignored(self) -> None:
        bot._discard_bot_api_copy("https://api.telegram.org/file/x/a.mp4", self.local)
        bot._discard_bot_api_copy(None, self.local)
        self.assertTrue(self.local.exists())

    def test_failure_is_swallowed_and_never_logs_the_token(self) -> None:
        # The folder name *is* the bot token, and OSError text has the path.
        err = PermissionError(13, "denied", str(self.source))
        with (
            mock.patch.object(Path, "unlink", side_effect=err),
            self.assertLogs(bot.log, "WARNING") as logs,
        ):
            bot._discard_bot_api_copy(str(self.source), self.local)
        self.assertNotIn(FAKE_TOKEN, "\n".join(logs.output))


class HandleVideoDiscardsCopyTests(unittest.IsolatedAsyncioTestCase):
    async def test_received_video_leaves_one_copy_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "bot-api" / FAKE_TOKEN / "documents" / "file_7.mp4"
            source.parent.mkdir(parents=True)
            source.write_bytes(b"v" * 5000)
            incoming = root / "incoming"

            status_msg = SimpleNamespace(edit_text=AsyncMock())
            message = SimpleNamespace(
                document=SimpleNamespace(
                    mime_type="video/mp4",
                    file_size=5000,
                    file_id="fid",
                    file_unique_id="uid",
                    file_name="clip.mp4",
                ),
                video=None,
                reply_text=AsyncMock(return_value=status_msg),
            )
            update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=1))
            tg_file = File("fid", "uid", file_path=str(source))
            context = SimpleNamespace(
                bot=SimpleNamespace(get_file=AsyncMock(return_value=tg_file))
            )
            with (
                mock.patch.object(bot, "BOT_API_DATA_DIR", root / "bot-api"),
                mock.patch.object(bot, "INCOMING_DIR", incoming),
                mock.patch.object(bot, "_allowed", return_value=True),
                mock.patch.object(bot, "_ensure_disk_room", AsyncMock(return_value=True)),
                mock.patch.object(bot, "_warn_if_metadata_stripped", AsyncMock()),
                mock.patch.object(bot, "_run_pipeline", AsyncMock(return_value="x")),
                mock.patch.object(bot.pipeline_state, "get", return_value={}),
            ):
                await bot.handle_video(update, context)

            self.assertEqual((incoming / "clip.mp4").read_bytes(), b"v" * 5000)
            self.assertFalse(source.exists())


if __name__ == "__main__":
    unittest.main()
