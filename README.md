# Hoyack Proposal Writing System

MVP implementation of `docs/spec.md`.

## What Works Now

- FastAPI backend with SQLModel persistence.
- Client and proposal CRUD.
- Interactive discovery questions.
- Transcript upload and simple extraction.
- Cross-examination and pain-chain MVP services.
- T&M and labor-value pricing calculators.
- DOCX proposal generation.
- React/TypeScript/Chakra proposal workspace shell.

The agent implementations are deterministic for the MVP. CrewAI, LiteLLM, Redis-backed workers, pgvector memory, PDF export, and deep research are scaffolded or documented as follow-on phases.

## Backend

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --reload
```

API health check:

```bash
curl http://localhost:8000/health
```

## Frontend

```bash
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`.

## Docker Compose

```bash
docker compose up --build
```

Backend: `http://localhost:8000`

Frontend: `http://localhost:5173`

The compose group runs:

- `db`: Postgres 16 with a named Docker volume.
- `backend`: FastAPI using `DATABASE_URL=postgresql+psycopg://...@db:5432/...`.
- `frontend`: Vite React app pointed at the backend API.

Sensitive runtime data is not committed. Local generated files and uploaded logos stay in ignored folders mounted into the backend container:

- `assets` mounted read-only at `/assets` for the Hoyack proposal logo.
- `docs` mounted read-only at `/docs` for local MSA templates.
- `backend/generated_documents`
- `backend/client_assets`

### One-Time SQLite To Postgres Migration

Start the database and backend first:

```bash
docker compose up -d --build db backend
```

Then copy the ignored local SQLite DB into the Postgres container group by mounting it read-only into a one-off backend container:

```bash
docker compose run --rm \
  -v "$(pwd)/backend/proposer.db:/tmp/proposer.db:ro" \
  backend \
  python scripts/migrate_sqlite_to_postgres.py --sqlite-path /tmp/proposer.db
```

If the target Postgres database already has rows and you intentionally want to replace them:

```bash
docker compose run --rm \
  -v "$(pwd)/backend/proposer.db:/tmp/proposer.db:ro" \
  backend \
  python scripts/migrate_sqlite_to_postgres.py --sqlite-path /tmp/proposer.db --truncate
```

Do not commit `backend/proposer.db`; it is ignored on purpose.
