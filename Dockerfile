FROM python:3.12-slim
# git + Node + Claude Code for the workshop, Inter (DejaVu as fallback) for the images,
# ffmpeg + headless Chromium (Playwright) so workers can run a project locally and look at it (`look`, forge/look.py)
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN apt-get update \
 && apt-get install -y --no-install-recommends git nodejs npm ffmpeg fonts-dejavu-core fonts-inter fonts-noto-color-emoji ca-certificates \
 && npm install -g @anthropic-ai/claude-code \
 && npm cache clean --force \
 && pip install --no-cache-dir playwright==1.66.0 \
 && playwright install --with-deps --only-shell chromium \
 && chmod -R a+rX /ms-playwright \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 -d /home/forge forge \
 && mkdir -p /work && chown forge:forge /work \
 && printf '#!/bin/sh\nexec python -m forge.look "$@"\n' > /usr/local/bin/look && chmod 755 /usr/local/bin/look
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DISABLE_AUTOUPDATER=1 HOME=/home/forge PYTHONPATH=/app
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY forge ./forge
COPY assets ./assets
COPY projects.json .
CMD ["python", "-m", "forge"]
