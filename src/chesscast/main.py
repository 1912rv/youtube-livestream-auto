from __future__ import annotations

import argparse
import json
import hashlib
import html
import logging
import os
import re
import signal
import subprocess
import tempfile
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path
from urllib.parse import quote

import chess
import chess.pgn
import requests
from PIL import Image, ImageStat
from googleapiclient.errors import HttpError

from chesscast.config import Settings, validate_rtmp_destination
from chesscast.media import AUDIO_CHUNK_SECONDS, GameRecap, LiveOutput, create_thumbnail
from chesscast.metadata import make_metadata
from chesscast.move_quality import analyze_game
from chesscast.spoken_analysis import (
    build_move_commentary_lines,
    build_local_game_summary,
    create_local_spoken_review,
    create_game_introduction_audio,
    create_move_commentary_audio,
    create_spoken_review,
    spoken_analysis_enabled,
)
from chesscast.youtube import schedule_broadcast, start_broadcast_for_stream_key


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": datetime.fromtimestamp(
                record.created, timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=True)


_log_handler = logging.StreamHandler()
_log_handler.setFormatter(JsonLogFormatter())
logging.basicConfig(level=logging.INFO, handlers=[_log_handler])
logger = logging.getLogger(__name__)
GAME_DIR = Path(os.getenv("HISTORICAL_GAME_DIR", "/games"))
PLAYER_DIR = Path(os.getenv("CHESSCAST_PLAYER_DIR", "/app/assets/players"))
FLAG_DIR = Path(os.getenv("CHESSCAST_FLAG_DIR", "/output/player-flags"))
PORTRAIT_API = "https://commons.wikimedia.org/w/api.php"
FLAG_URL = "https://flagcdn.com/w80/{country_code}.png"
COMMONS_HEADERS = {"User-Agent": "Chesscast/1.0 (historical chess replay)"}
GAME_START_DELAY_SECONDS = 2.0
FIDE_COUNTRY_CODES = {
    "ARG": "ar", "ARM": "am", "AUS": "au", "AUT": "at", "AZE": "az",
    "BEL": "be", "BLR": "by", "BRA": "br", "BUL": "bg", "CAN": "ca",
    "CHN": "cn", "COL": "co", "CRO": "hr", "CUB": "cu", "CZE": "cz",
    "DEN": "dk", "ESP": "es", "EST": "ee", "FIN": "fi", "FRA": "fr",
    "GEO": "ge", "GER": "de", "GRE": "gr", "HUN": "hu", "IND": "in",
    "IRL": "ie", "ISR": "il", "ITA": "it", "JPN": "jp", "KAZ": "kz",
    "KOR": "kr", "LAT": "lv", "LTU": "lt", "MDA": "md", "MEX": "mx",
    "MKD": "mk", "MNE": "me", "NED": "nl", "NOR": "no", "PER": "pe",
    "POL": "pl", "POR": "pt", "ROU": "ro", "RUS": "ru", "SLO": "si",
    "SRB": "rs", "SUI": "ch", "SVK": "sk", "SWE": "se", "TUR": "tr",
    "UKR": "ua", "USA": "us", "UZB": "uz",
}
COUNTRY_NAMES = {
    "ARMENIA": "am", "AZERBAIJAN": "az", "CHINA": "cn", "FRANCE": "fr",
    "GERMANY": "de", "INDIA": "in", "KAZAKHSTAN": "kz",
    "NETHERLANDS": "nl", "NORWAY": "no", "POLAND": "pl",
    "RUSSIA": "ru", "RUSSIANFEDERATION": "ru", "SPAIN": "es",
    "SWITZERLAND": "ch", "UKRAINE": "ua", "UNITEDSTATES": "us",
    "UNITEDSTATESOFAMERICA": "us", "UZBEKISTAN": "uz",
}
GAME_CACHE_DIR = Path(os.getenv("HISTORICAL_GAME_CACHE", "/output/historical-games"))
GAME_HISTORY_PATH = Path(os.getenv("HISTORICAL_GAME_HISTORY", "/output/historical-games.seen"))
PLAYER_CREDITS_PATH = Path(os.getenv("PLAYER_CREDITS_FILE", "/output/player-image-credits.md"))
MAX_CACHED_GAMES = 4
DEFAULT_ARCHIVE_PLAYERS = (
    "Carlsen", "Kasparov", "Karpov", "Anand", "Ding", "Kramnik",
    "Fischer", "Capablanca", "Alekhine", "Tal", "Botvinnik", "Lasker",
    "Spassky", "Morphy", "Anderssen",
)
DEFAULT_ARCHIVE_URLS = tuple(
    "https://raw.githubusercontent.com/kinairi/chess-data/master/"
    f"data/players/{player}.pgn"
    for player in DEFAULT_ARCHIVE_PLAYERS
)


@dataclass(frozen=True)
class PreparedGame:
    path: Path
    game: chess.pgn.Game
    white: str
    black: str
    white_country_code: str | None
    black_country_code: str | None
    title: str
    subtitle: str
    annotations: list[str | None]
    evaluations: list[tuple[int | None, int | None] | None]
    opening: str
    signature: str
    youtube_title: str
    description: str


def load_game(path: Path) -> chess.pgn.Game:
    with path.open(encoding="utf-8") as source:
        game = chess.pgn.read_game(source)
    if game is None or game.errors:
        raise ValueError(f"Unable to read valid historical game from {path}")
    return game


def _player_slug(name: str) -> str:
    person = name.split("/", 1)[0].strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", person).strip("-")


def _portrait_search_name(name: str) -> str:
    parts = [part.strip() for part in name.split(",", 1)]
    return " ".join(reversed(parts)) if len(parts) == 2 else name.strip()


