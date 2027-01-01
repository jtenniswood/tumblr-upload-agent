import asyncio
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from PIL import Image

from app.agents.orchestrator import UploadOrchestratorAgent
from app.agents.tumblr_publisher import TumblrPublishingAgent
from app.models.config import SystemConfig
from app.models.events import UploadResult


class UploadWorkflowTests(unittest.IsolatedAsyncioTestCase):
    async def test_renamed_image_reaches_publisher_and_is_cleaned_up(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, {
            "CONSUMER_KEY": "test", "CONSUMER_SECRET": "test",
            "OAUTH_TOKEN": "test", "OAUTH_SECRET": "test",
            "BLOG_NAME": "test", "POST_STATE": "queue",
            "ENABLE_IMAGE_ANALYSIS": "false",
            "BASE_UPLOAD_FOLDER": str(Path(tmp) / "upload"),
            "FAILED_UPLOAD_BASE": str(Path(tmp) / "failed"),
            "POLLING_INTERVAL": "0.05",
        }):
            config = SystemConfig()
            folder = config.file_watcher.base_upload_folder / "photos"
            folder.mkdir(parents=True)
            staging = folder / "arriving.part"
            destination = staging.with_suffix(".png")
            Image.new("RGB", (8, 8), "purple").save(staging, format="PNG")

            uploaded = asyncio.Event()

            async def publish(request):
                self.assertEqual(request.file_path, destination)
                self.assertEqual(request.state, "queue")
                self.assertEqual(request.tags, ["photos"])
                uploaded.set()
                return UploadResult(
                    success=True, post_id="test-post",
                    file_path=request.file_path, category=request.category,
                )

            orchestrator = UploadOrchestratorAgent(config=config)
            with (
                patch.object(TumblrPublishingAgent, "test_connection", AsyncMock(return_value=True)),
                patch.object(TumblrPublishingAgent, "publish_post", AsyncMock(side_effect=publish)) as send,
            ):
                await orchestrator.start()
                try:
                    staging.rename(destination)
                    await asyncio.wait_for(uploaded.wait(), timeout=3)
                    self.assertFalse(destination.exists())
                    send.assert_awaited_once()
                finally:
                    await orchestrator.stop()
