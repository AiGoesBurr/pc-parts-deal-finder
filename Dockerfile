FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt requirements-pcpp.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && pip install --no-cache-dir --no-deps -r requirements-pcpp.txt
COPY . .
ENV PORT=5000
CMD gunicorn app:app --workers 1 --threads 4 --bind 0.0.0.0:$PORT --timeout 300