def _country_code_from_header(value: str) -> str | None:
    raw_country = value.strip().upper()
    if re.fullmatch(r"[A-Z]{2}", raw_country):
        return raw_country.lower()
    country_name = re.sub(r"[^A-Z]", "", raw_country)
    return FIDE_COUNTRY_CODES.get(raw_country) or COUNTRY_NAMES.get(country_name)


def _fetch_country_flag(country_code: str | None) -> None:
    if country_code is None:
        return
    destination = FLAG_DIR / f"{country_code}.png"
    if destination.is_file():
        return
    try:
        response = requests.get(
            FLAG_URL.format(country_code=country_code),
            headers=COMMONS_HEADERS,
            timeout=(3, 8),
        )
        response.raise_for_status()
        with Image.open(BytesIO(response.content)) as flag:
            flag.verify()
        FLAG_DIR.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(response.content)
        logger.info("Fetched PGN-identified country flag: %s", country_code.upper())
    except (OSError, requests.RequestException, ValueError) as error:
        logger.warning(
            "Could not fetch PGN-identified country flag %s: %s",
            country_code.upper(),
            error,
        )


def _matches_player_portrait(name: str, title: str, description: str) -> bool:
    words = re.findall(r"[a-z]+", _portrait_search_name(name).lower())
    text = re.sub(r"<[^>]+>", " ", f"{title} {description}")
    searchable = re.sub(r"[^a-z]+", " ", html.unescape(text).lower())
    meaningful_words = [word for word in words if len(word) > 1]
    if not meaningful_words or not all(word in searchable.split() for word in meaningful_words):
        return False
    if len(meaningful_words) >= 2:
        return True
    return any(term in searchable for term in ("chess", "portrait", "photograph", "player"))


def _portrait_is_visible(source: Path | Image.Image) -> bool:
    try:
        image = Image.open(source).convert("RGB") if isinstance(source, Path) else source.convert("RGB")
        stats = ImageStat.Stat(image)
        return max(stats.mean) >= 18 and max(stats.stddev) >= 8
    except OSError:
        return False


def _record_portrait_credit(name: str, title: str, license_name: str,
                            artist: str) -> None:
    PLAYER_CREDITS_PATH.parent.mkdir(parents=True, exist_ok=True)
    file_url = "https://commons.wikimedia.org/wiki/" + quote(title.replace(" ", "_"))
    credit = f"- {name}: [{title}]({file_url}), {artist or 'author not listed'}, {license_name}."
    existing = PLAYER_CREDITS_PATH.read_text(encoding="utf-8") if PLAYER_CREDITS_PATH.exists() else ""
    if file_url not in existing:
        with PLAYER_CREDITS_PATH.open("a", encoding="utf-8") as output:
            if not existing:
                output.write("# Dynamically Fetched Player Portrait Credits\n\n")
            output.write(credit + "\n")


def _fetch_portrait(name: str) -> None:
    slug = _player_slug(name)
    if not slug:
        return
    destination = PLAYER_DIR / f"{slug}.jpg"
    if destination.is_file():
        if _portrait_is_visible(destination):
            return
        destination.unlink(missing_ok=True)
    try:
        search_name = _portrait_search_name(name)
        response = requests.get(
            PORTRAIT_API,
            params={
                "action": "query", "generator": "search",
                "gsrsearch": f"{search_name} chess player",
                "gsrnamespace": 6, "gsrlimit": 8, "prop": "imageinfo",
                "iiprop": "url|extmetadata", "iiurlwidth": 330, "format": "json",
            },
            headers=COMMONS_HEADERS,
            timeout=(4, 10),
        )
        response.raise_for_status()
        pages = response.json().get("query", {}).get("pages", {}).values()
        for page in pages:
            info = page.get("imageinfo", [{}])[0]
            metadata = info.get("extmetadata", {})
            page_title = page.get("title", "")
            description = metadata.get("ImageDescription", {}).get("value", "")
            if not _matches_player_portrait(name, page_title, description):
                continue
            license_name = html.unescape(
                metadata.get("LicenseShortName", {}).get("value", "")
            )
            if not any(term in license_name.lower() for term in
                       ("public domain", "cc0", "cc by")):
                continue
            image_response = requests.get(
                info["thumburl"], headers=COMMONS_HEADERS, timeout=(4, 10)
            )
            image_response.raise_for_status()
            from io import BytesIO

            portrait = Image.open(BytesIO(image_response.content)).convert("RGB")
            if not _portrait_is_visible(portrait):
                continue
            PLAYER_DIR.mkdir(parents=True, exist_ok=True)
            portrait.save(destination, format="JPEG", quality=90)
            _record_portrait_credit(
                name, page_title, license_name,
                html.unescape(metadata.get("Artist", {}).get("value", "")),
            )
            logger.info("Prefetched verified portrait for %s", name)
            return
    except (KeyError, OSError, requests.RequestException, ValueError) as error:
        logger.info("No portrait fetched for %s: %s", name, error)


def prepare_game(path: Path, analyze: bool = True) -> PreparedGame:
    game = load_game(path)
    white = game.headers.get("White", "White")
    black = game.headers.get("Black", "Black")
    white_country_code = _country_code_from_header(
        game.headers.get("WhiteCountry", "")
    )
    black_country_code = _country_code_from_header(
        game.headers.get("BlackCountry", "")
    )
    event = game.headers.get("Event", path.stem)
    title = {
        "Paris Opera House": "Morphy's Opera Game",
        "The Immortal Game": "The Immortal Game",
    }.get(event, event)
    site = game.headers.get("Site", "Chess archive").split(",", 1)[0]
    year = game.headers.get("Date", "").split(".", 1)[0]
    subtitle = " | ".join(value for value in (site, year) if value)
    signature = game_signature(game)
    youtube_title, description = make_metadata(
        title=title, white=white, black=black, event=event, site=site, year=year
    )
    _fetch_portrait(white)
    _fetch_portrait(black)
    _fetch_country_flag(white_country_code)
    _fetch_country_flag(black_country_code)
    if analyze:
        annotations, evaluations = analyze_game(game)
    else:
        annotations, evaluations = [], []
    opening = game.headers.get("Opening", "")
    if not opening and game.headers.get("ECO"):
        opening = f"ECO {game.headers['ECO']}"
    return PreparedGame(
        path=path,
        game=game,
        white=white,
        black=black,
        white_country_code=white_country_code,
        black_country_code=black_country_code,
        title=title,
        subtitle=subtitle,
        annotations=annotations,
        evaluations=evaluations,
        opening=opening,
        signature=signature,
        youtube_title=youtube_title,
        description=description,
    )


