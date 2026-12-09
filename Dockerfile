FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .

ENV HOST=0.0.0.0 \
    PORT=8002 \
    DATA_DIR=/app/data \
    COOKIE_SECURE=true

EXPOSE 8002
VOLUME ["/app/data"]

CMD ["python", "run.py"]
