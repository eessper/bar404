FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    DB_PATH=/data/lounge.db \
    ALLOW_DEMO_TIPS=false \
    MIN_MESSAGE_INTERVAL_SEC=8 \
    MAX_CONSECUTIVE_MESSAGES=2

WORKDIR /app
COPY main.py ./
COPY server ./server
COPY public ./public

RUN mkdir -p /data && useradd -r -u 10001 lounge && chown -R lounge:lounge /app /data
USER lounge

EXPOSE 8080
VOLUME ["/data"]

CMD ["python3", "main.py"]
