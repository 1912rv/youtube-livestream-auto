from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

DEFAULT_INGEST_URL = "rtmp://a.rtmp.youtube.com/live2"


def _resolve_rtmp_url(value: str, ingest_url: str) -> str:
    value = value.strip()
    if not value:
        return ""
    if not value.lower().startswith(("rtmp://", "rtmps://")):
        value = f"{ingest_url}/{value}"

    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"rtmp", "rtmps"} or not parsed.hostname:
        raise ValueError(f"Invalid RTMP destination: {value}")
    publish_path = parsed.path.strip("/")
    if (
        not publish_path
        or (
            parsed.hostname.lower().endswith("rtmp.youtube.com")
            and publish_path.lower() == "live2"
        )
    ):
        raise ValueError(
            "RTMP destination must include a stream key or publish path"
        )
    return value


def validate_rtmp_destination(rtmp_url: str, *, timeout: float = 10.0) -> None:
    parsed = urlparse(rtmp_url)
    port = parsed.port or (443 if parsed.scheme.lower() == "rtmps" else 1935)
    try:
        with socket.create_connection((parsed.hostname, port), timeout=timeout):
            pass
    except OSError as error:
        raise RuntimeError(
            f"RTMP endpoint for {parsed.hostname} is not reachable"
        ) from error


@dataclass(frozen=True)
class Settings:
    youtube_rtmp_url: str
    youtube_vertical_rtmp_url: str | None
    music_file: str
    music_volume: float

    @classmethod
    def from_env(cls, *, require_stream_url: bool = True) -> "Settings":
        load_dotenv()
        ingest_url = os.getenv("YOUTUBE_STREAM_URL", DEFAULT_INGEST_URL).rstrip("/")
        primary_value = (
            os.getenv("YOUTUBE_STREAM_KEY", "").strip()
            or os.getenv("YOUTUBE_RTMP_URL", "").strip()
        )
        if not primary_value and require_stream_url:
            raise ValueError("Set YOUTUBE_STREAM_KEY or YOUTUBE_RTMP_URL in .env")
        rtmp_url = ""
        if primary_value:
            rtmp_url = _resolve_rtmp_url(primary_value, ingest_url)

        vertical_value = os.getenv("YOUTUBE_VERTICAL_RTMP_URL", "").strip()
        vertical_ingest = os.getenv("YOUTUBE_VERTICAL_STREAM_URL", ingest_url).rstrip("/")
        vertical_rtmp_url = None
        if vertical_value:
            vertical_rtmp_url = _resolve_rtmp_url(vertical_value, vertical_ingest)
            if rtmp_url == vertical_rtmp_url:
                raise ValueError(
                    "Landscape and vertical RTMP destinations must use separate stream keys"
                )

        default_music = (
            Path(__file__).resolve().parents[2] / "assets" / "chesscast_theme.wav"
        )
        music_file = Path(os.getenv("MUSIC_FILE", str(default_music))).expanduser()
        if not music_file.is_file():
            raise ValueError(f"MUSIC_FILE does not point to a readable file: {music_file}")
        music_volume = float(os.getenv("MUSIC_VOLUME", "0.12"))
        if not 0 <= music_volume <= 1:
            raise ValueError("MUSIC_VOLUME must be between 0 and 1")
        return cls(str(rtmp_url), vertical_rtmp_url, str(music_file), music_volume)
