FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 jobbot \
    && useradd --system --uid 10001 --gid 10001 --home-dir /app --shell /usr/sbin/nologin jobbot \
    && install -d -o jobbot -g jobbot -m 0700 /app/data

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 JOBBOT_DB=/app/data/jobs.sqlite3
COPY jobbot ./jobbot
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY preferences.json ./
USER 10001:10001
CMD ["python", "-m", "jobbot", "serve"]
