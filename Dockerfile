# Reddit RSS feed generator.
FROM python:3.15-slim

WORKDIR /app
RUN pip install --no-cache-dir "markdown-it-py>=4.4.0"

COPY app.py .

ENV HOST=0.0.0.0 PORT=8000 \
    PYTHONUNBUFFERED=1
EXPOSE 8000

USER nobody
CMD ["python", "app.py"]
