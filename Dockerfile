FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ADDRESSBOOK_DATA_DIR=/data

WORKDIR /app

RUN useradd --create-home --uid 1000 appuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY addressbook ./addressbook
COPY samples ./samples
COPY scripts ./scripts

RUN mkdir -p /data /data/backups \
    && chown -R appuser:appuser /data \
    && chmod +x /app/scripts/entrypoint.sh

USER appuser

EXPOSE 8000
CMD ["/app/scripts/entrypoint.sh"]
