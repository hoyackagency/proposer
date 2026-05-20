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
