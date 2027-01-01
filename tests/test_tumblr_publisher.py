import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests

from app.agents.tumblr_publisher import TumblrPublishingAgent
from app.models.config import TumblrConfig
from app.models.events import UploadRequest


class TumblrPublisherTests(unittest.IsolatedAsyncioTestCase):
    async def test_stalled_response_times_out_without_resubmitting(self):
        agent = TumblrPublishingAgent(config=TumblrConfig(
            consumer_key="test", consumer_secret="test",
            oauth_token="test", oauth_secret="test", blog_name="test",
        ))
        self.addCleanup(agent.tumblr_client.close)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.png"
            path.write_bytes(b"test")
            request = UploadRequest(file_path=path, category="test", tags=[], state="queue")
            queued = Mock()
            queued.json.return_value = {"response": {"id": "queued"}}

            with patch.object(agent.tumblr_client.session, "post",
                              side_effect=[requests.ReadTimeout("upstream stalled"), queued]) as post:
                stalled = await agent.publish_post(request)
                self.assertEqual(stalled.error_type, "network_error")
                post.assert_called_once()
                self.assertEqual(post.call_args.kwargs["timeout"], (5, 30))

                result = await agent.publish_post(request)
                self.assertTrue(result.success)
                self.assertEqual(result.post_id, "queued")
                self.assertEqual(post.call_count, 2)
