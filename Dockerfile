FROM python:3.13-slim

# Install ffmpeg (video processing + fallback downloads)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python dependencies first so Docker can cache this layer
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Make N_m3u8DL-RE executable
RUN chmod +x binary/N_m3u8DL-RE

CMD ["python", "-m", "app"]
