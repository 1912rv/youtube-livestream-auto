from __future__ import annotations

import unittest

from chesscast.move_quality import is_book_move


class BookMoveTests(unittest.TestCase):
    def test_first_three_full_moves_are_book_moves(self) -> None:
        self.assertEqual([is_book_move(index) for index in range(6)], [True] * 6)
        self.assertFalse(is_book_move(6))

    def test_pgn_book_annotation_can_mark_later_moves(self) -> None:
        self.assertTrue(is_book_move(10, " [%book]"))


if __name__ == "__main__":
    unittest.main()
