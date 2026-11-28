FROM python:3.11-slim-bookworm

# Оптимизация памяти для слабых серверов
ENV PYTHONUNBUFFERED=1
ENV MALLOC_ARENA_MAX=2

# Устанавливаем системные зависимости, FFmpeg и среду Deno для yt-dlp
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    build-essential \
    curl \
    unzip \
    && rm -rf /var/lib/apt/lists/*

# Устанавливаем Deno (среда выполнения JavaScript для yt-dlp)
RUN curl -fsSL https://deno.land/install.sh | sh
ENV DENO_INSTALL="/root/.deno"
ENV PATH="${DENO_INSTALL}/bin:${PATH}"

WORKDIR /app

COPY requirements.txt .
# Устанавливаем зависимости и принудительно обновляем yt-dlp
RUN pip install --no-cache-dir -r requirements.txt && \
    pip install -U --no-cache-dir yt-dlp

COPY . .

CMD ["python", "main.py"]