def game_signature(game: chess.pgn.Game) -> str:
    headers = game.headers
    identity = "\0".join((
        headers.get("Event", ""), headers.get("Date", ""),
        headers.get("White", ""), headers.get("Black", ""),
        " ".join(move.uci() for move in game.mainline_moves()),
    ))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def game_has_result(game: chess.pgn.Game) -> bool:
    return game.headers.get("Result") in {"1-0", "0-1", "1/2-1/2"}


def game_is_draw(game: chess.pgn.Game) -> bool:
    return game.headers.get("Result") == "1/2-1/2"


def game_time_text(game: chess.pgn.Game, move_index: int | None = None) -> str | None:
    if move_index is not None:
        nodes = list(game.mainline())
        if move_index + 1 < len(nodes):
            match = re.search(r"%clk\s+(\S+)", nodes[move_index + 1].comment)
            if match:
                return f"CLOCK {match.group(1)}"
    time_control = game.headers.get("TimeControl", "").strip()
    if time_control and time_control not in {"-", "?"}:
        return f"TIME {time_control}"
    return None


def _cache_game(game: chess.pgn.Game) -> Path | None:
    if game.errors or game.end().ply() == 0 or not game_has_result(game):
        return None
    signature = game_signature(game)
    GAME_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = GAME_CACHE_DIR / f"{signature}.pgn"
    if path.exists():
        try:
            cached_game = load_game(path)
            if cached_game.errors or game_signature(cached_game) != signature:
                raise ValueError("Cached PGN does not match its filename")
        except (OSError, ValueError):
            logger.warning("Replacing invalid cached PGN: %s", path.name)
            path.unlink(missing_ok=True)
    if not path.exists():
        exporter = chess.pgn.StringExporter(
            headers=True, variations=False, comments=True
        )
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=GAME_CACHE_DIR,
            prefix=f".{signature}.", suffix=".tmp", delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            try:
                temporary.write(game.accept(exporter) + "\n")
                temporary.flush()
                os.fsync(temporary.fileno())
                os.replace(temporary_path, path)
            finally:
                temporary_path.unlink(missing_ok=True)
    path.touch()
    remember_game_signature(signature)
    prune_game_cache()
    return path


def fetch_chesscom_magnus_game(
    seen: set[str], *, deadline: float,
) -> Path | None:
    username = os.getenv("MAGNUS_CHESSCOM_USERNAME", "magnuscarlsen").strip()
    if not username:
        username = "magnuscarlsen"
    archives_url = (
        "https://api.chess.com/pub/player/"
        f"{quote(username, safe='')}/games/archives"
    )
    headers = {
        "Accept": "application/json",
        "User-Agent": "Chesscast/1.0 (historical chess replay)",
    }
    try:
        remaining = deadline - time.monotonic()
        response = requests.get(
            archives_url,
            headers=headers,
            timeout=(min(5, remaining), min(30, remaining)),
        )
        response.raise_for_status()
        archives = response.json().get("archives", [])
        draw_fallback: Path | None = None
        for archive_url in reversed(archives[-3:]):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            response = requests.get(
                archive_url,
                headers=headers,
                timeout=(min(5, remaining), min(30, remaining)),
            )
            response.raise_for_status()
            for game_data in reversed(response.json().get("games", [])):
                pgn_text = game_data.get("pgn")
                if not pgn_text:
                    continue
                game = chess.pgn.read_game(StringIO(pgn_text))
                if game is None or not game_has_result(game):
                    continue
                signature = game_signature(game)
                if signature in seen:
                    continue
                if game_is_draw(game):
                    if draw_fallback is None:
                        draw_fallback = _cache_game(game)
                    continue
                path = _cache_game(game)
                if path is not None:
                    logger.info("Fetched newest Magnus game from Chess.com")
                    return path
        if draw_fallback is not None:
            logger.info("Fetched a Magnus draw game because no decisive game was available")
            return draw_fallback
    except (OSError, requests.RequestException, ValueError) as error:
        logger.warning(
            "Chess.com Magnus game source unavailable (%s)", type(error).__name__
        )
    return None


