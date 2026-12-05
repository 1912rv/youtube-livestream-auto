from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path

import chess
import chess.engine
import chess.pgn

logger = logging.getLogger(__name__)
OPENING_BOOK_PLIES = 6


def is_book_move(index: int, comment: str = "") -> bool:
    return (
        index < OPENING_BOOK_PLIES
        or "[%book]" in comment.lower()
        or "[book]" in comment.lower()
    )


def analyze_game(
    game: chess.pgn.Game,
) -> tuple[list[str | None], list[tuple[int | None, int | None] | None]]:
    """Return heuristic move labels and post-move evaluations from White's perspective."""
    engine_path = os.getenv("STOCKFISH_PATH") or shutil.which("stockfish")
    if not engine_path and Path("/usr/games/stockfish").is_file():
        engine_path = "/usr/games/stockfish"
    moves = list(game.mainline_moves())
    nodes = list(game.mainline())

    def book_move(index: int) -> bool:
        comment = nodes[index].comment if index < len(nodes) else ""
        return is_book_move(index, comment)

    if not engine_path:
        logger.warning("Stockfish unavailable; streaming without move-quality labels")
        return [
            "BOOK" if book_move(index) else None
            for index in range(len(moves))
        ], [None] * len(moves)

    depth = max(8, int(os.getenv("STOCKFISH_DEPTH", "12")))
    move_timeout = max(0.1, float(os.getenv("STOCKFISH_MOVE_TIMEOUT_SECONDS", "10")))
    game_timeout = max(
        0.1, float(os.getenv("STOCKFISH_GAME_ANALYSIS_TIMEOUT_SECONDS", "60"))
    )
    labels: list[str | None] = []
    evaluations: list[tuple[int | None, int | None] | None] = []
    board = game.board()
    previous_error = False
    nodes = list(game.mainline())
    try:
        engine = chess.engine.SimpleEngine.popen_uci(engine_path)
    except (OSError, chess.engine.EngineError) as error:
        logger.warning("Could not start Stockfish (%s); streaming without labels", error)
        return [
            "BOOK" if book_move(index) else None
            for index in range(len(moves))
        ], [None] * len(moves)

    try:
        engine.configure({"Threads": 1, "Hash": 64})
        deadline = time.monotonic() + game_timeout
        for index, move in enumerate(moves):
            if book_move(index):
                labels.append("BOOK")
                board.push(move)
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    info = engine.analyse(
                        board,
                        chess.engine.Limit(
                            depth=depth, time=min(move_timeout, remaining)
                        ),
                    )
                    score = info["score"].white()
                    evaluations.append((score.score(), score.mate()))
                else:
                    evaluations.append(None)
                previous_error = False
                continue

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    "Stockfish analysis reached its %.1fs game timeout",
                    game_timeout,
                )
                labels.extend([None] * (len(moves) - len(labels)))
                evaluations.extend([None] * (len(moves) - len(evaluations)))
                break
            mover = board.turn
            moving_piece = board.piece_at(move.from_square)
            limit = chess.engine.Limit(
                depth=depth, time=min(move_timeout, max(0.1, remaining / 2))
            )
            before = engine.analyse(board, limit)
            best_move = before.get("pv", [None])[0]
            before_score = before["score"].pov(mover).score(mate_score=100_000)
            next_board = board.copy(stack=False)
            next_board.push(move)
            after = engine.analyse(next_board, limit)
            after_score = after["score"].pov(mover).score(mate_score=100_000)
            loss = before_score - after_score
            white_score = after["score"].white()
            evaluations.append((white_score.score(), white_score.mate()))

            if loss >= 300:
                quality = "BLUNDER"
            elif loss >= 150:
                quality = "MISTAKE"
            elif previous_error and move != best_move:
                quality = "MISS"
            elif loss >= 75:
                quality = "INACCURACY"
            elif best_move == move:
                response = after.get("pv", [None])[0]
                is_sacrifice = (
                    moving_piece is not None
                    and moving_piece.piece_type in {
                        chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN
                    }
                    and response is not None
                    and next_board.is_capture(response)
                    and response.to_square == move.to_square
                )
                quality = "BRILLIANT" if is_sacrifice and loss < 15 else "BEST MOVE"
            elif loss <= 10:
                quality = "GREAT MOVE"
            elif loss <= 30:
                quality = "EXCELLENT"
            elif loss <= 75:
                quality = "GOOD"
            else:
                quality = "INACCURACY"

            labels.append(quality)
            previous_error = loss >= 150
            board.push(move)
    except (chess.engine.EngineError, KeyError, TypeError, ValueError) as error:
        logger.warning("Stockfish analysis stopped (%s); later moves will be unlabelled", error)
        labels.extend([None] * (len(moves) - len(labels)))
        evaluations.extend([None] * (len(moves) - len(evaluations)))
    finally:
        engine.quit()
    return labels, evaluations


def classify_moves(game: chess.pgn.Game) -> list[str | None]:
    """Score a PGN with Stockfish; labels are a lightweight heuristic, not Chess.com ratings."""
    return analyze_game(game)[0]
