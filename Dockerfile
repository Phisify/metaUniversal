FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

# System packages first: libatomic1 is needed by Playwright's bundled Node, ffmpeg makes the static reels.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 fonts-inter ffmpeg \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install -r requirements.txt \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY . .
CMD ["python", "-m", "engine.main", "schedule"]
