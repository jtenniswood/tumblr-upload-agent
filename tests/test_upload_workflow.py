import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from PIL import Image

from app.agents.image_analysis import ImageAnalysisAgent
from app.agents.orchestrator import UploadOrchestratorAgent
from app.agents.tumblr_publisher import TumblrPublishingAgent
from app.models.config import SystemConfig
from app.models.events import ImageAnalysis, UploadResult


class UploadWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "CONSUMER_KEY": "test", "CONSUMER_SECRET": "test",
            "OAUTH_TOKEN": "test", "OAUTH_SECRET": "test",
            "BLOG_NAME": "test", "POST_STATE": "queue",
            "ENABLE_IMAGE_ANALYSIS": "false", "GEMINI_API_KEY": "",
            "BASE_UPLOAD_FOLDER": str(self.root / "upload"),
            "FAILED_UPLOAD_BASE": str(self.root / "failed"),
            "AUTO_DISCOVER_CATEGORIES": "true", "FILE_EXTENSIONS": ".png",
            "POLLING_INTERVAL": "0.05", "UPLOAD_DELAY": "0", "BURST_LIMIT": "10",
            "MAX_UPLOADS_PER_HOUR": "10", "MAX_UPLOADS_PER_DAY": "10",
            "MAX_CONCURRENT_UPLOADS": "2",
        }))
        self.config = SystemConfig()
        self.folder = self.config.file_watcher.base_upload_folder / "photos"
        self.folder.mkdir(parents=True)
        self.enterContext(patch.object(
            TumblrPublishingAgent, "test_connection", AsyncMock(return_value=True)
        ))

    @staticmethod
    def result_for(request):
        return UploadResult(
            success=True, post_id="test-post", file_path=request.file_path, category=request.category,
        )

    async def start(self, publish):
        sender = self.enterContext(patch.object(
            TumblrPublishingAgent, "publish_post", AsyncMock(side_effect=publish)
        ))
        worker = UploadOrchestratorAgent(config=self.config)
        await worker.start()
        self.addAsyncCleanup(worker.stop)
        return worker, sender

    async def test_renamed_image_reaches_publisher_and_is_cleaned_up(self):
        staging = self.folder / "arriving.part"
        destination = staging.with_suffix(".png")
        Image.new("RGB", (8, 8), "purple").save(staging, format="PNG")
        uploaded = asyncio.Event()

        async def publish(request):
            self.assertEqual(request.file_path, destination)
            self.assertEqual(request.state, "queue")
            self.assertEqual(request.tags, ["photos"])
            uploaded.set()
            return self.result_for(request)

        _, send = await self.start(publish)
        staging.rename(destination)
        await asyncio.wait_for(uploaded.wait(), timeout=3)
        self.assertFalse(destination.exists())
        send.assert_awaited_once()

    async def test_preparation_is_bounded_and_publish_order_survives_out_of_order_analysis(self):
        self.enterContext(patch.dict(os.environ, {"ENABLE_IMAGE_ANALYSIS": "true"}))
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        second_ready = asyncio.Event()
        third_started = asyncio.Event()
        finished = asyncio.Event()
        names = ("first.png", "second.png", "third.png")
        sent = []

        async def analyze(path):
            if path.name == names[0]:
                first_started.set()
                await release_first.wait()
            elif path.name == names[1]:
                second_ready.set()
            else:
                third_started.set()
            return ImageAnalysis(file_path=path, description=f"Description for {path.name}")

        async def publish(request):
            name = request.file_path.name
            self.assertEqual(request.caption, f"Description for {name}")
            sent.append(name)
            if len(sent) == len(names):
                finished.set()
            return self.result_for(request)

        self.enterContext(patch.object(ImageAnalysisAgent, "test_analysis", AsyncMock(return_value=True)))
        self.enterContext(patch.object(ImageAnalysisAgent, "analyze_image", AsyncMock(side_effect=analyze)))
        worker, _ = await self.start(publish)

        # Submit to the watcher queue in a known order, independent of filesystem enumeration.
        for name in names:
            source = self.root / name
            source.write_bytes(b"test")
            worker.file_watcher._queue_file_event(worker.file_watcher._read_file_event(source, "photos"))

        await asyncio.wait_for(first_started.wait(), 3)
        await asyncio.wait_for(second_ready.wait(), 3)
        self.assertFalse(third_started.is_set())
        self.assertEqual(sent, [])
        release_first.set()
        await asyncio.wait_for(finished.wait(), 3)
        self.assertEqual(sent, list(names))

    async def test_stop_drains_started_post_and_leaves_next_source_for_restart(self):
        publishing = asyncio.Event()
        release = asyncio.Event()
        paths = [self.root / name for name in ("first.png", "second.png")]

        async def publish(request):
            self.assertEqual(request.file_path, paths[0])
            publishing.set()
            await release.wait()
            return self.result_for(request)

        worker, sender = await self.start(publish)
        for path in paths:
            path.write_bytes(b"test")
            worker.file_watcher._queue_file_event(worker.file_watcher._read_file_event(path, "photos"))
        await asyncio.wait_for(publishing.wait(), 3)

        stop = asyncio.create_task(worker.stop())
        try:
            await asyncio.sleep(0)
            self.assertFalse(stop.done())
            self.assertTrue(paths[0].exists())
        finally:
            release.set()
            await asyncio.wait_for(stop, 3)

        sender.assert_awaited_once()
        self.assertFalse(paths[0].exists())
        self.assertTrue(paths[1].exists())

    async def test_replaced_source_gets_its_own_upload_and_survives_original_cleanup(self):
        path = self.root / "replaced.png"
        complete = asyncio.Event()
        uploaded = []

        async def publish(request):
            uploaded.append(request.file_path.read_bytes())
            if len(uploaded) == 1:
                replacement = path.with_suffix(".part")
                replacement.write_bytes(b"second")
                replacement.replace(path)
            else:
                complete.set()
            return self.result_for(request)

        worker, _ = await self.start(publish)
        path.write_bytes(b"first")
        worker.file_watcher._queue_file_event(worker.file_watcher._read_file_event(path, "photos"))
        await asyncio.wait_for(complete.wait(), 3)
        self.assertEqual(uploaded, [b"first", b"second"])
        self.assertFalse(path.exists())