def fetch_archive_game(seen: set[str]) -> Path | None:
    deadline = time.monotonic() + max(
        1.0, float(os.getenv("GAME_LOAD_TIMEOUT_SECONDS", "120"))
    )
    configured_urls = [
        value.strip()
        for value in os.getenv("HISTORICAL_PGN_URLS", "").split(",")
        if value.strip()
    ]
    if not configured_urls:
        path = fetch_chesscom_magnus_game(seen, deadline=deadline)
        if path is not None:
            return path
    urls = configured_urls or list(DEFAULT_ARCHIVE_URLS)
    draw_fallback: Path | None = None
    for url in urls:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("Historical PGN loading exceeded its configured timeout")
            return None


        if not url.startswith("https://"):
            logger.warning("Ignoring non-HTTPS historical PGN source")
            continue
        try:
            headers = {"User-Agent": "Chesscast/1.0 (historical chess replay)"}
            response = requests.get(
                url,
                headers=headers,
                timeout=(min(5, remaining), min(30, remaining)),
            )
            response.raise_for_status()
            source = StringIO(response.text)
            while game := chess.pgn.read_game(source):
                if game.errors or game.end().ply() == 0 or not game_has_result(game):
                    continue
                if re.search(r"/Carlsen\.pgn(?:$|\?)", url, re.IGNORECASE):
                    year_text = game.headers.get("Date", "").split(".", 1)[0]
                    if not year_text.isdigit() or not 2008 <= int(year_text) <= datetime.now().year:
                        continue
                signature = game_signature(game)
                if signature in seen:
                    continue
                if game_is_draw(game):
                    if draw_fallback is None:
                        draw_fallback = _cache_game(game)
                    continue
                path = _cache_game(game)
                if path is not None:
                    logger.info("Fetched a new archived game from public PGN source")
                    return path
        except (OSError, requests.RequestException, ValueError) as error:
            logger.warning("Historical PGN source unavailable (%s)", type(error).__name__)
    if draw_fallback is not None:
        logger.info("Fetched an archived draw game because no decisive game was available")
        return draw_fallback
    return None


def fetch_live_game(username: str, source: str = "both") -> chess.pgn.Game | None:
    username = username.strip()
    if not username:
        return None

    def lichess() -> chess.pgn.Game | None:
        try:
            response = requests.get(
                f"https://lichess.org/api/user/{quote(username, safe='')}/current-game",
                headers={
                    "Accept": "application/x-chess-pgn",
                    "User-Agent": "Chesscast/1.0",
                },
                params={"clocks": "true", "evals": "true", "opening": "true"},
                timeout=(5, 15),
            )
            if response.status_code == 404:
                return None
            response.raise_for_status()
            game = chess.pgn.read_game(StringIO(response.text))
            if (
                game is None
                or game.errors
                or game.headers.get("Result") not in {"", "*"}
            ):
                return None
            return game
        except (OSError, requests.RequestException, ValueError):
            return None

    def chesscom() -> chess.pgn.Game | None:
        try:
            response = requests.get(
                f"https://api.chess.com/pub/player/{quote(username, safe='')}/games",
                headers={"Accept": "application/json", "User-Agent": "Chesscast/1.0"},
                timeout=(5, 15),
            )
            response.raise_for_status()
            games = response.json().get("games", [])
            for game_data in reversed(games):
                pgn_text = game_data.get("pgn")
                if not pgn_text:
                    continue
                game = chess.pgn.read_game(StringIO(pgn_text))
                if (
                    game is not None
                    and not game.errors
                    and game.headers.get("Result") not in {"", "*"}
                ):
                    return game
        except (OSError, requests.RequestException, ValueError):
            pass
        return None

    sources = ("lichess", "chesscom") if source == "both" else (source,)
    for provider in sources:
        game = lichess() if provider == "lichess" else chesscom()
        if game is not None:
            logger.info("Fetched live game for %s from %s", username, provider)
            return game
    return None


def fetch_latest_completed_game(
    username: str, source: str = "both"
) -> chess.pgn.Game | None:
    username = username.strip()
    if not username:
        return None

    def lichess() -> chess.pgn.Game | None:
        try:
            response = requests.get(
                f"https://lichess.org/api/games/user/{quote(username, safe='')}",
                headers={
                    "Accept": "application/x-chess-pgn",
                    "User-Agent": "Chesscast/1.0",
                },
                params={
                    "max": "1",
                    "ongoing": "false",
                    "clocks": "true",
                    "evals": "true",
                    "opening": "true",
                },
                timeout=(5, 15),
            )
            response.raise_for_status()
            game = chess.pgn.read_game(StringIO(response.text))
            if game is not None and not game.errors and game_has_result(game):
                return game
        except (OSError, requests.RequestException, ValueError):
            pass
        return None

    def chesscom() -> chess.pgn.Game | None:
        try:
            archives_response = requests.get(
                f"https://api.chess.com/pub/player/{quote(username, safe='')}/games/archives",
                headers={"Accept": "application/json", "User-Agent": "Chesscast/1.0"},
                timeout=(5, 15),
            )
            archives_response.raise_for_status()
            archives = archives_response.json().get("archives", [])
            for archive_url in reversed(archives[-2:]):
                response = requests.get(
                    archive_url,
                    headers={"Accept": "application/json", "User-Agent": "Chesscast/1.0"},
                    timeout=(5, 15),
                )
                response.raise_for_status()
                for game_data in reversed(response.json().get("games", [])):
                    pgn_text = game_data.get("pgn")
                    if not pgn_text:
                        continue
                    game = chess.pgn.read_game(StringIO(pgn_text))
                    if game is not None and not game.errors and game_has_result(game):
                        return game
        except (OSError, requests.RequestException, ValueError):
            pass
        return None

    sources = ("lichess", "chesscom") if source == "both" else (source,)
    for provider in sources:
        game = lichess() if provider == "lichess" else chesscom()
        if game is not None:
            logger.info("Fetched latest completed game for %s from %s", username, provider)
            return game
    return None


def cached_game_signatures() -> set[str]:
    signatures = set()
    if GAME_HISTORY_PATH.is_file():
        signatures.update(
            line.strip() for line in GAME_HISTORY_PATH.read_text(encoding="utf-8").splitlines()
            if line.strip()
        )
    for path in GAME_CACHE_DIR.glob("*.pgn"):
        try:
            signatures.add(game_signature(load_game(path)))
        except (OSError, ValueError):
            logger.warning("Ignoring invalid cached PGN: %s", path.name)
    return signatures


def remember_game_signature(signature: str) -> None:
    GAME_HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with GAME_HISTORY_PATH.open("a", encoding="utf-8") as history:
        history.write(signature + "\n")


