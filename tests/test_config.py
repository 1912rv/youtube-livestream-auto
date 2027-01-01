import os
import unittest
from unittest.mock import patch

from chesscast.config import Settings


class SettingsTest(unittest.TestCase):
    def test_rejects_full_rtmp_destination_without_stream_key(self) -> None:
        env = {
            "YOUTUBE_RTMP_URL": "rtmp://a.rtmp.youtube.com/live2",
            "YOUTUBE_VERTICAL_RTMP_URL": "",
        }
        with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(
            ValueError, "stream key"
        ):
            Settings.from_env()

    def test_rejects_reused_landscape_stream_key_for_vertical_output(self) -> None:
        env = {
            "YOUTUBE_RTMP_URL": "shared-key",
            "YOUTUBE_VERTICAL_RTMP_URL": "shared-key",
        }
        with patch.dict(os.environ, env, clear=True), self.assertRaisesRegex(
            ValueError, "separate stream keys"
        ):
            Settings.from_env()

    def test_resolves_separate_landscape_and_vertical_stream_keys(self) -> None:
        env = {
            "YOUTUBE_RTMP_URL": "landscape-key",
            "YOUTUBE_VERTICAL_RTMP_URL": "vertical-key",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings.from_env()

        self.assertEqual(
            settings.youtube_rtmp_url,
            "rtmp://a.rtmp.youtube.com/live2/landscape-key",
        )
        self.assertEqual(
            settings.youtube_vertical_rtmp_url,
            "rtmp://a.rtmp.youtube.com/live2/vertical-key",
        )


if __name__ == "__main__":
    unittest.main()
