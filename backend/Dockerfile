# syntax=docker/dockerfile:1
FROM node:22-slim AS frontend-build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

FROM python:3.12-slim AS runtime
ARG GIT_COMMIT=unknown
ENV PROPOSER_GIT_COMMIT=$GIT_COMMIT
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium fonts-liberation \
    && rm -rf /var/lib/apt/lists/*
COPY backend/pyproject.toml ./
RUN pip install --no-cache-dir -e .
COPY backend/app ./app
# The migrations the app runs at startup (app.core.db.alembic_config finds /app/alembic.ini beside /app/app).
COPY backend/alembic.ini ./
COPY backend/alembic ./alembic
COPY backend/scripts ./scripts
COPY hermes ./hermes
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM runtime AS test
# REPO_ROOT / "assets" resolves to /assets in-image (the runtime stage gets it from the compose mount).
COPY assets /assets
COPY mcp-server ./mcp-server
RUN pip install --no-cache-dir -e ".[dev]" -e "./mcp-server[dev]"
COPY backend/tests ./tests
# The Hermes container overlay's tests parse both compose files (nonsecret).
COPY docker-compose.yml docker-compose.hermes.yml ./
COPY --from=frontend-build /app/dist /frontend-dist
ENV FRONTEND_DIST=/frontend-dist PIPELINE_DATABASE_URL="" GENERATED_DOCUMENTS_DIR=/tmp/generated CLIENT_ASSETS_DIR=/tmp/client_assets
CMD ["bash", "scripts/check-in-image.sh"]
