import chess
import chess.pgn
from io import StringIO

from chesscast import main


def _pgn(event: str, result: str = "1-0") -> str:
    return f"""[Event "{event}"]
[Date "2026.01.01"]
[White "Magnus Carlsen"]
[Black "Opponent"]
[Result "{result}"]

1. e4 e5 2. Nf3 Nc6 3. Bb5 {result}
"""


def test_fetch_archive_game_uses_newest_magnus_live_source(monkeypatch, tmp_path):
    cache_dir = tmp_path / "cache"
    history_path = tmp_path / "seen"
    requested_urls: list[str] = []

    class Response:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            if requested_urls[-1].endswith("/archives"):
                return {"archives": ["https://api.chess.com/games/2026/01"]}
            return {
                "games": [
                    {"pgn": _pgn("Older Magnus game")},
                    {"pgn": _pgn("Newest Magnus game")},
                ]
            }

    def fake_get(url, **_kwargs):
        requested_urls.append(url)
        return Response()

    monkeypatch.setattr(main, "GAME_CACHE_DIR", cache_dir)
    monkeypatch.setattr(main, "GAME_HISTORY_PATH", history_path)
    monkeypatch.setattr(main.requests, "get", fake_get)

    path = main.fetch_archive_game(set())

    assert path is not None
    assert path.parent == cache_dir
    assert chess.pgn.read_game(path.open(encoding="utf-8")).headers["Event"] == (
        "Newest Magnus game"
    )
    assert requested_urls
    assert requested_urls[0] == (
        "https://api.chess.com/pub/player/magnuscarlsen/games/archives"
    )


def test_game_files_require_results_and_prefer_decisive_games(monkeypatch, tmp_path):
    (tmp_path / "draw.pgn").write_text(_pgn("Draw", "1/2-1/2"), encoding="utf-8")
    (tmp_path / "decisive.pgn").write_text(_pgn("Decisive"), encoding="utf-8")
    (tmp_path / "unknown.pgn").write_text(
        _pgn("Unknown", "*"), encoding="utf-8"
    )
    monkeypatch.setattr(main, "GAME_DIR", tmp_path)

    paths = main.game_files()

    assert [path.name for path in paths] == ["decisive.pgn", "draw.pgn"]


def test_fetch_live_game_uses_lichess_current_game(monkeypatch):
    pgn = _pgn("Live from Lichess")

    class Response:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        @property
        def text(self) -> str:
            return pgn

    monkeypatch.setattr(main.requests, "get", lambda *_args, **_kwargs: Response())

    game = main.fetch_live_game("test-user", "lichess")

    assert game is not None
    assert game.headers["Event"] == "Live from Lichess"


def test_fetch_live_game_rejects_a_completed_result(monkeypatch):
    class Response:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        @property
        def text(self) -> str:
            return _pgn("Completed")

    monkeypatch.setattr(main.requests, "get", lambda *_args, **_kwargs: Response())

    assert main.fetch_live_game("test-user", "lichess") is None


def test_game_time_text_prefers_move_clock_and_falls_back_to_time_control():
    game = chess.pgn.read_game(
        StringIO(
            """[Event "Timed"]
[TimeControl "10+5"]
[Result "*"]

1. e4 {[%clk 0:09:58]} e5 2. Nf3 *
"""
        )
    )

    assert main.game_time_text(game, 0) == "CLOCK 0:09:58"
    assert main.game_time_text(game, 1) == "TIME 10+5"
