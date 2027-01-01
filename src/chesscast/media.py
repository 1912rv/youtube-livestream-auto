from __future__ import annotations

import errno
import io
import logging
import math
import os
import queue
import re
import select
import struct
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

import cairosvg
import chess
import chess.svg
from PIL import Image, ImageDraw, ImageFont, ImageOps

logger = logging.getLogger(__name__)
STREAM_LAYOUT = os.getenv("STREAM_LAYOUT", "vertical").lower()
if STREAM_LAYOUT not in {"vertical", "landscape"}:
    raise ValueError("STREAM_LAYOUT must be 'vertical' or 'landscape'")
LANDSCAPE_WIDTH, LANDSCAPE_HEIGHT, LANDSCAPE_BOARD_SIZE = 1280, 720, 380
VERTICAL_WIDTH, VERTICAL_HEIGHT, VERTICAL_BOARD_SIZE = 720, 1280, 600
FPS = 24
AUDIO_RATE, AUDIO_CHANNELS = 44_100, 2
AUDIO_CHUNK_SECONDS = 0.1
AUDIO_CHUNK_BYTES = int(AUDIO_RATE * AUDIO_CHANNELS * 2 * AUDIO_CHUNK_SECONDS)
SILENCE_CHUNK = bytes(AUDIO_CHUNK_BYTES)
WIDTH, HEIGHT, BOARD_SIZE = (
    (VERTICAL_WIDTH, VERTICAL_HEIGHT, VERTICAL_BOARD_SIZE)
    if STREAM_LAYOUT == "vertical"
    else (LANDSCAPE_WIDTH, LANDSCAPE_HEIGHT, LANDSCAPE_BOARD_SIZE)
)
BACKGROUND = Path(os.getenv("CHESSCAST_BACKGROUND", "/app/assets/chess_live_thumbnail.png"))
PLAYER_DIR = Path(os.getenv("CHESSCAST_PLAYER_DIR", "/app/assets/players"))
FLAG_DIR = Path(os.getenv("CHESSCAST_FLAG_DIR", "/output/player-flags"))
FONT_DIR = "/usr/share/fonts/truetype/dejavu"
MOVE_LABEL_COLORS = {
    "BRILLIANT": "#13b8a6",
    "GREAT MOVE": "#5796c6",
    "BEST MOVE": "#a4c84c",
    "EXCELLENT": "#8fba49",
    "GOOD": "#95a88e",
    "BOOK": "#b29470",
    "INACCURACY": "#f5bf43",
    "MISTAKE": "#e99233",
    "MISS": "#ed7165",
    "BLUNDER": "#d64242",
}
MOVE_BADGES = {
    "BRILLIANT": "BR",
    "GREAT MOVE": "GR",
    "BEST MOVE": "star",
    "EXCELLENT": "EX",
    "GOOD": "GD",
    "BOOK": "BK",
    "INACCURACY": "IN",
    "MISTAKE": "MI",
    "MISS": "MS",
    "BLUNDER": "BL",
}


@dataclass(frozen=True)
class GameRecap:
    result: str
    key_move: str
    key_quality: str | None
    analysis_summary: str
    will_continue: bool = True


def _draw_move_badge(draw: ImageDraw.ImageDraw, center: tuple[int, int],
                     quality: str) -> None:
    badge = MOVE_BADGES[quality]
    color = MOVE_LABEL_COLORS[quality]
    draw.ellipse((center[0] - 11, center[1] - 11,
                  center[0] + 11, center[1] + 11), fill=color)
    ink = "#f8f8f4"
    if badge == "star":
        points = []
        for index in range(10):
            angle = -math.pi / 2 + index * math.pi / 5
            radius = 8 if index % 2 == 0 else 3.5
            points.append((center[0] + math.cos(angle) * radius,
                           center[1] + math.sin(angle) * radius))
        draw.polygon(points, fill=ink)
    elif badge == "thumb":
        x, y = center
        draw.polygon([(x - 5, y - 1), (x - 2, y - 3), (x + 1, y - 8),
                      (x + 4, y - 7), (x + 3, y - 2), (x + 7, y - 2),
                      (x + 8, y), (x + 6, y + 7), (x - 5, y + 7)], fill=ink)
        draw.rectangle((x - 8, y - 1, x - 6, y + 7), fill=ink)
    elif badge == "check":
        x, y = center
        draw.line((x - 7, y, x - 2, y + 5, x + 7, y - 6), fill=ink, width=3)
    elif badge == "book":
        x, y = center
        draw.polygon([(x - 8, y - 6), (x - 2, y - 5), (x, y - 3),
                      (x, y + 7), (x - 3, y + 5), (x - 8, y + 5)], fill=ink)
        draw.polygon([(x + 8, y - 6), (x + 2, y - 5), (x, y - 3),
                      (x, y + 7), (x + 3, y + 5), (x + 8, y + 5)], fill=ink)
    elif badge == "cross":
        x, y = center
        draw.line((x - 5, y - 5, x + 5, y + 5), fill=ink, width=3)
        draw.line((x + 5, y - 5, x - 5, y + 5), fill=ink, width=3)
    else:
        badge_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 11)
        draw.text(center, badge, font=badge_font, fill=ink, anchor="mm")


def _evaluation_text(evaluation: tuple[int | None, int | None] | None) -> str:
    if evaluation is None:
        return "EVAL UNAVAILABLE"
    centipawns, mate = evaluation
    if mate is not None:
        if mate == 0:
            return "DRAW"
        side = "WHITE" if mate > 0 else "BLACK"
        return f"{side} M{abs(mate)}"
    if centipawns is None:
        return "EVAL UNAVAILABLE"
    if centipawns == 0:
        return "EVEN 0.00"
    side = "WHITE" if centipawns > 0 else "BLACK"
    return f"{side} +{abs(centipawns) / 100:.2f}"


def _evaluation_share(evaluation: tuple[int | None, int | None] | None) -> float:
    if evaluation is None:
        return 0.5
    centipawns, mate = evaluation
    if mate is not None:
        return 0.97 if mate > 0 else 0.03
    if centipawns is None:
        return 0.5
    return 0.5 + 0.47 * math.tanh(centipawns / 300)


def _recent_moves(board: chess.Board, count: int = 8) -> list[str]:
    root = board.root()
    san_moves: list[tuple[int, bool, str]] = []
    for move in board.move_stack:
        move_number = root.fullmove_number
        san_moves.append((move_number, root.turn == chess.WHITE, root.san(move)))
        root.push(move)
    rows: list[str] = []
    for move_number, is_white, san in san_moves[-count:]:
        if is_white:
            rows.append(f"{move_number}. {san}")
        elif rows and rows[-1].startswith(f"{move_number}. "):
            rows[-1] += f" {san}"
        else:
            rows.append(f"{move_number}... {san}")
    return rows


