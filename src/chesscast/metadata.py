from __future__ import annotations


def make_metadata(
    *, title: str, white: str, black: str, event: str, site: str, year: str,
) -> tuple[str, str]:
    fallback_title = f"{title}: {white} vs {black} ({year})"[:100]
    fallback_description = (
        f"Replay of {event}, featuring {white} as White and {black} as Black.\n\n"
        f"Played at {site} in {year}. This archived PGN is replayed on an original "
        "chessboard graphic with Stockfish move-quality analysis and instrumental "
        "background music. It is a historical game replay, not a live tournament game.\n\n"
        "Move-quality labels are engine estimates and may differ from human analysis."
    )

    return fallback_title, fallback_description
