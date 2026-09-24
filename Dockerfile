FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# tzdata: TZ (set in fly.toml) decides what "today" is for the page and the sync.
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY polar polar
COPY training training
COPY static static
COPY templates templates

EXPOSE 8080
# The tables are created at start, not at build: the volume holding the
# database is only mounted when the machine runs.
CMD ["sh", "-c", "python -m training.db init && exec gunicorn --bind 0.0.0.0:8080 --workers 2 --timeout 120 --access-logfile - training.web:app"]
