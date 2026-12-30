FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DIGEST_DATA_DIR=/data \
    DIGEST_HOST=0.0.0.0 \
    DIGEST_CALLBACK_HOST=0.0.0.0

WORKDIR /app

COPY pyproject.toml ./
RUN python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml', 'rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY digest ./digest
RUN pip install --no-cache-dir --no-deps . \
    && useradd --create-home --shell /usr/sbin/nologin digest \
    && mkdir -p /data \
    && chown digest:digest /data \
    && chmod 700 /data

USER digest
EXPOSE 8000

CMD ["python", "-m", "digest", "serve"]
