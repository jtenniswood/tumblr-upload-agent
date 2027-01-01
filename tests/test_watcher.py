import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import AsyncMock, patch

from app.agents.file_watcher import FileWatcherAgent
from app.agents.orchestrator import UploadOrchestratorAgent
from app.models.config import FileWatcherConfig
from app.models.events import FileEvent


class FileWatcherTests(unittest.IsolatedAsyncioTestCase):
    async def test_scan_and_rename_discover_each_file_once(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            category = root / "photos"
            category.mkdir()
            ready = category / "ready.png"
            ready.write_bytes(b"ready")
            staged = category / "incoming.part"
            staged.write_bytes(b"incoming")

            watcher = FileWatcherAgent(config=FileWatcherConfig(
                base_upload_folder=root, polling_interval=0.05,
            ))
            await watcher.start()
            events = watcher.get_file_events()
            try:
                await watcher.scan_existing_files()
                await watcher.scan_existing_files()
                self.assertEqual(watcher.get_queue_size(), 1)
                self.assertEqual((await anext(events)).file_path, ready)

                renamed = staged.with_suffix(".png")
                staged.rename(renamed)
                event = await asyncio.wait_for(anext(events), timeout=2)
                self.assertEqual(event.file_path, renamed)
                self.assertEqual(event.file_size, 8)
                self.assertEqual(watcher.get_queue_size(), 0)
            finally:
                await events.aclose()
                await watcher.stop()

    async def test_stable_backlog_skips_extra_sleep_and_same_size_edit_does_not(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.png"
            path.write_bytes(b"first")
            info = path.stat()
            event = FileEvent(
                file_path=path, category="photos", file_size=info.st_size,
                file_version=FileEvent.version_of(info), observed_at=monotonic() - 1,
            )
            worker = UploadOrchestratorAgent.model_construct(is_running=True)
            with patch("app.agents.orchestrator.asyncio.sleep", new_callable=AsyncMock) as sleep:
                self.assertTrue(await worker._validate_file_ready(event))
                sleep.assert_not_awaited()

            path.write_bytes(b"later")
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
            clock = monotonic()
            with (
                patch("app.agents.orchestrator.monotonic", side_effect=[clock, clock, clock + 0.5]),
                patch("app.agents.orchestrator.asyncio.sleep", new_callable=AsyncMock) as sleep,
            ):
                self.assertTrue(await worker._validate_file_ready(event))
                sleep.assert_awaited_once_with(0.5)