def prune_game_cache() -> None:
    cached = sorted(
        GAME_CACHE_DIR.glob("*.pgn"),
        key=lambda path: path.stat().st_mtime_ns,
        reverse=True,
    )
    for old_path in cached[MAX_CACHED_GAMES:]:
        old_path.unlink(missing_ok=True)


def clear_downloaded_game_cache() -> None:
    removed = 0
    for pattern in ("*.pgn", ".*.tmp"):
        for path in GAME_CACHE_DIR.glob(pattern):
            path.unlink(missing_ok=True)
            removed += 1
    if removed:
        logger.info(
            "Removed %d downloaded game/cache files; retaining signature history",
            removed,
        )


def prepare_next_game(
    paths: list[Path], index: int, seen: set[str], *, bundled_only: bool = False
) -> PreparedGame:
    if not bundled_only:
        archive_path = fetch_archive_game(seen)
        if archive_path is not None:
            return prepare_game(archive_path, analyze=False)

    candidates: list[tuple[bool, Path]] = []
    for offset in range(len(paths)):
        path = paths[(index + offset) % len(paths)]
        game = load_game(path)
        signature = game_signature(game)
        if signature not in seen:
            candidates.append((game_is_draw(game), path))
    if candidates:
        _, path = min(candidates, key=lambda candidate: (candidate[0], candidate[1].name))
        remember_game_signature(game_signature(load_game(path)))
        return prepare_game(path, analyze=False)
    return prepare_game(paths[index % len(paths)], analyze=False)


def game_files() -> list[Path]:
    paths = []
    for path in GAME_DIR.glob("*.pgn"):
        try:
            game = load_game(path)
            if game.end().ply() == 0 or not game_has_result(game):
                raise ValueError("PGN contains no moves or has no result")
        except (OSError, ValueError) as error:
            logger.warning("Skipping invalid PGN %s: %s", path.name, error)
            continue
        paths.append(path)
    priority = {"morphy-opera-1858.pgn": 0, "anderssen-immortal-1851.pgn": 1}
    return sorted(
        paths,
        key=lambda path: (
            priority.get(path.name, 2),
            game_is_draw(load_game(path)),
            path.name,
        ),
    )


def announce_when_ready(future: Future[PreparedGame], outputs: list[LiveOutput]) -> bool:
    if not future.done():
        return False
    upcoming = future.result()
    for output in outputs:
        output.set_next_game(upcoming.title, upcoming.white, upcoming.black)
    return True


