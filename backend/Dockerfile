FROM python:3.12-alpine

ENV PYTHONDONTWRITEBYTECODE=1

RUN apk add --no-cache \
    ffmpeg \
    aria2 \
    ca-certificates \
    tzdata

RUN addgroup -g 1000 -S appuser \
    && adduser -u 1000 -S -G appuser -h /app appuser

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY adapters.py app.py bili_vip.py /app/
COPY static/ /app/static/

RUN mkdir -p /data/downloads /data/secrets \
    && chown -R 1000:1000 /app /data

USER 1000:1000

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)" || exit 1

CMD ["python3", "-B", "/app/app.py"]
