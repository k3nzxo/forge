FROM python:3.12-slim
# git + Node + Claude Code for the workshop, Inter (DejaVu as fallback) for the images
RUN apt-get update \
 && apt-get install -y --no-install-recommends git nodejs npm fonts-dejavu-core fonts-inter ca-certificates \
 && npm install -g @anthropic-ai/claude-code \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 -d /home/forge forge
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DISABLE_AUTOUPDATER=1 HOME=/home/forge
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY forge ./forge
COPY assets ./assets
COPY projects.json .
CMD ["python", "-m", "forge"]