def run_playlist(settings: Settings, paths: list[Path], first: PreparedGame,
                 max_games: int = 0, max_runtime_seconds: float = 0,
                 record_preview: Path | None = None,
                 bundled_only: bool = False) -> None:
    move_delay = max(10.0, float(os.getenv("HISTORICAL_MOVE_DELAY", "10")))
    executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="game-prefetch")
    current_index = paths.index(first.path) if first.path in paths else -1
    current = first
    stream_started = time.monotonic()
    current_analysis = executor.submit(analyze_game, current.game)
    next_index = (current_index + 1) % len(paths)
    prune_game_cache()
    seen = cached_game_signatures()
    seen.add(current.signature)
    next_game = executor.submit(
        prepare_next_game, paths, next_index, set(seen), bundled_only=bundled_only
    )
    thumbnail = Path(os.getenv("THUMBNAIL_OUTPUT", "/output/chesscast-thumbnail.png"))
    create_thumbnail(thumbnail, current.title, current.white, current.black,
                     current.game.board(), current.subtitle)
    if record_preview is not None:
        outputs = [
            LiveOutput(
                "", current.title, settings.music_file, settings.music_volume,
                current.subtitle, layout="landscape", opening=current.opening,
                recording_path=record_preview,
            )
        ]
    else:
        outputs = [
            LiveOutput(settings.youtube_rtmp_url, current.title,
                       settings.music_file, settings.music_volume,
                       current.subtitle, layout="landscape", opening=current.opening)
        ]
        if settings.youtube_vertical_rtmp_url:
            outputs.append(
                LiveOutput(settings.youtube_vertical_rtmp_url, current.title,
                           settings.music_file, settings.music_volume,
                           current.subtitle, layout="vertical", opening=current.opening)
        )
    for output in outputs:
        output.update(current.game.board(), current.white, current.black, None,
                      current.title, current.subtitle,
                      white_country_code=current.white_country_code,
                      black_country_code=current.black_country_code)
    try:
        for output in outputs:
            output.start()
        if os.getenv("YOUTUBE_AUTO_START_BROADCAST", "").strip().lower() in {
            "1", "true", "yes", "on",
        }:
            try:
                broadcast_id = start_broadcast_for_stream_key(
                    settings.youtube_rtmp_url.rsplit("/", 1)[-1]
                )
                logger.info("Started YouTube broadcast %s", broadcast_id)
            except (HttpError, OSError, RuntimeError, TimeoutError, ValueError) as error:
                logger.warning(
                    "Could not start YouTube broadcast automatically: %s", error
                )
        for output in outputs:
            output.play_game_intro(
                current.white,
                current.black,
                current.title,
            )
        if max_games > 1:
            for output in outputs:
                output.set_status("MAGNUS CARLSEN | LATEST VERIFIED GAMES")
            time.sleep(max(3.0, float(os.getenv("VIDEO_INTRO_SECONDS", "5"))))
        current_annotations, current_evaluations = current_analysis.result()
        games_completed = 0
        while True:
            opponent = current.black if current.white.lower() == "magnus carlsen" else current.white
            if max_games > 1:
                for output in outputs:
                    output.set_status(
                        f"GAME {games_completed + 1}/{max_games} | VS {opponent}"
                    )
                time.sleep(max(1.0, float(os.getenv("VIDEO_GAME_CARD_SECONDS", "2"))))
            game_introduction_future = executor.submit(
                create_game_introduction_audio,
                current.game,
            )
            move_commentary_future = executor.submit(
                create_move_commentary_audio,
                current.game,
                current_annotations,
            )
            logger.info("Playing %s: %s vs %s", current.title, current.white, current.black)
            board = current.game.board()
            time.sleep(GAME_START_DELAY_SECONDS)
            played_san: list[str] = []
            moves = list(current.game.mainline_moves())
            try:
                game_introduction = game_introduction_future.result()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                logger.exception(
                    "Game introduction failed; continuing without the introduction"
                )
                game_introduction = b""
            announced = announce_when_ready(next_game, outputs)
            if game_introduction:
                intro_durations = [
                    output.enqueue_voice(game_introduction)
                    for output in outputs
                ]
                intro_duration = max(intro_durations, default=0.0)
                time.sleep(intro_duration + AUDIO_CHUNK_SECONDS)
            try:
                move_commentary = move_commentary_future.result()
            except (OSError, RuntimeError, subprocess.SubprocessError):
                logger.exception(
                    "Move narration failed; continuing the replay without move audio"
                )
                move_commentary = [b""] * len(moves)
            commentary_lines = build_move_commentary_lines(
                current.game, current_annotations
            )
            if len(commentary_lines) != len(moves):
                raise RuntimeError(
                    "Move commentary count does not match the game move count"
                )
            commentary_index = 0
            for index, move in enumerate(moves):
                san = board.san(move)
                played_san.append(san)
                board.push(move)
                for output in outputs:
                    if board.is_checkmate():
                        output.enqueue_effect("checkmate")
                    elif board.is_check():
                        output.enqueue_effect("check")
                    else:
                        output.enqueue_effect("move")
                quality = (current_annotations[index]
                           if index < len(current_annotations) else None)
                evaluation = (current_evaluations[index]
                              if index < len(current_evaluations) else None)
                for output in outputs:
                    output.update(board, current.white, current.black, move,
                                  current.title, current.subtitle, quality,
                                  evaluation, current.opening,
                                  current.white_country_code,
                                  current.black_country_code,
                                  game_time_text(current.game, index))
                logger.info("Historical replay: %s%s", san,
                            f" [{quality}]" if quality else "")
                if not announced:
                    announced = announce_when_ready(next_game, outputs)
                if commentary_lines[index]:
                    durations = [
                        output.enqueue_voice(move_commentary[commentary_index])
                        for output in outputs
                    ]
                    commentary_index += 1
                else:
                    durations = []
                voice_duration = max(durations, default=0.0)
                wait_duration = max(
                    move_delay,
                    voice_duration + AUDIO_CHUNK_SECONDS if voice_duration else 0.0,
                )
                time.sleep(wait_duration)
            games_completed += 1
            logger.info("Completed historical game %d%s", games_completed,
                        f"/{max_games}" if max_games else "")
            priorities = {
                "BLUNDER": 4,
                "MISTAKE": 3,
                "MISS": 2,
                "BRILLIANT": 1,
            }
            critical_index = max(
                (index for index, label in enumerate(current_annotations)
                 if label in priorities),
                key=lambda index: priorities[current_annotations[index] or ""],
                default=None,
            )
            result = current.game.headers.get("Result", "*")
            if result == "*":
                result = board.result(claim_draw=True)
            critical_quality = (
                current_annotations[critical_index]
                if critical_index is not None else None
            )
            if critical_index is not None and critical_index < len(played_san):
                critical_san = played_san[critical_index]
                critical_move = moves[critical_index]
                critical_board = current.game.board()
                for preceding_move in moves[:critical_index]:
                    critical_board.push(preceding_move)
                critical_number = critical_board.fullmove_number
                move_prefix = (
                    f"{critical_number}. "
                    if critical_board.turn == chess.WHITE
                    else f"{critical_number}... "
                )
                key_move = f"{move_prefix}{critical_san}"
            else:
                critical_san = "no critical move tagged"
                critical_move = moves[-1] if moves else None
                if played_san:
                    final_move_board = current.game.board()
                    for preceding_move in moves[:-1]:
                        final_move_board.push(preceding_move)
                    final_prefix = (
                        f"{final_move_board.fullmove_number}. "
                        if final_move_board.turn == chess.WHITE
                        else f"{final_move_board.fullmove_number}... "
                    )
                    key_move = f"Final move: {final_prefix}{played_san[-1]}"
                else:
                    key_move = critical_san
            analysis_summary = build_local_game_summary(current.game)
            transition_delay = max(
                0.0, float(os.getenv("INTER_GAME_TRANSITION_SECONDS", "8"))
            )
            will_continue = not (
                (max_games and games_completed >= max_games)
                or (
                    max_runtime_seconds
                    and time.monotonic() - stream_started + transition_delay
                    >= max_runtime_seconds
                )
            )
            for output in outputs:
                output.show_recap(
                    GameRecap(
                        result=result,
                        key_move=key_move,
                        key_quality=critical_quality,
                        analysis_summary=analysis_summary,
                        will_continue=will_continue,
                    ),
                    critical_move,
                    critical_quality,
                )
            spoken_review_future = (
                executor.submit(
                    create_spoken_review,
                    current.game,
                    current_annotations,
                    current_evaluations,
                )
                if spoken_analysis_enabled()
                else executor.submit(
                    create_local_spoken_review,
                    current.game,
                    current_annotations,
                    current_evaluations,
                )
            )
            logger.info("Final analysis summary: %s", analysis_summary)
            transition_deadline = time.monotonic() + transition_delay
            spoken_wait_seconds = max(
                1.0, float(os.getenv("SPOKEN_ANALYSIS_WAIT_SECONDS", "90"))
            )
            spoken_deadline = time.monotonic() + spoken_wait_seconds
            spoken_resolved = spoken_review_future is None
            audio_deadline = 0.0
            while True:
                now = time.monotonic()
                if spoken_review_future is not None and not spoken_resolved:
                    if spoken_review_future.done():
                        try:
                            pcm_audio = spoken_review_future.result()
                            if pcm_audio:
                                durations = [
                                    output.enqueue_voice(pcm_audio)
                                    for output in outputs
                                ]
                                audio_deadline = time.monotonic() + max(durations)
                                logger.info(
                                    "Queued %.1fs of spoken game review",
                                    max(durations),
                                )
                        except Exception:
                            logger.exception("Spoken review failed")
                            if spoken_analysis_enabled():
                                try:
                                    pcm_audio = create_local_spoken_review(
                                        current.game,
                                        current_annotations,
                                        current_evaluations,
                                    )
                                    durations = [
                                        output.enqueue_voice(pcm_audio)
                                        for output in outputs
                                    ]
                                    audio_deadline = time.monotonic() + max(durations)
                                    logger.warning(
                                        "Used local narration after browser review failed"
                                    )
                                except (OSError, RuntimeError, subprocess.SubprocessError):
                                    logger.exception("Local narration fallback failed")
                        spoken_resolved = True
                    elif now >= spoken_deadline:
                        logger.warning(
                            "Spoken review did not finish within %.0f seconds",
                            spoken_wait_seconds,
                        )
                        spoken_resolved = True
                if not announced:
                    announced = announce_when_ready(next_game, outputs)
                deadline = max(transition_deadline, audio_deadline + 0.5)
                remaining = deadline - time.monotonic()
                if remaining <= 0 and spoken_resolved:
                    break
                time.sleep(min(0.25, remaining) if remaining > 0 else 0.25)
            if max_games and games_completed >= max_games:
                logger.info("Game limit reached; stopping outputs cleanly")
                for output in outputs:
                    output.set_status("SUBSCRIBE | LIKE | COMMENT YOUR FAVORITE GAME")
                time.sleep(max(3.0, float(os.getenv("VIDEO_OUTRO_SECONDS", "8"))))
                break
            if (max_runtime_seconds
                    and time.monotonic() - stream_started >= max_runtime_seconds):
                logger.info("Runtime limit reached at game boundary; stopping both outputs")
                break
            # The encoder and music keep running; only the board/game metadata changes.
            next_prepared = next_game.result()
            if not announced:
                for output in outputs:
                    output.set_next_game(
                        next_prepared.title, next_prepared.white, next_prepared.black
                    )
            current = next_prepared
            seen.add(current.signature)
            current_index = paths.index(current.path) if current.path in paths else next_index
            next_index = (current_index + 1) % len(paths)
            next_game = executor.submit(
                prepare_next_game, paths, next_index, set(seen),
                bundled_only=bundled_only,
            )
            current_analysis = executor.submit(analyze_game, current.game)
            for output in outputs:
                output.update(current.game.board(), current.white, current.black, None,
                              current.title, current.subtitle,
                              opening=current.opening,
                              white_country_code=current.white_country_code,
                              black_country_code=current.black_country_code)
            current_annotations, current_evaluations = current_analysis.result()
    except KeyboardInterrupt:
        logger.info("Stopping archived game playlist")
    finally:
        for output in outputs:
            output.stop()
        executor.shutdown(wait=True, cancel_futures=True)


