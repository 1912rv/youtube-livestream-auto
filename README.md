# youtube-livestream-auto

## Chesscast Live

Chesscast continuously streams archived chess games with a centered board, player portraits, and instrumental background music. Before each game finishes, it loads and analyzes the next PGN and looks for public-domain or CC0 player portraits on Wikimedia Commons. The encoder and music remain active during game changes. Stockfish supplies lightweight best/good/brilliant/inaccuracy/mistake/blunder heuristics; these are not Chess.com's proprietary move ratings. The first six plies (the first three full moves) are marked as opening-book moves.

Each landscape and portrait FFmpeg process runs independently of the game loop. Encoders restart after RTMP/process failures with exponential backoff and monitor FFmpeg output progress for stalls. Shutdown closes the video input so FFmpeg can flush the stream before it exits. Logs are emitted as JSON. Set `STOCKFISH_MOVE_TIMEOUT_SECONDS` and `STOCKFISH_GAME_ANALYSIS_TIMEOUT_SECONDS` to bound engine work, `GAME_LOAD_TIMEOUT_SECONDS` to bound archive fetching, and `INTER_GAME_TRANSITION_SECONDS` to tune the final-position recap duration.

### Optional spoken game reviews

The bundled Piper neural voice (`en_US-lessac-medium`) can narrate PGN-grounded game reviews without an API or sign-in. With `ENABLE_SPOKEN_ANALYSIS=false` (the default), local Stockfish/Piper reviews are used for live streams and local recordings; they include opening moves, notable engine labels, significant available evaluation swings, and detected tactical finishes. `PIPER_LENGTH_SCALE` adjusts speaking rate (higher is slower; default `0.95`). The recap remains on screen until the narration finishes, with a five-second minimum transition. Move-by-move narration adds time according to each spoken line; actual duration depends on the game and synthesis speed. ChatGPT website reviews are optional: set `ENABLE_SPOKEN_ANALYSIS=true` to request one through headless Chromium. No OpenAI API is used. ChatGPT receives the PGN plus move-aligned critical-move labels and available Stockfish evaluation swings, and is asked for a 250–350 word review of plans, turning points, and the finish. If the browser review fails, Chesscast falls back to local narration. Deeper reviews can lengthen the between-game recap. ChatGPT browser reviews submit the game's moves, player names, result, and Stockfish heuristic estimates through your signed-in browser session; do not use this with games or account data you are not allowed to share. Review wording distinguishes engine estimates from human annotations. `SPOKEN_ANALYSIS_WAIT_SECONDS` limits how long the intermission waits, `GPT_REVIEW_TIMEOUT_SECONDS` bounds browser interaction, and `VOICE_VOLUME` controls narration level.

The browser profile contains a sensitive login session. Keep it private and out of source control. Confirm that this browser use is allowed by ChatGPT's current terms. It relies on website UI selectors and may break when the site changes. On a computer with a graphical desktop, install the project requirements and Chromium, then sign in normally once:

```sh
pip install -r requirements.txt
python -m playwright install chromium
mkdir -p output
GPT_BROWSER_PROFILE="$PWD/output/gpt-profile" PYTHONPATH=src \
  python -m chesscast.spoken_analysis --login
```

The login command opens a headed browser; complete sign-in yourself and return to the terminal. Do not provide your password to the program. Mount that same profile directory at `/output/gpt-profile` when running the Docker image, then enable spoken analysis in `.env`. The first login cannot be performed headlessly. Login challenges, CAPTCHA, or a changed ChatGPT website UI are not bypassed; browser automation can stop working when the website changes. The hosted GitHub Actions workflow does not enable spoken reviews because its temporary runners do not have your authenticated browser profile.

The broadcast includes a White/Black advantage indicator with evaluation and mate scores, up to the last eight half-moves, PGN opening and game-phase labels, turn and move number, and an explicit **Now Playing** matchup. After each game, the always-on encoders switch to a dedicated recap scene with the final position and result, a key move (or a clear no-tag fallback), an engine-estimate summary, and an **Up Next** matchup; the next game then starts automatically without restarting either stream. Move-quality tags and their board badges are explicitly presented as **engine estimates**, not authoritative human annotations. Player names come from the PGN. Country flags are shown only when the PGN supplies a recognized player-country tag; they are never inferred from names. When a valid country is present, its flag is downloaded and cached under `output/player-flags`. This repository does not currently integrate YouTube live chat, so viewer move submissions/countdowns and chat-based leaderboards are not enabled. Shorts clipping and channel-level content-pillar scheduling also remain separate publishing workflows.

Each move receives a short animated path from its source square to its destination square, followed by the move badge and the on-screen engine estimate. A subtle board-click sound accompanies moves; checks and checkmates use distinct two-tone and chord effects.

The default soundtrack is an original, calm piano loop with a light arpeggio, kept below the voice. Set `MUSIC_FILE` to use a different local audio track. When PGN `WhiteCountry` or `BlackCountry` values contain a recognized country code or supported country name, Chesscast caches and displays the matching flag; missing or unrecognized country metadata is left blank rather than guessed.

Each game now opens with a spoken introduction using available PGN details such as event, players, year, site, and opening. The starting board is held for two seconds before the introduction stage; move narration is prepared in parallel so it does not hold up the opening. The board remains on the starting position until the introduction finishes. Short, varied move-by-move lines then describe the position in natural language, with restrained, clearly qualified Stockfish callouts on notable moves. The board holds on each move while its line plays; the full-game spoken recap follows at the end. Piper remains a synthetic voice, so the wording is more conversational but is not a human recording.

## Run

