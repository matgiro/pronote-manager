FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PRONOTE_CONFIG=/config/config.yaml PRONOTE_DATA_DIR=/data TZ=Europe/Paris \
    HOME=/data/claude-home CLAUDE_BIN=/usr/local/bin/claude

# Claude Code (claude -p) pour résumer les discussions avec l'abonnement Claude, comme Rameur
RUN apt-get update -qq \
 && apt-get install -y -qq --no-install-recommends nodejs npm ca-certificates \
 && npm install -g --silent @anthropic-ai/claude-code \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/*

# Claude Code (résumés IA avec le jeton `claude setup-token`)
RUN apt-get update && apt-get install -y --no-install-recommends nodejs npm \
    && npm install -g @anthropic-ai/claude-code \
    && rm -rf /var/lib/apt/lists/* /root/.npm
ENV HOME=/data/claude-home

WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app

RUN useradd --system --uid 1000 pronote && mkdir -p /data /config && chown pronote /data
USER pronote

EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"
CMD ["uvicorn", "app.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
