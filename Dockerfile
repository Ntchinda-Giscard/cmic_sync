# Image de l'intergiciel (remplace le service Windows de la spécification) : interface d'administration
# sur le port 8080 + traitement en arrière-plan. Sa base SQLite est dans le volume /data.
FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.10.8 /uv /usr/local/bin/uv

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    APP_DB_PATH=/data/cmic_sync.db \
    WEB_HOST=0.0.0.0 \
    WEB_PORT=8080

WORKDIR /app

# Dépendances d'abord : couche réutilisée tant que uv.lock ne change pas.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY README.md alembic.ini ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

RUN useradd --system --uid 10001 --no-create-home cmic \
    && mkdir /data && chown cmic /data
USER cmic
VOLUME ["/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4)"]

ENTRYPOINT ["cmic-sync"]
CMD ["serve"]
