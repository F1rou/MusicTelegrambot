FROM python:3.11-slim-bookworm

# Оптимизация памяти для слабых серверов
ENV PYTHONUNBUFFERED=1
ENV MALLOC_ARENA_MAX=2

# Устанавливаем системные зависимости, FFmpeg и curl для Deno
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
# Устанавливаем зависимости, обновляем yt-dlp и ставим решатель задач EJS
RUN pip install --no-cache-dir -r requirements.txt && \
    pip install -U --no-cache-dir yt-dlp yt-dlp-ejs

COPY . .

# Настраиваем yt-dlp на использование Deno и удаленного скрипта EJS
RUN mkdir -p /root/.config/yt-dlp && \
    echo "--js-runtimes deno" > /root/.config/yt-dlp/config && \
    echo "--remote-components ejs:github" >> /root/.config/yt-dlp/config

CMD ["python", "main.py"]
