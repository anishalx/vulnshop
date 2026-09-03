FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update -o Acquire::Retries=3 \
    && apt-get install -y --no-install-recommends --fix-missing \
    iputils-ping \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py seed.py flags_data.py entrypoint.sh ./
COPY templates/ templates/
COPY static/ static/
COPY files/ files/

RUN mkdir -p /data /app/files && chmod +x entrypoint.sh

EXPOSE 5000

ENTRYPOINT ["./entrypoint.sh"]