def _game_phase(board: chess.Board) -> str:
    if board.fullmove_number <= 10:
        return "OPENING"
    pieces = list(board.piece_map().values())
    if len(pieces) <= 12 or (
        not any(piece.piece_type == chess.QUEEN for piece in pieces)
        and len(pieces) <= 14
    ):
        return "ENDGAME"
    return "MIDDLEGAME"


def _move_quality_label(quality: str | None) -> str:
    if quality is None:
        return "PGN REPLAY"
    if quality == "BOOK":
        return "BOOK MOVE: FIRST 3 FULL MOVES"
    return f"ENGINE EST: {quality.title()}"


def _draw_country_flag(
    image: Image.Image,
    country_code: str | None,
    xy: tuple[int, int],
    size: tuple[int, int],
) -> None:
    if country_code is None or not re.fullmatch(r"[a-z]{2}", country_code):
        return
    try:
        flag = Image.open(FLAG_DIR / f"{country_code}.png").convert("RGB")
    except OSError:
        return
    flag = ImageOps.contain(flag, size)
    left = xy[0] + (size[0] - flag.width) // 2
    top = xy[1] + (size[1] - flag.height) // 2
    image.paste(flag, (left, top))
    ImageDraw.Draw(image).rectangle(
        (left, top, left + flag.width - 1, top + flag.height - 1),
        outline="#82919c",
        width=1,
    )


def _move_history_lines(board: chess.Board, moves_per_line: int = 2) -> list[str]:
    recent = _recent_moves(board, count=8)
    return [
        "   ".join(recent[index:index + moves_per_line])
        for index in range(0, len(recent), moves_per_line)
    ]


def _draw_evaluation_bar(
    draw: ImageDraw.ImageDraw,
    bounds: tuple[int, int, int, int],
    evaluation: tuple[int | None, int | None] | None,
) -> None:
    left, top, right, bottom = bounds
    draw.rounded_rectangle(bounds, radius=4, fill="#293437")
    white_height = int((bottom - top) * _evaluation_share(evaluation))
    draw.rounded_rectangle(
        (left, bottom - white_height, right, bottom),
        radius=4,
        fill="#f3f1e9",
    )


def _draw_status_banner(
    draw: ImageDraw.ImageDraw,
    bounds: tuple[int, int, int, int],
    text: str | None,
) -> None:
    if not text:
        return
    left, top, right, bottom = bounds
    font_size = 20
    font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", font_size)
    while draw.textlength(text, font=font) > right - left - 24 and font_size > 11:
        font_size -= 1
        font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", font_size)
    draw.rounded_rectangle(bounds, radius=10, fill="#192528", outline="#d4f35b", width=2)
    draw.text(((left + right) // 2, (top + bottom) // 2), text[:76],
              font=font, fill="#f5f3ed", anchor="mm")


def _fit_font(
    draw: ImageDraw.ImageDraw,
    text: str,
    width: int,
    size: int,
    bold: bool = True,
    minimum: int = 10,
) -> ImageFont.FreeTypeFont:
    font_path = f"{FONT_DIR}/DejaVuSans-Bold.ttf" if bold else f"{FONT_DIR}/DejaVuSans.ttf"
    font = ImageFont.truetype(font_path, size)
    while draw.textlength(text, font=font) > width and size > minimum:
        size -= 1
        font = ImageFont.truetype(font_path, size)
    return font


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont,
    width: int,
) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        candidate = f"{current} {word}".strip()
        if current and draw.textlength(candidate, font=font) > width:
            lines.append(current)
            current = word
        else:
            current = candidate
    if current:
        lines.append(current)
    return lines


