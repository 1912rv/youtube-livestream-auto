FROM python:3.12-slim

ENV PYTHONPATH=/app/src \
    PYTHONUNBUFFERED=1 \
    STREAM_LAYOUT=vertical \
    HISTORICAL_GAME_DIR=/games \
    CHESSCAST_PLAYER_DIR=/app/assets/players \
    CHESSCAST_BACKGROUND=/app/assets/chess_live_thumbnail.png \
    PIPER_MODEL=/opt/piper/en_US-lessac-medium.onnx \
    GPT_BROWSER_PROFILE=/output/gpt-profile

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ffmpeg stockfish libcairo2 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt
RUN python -m playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /opt/piper \
    && curl -fsSL "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/lessac/medium/en_US-lessac-medium.onnx" \
        -o /opt/piper/en_US-lessac-medium.onnx \
    && curl -fsSL "https://huggingface.co/rhasspy/piper-voices/resolve/v1.0.0/en/en_US/lessac/medium/en_US-lessac-medium.onnx.json" \
        -o /opt/piper/en_US-lessac-medium.onnx.json
COPY src ./src
COPY games /games
COPY assets ./assets
RUN mkdir -p /output

CMD ["python", "-m", "chesscast.main"]