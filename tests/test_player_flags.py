from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import chess
from PIL import Image

from chesscast.main import _country_code_from_header
from chesscast.media import _draw_country_flag, _scene


class PlayerFlagTests(unittest.TestCase):
    def test_country_code_uses_explicit_pgn_values_only(self) -> None:
        self.assertEqual(_country_code_from_header("NOR"), "no")
        self.assertEqual(_country_code_from_header("Norway"), "no")
        self.assertEqual(_country_code_from_header("US"), "us")
        self.assertIsNone(_country_code_from_header(""))
        self.assertIsNone(_country_code_from_header("N/A"))
        self.assertIsNone(_country_code_from_header("unknown"))

    def test_draws_flag_when_cached_and_skips_when_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            flag_path = Path(directory) / "no.png"
            Image.new("RGB", (4, 2), "#d64242").save(flag_path)
            canvas = Image.new("RGB", (40, 20), "#111820")
            with patch("chesscast.media.FLAG_DIR", Path(directory)):
                _draw_country_flag(canvas, "no", (5, 5), (24, 12))
                _draw_country_flag(canvas, "bad", (5, 5), (24, 12))

            self.assertEqual(canvas.getpixel((10, 10)), (214, 66, 66))
            self.assertEqual(canvas.getpixel((1, 1)), (17, 24, 32))

    def test_flag_is_shown_in_both_live_layouts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            Image.new("RGB", (4, 2), "#d64242").save(
                Path(directory) / "no.png"
            )
            with patch("chesscast.media.FLAG_DIR", Path(directory)):
                vertical = _scene(
                    "Test", "White", "Black", chess.Board(), None,
                    layout="vertical", white_country_code="no",
                )
                landscape = _scene(
                    "Test", "White", "Black", chess.Board(), None,
                    layout="landscape", white_country_code="no",
                )

        self.assertEqual(vertical.getpixel((620, 1010)), (214, 66, 66))
        self.assertEqual(landscape.getpixel((83, 360)), (214, 66, 66))


if __name__ == "__main__":
    unittest.main()