Keep `.env` private. `YOUTUBE_RTMP_URL` (or `YOUTUBE_STREAM_KEY`) is the landscape stream key; `YOUTUBE_VERTICAL_RTMP_URL` is a separate vertical stream key. The two keys must not be identical. Both default to YouTube's primary ingest server. Set `YOUTUBE_STREAM_URL` or `YOUTUBE_VERTICAL_STREAM_URL` only if Studio gives a different ingest server. Full RTMP URLs must include a stream key after the ingest path. The app sends the same game, move labels, music, and next-game preview to both outputs, rendering 1280x720 landscape and 720x1280 portrait independently.

Audio starts with the first video frame and is paced against a monotonic clock to limit drift. The bundled five-minute theme is kept soft, lightly filtered, and automatically ducked under spoken reviews; adjust `MUSIC_VOLUME` in `.env` if needed (default `0.12`). Set `MUSIC_FILE` to override the bundled theme.

```sh
docker build -t chesscast:local .
docker run -d --name chesscast-live --restart unless-stopped \
  --env-file .env \
  -v "$PWD/output:/output" \
  chesscast:local
```

Stop the stream with `docker stop chesscast-live`. The generated YouTube thumbnail is written to `output/chesscast-thumbnail.png` at 1280x720. The live encoder sends native 720x1280 portrait video by default, with the board, move labels, player portraits, and next-game information composed for a phone screen. Set `STREAM_LAYOUT=landscape` to send 1280x720 landscape video instead. Native portrait input is intended for YouTube's vertical live/Shorts discovery feed; Auto-crop is not a substitute for portrait output.

### Record a local two-game preview

This records the two bundled games, with spoken game analysis in each recap, to an MP4 without RTMP keys or a YouTube broadcast. Each move remains on screen for at least 15 seconds, with voice narration taking precedence when it is longer.

```sh
docker build -t chesscast:local .
mkdir -p output
docker run --rm --init \
  -e HISTORICAL_MOVE_DELAY=10 \
  -e INTER_GAME_TRANSITION_SECONDS=5 \
  -v "$PWD/output:/output" \
  chesscast:local python -m chesscast.main \
    --record-preview /output/two-game-preview.mp4 --max-games 2
```

Open `output/two-game-preview.mp4` to see the first game, recap, next-game introduction, and second game.

## YouTube Vertical Live Setup

Before starting the encoder, schedule a new stream from YouTube Studio's **Manage** page. Open its vertical layout editor and select/customize a preset, turn **Auto-start** off, and set visibility to **Public** if it should be discoverable in the Shorts feed. The encoder outputs SDR BT.709 (`yuv420p`) with no HDR metadata. Once the event is configured, start the container and wait for the preview/ingestion status in Studio, then press **Go Live** there; the publisher will not auto-start the broadcast.

The bundled portrait credits are in [assets/players/ATTRIBUTION.md](assets/players/ATTRIBUTION.md). The historical PGNs are in `games/`; clock times are not shown unless they are present in a source PGN.

At startup and before each handoff, Chesscast fetches an unseen game from public collections. It first checks Magnus Carlsen's three newest public Chess.com monthly archives (`magnuscarlsen`) and selects the newest unseen game, then falls back to the bundled static archive, prioritizing world champions Kasparov, Karpov, Anand, Ding, Kramnik, Fischer, Capablanca, Alekhine, Tal, Botvinnik, Lasker, and Spassky, then Morphy and Anderssen. Set `MAGNUS_CHESSCOM_USERNAME` to a different public Chess.com username if needed. Downloaded PGNs are cached under `output/historical-games`; only the four most recently fetched game files are retained. A small `output/historical-games.seen` file stores hashes only so games are not repeated across restarts. The static fallback archive is [`kinairi/chess-data`](https://github.com/kinairi/chess-data), licensed GPL-3.0. Set `HISTORICAL_PGN_URLS` to a comma-separated list of HTTPS PGN URLs to override the default sources. If all archive sources are unavailable or exhausted, Chesscast falls back to bundled games.

## YouTube Metadata And Scheduling

Scheduling creates an accurate template title and description, uploads the generated thumbnail, binds the existing reusable stream, then waits and starts publishing at the scheduled time. It requires YouTube Data API v3 enabled in a Google Cloud project and a Desktop OAuth client authorized for the channel. Download its JSON as `client_secret.json`; keep it out of source control.

Stop the immediate livestream before scheduling another broadcast on the same stream key. Run the scheduling process in the foreground so it can wait for the start time and publish the stream:

```sh
docker stop chesscast-live
docker run --rm --name chesscast-scheduled --env-file .env \
  -v "$PWD/output:/output" \
  -v "$PWD/client_secret.json:/app/client_secret.json:ro" \
  -p 127.0.0.1:8080:8080 \
  chesscast:local --schedule-at 2026-10-02T18:00:00Z --privacy private
```

On first use, authorize the channel using the URL printed in the container logs; the OAuth callback uses port 8080. Keep the process running until the scheduled time. YouTube may still require channel verification or a one-time Studio confirmation.

## GitHub Actions

The daily workflow runs at 18:00 Asia/Kolkata (12:30 UTC), streams up to 100 complete games to both configured RTMP keys, and stops the encoders after a final game's moves. A 5.5-hour graceful runtime limit prevents the 6-hour hosted-runner timeout from interrupting a game. Add `YOUTUBE_RTMP_URL` and `YOUTUBE_VERTICAL_RTMP_URL` as repository Actions secrets. The workspace must be pushed to a GitHub repository before its scheduled workflow can run. The action does not create or transition YouTube broadcasts; schedule/configure both Studio events and enable Auto-stop there. Auto-stop is also enabled by the local OAuth scheduler.

Suggested stream title: **World Chess Champions Replayed Live | Carlsen, Kasparov & Engine Move Ratings**. The games are archived replays, not live tournament games.
