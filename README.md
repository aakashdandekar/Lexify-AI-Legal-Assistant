# Lexify: AI Legal Assistant (v2 Backend)

> **Disclaimer:** Not legal advice. Lexify provides AI-generated informational analysis only; consult a qualified attorney licensed in your jurisdiction before acting.

Lexify v2 is a Dockerized FastAPI modular monolith backed by **PostgreSQL (`pgvector`) + SQLAlchemy ORM**, **Redis**, and the **Google Gemini API (`google-genai`)**. It serves a separate React frontend with **plain-text SSE streaming** (no static templates, no HTML responses) and opts out of server-side Gemini interaction retention (`store=False`).

## Architecture

```text
main.py                    # Single FastAPI + Uvicorn entrypoint (lifespan, CORS, routers)
src/
├── utils/
│   ├── database.py        # PostgreSQL + SQLAlchemy async engine, init_db(), get_db(), close_db()
│   ├── redis.py           # Redis async client, get_redis(), close_redis(), cache, job queue & @rate_limit decorator
│   ├── security.py        # bcrypt, JWT (jti + Redis revocation), get_current_user(), Fernet crypto
│   ├── gemini.py          # google-genai client (store=False), embeddings, generation, SSE formatting & streaming
│   └── parser.py          # PDF/DOCX extraction with page numbers, section hints & chunking
├── authmodule/                  # /auth/*      (AuthService)
├── usersmodule/                 # /users/*     (UserService: profiles, clients, audit logs, account delete)
├── documentsmodule/             # /documents/* (DocumentService: analysis, risks/playbook, compare, streaming, jobs, export)
└── chatmodule/                  # /chat/*      (ChatService: multi-session pgvector RAG w/ citations & refusal gate)
```

Each feature module uses the same 4-file pattern: `model.py` (SQLAlchemy ORM), `schema.py` (Pydantic), `service.py` (class-based), and `router.py` (`Depends(get_db)`, `Depends(get_redis)`, `@rate_limit`).

Database schemas (`auth`, `users`, `documents`, `chat`), the `vector` extension, and all tables are created purely via SQLAlchemy ORM inside `main.py` lifespan (`init_db()`). No `init.sql` is used.

## Quick Start (Docker Compose)

1. Copy `.env.example` to `.env` and fill in `GEMINI_API_KEY`, `SECRET_KEY`, and `FERNET_KEY`:
   ```bash
   cp .env.example .env
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```
2. Start PostgreSQL (`pgvector`), Redis, and the API:
   ```bash
   docker compose up --build
   ```
3. Open API docs at `http://localhost:8000/docs` (health check: `GET http://localhost:8000/health`).

## Endpoints

### Auth (`/auth`)
- `POST /auth/register` — Create account, return `access_token` + `refresh_token` (`@rate_limit`: 5 / 15m)
- `POST /auth/login` — Authenticate, return `access_token` + `refresh_token` (`@rate_limit`: **3 failed attempts / 15m** per IP+email)
- `POST /auth/refresh` — Rotate refresh token (7d TTL in Redis) and issue a new token pair (`@rate_limit`: 10 / 1m)
- `POST /auth/logout` — Revoke access token `jti` (and optional `refresh_token`) in Redis

### Users & Clients (`/users`)
- `GET /users/profile` — Cached user profile
- `PATCH /users/profile` — Update name (invalidates cache)
- `POST /users/clients` / `GET /users/clients` / `DELETE /users/clients/{client_id}` — Client/matter CRUD
- `GET /users/audit-logs` — Tenant-isolated, metadata-only audit logs
- `DELETE /users/account` — One-click permanent deletion of all tenant data + JWT revocation

### Documents (`/documents`)
- `POST /documents/analyze` — Queue async overview/dates/obligations analysis (`202` + `job_id`, SHA-256 cached)
- `POST /documents/analyze/risks` — Risk & Playbook Checker (severity, plain-English impact, verbatim quotes, counter-wording, `PASS`/`FLAG`/`FAIL` scoring)
- `POST /documents/compare` — Cross-document diff (`mode=diff`) or MSA/SOW/Addendum override detection (`mode=conflict`)
- `POST /documents/clause-explanation` — **Plain-text SSE streaming** clause breakdown (`event: delta`, `event: metadata`, `event: done`)
- `POST /documents/clause-explanation/job` — Async Redis job variant
- `GET /documents/jobs/{job_id}` — Poll job status (`queued` / `processing` / `completed` / `failed`)
- `GET /documents` — List stored documents
- `GET /documents/{document_id}/export?format=json|csv` — Structured JSON or CSV export
- `DELETE /documents/{document_id}` — Permanently delete document, chunks, and analyses

### Chat & RAG (`/chat`)
- `POST /chat/sessions` — Upload PDF/DOCX, chunk & embed into `pgvector`, Fernet-encrypt doc text
- `POST /chat/sessions/{session_id}/message` — JSON `{"query": "..."}` → SSE plain-text stream with pinpoint `citations`, `confidence`, `refused`, and `disclaimer` metadata (strict refusal gate)
- `POST /chat/sessions/{session_id}/save` — Auto-generate title (`gemini-3.5-flash-lite`) & save session
- `GET /chat/sessions` / `GET /chat/sessions/{session_id}` / `DELETE /chat/sessions/{session_id}` — List, inspect (decrypted), or permanently delete sessions

## Redis Features
- **Decorator rate limiting** (`@rate_limit`) including failed-attempt lockouts
- **Caching** (user profile, SHA-256 document analyses, clause explanations)
- **JWT revocation blacklist** (`auth:revoked:{jti}`)
- **Async job queue** (`LPUSH`/`BRPOP` + hash status, background worker in `main.py` lifespan)
- **Active chat write-through cache** synced to Fernet-encrypted PostgreSQL rows

## Tests

```bash
pytest -v
```
