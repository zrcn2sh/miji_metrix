# Miji-Metrix — 실행기·텔레그램 봇·스캐너/애널리스트(동일 이미지)
FROM python:3.12-slim-bookworm

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /app/data

# 기본 CMD는 compose에서 덮어씀
CMD ["python", "agents/executor/executor.py"]