def run_live_game(
    settings: Settings,
    username: str,
    source: str,
    max_runtime_seconds: float = 0,
) -> None:
    game = fetch_live_game(username, source)
    live_game = game is not None
    if game is None:
        game = fetch_latest_completed_game(username, source)
    if game is None:
        raise RuntimeError(f"No live or completed game found for {username}")
    path = _cache_game(game)
    if path is None:
        raise RuntimeError("Unable to cache the live game")
    current = prepare_game(path, analyze=False)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="live-analysis")
    analysis_future = executor.submit(analyze_game, current.game)
    annotations: list[str | None] = []
    evaluations: list[tuple[int | None, int | None] | None] = []
    outputs = [
        LiveOutput(settings.youtube_rtmp_url, current.title,
                   settings.music_file, settings.music_volume,
                   current.subtitle, layout="landscape", opening=current.opening)
    ]
    if settings.youtube_vertical_rtmp_url:
        outputs.append(
            LiveOutput(settings.youtube_vertical_rtmp_url, current.title,
                       settings.music_file, settings.music_volume,
                       current.subtitle, layout="vertical", opening=current.opening)
        )
    for output in outputs:
        output.update(
            current.game.board(), current.white, current.black, None,
            current.title, current.subtitle, opening=current.opening,
            white_country_code=current.white_country_code,
            black_country_code=current.black_country_code,
        )
        output.start()
        output.set_status(
            f"LIVE GAME | {username}" if live_game else f"LATEST GAME | {username}"
        )
    if os.getenv("YOUTUBE_AUTO_START_BROADCAST", "").strip().lower() in {
        "1", "true", "yes", "on",
    }:
        try:
            broadcast_id = start_broadcast_for_stream_key(
                settings.youtube_rtmp_url.rsplit("/", 1)[-1]
            )
            logger.info("Started YouTube broadcast %s", broadcast_id)
        except (HttpError, OSError, RuntimeError, TimeoutError, ValueError) as error:
            logger.warning(
                "Could not start YouTube broadcast automatically: %s", error
            )
    if not live_game:
        moves = list(game.mainline_moves())
        last_move = moves[-1] if moves else None
        for output in outputs:
            output.update(
                game.board(), current.white, current.black,
                last_move,
                current.title, current.subtitle,
                opening=current.opening,
                white_country_code=current.white_country_code,
                black_country_code=current.black_country_code,
            )
            output.set_status("LATEST COMPLETED GAME")
    started = time.monotonic()
    move_count = len(list(current.game.mainline_moves()))
    try:
        while not (max_runtime_seconds and time.monotonic() - started >= max_runtime_seconds):
            time.sleep(max(1.0, float(os.getenv("LIVE_POLL_SECONDS", "2"))))
            updated = fetch_live_game(username, source)
            if updated is None:
                continue
            updated_count = len(list(updated.mainline_moves()))
            if updated_count <= move_count:
                continue
            current = replace(
                current,
                game=updated,
                signature=game_signature(updated),
                subtitle=" | ".join(
                    value for value in (
                        updated.headers.get("Site", "").split(",", 1)[0],
                        updated.headers.get("Date", "").split(".", 1)[0],
                    ) if value
                ),
            )
            board = updated.board()
            for move in updated.mainline_moves():
                board.push(move)
            last_move = list(updated.mainline_moves())[-1]
            analysis_future = executor.submit(analyze_game, updated)
            try:
                annotations, evaluations = analysis_future.result(timeout=0)
            except TimeoutError:
                pass
            index = updated_count - 1
            quality = annotations[index] if index < len(annotations) else None
            evaluation = evaluations[index] if index < len(evaluations) else None
            for output in outputs:
                output.update(
                    board, current.white, current.black,
                    last_move,
                    current.title, current.subtitle,
                    quality,
                    evaluation,
                    opening=current.opening,
                    white_country_code=current.white_country_code,
                    black_country_code=current.black_country_code,
                )
            move_count = updated_count
            if updated.headers.get("Result") not in {"*", ""}:
                for output in outputs:
                    output.set_status("GAME COMPLETE")
                break
    finally:
        for output in outputs:
            output.stop()
        executor.shutdown(wait=True, cancel_futures=True)


