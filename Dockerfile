FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
    && pip install --no-cache-dir -r requirements.txt \
    && apt-get purge -y --auto-remove gcc libc6-dev \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir data && chown 10001:10001 data
COPY --chown=10001:10001 app.py mapping.py queue_store.py worker.py source_reader.py user_session.py media_transfer.py watermark.py scheduler.py backup.py ./
COPY --chown=10001:10001 assets ./assets
USER 10001:10001
CMD ["python","-u","app.py"]
