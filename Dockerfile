FROM python:3.11-slim-trixie
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt requirements-push.txt pcpartpicker-no-deps.txt ./
RUN pip install --no-cache-dir --require-hashes -r requirements.txt \
    && pip install --no-cache-dir --require-hashes -r requirements-push.txt \
    && pip install --no-cache-dir --no-deps -r pcpartpicker-no-deps.txt
COPY . .
RUN useradd --create-home --uid 10001 appuser \
    && chown -R appuser:appuser /app
USER appuser
ENV PORT=5000
CMD gunicorn app:app --workers 1 --threads 4 --bind 0.0.0.0:$PORT --timeout 300