def _handle_termination(signum: int, _frame: object) -> None:
    raise KeyboardInterrupt(f"received termination signal {signum}")


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_termination)
    parser = argparse.ArgumentParser(description="Historical chess livestream")
    parser.add_argument("--schedule-at",
                        help="Schedule in ISO-8601 with timezone, then stream at that time")
    parser.add_argument("--privacy", choices=("private", "unlisted", "public"),
                        default="private")
    parser.add_argument("--max-games", type=int,
                        default=int(os.getenv("MAX_GAMES", "0")),
                        help="Stop cleanly after this many completed games; 0 means unlimited")
    parser.add_argument("--max-runtime-seconds", type=float,
                        default=float(os.getenv("MAX_STREAM_SECONDS", "0")),
                        help="Stop at the next game boundary after this runtime; 0 means unlimited")
    parser.add_argument(
        "--record-preview",
        type=Path,
        help="Record a local landscape MP4 without requiring YouTube RTMP keys",
    )
    parser.add_argument("--live-username", default=os.getenv("LIVE_USERNAME", "").strip(),
                        help="Fetch a live game for this Chess.com or Lichess username")
    parser.add_argument("--live-source", choices=("lichess", "chesscom", "both"),
                        default=os.getenv("LIVE_SOURCE", "both"),
                        help="Live-game provider")
    parser.add_argument("--live", action="store_true",
                        help="Follow a live game instead of the historical playlist")
    args = parser.parse_args()
    if args.max_games < 0 or args.max_runtime_seconds < 0:
        parser.error("game and runtime limits must be zero or greater")
    if args.schedule_at and args.record_preview:
        parser.error("--schedule-at cannot be combined with --record-preview")

    try:
        settings = Settings.from_env(require_stream_url=not bool(args.record_preview))
        if not args.record_preview:
            validate_rtmp_destination(settings.youtube_rtmp_url)
            if settings.youtube_vertical_rtmp_url:
                validate_rtmp_destination(settings.youtube_vertical_rtmp_url)
        if args.live:
            if not args.live_username:
                parser.error("--live-username is required with --live")
            run_live_game(
                settings, args.live_username, args.live_source,
                max_runtime_seconds=args.max_runtime_seconds,
            )
            return
        paths = game_files()
        if not paths:
            raise ValueError(f"No historical PGN files found in {GAME_DIR}")
        seen = cached_game_signatures()
        first_path = fetch_archive_game(seen) or paths[0]
        if first_path in paths:
            remember_game_signature(game_signature(load_game(first_path)))
        first = prepare_game(first_path, analyze=False)
    
        if args.schedule_at:
            scheduled_at = datetime.fromisoformat(args.schedule_at.replace("Z", "+00:00"))
            if scheduled_at.tzinfo is None:
                raise ValueError("--schedule-at must include a timezone")
            title, description = make_metadata(
                title=first.title,
                white=first.white,
                black=first.black,
                event=first.game.headers.get("Event", first.title),
                site=first.game.headers.get("Site", "Chess archive"),
                year=first.game.headers.get("Date", "").split(".", 1)[0],
            )
            first = replace(first, title=title, youtube_title=title, description=description)
            thumbnail = Path(os.getenv("THUMBNAIL_OUTPUT", "/output/chesscast-thumbnail.png"))
            create_thumbnail(thumbnail, first.title, first.white, first.black,
                             first.game.board(), first.subtitle)
            stream_key = settings.youtube_rtmp_url.rsplit("/", 1)[-1]
            url = schedule_broadcast(
                stream_key=stream_key,
                title=title,
                description=description,
                scheduled_at=scheduled_at,
                thumbnail=thumbnail,
                privacy=args.privacy,
            )
            logger.info("Scheduled YouTube broadcast: %s", url)
            while datetime.now(timezone.utc) < scheduled_at.astimezone(timezone.utc):
                time.sleep(min(60, (scheduled_at - datetime.now(scheduled_at.tzinfo)).total_seconds()))
    
        run_playlist(settings, paths, first, max_games=args.max_games,
                     max_runtime_seconds=args.max_runtime_seconds,
                     record_preview=args.record_preview,
                     bundled_only=False)
    finally:
        clear_downloaded_game_cache()


if __name__ == "__main__":
    main()
