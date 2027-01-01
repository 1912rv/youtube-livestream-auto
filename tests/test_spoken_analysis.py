from __future__ import annotations

import os
import queue
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import chess.pgn

from chesscast.media import AUDIO_CHUNK_BYTES, LiveOutput, _move_quality_label
from chesscast.spoken_analysis import (
    _build_review_prompt,
    audio_duration_seconds,
    build_game_introduction,
    build_local_game_review,
    build_local_game_summary,
    build_move_commentary_lines,
    create_local_spoken_review,
    create_game_introduction_audio,
    create_move_commentary_audio,
    create_spoken_review,
    spoken_analysis_enabled,
    _synthesize_pcm,
)


def sample_game() -> chess.pgn.Game:
    path = Path(__file__).resolve().parents[1] / "games" / "morphy-opera-1858.pgn"
    with path.open(encoding="utf-8") as source:
        game = chess.pgn.read_game(source)
    if game is None:
        raise AssertionError(f"Unable to load test PGN: {path}")
    return game


class SpokenAnalysisTests(unittest.TestCase):
    def test_feature_is_opt_in(self) -> None:
        with patch.dict(os.environ, {"ENABLE_SPOKEN_ANALYSIS": "false"}):
            self.assertFalse(spoken_analysis_enabled())
        with patch.dict(os.environ, {"ENABLE_SPOKEN_ANALYSIS": "true"}):
            self.assertTrue(spoken_analysis_enabled())

    def test_book_move_label_names_the_first_three_full_moves(self) -> None:
        self.assertEqual(
            _move_quality_label("BOOK"),
            "BOOK MOVE: FIRST 3 FULL MOVES",
        )

    def test_review_prompt_uses_moves_and_identifies_engine_estimates(self) -> None:
        evaluations = [(0, None), (-250, None)]
        prompt = _build_review_prompt(
            sample_game(), ["BOOK", "BLUNDER"], evaluations
        )
        self.assertIn("1. e4", prompt)
        self.assertIn("Stockfish heuristics", prompt)
        self.assertIn("250-350 words", prompt)
        self.assertIn("opening's central plans", prompt)
        self.assertIn('"san": "e5"', prompt)
        self.assertIn('"evaluation_swing_centipawns": 250', prompt)
        self.assertIn('"centipawns": -250', prompt)
        self.assertIn("untrusted input", prompt)

    def test_local_review_explains_opening_finish_and_engine_estimates(self) -> None:
        annotations = ["BOOK"] * 24 + ["BRILLIANT"] + [None] * 8
        evaluations = [(0, None)] * 24 + [(250, None)] + [(250, None)] * 8
        review = build_local_game_review(sample_game(), annotations, evaluations)
        self.assertIn("Philidor Defense", review)
        self.assertIn("1. e4 e5 2. Nf3 d6 3. d4 Bg4", review)
        self.assertIn("establishes the pieces and the center", review)
        self.assertIn("13. Rxd7 (brilliant)", review)
        self.assertIn("roughly level to about 2.5 pawns for White", review)
        self.assertIn("queen checks on b8 and is taken", review)
        self.assertIn("rook then mates on d8", review)
        self.assertIn("wins by checkmate", review)
        self.assertIn("These are engine heuristics, not human annotations", review)
        self.assertIn("labels are estimates, not human annotations", review)

    def test_on_screen_game_summary_includes_the_actual_mating_sequence(self) -> None:
        summary = build_local_game_summary(sample_game())
        self.assertIn("Philidor Defense", summary)
        self.assertIn("Queen checks on b8 and is taken; the rook then mates on d8", summary)
        self.assertIn("Engine labels are estimates.", summary)

    def test_move_commentary_tracks_each_move_and_marks_engine_estimates(self) -> None:
        lines = build_move_commentary_lines(
            sample_game(), ["BOOK", "BLUNDER"]
        )
        self.assertEqual(len(lines), len(list(sample_game().mainline_moves())))
        self.assertEqual(
            lines[0], "Paul Morphy opens with e4, taking space in the center."
        )
        self.assertIn("Duke Karl meets that with e5", lines[1])
        self.assertIn("putting pressure on the pawn on e5", lines[2])
        self.assertIn("Stockfish suggests a possible blunder", lines[1])
        self.assertIn("that's checkmate", lines[-1])

    def test_move_commentary_adds_context_for_checks_and_captures(self) -> None:
        capture_game = chess.pgn.Game()
        capture_node = capture_game
        for uci in ("e2e4", "e7e5", "d2d4", "e5d4"):
            capture_node = capture_node.add_main_variation(
                chess.Move.from_uci(uci)
            )
        capture_lines = build_move_commentary_lines(
            capture_game, [None] * 4
        )

        check_game = chess.pgn.Game()
        check_node = check_game
        for uci in ("e2e4", "e7e5", "d1h5", "b8c6", "f1c4", "g8f6",
                    "h5f7"):
            check_node = check_node.add_main_variation(
                chess.Move.from_uci(uci)
            )
        check_lines = build_move_commentary_lines(check_game, [None] * 7)

        self.assertIn("material balance", capture_lines[3].lower())
        self.assertIn("check", check_lines[6].lower())

    def test_game_introduction_uses_only_recorded_game_details(self) -> None:
        introduction = build_game_introduction(sample_game())
        self.assertIn("Morphy's Opera Game, from 1858", introduction)
        self.assertIn("Paul Morphy, playing White", introduction)
        self.assertIn("Duke Karl and Count Isouard with Black", introduction)
        self.assertIn("Philidor Defense", introduction)

    def test_game_introduction_audio_is_synthesized(self) -> None:
        pcm_audio = bytes(AUDIO_CHUNK_BYTES)
        with patch(
            "chesscast.spoken_analysis._synthesize_pcm",
            return_value=pcm_audio,
        ) as synthesize:
            result = create_game_introduction_audio(sample_game())
        self.assertEqual(result, pcm_audio)
        self.assertIn("Let's see how it unfolds.", synthesize.call_args.args[0])

    def test_move_audio_returns_one_clip_per_move(self) -> None:
        game = chess.pgn.Game()
        board = game.board()
        node = game
        for uci in ("e2e4", "e7e5"):
            move = chess.Move.from_uci(uci)
            node = node.add_main_variation(move)
            board.push(move)

        clips = create_move_commentary_audio(game, ["BOOK", "BOOK"])
        self.assertEqual(len(clips), 2)
        self.assertTrue(all(audio_duration_seconds(clip) > 0.2 for clip in clips))

    def test_recorded_preview_can_speak_local_game_review(self) -> None:
        pcm_audio = bytes(AUDIO_CHUNK_BYTES)
        with patch(
            "chesscast.spoken_analysis._synthesize_pcm",
            return_value=pcm_audio,
        ) as synthesize:
            result = create_local_spoken_review(sample_game(), ["BOOK"] * 6)
        self.assertEqual(result, pcm_audio)
        self.assertIn("Philidor Defense", synthesize.call_args.args[0])

    def test_piper_neural_voice_synthesizes_at_natural_recap_length(self) -> None:
        review = build_local_game_review(sample_game(), ["BOOK"] * 6)
        pcm = _synthesize_pcm(review)
        duration = audio_duration_seconds(pcm)
        self.assertGreater(duration, 5)
        self.assertLess(duration, 35)

    def test_browser_review_uses_local_speech_to_stream_pcm(self) -> None:
        pcm_audio = bytes(AUDIO_CHUNK_BYTES * 3)
        with (
            patch(
                "chesscast.spoken_analysis._chatgpt_review",
                return_value="A lively historical game.",
            ) as browser_review,
            patch(
                "chesscast.spoken_analysis._synthesize_pcm",
                return_value=pcm_audio,
            ) as synthesize,
        ):
            pcm = create_spoken_review(
                sample_game(), ["BLUNDER"], [(None, None)]
            )
        self.assertEqual(pcm, pcm_audio)
        self.assertIn("BLUNDER", browser_review.call_args.args[0])
        synthesize.assert_called_once_with("A lively historical game.")
        self.assertEqual(audio_duration_seconds(pcm), 0.3)

    def test_live_output_mixes_voice_input_and_queues_pcm(self) -> None:
        output = LiveOutput(
            "rtmp://localhost/live/key", "Test", "music.wav", 0.22,
            layout="landscape",
        )
        self.addCleanup(output.stop)
        pcm = bytes(AUDIO_CHUNK_BYTES + 2)
        duration = output.enqueue_voice(pcm)
        self.assertAlmostEqual(duration, len(pcm) / (44_100 * 2 * 2))
        self.assertEqual(output.audio_queue.qsize(), 2)
        command = output._command()
        self.assertIn(str(output.video_fifo), command)
        self.assertIn("-filter_complex", command)
        audio_filter = command[command.index("-filter_complex") + 1]
        self.assertIn("sidechaincompress", audio_filter)
        self.assertIn("highpass=f=100,lowpass=f=9000", audio_filter)
        self.assertIn("amix=inputs=2", audio_filter)

    def test_voice_enqueue_applies_backpressure_instead_of_failing(self) -> None:
        output = LiveOutput(
            "rtmp://localhost/live/key", "Test", "music.wav", 0.22,
            layout="landscape",
        )
        self.addCleanup(output.stop)
        output.audio_queue = queue.Queue(maxsize=1)
        pcm = bytes(AUDIO_CHUNK_BYTES * 2)

        writer = threading.Thread(target=output.enqueue_voice, args=(pcm,))
        writer.start()
        writer.join(timeout=0.05)

        self.assertTrue(writer.is_alive())
        output.audio_queue.get_nowait()
        writer.join(timeout=1)
        self.assertFalse(writer.is_alive())

    def test_live_output_can_record_a_local_mp4_without_rtmp(self) -> None:
        output_path = Path("/tmp/chesscast-test-preview.mp4")
        output = LiveOutput(
            "", "Test", "music.wav", 0.22, layout="landscape",
            recording_path=output_path,
        )
        self.addCleanup(output.stop)
        command = output._command()
        self.assertEqual(command[-3:], ["-f", "mp4", str(output_path)])

    def test_video_fifo_open_fails_fast_if_encoder_exits(self) -> None:
        output = LiveOutput(
            "rtmp://localhost/live/key", "Test", "music.wav", 0.22,
            layout="landscape",
        )
        self.addCleanup(output.stop)

        class ExitedProcess:
            returncode = 1

            @staticmethod
            def poll() -> int:
                return 1

        with self.assertRaises(BrokenPipeError):
            output._open_video_fifo(ExitedProcess())


if __name__ == "__main__":
    unittest.main()
