# syntax=docker/dockerfile:1
FROM python:3.12-slim

# lite (default): regex PII + Gemini embeddings (small).  full: Presidio + spaCy + fastembed.
ARG VARIANT=lite
# Runtime defaults must match what the variant installs: lite has no Presidio/fastembed.
# The full build passes PII_MODE=presidio EMBED_BACKEND=fastembed (see docker-compose.yml).
ARG PII_MODE=regex
ARG EMBED_BACKEND=gemini
ENV PII_MODE=${PII_MODE} EMBED_BACKEND=${EMBED_BACKEND}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    FASTEMBED_CACHE_DIR=/srv/.cache/fastembed \
    TLDEXTRACT_CACHE=/srv/.cache/tldextract TLDEXTRACT_CACHE_TIMEOUT=5
WORKDIR /srv

COPY requirements.txt requirements-lite.txt ./
RUN if [ "$VARIANT" = "full" ]; then \
        pip install -r requirements.txt && python -m spacy download en_core_web_sm ; \
    else \
        pip install -r requirements-lite.txt ; \
    fi

RUN useradd --create-home --uid 10001 appuser && mkdir -p /srv/.cache/fastembed
# bake the embedding model and the public-suffix list (Presidio's email recognizer uses
# tldextract) into the image, so pods never hit the network at startup (full only)
RUN if [ "$VARIANT" = "full" ]; then \
        python -c "from fastembed import TextEmbedding; TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/srv/.cache/fastembed')" && \
        python -c "import tldextract; tldextract.extract('warmup@example.com')" ; \
    fi

COPY app ./app
COPY config ./config
COPY mock_llm ./mock_llm
RUN chown -R appuser:appuser /srv
USER appuser

ENV PORT=8000 WEB_CONCURRENCY=1
EXPOSE 8000
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers ${WEB_CONCURRENCY} --proxy-headers --forwarded-allow-ips='*' --timeout-graceful-shutdown 20 --timeout-keep-alive 75"]
