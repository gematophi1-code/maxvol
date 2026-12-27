FROM python:3.13.12-slim-bookworm

# ffmpeg нужен для проигрывания, libopus — для голоса Discord
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg libopus0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# bgutil-ytdlp-pot-provider: плагин yt-dlp для PO-токенов (работает в паре с контейнером bgutil)
RUN pip install --no-cache-dir -r requirements.txt bgutil-ytdlp-pot-provider==2.0.2

# launcher.py, telegram_panel.py, vps.py snapshot_vps.py and release_control.py run only on the host.
COPY bot.py audio.py youtube_session.py spotify.py vk_music.py monitor.py usage_stats.py resources.py recovery.py monitor.html docker-entrypoint.sh ./
RUN chmod +x docker-entrypoint.sh \
    && useradd --create-home --uid 1000 bot \
    && mkdir -p downloads logs && chown bot:bot downloads logs
USER bot

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    FFMPEG_PATH=ffmpeg
ENTRYPOINT ["./docker-entrypoint.sh"]
