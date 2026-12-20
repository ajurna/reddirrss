# Reddit RSS feed generator — no third-party dependencies, stdlib only.
FROM python:3.15-slim

WORKDIR /app
COPY app.py .

ENV HOST=0.0.0.0 PORT=8000 \
    PYTHONUNBUFFERED=1
EXPOSE 8000

USER nobody
CMD ["python", "app.py"]
