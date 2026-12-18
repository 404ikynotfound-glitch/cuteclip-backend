# Gunakan Python 3.11 versi slim agar ukuran image ringan dan cepat
FROM python:3.11-slim

# Instal FFmpeg dan dependensi sistem yang dibutuhkan yt-dlp & Whisper
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Atur folder kerja di dalam container
WORKDIR /app

# Salin dan instal dependensi Python terlebih dahulu (lebih efisien untuk cache)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Salin kode backend FastAPI ke dalam container
COPY backend_api.py .

# Buat folder penyimpanan sementara hasil klip
RUN mkdir -p storage/cuteclips

# Port default yang digunakan FastAPI / Uvicorn
EXPOSE 8000

# Jalankan server API CuteClip AI
CMD ["uvicorn", "backend_api:app", "--host", "0.0.0.0", "--port", "8000"]