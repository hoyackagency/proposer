# syntax=docker/dockerfile:1
FROM node:22-slim AS frontend-build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
# Sign-in for the built site (frontend/src/auth/supabase.ts). Both are public values; unset builds a site without a
# sign-in screen, for an API that asks for none.
ARG VITE_SUPABASE_URL=""
ARG VITE_SUPABASE_ANON_KEY=""
ENV VITE_SUPABASE_URL=$VITE_SUPABASE_URL VITE_SUPABASE_ANON_KEY=$VITE_SUPABASE_ANON_KEY
RUN npm run build

# northstar-auth is on no package index: this stage makes a wheel of it from the private northstar-spine repo, and
# the stages below install that wheel with pip (--find-links). The build needs a token that can read the repo, and it
# takes it only as the BuildKit secret `spine_token`, never as a build argument (an argument is kept in the image
# history on the machine that built it):
#
#     SPINE_READ_TOKEN=$(gh auth token) docker build --secret id=spine_token,env=SPINE_READ_TOKEN -f backend/Dockerfile .
#     SPINE_READ_TOKEN=$(gh auth token) docker compose build backend   # docker-compose.yml maps the variable to the secret
#
# The token is used by one RUN of this stage, which no served image is made from.
FROM python:3.12-slim AS spine
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
# Moves with the pin in backend/pyproject.toml.
ARG NORTHSTAR_AUTH_REF=auth-v0.4.0
# GIT_CONFIG_* is git configuration for this one command: nothing is written to disk.
RUN --mount=type=secret,id=spine_token \
    token="$(cat /run/secrets/spine_token 2>/dev/null || true)" \
    && if [ -z "$token" ]; then \
         echo "No token for northstar-spine: pass the BuildKit secret spine_token (README, Sign-in)." >&2; \
         exit 1; \
       fi \
    && GIT_CONFIG_COUNT=1 \
       GIT_CONFIG_KEY_0="url.https://x-access-token:${token}@github.com/hoyackagency/northstar-spine.insteadOf" \
       GIT_CONFIG_VALUE_0="https://github.com/hoyackagency/northstar-spine" \
       pip wheel --no-cache-dir --no-deps --wheel-dir /wheels \
         "northstar-auth @ git+https://github.com/hoyackagency/northstar-spine@${NORTHSTAR_AUTH_REF}#subdirectory=packages/northstar-auth"

FROM python:3.12-slim AS runtime
WORKDIR /app
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium fonts-liberation \
    && rm -rf /var/lib/apt/lists/*
COPY backend/pyproject.toml ./
# artifact_manifest records its hash (the backend root is /app in the image).
COPY backend/uv.lock ./
# The northstar-auth wheel (stage `spine`); it stays in the image for the test stage's install.
COPY --from=spine /wheels /wheels
RUN pip install --no-cache-dir --find-links /wheels -e .
COPY backend/app ./app
# The migrations the app runs at startup (app.core.db.alembic_config finds /app/alembic.ini beside /app/app).
COPY backend/alembic.ini ./
COPY backend/alembic ./alembic
COPY backend/scripts ./scripts
COPY hermes ./hermes
# Fonts the design tokens embed (app.services.design_tokens checks them at import; REPO_ROOT/assets is /assets here).
# Compose mounts ./assets over this; an image-only deployment (staging Railway) needs the baked copy.
COPY assets/fonts /assets/fonts
# The Supabase Root 2021 CA (vendored from northstar-spine packages/northstar-deploy): a deployment that connects to
# Supabase Postgres with sslmode=verify-full points sslrootcert here. Unused unless a DSN names it.
COPY backend/certs/supabase-root-2021.crt /etc/ssl/northstar/supabase-root-2021.crt
# Last in the stage so a new commit does not bust the apt/pip layers; the test stage inherits it.
ARG GIT_COMMIT=unknown
ENV PROPOSER_GIT_COMMIT=$GIT_COMMIT
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM runtime AS test
# REPO_ROOT / "assets" resolves to /assets in-image (the runtime stage bakes assets/fonts; .dockerignore keeps only fonts).
COPY assets /assets
COPY mcp-server ./mcp-server
COPY scripts/mcp_token.py ./scripts/mcp_token.py
RUN pip install --no-cache-dir --find-links /wheels -e ".[dev]" -e "./mcp-server[dev]"
COPY backend/tests ./tests
# The Dockerfile test reads it (it pins that the token is a secret, not a build argument).
COPY backend/Dockerfile ./backend/Dockerfile
# The Hermes container overlay's tests parse both compose files (nonsecret).
COPY docker-compose.yml docker-compose.hermes.yml ./
COPY --from=frontend-build /app/dist /frontend-dist
ENV FRONTEND_DIST=/frontend-dist PIPELINE_DATABASE_URL="" GENERATED_DOCUMENTS_DIR=/tmp/generated CLIENT_ASSETS_DIR=/tmp/client_assets
CMD ["bash", "scripts/check-in-image.sh"]
