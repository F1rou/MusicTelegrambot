FROM python:3.11-slim

# Устанавливаем системный FFmpeg (на случай, если понадобится)
RUN apt-get update && apt-get install -y ffmpeg

# Создаем рабочую папку
WORKDIR /app

# Копируем файл с зависимостями и устанавливаем их
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Копируем остальные файлы (main.py, куки и т.д.)
COPY . .

# Запускаем бота
CMD ["python", "main.py"]