def _recap_scene(
    title: str,
    white: str,
    black: str,
    board: chess.Board,
    last_move: chess.Move | None,
    subtitle: str,
    next_info: tuple[str, str, str] | None,
    recap: GameRecap,
    layout: str,
) -> Image.Image:
    if layout == "landscape":
        width, height, board_size = LANDSCAPE_WIDTH, LANDSCAPE_HEIGHT, 390
        image = Image.new("RGB", (width, height), "#101719")
        draw = ImageDraw.Draw(image)
        draw.rectangle((30, 25, width - 30, height - 25),
                       outline="#344347", width=2)
        draw.text((64, 45), "GAME RECAP", font=ImageFont.truetype(
            f"{FONT_DIR}/DejaVuSans-Bold.ttf", 16), fill="#d4f35b")
        title_font = _fit_font(draw, title.upper(), 700, 28)
        draw.text((64, 70), title.upper(), font=title_font, fill="#f5f3ed")
        draw.text((64, 112), f"{white}  vs  {black}", font=_fit_font(
            draw, f"{white}  vs  {black}", 700, 18, bold=False),
            fill="#aab7ba")
        board_png = cairosvg.svg2png(
            bytestring=chess.svg.board(
                board, size=board_size, lastmove=last_move, coordinates=True
            ).encode(),
            output_width=board_size,
            output_height=board_size,
        )
        image.paste(Image.open(io.BytesIO(board_png)).convert("RGB"), (64, 175))

        draw.rounded_rectangle((500, 140, 1215, 625), radius=16, fill="#1c292c")
        label_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 15)
        body_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 16)
        draw.text((540, 165), "FINAL RESULT", font=label_font, fill="#d4f35b")
        draw.text((540, 190), recap.result, font=ImageFont.truetype(
            f"{FONT_DIR}/DejaVuSans-Bold.ttf", 40), fill="#f5f3ed")
        draw.text((540, 250), "KEY MOMENT  |  ENGINE ESTIMATE",
                  font=label_font, fill="#d4f35b")
        key_text = recap.key_move
        if recap.key_quality:
            key_text += f"  ·  {recap.key_quality.title()}"
        draw.text((540, 275), key_text, font=_fit_font(
            draw, key_text, 640, 24), fill="#f5f3ed")
        draw.text((540, 330), "GAME ANALYSIS", font=label_font, fill="#d4f35b")
        summary_lines = _wrap_text(draw, recap.analysis_summary, body_font, 640)
        for index, line in enumerate(summary_lines[:2]):
            draw.text((540, 355 + index * 24), line, font=body_font,
                      fill="#c4cece")
        draw.line((540, 420, 1175, 420), fill="#344347", width=2)
        draw.text((540, 445), "UP NEXT", font=label_font, fill="#d4f35b")
        if next_info:
            next_title, next_white, next_black = next_info
            matchup = f"{next_white}  vs  {next_black}"
            draw.text((540, 472), next_title, font=_fit_font(
                draw, next_title, 640, 27), fill="#f5f3ed")
            draw.text((540, 515), matchup, font=_fit_font(
                draw, matchup, 640, 20, bold=False), fill="#aab7ba")
            next_label = (
                "NEXT GAME STARTING SHORTLY"
                if recap.will_continue else "UPCOMING MATCHUP PREVIEW"
            )
            draw.text((540, 560), next_label,
                      font=ImageFont.truetype(
                          f"{FONT_DIR}/DejaVuSans-Bold.ttf", 13),
                      fill="#d4f35b")
        else:
            message = (
                "Preparing next matchup..."
                if recap.will_continue else "Stream session complete"
            )
            draw.text((540, 480), message,
                      font=body_font, fill="#f5f3ed")
        draw.text((64, 598), subtitle.upper()[:48],
                  font=ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 13),
                  fill="#82919c")
        return image

    width, height, board_size = VERTICAL_WIDTH, VERTICAL_HEIGHT, 500
    image = Image.new("RGB", (width, height), "#101719")
    draw = ImageDraw.Draw(image)
    draw.rectangle((24, 25, width - 24, height - 24),
                   outline="#344347", width=2)
    label_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 15)
    body_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 16)
    draw.text((width // 2, 42), "GAME RECAP", font=label_font,
              fill="#d4f35b", anchor="mt")
    title_font = _fit_font(draw, title.upper(), width - 80, 28)
    draw.text((width // 2, 70), title.upper(), font=title_font,
              fill="#f5f3ed", anchor="mt")
    matchup_now = f"{white}  vs  {black}"
    draw.text((width // 2, 108), matchup_now, font=_fit_font(
        draw, matchup_now, width - 90, 17, bold=False),
        fill="#aab7ba", anchor="mt")
    draw.text((width // 2, 139), f"FINAL RESULT  {recap.result}",
              font=ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 21),
              fill="#f5f3ed", anchor="mt")
    board_png = cairosvg.svg2png(
        bytestring=chess.svg.board(
            board, size=board_size, lastmove=last_move, coordinates=True
        ).encode(),
        output_width=board_size,
        output_height=board_size,
    )
    image.paste(Image.open(io.BytesIO(board_png)).convert("RGB"),
                ((width - board_size) // 2, 180))
    draw = ImageDraw.Draw(image)
    draw.text((55, 705), "KEY MOMENT  |  ENGINE ESTIMATE",
              font=label_font, fill="#d4f35b")
    key_text = recap.key_move
    if recap.key_quality:
        key_text += f"  ·  {recap.key_quality.title()}"
    draw.text((55, 730), key_text, font=_fit_font(
        draw, key_text, width - 110, 22), fill="#f5f3ed")
    draw.text((55, 770), "GAME ANALYSIS", font=label_font, fill="#d4f35b")
    summary_lines = _wrap_text(draw, recap.analysis_summary, body_font, width - 110)
    for index, line in enumerate(summary_lines[:3]):
        draw.text((55, 795 + index * 20), line, font=body_font, fill="#c4cece")

    draw.rounded_rectangle((45, 890, width - 45, 1165), radius=16, fill="#1c292c")
    draw.text((width // 2, 916), "UP NEXT", font=label_font,
              fill="#d4f35b", anchor="mt")
    if next_info:
        next_title, next_white, next_black = next_info
        draw.text((width // 2, 947), next_title.upper()[:32],
                  font=_fit_font(draw, next_title.upper(), width - 110, 24),
                  fill="#f5f3ed", anchor="mt")
        matchup = f"{next_white}  vs  {next_black}"
        draw.text((width // 2, 986), matchup, font=_fit_font(
            draw, matchup, width - 110, 17, bold=False),
            fill="#aab7ba", anchor="mt")
        next_label = (
            "NEXT GAME STARTING SHORTLY"
            if recap.will_continue else "UPCOMING MATCHUP PREVIEW"
        )
        draw.text((width // 2, 1030), next_label,
                  font=label_font, fill="#d4f35b", anchor="mt")
    else:
        message = (
            "Preparing next matchup..."
            if recap.will_continue else "Stream session complete"
        )
        draw.text((width // 2, 958), message,
                  font=body_font, fill="#f5f3ed", anchor="mt")
    draw.text((width // 2, 1200), "HISTORICAL PGN  |  ENGINE ESTIMATES",
              font=ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 13),
              fill="#82919c", anchor="mt")
    return image


def _landscape_scene(
    title: str,
    white: str,
    black: str,
    board: chess.Board,
    last_move: chess.Move | None,
    subtitle: str = "",
    next_info: tuple[str, str, str] | None = None,
    quality: str | None = None,
    evaluation: tuple[int | None, int | None] | None = None,
    opening: str = "",
    status: str | None = None,
    white_country_code: str | None = None,
    black_country_code: str | None = None,
    clock_text: str | None = None,
) -> Image.Image:
    try:
        image = Image.open(BACKGROUND).convert("RGB")
    except OSError:
        image = Image.new("RGB", (LANDSCAPE_WIDTH, LANDSCAPE_HEIGHT), "#111820")
    draw = ImageDraw.Draw(image)
    draw.rectangle((50, 45, 1230, 670), fill="#111a1d")
    for x in range(64, 1230, 64):
        draw.line((x, 45, x, 670), fill="#192528", width=1)
    for y in range(64, 670, 64):
        draw.line((50, y, 1230, y), fill="#192528", width=1)

    svg = chess.svg.board(board, size=LANDSCAPE_BOARD_SIZE, lastmove=last_move,
                          coordinates=True)
    board_png = cairosvg.svg2png(
        bytestring=svg.encode(), output_width=LANDSCAPE_BOARD_SIZE,
        output_height=LANDSCAPE_BOARD_SIZE,
    )
    image.paste(Image.open(io.BytesIO(board_png)).convert("RGB"), (450, 155))
    _draw_evaluation_bar(draw, (431, 155, 441, 535), evaluation)
    if quality and last_move:
        cell = (LANDSCAPE_BOARD_SIZE - 28) / 8
        left = 450 + 14 + chess.square_file(last_move.to_square) * cell
        top = 155 + 14 + (7 - chess.square_rank(last_move.to_square)) * cell
        center = (int(left + cell - 9), int(top + 10))
        _draw_move_badge(draw, center, quality)

    tag = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 18)
    heading = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 27)
    body = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 21)
    small = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 16)

    draw.text((640, 15), title.upper()[:28], font=heading,
              fill="#f5f3ed", anchor="mt")
    draw.text((640, 48), subtitle.upper()[:34], font=small,
              fill="#d4f35b", anchor="mt")
    now_playing = f"NOW PLAYING: {white}  vs  {black}"
    draw.text((640, 66), now_playing, font=_fit_font(
        draw, now_playing, 760, 12, bold=True, minimum=9),
        fill="#aab7ba", anchor="mt")

    def portrait(name: str, xy: tuple[int, int], size: int) -> None:
        person = name.split("/", 1)[0].strip()
        slug = re.sub(r"[^a-z0-9]+", "-", person.lower()).strip("-")
        portrait_path = PLAYER_DIR / f"{slug}.jpg"
        initials = "".join(part[0] for part in person.split()[:2]).upper() or "?"
        try:
            photo = ImageOps.fit(Image.open(portrait_path).convert("RGB"), (size, size))
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
            image.paste(photo, xy, mask)
        except OSError:
            draw.ellipse((*xy, xy[0] + size, xy[1] + size), fill="#d4f35b")
            draw.text((xy[0] + size // 2, xy[1] + size // 2), initials,
                      font=tag, fill="#111a1d", anchor="mm")

    # This compact center column remains visible in YouTube's 9:16 auto-crop.
    portrait(black, (457, 82), 52)
    draw.text((523, 81), "BLACK", font=small, fill="#d4f35b")
    draw.text((523, 103), black[:31].upper(), font=tag, fill="#f5f3ed")
    portrait(white, (457, 562), 52)
    draw.text((523, 563), "WHITE", font=small, fill="#d4f35b")
    draw.text((523, 585), white[:31].upper(), font=tag, fill="#f5f3ed")

    # Full player cards are visible in landscape; the center column stays uncluttered.
    draw.rounded_rectangle((64, 125, 420, 590), radius=12, fill="#1c292c")
    draw.rounded_rectangle((860, 125, 1216, 590), radius=12, fill="#1c292c")
    portrait(white, (172, 174), 140)
    portrait(black, (968, 174), 140)
    draw.text((242, 345), "WHITE", font=small, fill="#d4f35b", anchor="mt")
    draw.text((242, 376), white[:24].upper(), font=tag, fill="#f5f3ed", anchor="mt")
    _draw_country_flag(image, white_country_code, (82, 356), (44, 29))
    draw.text((1038, 345), "BLACK", font=small, fill="#d4f35b", anchor="mt")
    black_names = [name.strip() for name in black.split("/")]
    for index, name in enumerate(black_names[:2]):
        draw.text((1038, 376 + index * 34), name[:24].upper(), font=tag,
                  fill="#f5f3ed", anchor="mt")
    _draw_country_flag(image, black_country_code, (1154, 356), (44, 29))
    if len(black_names) > 1:
        draw.text((1038, 451), "PLAYED AS A TEAM", font=small,
                  fill="#aab7ba", anchor="mt")
    history = _recent_moves(board)
    draw.text((242, 478), "RECENT MOVES", font=small, fill="#d4f35b", anchor="mt")
    history_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 12)
    for index, move_text in enumerate(history[-5:]):
        draw.text((242, 493 + index * 12), move_text[:32], font=history_font,
                  fill="#f5f3ed", anchor="mt")
    detail = opening[:32] if opening else "Opening not listed"
    draw.text((242, 558), detail, font=small, fill="#aab7ba", anchor="mt")
    detail_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 12)
    draw.text((242, 578),
              f"{_game_phase(board)}  |  EVAL {_evaluation_text(evaluation)}",
              font=detail_font, fill="#aab7ba", anchor="mt")

    turn = "WHITE TO MOVE" if board.turn == chess.WHITE else "BLACK TO MOVE"
    clock_label = f"  |  {clock_text}" if clock_text else ""
    if next_info:
        next_font_size = 13
        next_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", next_font_size)
        next_title, next_white, next_black = next_info
        matchup = f"{next_white.upper()} VS {next_black.upper()}"
        while draw.textlength(matchup, font=next_font) > 370 and next_font_size > 10:
            next_font_size -= 1
            next_font = ImageFont.truetype(
                f"{FONT_DIR}/DejaVuSans.ttf", next_font_size
            )
        while draw.textlength(matchup, font=next_font) > 370 and len(matchup) > 8:
            matchup = matchup[:-4] + "..."
        draw.text((640, 617), f"NEXT: {next_title.upper()[:28]}", font=next_font,
                  fill="#d4f35b", anchor="mt")
        draw.text((640, 636), matchup, font=next_font, fill="#f5f3ed", anchor="mt")
        prefix = f"MOVE {board.fullmove_number}  |  {turn}{clock_label}  |  "
        label = _move_quality_label(quality)
        full_line = prefix + label
        line_left = (LANDSCAPE_WIDTH - draw.textlength(full_line, font=small)) / 2
        draw.text((line_left, 661), prefix, font=small, fill="#aab7ba")
        draw.text((line_left + draw.textlength(prefix, font=small), 661), label,
                  font=small, fill=MOVE_LABEL_COLORS.get(quality, "#aab7ba"))
    else:
        prefix = f"MOVE {board.fullmove_number}  |  {turn}{clock_label}  |  "
        label = _move_quality_label(quality)
        full_line = prefix + label
        line_left = (LANDSCAPE_WIDTH - draw.textlength(full_line, font=small)) / 2
        draw.text((line_left, 644), prefix, font=small, fill="#aab7ba")
        draw.text((line_left + draw.textlength(prefix, font=small), 644), label,
                  font=small, fill=MOVE_LABEL_COLORS.get(quality, "#aab7ba"))
    _draw_status_banner(draw, (470, 315, 810, 375), status)
    return image


def _vertical_scene(
    title: str,
    white: str,
    black: str,
    board: chess.Board,
    last_move: chess.Move | None,
    subtitle: str = "",
    next_info: tuple[str, str, str] | None = None,
    quality: str | None = None,
    evaluation: tuple[int | None, int | None] | None = None,
    opening: str = "",
    status: str | None = None,
    white_country_code: str | None = None,
    black_country_code: str | None = None,
    clock_text: str | None = None,
) -> Image.Image:
    image = Image.new("RGB", (VERTICAL_WIDTH, VERTICAL_HEIGHT), "#111820")
    draw = ImageDraw.Draw(image)
    draw.rectangle((24, 25, VERTICAL_WIDTH - 24, VERTICAL_HEIGHT - 24),
                   outline="#344347", width=2)
    for y in range(110, VERTICAL_HEIGHT - 40, 64):
        draw.line((26, y, VERTICAL_WIDTH - 26, y), fill="#1a282b", width=1)

    title_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 29)
    player_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 23)
    label_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans-Bold.ttf", 16)
    body_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 17)
    small_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 14)

    draw.text((WIDTH // 2, 42), title.upper()[:32], font=title_font,
              fill="#f5f3ed", anchor="mt")
    draw.text((WIDTH // 2, 82), subtitle.upper()[:38], font=small_font,
              fill="#d4f35b", anchor="mt")
    now_playing = f"NOW PLAYING: {white}  vs  {black}"
    draw.text((WIDTH // 2, 101), now_playing, font=_fit_font(
        draw, now_playing, VERTICAL_WIDTH - 90, 13, bold=True, minimum=9),
        fill="#aab7ba", anchor="mt")

    def portrait(name: str, xy: tuple[int, int], size: int) -> None:
        person = name.split("/", 1)[0].strip()
        slug = re.sub(r"[^a-z0-9]+", "-", person.lower()).strip("-")
        initials = "".join(part[0] for part in person.split()[:2]).upper() or "?"
        try:
            photo = ImageOps.fit(
                Image.open(PLAYER_DIR / f"{slug}.jpg").convert("RGB"),
                (size, size),
            )
            mask = Image.new("L", (size, size), 0)
            ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
            image.paste(photo, xy, mask)
        except OSError:
            draw.ellipse((*xy, xy[0] + size, xy[1] + size), fill="#d4f35b")
            draw.text((xy[0] + size // 2, xy[1] + size // 2), initials,
                      font=label_font, fill="#111a1d", anchor="mm")

    def player_row(
        name: str, color_name: str, top: int, country_code: str | None
    ) -> None:
        draw.rounded_rectangle((45, top, VERTICAL_WIDTH - 45, top + 100), radius=12,
                               fill="#1c292c")
        portrait(name, (64, top + 12), 76)
        draw.text((158, top + 14), color_name, font=small_font,
                  fill="#d4f35b")
        fitted_player_font = _fit_font(
            draw, name.upper(), VERTICAL_WIDTH - 285, player_font.size,
            minimum=14,
        )
        draw.text((158, top + 42), name.upper(), font=fitted_player_font,
                  fill="#f5f3ed")
        _draw_country_flag(
            image, country_code, (VERTICAL_WIDTH - 105, top + 35), (44, 29)
        )

    player_row(black, "BLACK", 120, black_country_code)
    board_x = (VERTICAL_WIDTH - VERTICAL_BOARD_SIZE) // 2
    board_y = 242
    svg = chess.svg.board(board, size=VERTICAL_BOARD_SIZE, lastmove=last_move,
                          coordinates=True)
    board_png = cairosvg.svg2png(bytestring=svg.encode(),
                                 output_width=VERTICAL_BOARD_SIZE,
                                 output_height=VERTICAL_BOARD_SIZE)
    image.paste(Image.open(io.BytesIO(board_png)).convert("RGB"),
                (board_x, board_y))
    draw = ImageDraw.Draw(image)
    _draw_evaluation_bar(draw, (45, board_y, 54, board_y + VERTICAL_BOARD_SIZE),
                         evaluation)

    if quality and last_move:
        cell = (VERTICAL_BOARD_SIZE - 28) / 8
        left = board_x + 14 + chess.square_file(last_move.to_square) * cell
        top = board_y + 14 + (7 - chess.square_rank(last_move.to_square)) * cell
        _draw_move_badge(draw, (int(left + cell - 10), int(top + 10)), quality)

    turn = "WHITE TO MOVE" if board.turn == chess.WHITE else "BLACK TO MOVE"
    clock_label = f"  |  {clock_text}" if clock_text else ""
    prefix = f"MOVE {board.fullmove_number}  |  {turn}{clock_label}  |  "
    label = _move_quality_label(quality)
    full_line = prefix + label
    font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 16)
    start_x = (VERTICAL_WIDTH - draw.textlength(full_line, font=font)) / 2
    draw.text((start_x, 855), prefix, font=font, fill="#aab7ba")
    draw.text((start_x + draw.textlength(prefix, font=font), 855), label,
              font=font, fill=MOVE_LABEL_COLORS.get(quality, "#aab7ba"))

    context = (
        f"{opening[:24] if opening else 'Opening not listed'}"
        f"  |  {_game_phase(board)}"
    )
    draw.text((VERTICAL_WIDTH // 2, 878), context, font=small_font,
              fill="#aab7ba", anchor="mt")
    draw.text((VERTICAL_WIDTH // 2, 901), f"EVAL {_evaluation_text(evaluation)}",
              font=small_font, fill="#aab7ba", anchor="mt")
    history_lines = _move_history_lines(board)
    for index, history in enumerate(history_lines[-3:]):
        history_font = ImageFont.truetype(f"{FONT_DIR}/DejaVuSans.ttf", 12)
        while draw.textlength(history, font=history_font) > VERTICAL_WIDTH - 100:
            history_font = ImageFont.truetype(
                f"{FONT_DIR}/DejaVuSans.ttf", max(9, history_font.size - 1)
            )
            if history_font.size == 9:
                break
        draw.text((VERTICAL_WIDTH // 2, 915 + index * 17), history,
                  font=history_font, fill="#f5f3ed", anchor="mt")

    player_row(white, "WHITE", 970, white_country_code)
    if next_info:
        next_title, next_white, next_black = next_info
        draw.rounded_rectangle((45, 1080, VERTICAL_WIDTH - 45, 1180), radius=12,
                               fill="#1c292c")
        draw.text((VERTICAL_WIDTH // 2, 1087), "COMING NEXT", font=label_font,
                  fill="#d4f35b", anchor="mt")
        draw.text((VERTICAL_WIDTH // 2, 1110), next_title.upper()[:30], font=player_font,
                  fill="#f5f3ed", anchor="mt")
        matchup = f"{next_white.upper()} VS {next_black.upper()}"
        matchup_font = body_font
        while draw.textlength(matchup, font=matchup_font) > VERTICAL_WIDTH - 100:
            matchup_font = ImageFont.truetype(
                f"{FONT_DIR}/DejaVuSans.ttf", max(12, matchup_font.size - 1)
            )
            if matchup_font.size == 12:
                break
        draw.text((VERTICAL_WIDTH // 2, 1146), matchup, font=matchup_font,
                  fill="#aab7ba", anchor="mt")

    draw.text((VERTICAL_WIDTH // 2, 1202), "HISTORICAL PGN  |  INSTRUMENTAL AUDIO",
              font=small_font, fill="#82919c", anchor="mt")
    _draw_status_banner(draw, (95, 490, 625, 550), status)
    return image


def _scene(
    title: str,
    white: str,
    black: str,
    board: chess.Board,
    last_move: chess.Move | None,
    subtitle: str = "",
    next_info: tuple[str, str, str] | None = None,
    quality: str | None = None,
    layout: str | None = None,
    evaluation: tuple[int | None, int | None] | None = None,
    opening: str = "",
    status: str | None = None,
    recap: GameRecap | None = None,
    white_country_code: str | None = None,
    black_country_code: str | None = None,
    clock_text: str | None = None,
) -> Image.Image:
    selected_layout = layout or STREAM_LAYOUT
    if selected_layout not in {"vertical", "landscape"}:
        raise ValueError("layout must be 'vertical' or 'landscape'")
    if recap is not None:
        return _recap_scene(
            title, white, black, board, last_move, subtitle, next_info,
            recap, selected_layout,
        )
    renderer = _vertical_scene if selected_layout == "vertical" else _landscape_scene
    return renderer(title, white, black, board, last_move, subtitle, next_info,
                    quality, evaluation, opening, status, white_country_code,
                    black_country_code, clock_text)


def create_thumbnail(
    path: Path,
    title: str,
    white: str,
    black: str,
    board: chess.Board,
    subtitle: str = "",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    _landscape_scene(title, white, black, board, None, subtitle).save(
        path, format="PNG", optimize=True
    )
    return path


class LiveOutput:
    def __init__(self, rtmp_url: str, title: str, music_file: str, music_volume: float,
                 subtitle: str = "", layout: str | None = None,
                 opening: str = "", recording_path: Path | None = None):
        if not rtmp_url and recording_path is None:
            raise ValueError("An RTMP URL or local recording path is required")
        self.layout = layout or STREAM_LAYOUT
        if self.layout not in {"vertical", "landscape"}:
            raise ValueError("layout must be 'vertical' or 'landscape'")
        self.width, self.height = (
            (VERTICAL_WIDTH, VERTICAL_HEIGHT) if self.layout == "vertical"
            else (LANDSCAPE_WIDTH, LANDSCAPE_HEIGHT)
        )
        self.rtmp_url = rtmp_url
        self.recording_path = recording_path
        if recording_path is not None:
            if recording_path.exists():
                raise FileExistsError(f"Preview recording already exists: {recording_path}")
            recording_path.parent.mkdir(parents=True, exist_ok=True)
        self.title = title
        self.subtitle = subtitle
        self.opening = opening
        self.music_file = music_file
        self.music_volume = music_volume
        self.voice_volume = float(os.getenv("VOICE_VOLUME", "1.0"))
        if not 0 <= self.voice_volume <= 1:
            raise ValueError("VOICE_VOLUME must be between 0 and 1")
        self.stop_event = threading.Event()
        self.frame_lock = threading.Lock()
        self.board = chess.Board()
        self.white, self.black = "Paul Morphy", "Duke Karl / Count Isouard"
        self.white_country_code: str | None = None
        self.black_country_code: str | None = None
        self.clock_text: str | None = None
        self.last_move: chess.Move | None = None
        self.quality: str | None = None
        self.evaluation: tuple[int | None, int | None] | None = None
        self.next_info: tuple[str, str, str] | None = None
        self.status: str | None = None
        self.recap: GameRecap | None = None
        self.animation_move: chess.Move | None = None
        self.animation_started = 0.0
        self.game_intro_started = 0.0
        self.game_intro_duration = 4.0
        self.health_lock = threading.Lock()
        self.last_progress = 0.0
        self.audio_queue: queue.Queue[bytes] = queue.Queue(maxsize=1200)
        self.temp_dir = tempfile.TemporaryDirectory(prefix="chesscast-")
        self.video_fifo = Path(self.temp_dir.name) / "video.raw"
        os.mkfifo(self.video_fifo)
        self.frame = _scene(self.title, self.white, self.black, self.board, None,
                            self.subtitle, layout=self.layout).tobytes()
        self.process: subprocess.Popen[bytes] | None = None
        self.writer: threading.Thread | None = None

    def start(self) -> None:
        if self.writer and self.writer.is_alive():
            return
        self.stop_event.clear()
        self.game_intro_started = time.monotonic()
        self.writer = threading.Thread(target=self._run_encoder, daemon=True)
        self.writer.start()
        destination = "recording" if self.recording_path else "stream"
        logger.info("Starting supervised %s %dx%d %s", self.layout,
                    self.width, self.height, destination)

    def _command(self) -> list[str]:
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "warning",
            "-thread_queue_size", "8", "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-video_size", f"{self.width}x{self.height}", "-framerate", str(FPS),
            "-i", str(self.video_fifo),
            "-thread_queue_size", "32", "-f", "s16le", "-ar", str(AUDIO_RATE),
            "-ac", str(AUDIO_CHANNELS), "-i", "pipe:0",
            "-thread_queue_size", "8", "-stream_loop", "-1", "-re",
            "-i", self.music_file,
            "-filter_complex",
            f"[1:a]volume={self.voice_volume},asplit=2[voice][voice_sidechain];"
            f"[2:a]volume={self.music_volume},highpass=f=80,lowpass=f=16000,"
            "equalizer=f=500:t=q:w=1:g=-2,"
            "equalizer=f=3000:t=q:w=1:g=1,"
            "acompressor=threshold=0.08:ratio=3:attack=20:release=250,"
            "loudnorm=I=-18:LRA=7:TP=-1.5[music];"
            "[music][voice_sidechain]"
            "sidechaincompress=threshold=0.025:ratio=6:attack=20:release=500[ducked];"
            "[voice][ducked]amix=inputs=2:duration=longest:dropout_transition=0:"
            "normalize=0,alimiter=limit=0.95[aout]",
            "-map", "0:v:0", "-map", "[aout]", "-c:v", "libx264",
            "-preset", "veryfast", "-tune", "zerolatency", "-pix_fmt", "yuv420p",
            "-r", str(FPS), "-g", str(FPS * 2), "-b:v", "2500k",
            "-minrate", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
            "-color_primaries", "bt709", "-color_trc", "bt709",
            "-colorspace", "bt709", "-color_range", "tv",
            "-x264-params", "nal-hrd=cbr:force-cfr=1",
            "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
            "-progress", "pipe:1", "-nostats", "-shortest",
        ]
        if self.recording_path is not None:
            command.extend([
                "-movflags", "+faststart", "-f", "mp4", str(self.recording_path),
            ])
        else:
            command.extend(["-f", "flv", self.rtmp_url])
        return command

    def update(self, board: chess.Board, white: str, black: str,
               last_move: chess.Move | None, title: str | None = None,
               subtitle: str | None = None, quality: str | None = None,
               evaluation: tuple[int | None, int | None] | None = None,
               opening: str | None = None,
               white_country_code: str | None = None,
               black_country_code: str | None = None,
               clock_text: str | None = None) -> None:
        with self.frame_lock:
            self.board, self.white, self.black = board.copy(), white, black
            self.white_country_code = white_country_code
            self.black_country_code = black_country_code
            self.clock_text = clock_text
            self.last_move = last_move
            self.animation_move = last_move
            self.animation_started = time.monotonic()
            if self.status is not None:
                self.status = None
                self.next_info = None
            if self.recap is not None:
                self.recap = None
                self.next_info = None
            if title is not None:
                if title != self.title:
                    self.next_info = None
                    self.status = None
                self.title = title
            if subtitle is not None:
                self.subtitle = subtitle
            if opening is not None:
                self.opening = opening
            self.quality = quality
            self.evaluation = evaluation
            self.frame = _scene(self.title, white, black, self.board, last_move,
                                self.subtitle, self.next_info, self.quality,
                                self.layout, self.evaluation, self.opening,
                                self.status, self.recap, self.white_country_code,
                                self.black_country_code, self.clock_text).tobytes()

    def set_next_game(self, title: str, white: str, black: str) -> None:
        with self.frame_lock:
            self.next_info = (title, white, black)
            self.frame = _scene(self.title, self.white, self.black, self.board,
                                self.last_move, self.subtitle, self.next_info,
                                self.quality, self.layout, self.evaluation,
                                self.opening, self.status, self.recap,
                                white_country_code=self.white_country_code,
                                black_country_code=self.black_country_code,
                                clock_text=self.clock_text).tobytes()

    def set_status(self, status: str | None) -> None:
        with self.frame_lock:
            self.status = status
            self.frame = _scene(
                self.title, self.white, self.black, self.board, self.last_move,
                self.subtitle, self.next_info, self.quality, self.layout,
                self.evaluation, self.opening, self.status, self.recap,
                self.white_country_code, self.black_country_code,
                self.clock_text,
            ).tobytes()

    def play_game_intro(
        self,
        white: str,
        black: str,
        title: str,
    ) -> None:
        with self.frame_lock:
            self.white = white
            self.black = black
            self.title = title
            self.game_intro_started = time.monotonic()

    def show_recap(
        self,
        recap: GameRecap,
        last_move: chess.Move | None,
        quality: str | None,
    ) -> None:
        with self.frame_lock:
            self.recap = recap
            self.status = None
            self.last_move = last_move
            self.quality = quality
            self.frame = _scene(
                self.title, self.white, self.black, self.board, self.last_move,
                self.subtitle, self.next_info, self.quality, self.layout,
                self.evaluation, self.opening, recap=self.recap,
                white_country_code=self.white_country_code,
                black_country_code=self.black_country_code,
                clock_text=self.clock_text,
            ).tobytes()

    def enqueue_voice(self, pcm_audio: bytes) -> float:
        if not pcm_audio:
            return 0.0
        chunks = [
            pcm_audio[index:index + AUDIO_CHUNK_BYTES]
            for index in range(0, len(pcm_audio), AUDIO_CHUNK_BYTES)
        ]
        for chunk in chunks:
            if len(chunk) < AUDIO_CHUNK_BYTES:
                chunk += bytes(AUDIO_CHUNK_BYTES - len(chunk))
            while not self.stop_event.is_set():
                try:
                    self.audio_queue.put(chunk, timeout=0.1)
                    break
                except queue.Full:
                    continue
        return len(pcm_audio) / (AUDIO_RATE * AUDIO_CHANNELS * 2)

    def enqueue_effect(self, effect: str) -> float:
        if effect not in {"move", "check", "checkmate"}:
            return 0.0
        durations = {
            "move": (0.12, ((170.0, 0.5), (340.0, 0.22))),
            "check": (0.28, ((520.0, 0.6), (780.0, 0.5))),
            "checkmate": (0.62, ((330.0, 0.72), (494.0, 0.72), (659.0, 0.68))),
        }
        duration, tones = durations[effect]
        samples = int(AUDIO_RATE * duration)
        pcm = bytearray()
        for index in range(samples):
            time_seconds = index / AUDIO_RATE
            sample = 0.0
            for frequency, amplitude in tones:
                sample += amplitude * math.sin(2 * math.pi * frequency * time_seconds)
            transient = math.exp(-time_seconds * (34 if effect == "move" else 12))
            sample *= max(0.0, 1.0 - time_seconds / duration)
            if effect == "move":
                sample = sample * 0.7 + transient * 0.3 * math.sin(
                    2 * math.pi * 86 * time_seconds
                )
            left = int(max(-32767, min(32767, sample * 9000)))
            right = int(max(-32767, min(32767, sample * 8600)))
            pcm.extend(struct.pack("<hh", left, right))
        chunks = [
            pcm[index:index + AUDIO_CHUNK_BYTES]
            for index in range(0, len(pcm), AUDIO_CHUNK_BYTES)
        ]
        for chunk in chunks:
            if len(chunk) < AUDIO_CHUNK_BYTES:
                chunk += bytes(AUDIO_CHUNK_BYTES - len(chunk))
            self.audio_queue.put_nowait(chunk)
        return duration

    def stop(self) -> None:
        self.stop_event.set()
        if self.writer is not None:
            self.writer.join(timeout=20)
            if self.writer.is_alive():
                logger.error("Encoder supervisor did not stop within 20 seconds")
                return
        self.temp_dir.cleanup()

    def _animated_frame(self, frame: bytes) -> bytes:
        intro_elapsed = time.monotonic() - self.game_intro_started
        if intro_elapsed < self.game_intro_duration:
            image = Image.frombytes("RGB", (self.width, self.height), frame)
            draw = ImageDraw.Draw(image, "RGBA")
            progress = min(1.0, intro_elapsed / self.game_intro_duration)
            ease = 1.0 - (1.0 - progress) ** 3
            title_font = ImageFont.truetype(
                f"{FONT_DIR}/DejaVuSans-Bold.ttf", 52 if self.layout == "landscape" else 42
            )
            subtitle_font = ImageFont.truetype(
                f"{FONT_DIR}/DejaVuSans.ttf", 22 if self.layout == "landscape" else 18
            )
            center_x = self.width // 2
            title_y = int(self.height * 0.43 - (1.0 - ease) * 80)
            subtitle_y = int(self.height * 0.53 + (1.0 - ease) * 50)
            alpha = int(255 * min(1.0, progress * 3))
            draw.rounded_rectangle(
                (center_x - 360, title_y - 36, center_x + 360, title_y + 38),
                radius=18,
                fill=(17, 26, 29, min(230, alpha)),
                outline=(212, 243, 91, alpha),
                width=3,
            )
            draw.text((center_x, title_y), "GAME START", font=title_font,
                      fill=(245, 243, 237, alpha), anchor="mm")
            draw.text((center_x, subtitle_y), f"{self.white}  VS  {self.black}",
                      font=subtitle_font, fill=(212, 243, 91, alpha), anchor="mm")
            return image.tobytes()

        if self.animation_move is None:
            return frame
        elapsed = time.monotonic() - self.animation_started
        if elapsed >= 1.2:
            return frame
        phase = min(1.0, elapsed / 1.2)
        image = Image.frombytes("RGB", (self.width, self.height), frame)
        draw = ImageDraw.Draw(image, "RGBA")
        if self.layout == "landscape":
            board_x, board_y, board_size = 450, 155, LANDSCAPE_BOARD_SIZE
        else:
            board_x = (self.width - VERTICAL_BOARD_SIZE) // 2
            board_y = 242
            board_size = VERTICAL_BOARD_SIZE
        cell = board_size / 8

        def square_center(square: chess.Square) -> tuple[float, float]:
            file_number = chess.square_file(square)
            rank_number = chess.square_rank(square)
            return (
                board_x + (file_number + 0.5) * cell,
                board_y + (7 - rank_number + 0.5) * cell,
            )

        start = square_center(self.animation_move.from_square)
        end = square_center(self.animation_move.to_square)
        x = start[0] + (end[0] - start[0]) * phase
        y = start[1] + (end[1] - start[1]) * phase
        draw.line((*start, *end), fill=(212, 243, 91, 90), width=5)
        draw.ellipse((x - 14, y - 14, x + 14, y + 14),
                     fill=(212, 243, 91, 185), outline=(255, 255, 255, 230),
                     width=3)
        draw.ellipse((x - 5, y - 5, x + 5, y + 5),
                     fill=(255, 255, 255, 245))
        return image.tobytes()

    def _read_progress(self, stream: BinaryIO) -> None:
        last_output_time = -1
        for raw_line in stream:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if line.startswith(("out_time_ms=", "out_time_us=")):
                try:
                    output_time = int(line.partition("=")[2])
                except ValueError:
                    continue
                if output_time <= last_output_time:
                    continue
                last_output_time = output_time
                with self.health_lock:
                    self.last_progress = time.monotonic()

    @staticmethod
    def _read_errors(stream: BinaryIO) -> None:
        for raw_line in stream:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if line:
                logger.warning("FFmpeg: %s", line)

    @staticmethod
    def _write_fd(
        descriptor: int,
        data: bytes,
        *,
        timeout: float,
        stop_event: threading.Event,
        finish_on_stop: bool = False,
    ) -> None:
        os.set_blocking(descriptor, False)
        remaining = memoryview(data)
        deadline = time.monotonic() + timeout
        while remaining and (finish_on_stop or not stop_event.is_set()):
            _, writable, _ = select.select([], [descriptor], [], 1)
            if not writable:
                if time.monotonic() >= deadline:
                    raise TimeoutError("FFmpeg stopped accepting input")
                continue
            try:
                written = os.write(descriptor, remaining)
            except BlockingIOError:
                continue
            if written == 0:
                raise BrokenPipeError("FFmpeg input closed")
            remaining = remaining[written:]
        if remaining and not finish_on_stop and not stop_event.is_set():
            raise BrokenPipeError("FFmpeg input write was interrupted")

    def _write_audio(
        self,
        process: subprocess.Popen[bytes],
        audio_stop: threading.Event,
    ) -> None:
        if process.stdin is None:
            logger.error("FFmpeg voice input pipe is unavailable")
            return
        descriptor = process.stdin.fileno()
        next_chunk_at = time.monotonic()
        while not audio_stop.is_set() and not self.stop_event.is_set():
            try:
                chunk = self.audio_queue.get_nowait()
            except queue.Empty:
                chunk = SILENCE_CHUNK
            try:
                self._write_fd(
                    descriptor, chunk, timeout=5,
                    stop_event=audio_stop,
                    finish_on_stop=True,
                )
            except (BrokenPipeError, OSError, TimeoutError) as error:
                if not audio_stop.is_set() and not self.stop_event.is_set():
                    logger.warning("FFmpeg voice input stopped: %s", error)
                return
            next_chunk_at += AUDIO_CHUNK_SECONDS
            audio_stop.wait(max(0.0, next_chunk_at - time.monotonic()))

    def _open_video_fifo(self, process: subprocess.Popen[bytes]) -> int:
        deadline = time.monotonic() + 10
        while not self.stop_event.is_set():
            try:
                return os.open(
                    self.video_fifo,
                    os.O_WRONLY | os.O_NONBLOCK,
                )
            except OSError as error:
                if error.errno != errno.ENXIO:
                    raise
                if process.poll() is not None:
                    raise BrokenPipeError(
                        f"FFmpeg exited with status {process.returncode}"
                    ) from error
                if time.monotonic() >= deadline:
                    raise TimeoutError("FFmpeg did not open the video input")
                self.stop_event.wait(0.1)
        raise BrokenPipeError("Video input stopped")

    @staticmethod
    def _stop_process(process: subprocess.Popen[bytes], graceful: bool) -> None:
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if graceful:
            try:
                process.wait(timeout=8)
                return
            except subprocess.TimeoutExpired:
                logger.warning("FFmpeg did not flush within 8 seconds; terminating")
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()

    def _run_encoder(self) -> None:
        backoff = 1.0
        interval = 1 / FPS
        while not self.stop_event.is_set():
            process: subprocess.Popen[bytes] | None = None
            audio_stop = threading.Event()
            audio_writer: threading.Thread | None = None
            try:
                process = subprocess.Popen(
                    self._command(),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                )
                self.process = process
                with self.health_lock:
                    self.last_progress = time.monotonic()
                threading.Thread(
                    target=self._read_progress, args=(process.stdout,), daemon=True
                ).start()
                threading.Thread(
                    target=self._read_errors, args=(process.stderr,), daemon=True
                ).start()
                if self.recording_path is not None:
                    logger.info("Recording %s preview to %s",
                                self.layout, self.recording_path)
                else:
                    logger.info("Publishing %s stream to configured RTMP endpoint",
                                self.layout)
                video_descriptor = self._open_video_fifo(process)
                next_frame = time.monotonic()
                healthy_since = next_frame
                try:
                    while not self.stop_event.is_set():
                        if process.poll() is not None:
                            raise BrokenPipeError(
                                f"FFmpeg exited with status {process.returncode}"
                            )
                        with self.health_lock:
                            progress_age = time.monotonic() - self.last_progress
                        if progress_age > 30:
                            raise TimeoutError(
                                f"FFmpeg output made no progress for {progress_age:.0f}s"
                            )
                        with self.frame_lock:
                            frame = self.frame
                        frame = self._animated_frame(frame)
                        self._write_fd(
                            video_descriptor, frame, timeout=10,
                            stop_event=self.stop_event,
                            finish_on_stop=True,
                        )
                        if audio_writer is None:
                            audio_writer = threading.Thread(
                                target=self._write_audio,
                                args=(process, audio_stop),
                                daemon=True,
                            )
                            audio_writer.start()
                        next_frame += interval
                        self.stop_event.wait(max(0, next_frame - time.monotonic()))
                        if time.monotonic() - healthy_since >= 60:
                            backoff = 1.0
                            healthy_since = time.monotonic()
                finally:
                    os.close(video_descriptor)
            except (BrokenPipeError, OSError, TimeoutError) as error:
                if not self.stop_event.is_set():
                    logger.warning("FFmpeg output will restart: %s", error)
            finally:
                audio_stop.set()
                if audio_writer is not None:
                    audio_writer.join(timeout=2)
                if process is not None:
                    self._stop_process(process, graceful=self.stop_event.is_set())
                self.process = None
            if not self.stop_event.is_set():
                logger.info("Retrying %s encoder in %.0f seconds", self.layout, backoff)
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, 30)
