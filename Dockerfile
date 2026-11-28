FROM python:3.11-slim-bookworm

# Оптимизация памяти для слабых серверов
ENV PYTHONUNBUFFERED=1
ENV MALLOC_ARENA_MAX=2

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
# Устанавливаем зависимости и принудительно обновляем yt-dlp до последней версии
RUN pip install --no-cache-dir -r requirements.txt && \
    pip install -U --no-cache-dir yt-dlp

COPY . .

CMD ["python", "main.py"]
