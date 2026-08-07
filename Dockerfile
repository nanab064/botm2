FROM python:3.11-slim

# Instalacja FFmpeg i zależności
RUN apt-get update && apt-get install -y ffmpeg && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# Wystawiamy port (Render sam przypisze odpowiedni)
EXPOSE 8080

CMD ["python", "main.py"]