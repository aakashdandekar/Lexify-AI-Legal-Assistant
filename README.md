# Lexify: AI Legal Assistant

[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12+-3776AB.svg?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-Backend-009688.svg?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-pgvector-4169E1.svg?logo=postgresql&logoColor=white)](https://github.com/pgvector/pgvector)
[![Redis](https://img.shields.io/badge/Redis-7-DC382D.svg?logo=redis&logoColor=white)](https://redis.io/)
[![Docker](https://img.shields.io/badge/Docker-Compose-2496ED.svg?logo=docker&logoColor=white)](https://docs.docker.com/compose/)

An open-source **FastAPI** backend for legal document analysis, risk & playbook review, cross-document comparison, and citation-grounded RAG chat — powered by **PostgreSQL (`pgvector`)**, **Redis**, and the **Google Gemini API (`google-genai`)**.

Designed as a pure API backend for a separate frontend (e.g., React) with **plain-text Server-Sent Events (SSE) streaming**, rotating JWT refresh tokens, Fernet encryption at rest, and zero-retention Gemini calls (`store=False`).

> [!IMPORTANT]
> **Not Legal Advice.** Lexify provides AI-generated informational analysis only and does not constitute legal advice. Always consult a qualified attorney licensed in your jurisdiction before signing or acting on any legal document.

---

## Features

- **Risk & Playbook Checker** — Flags risky clauses with severity (`CRITICAL` / `HIGH` / `MEDIUM` / `LOW`), plain-English impact, verbatim quotes, page/section citations, counter-proposal wording, negotiation email snippets, and playbook scoring (`PASS` / `FLAG` / `FAIL`).
- **Cross-Document Diff & Conflict Detection** — Compares two drafts (`mode=diff` for v1 vs. v2 risk shifts) or related agreements (`mode=conflict` for MSA / SOW / DPA / Addendum overrides).
- **Document Overview & Deadlines** — Extracts overview metadata, parties, key dates/obligations, missing clauses, glossary, validity checklist, and jurisdiction-aware warnings (queued asynchronously via Redis).
- **Plain-Text Streaming Clause Explanation** — Streams clause-by-clause plain-language breakdowns over SSE (`text/event-stream`, no HTML).
- **Citation-Grounded RAG Chat** — Multi-session document Q&A (including "What if?" scenarios) backed by `pgvector` cosine similarity, strict refusal gate when unsupported, pinpoint `{doc, page, section, quote}` citations, write-through Redis cache, and auto-generated titles.
- **Structured Exports & Audit Trail** — Export analyses as JSON or CSV, manage client/matter records, review metadata-only audit logs, and permanently delete documents, sessions, or entire accounts in one call.
- **Hardened Auth & Rate Limiting** — `bcrypt` password hashing, 15-minute access JWTs + rotating 7-day refresh tokens in Redis, token revocation on logout, and decorator-based `@rate_limit` (including 3-failed-attempt login lockouts).

---

## Architecture

```mermaid
flowchart LR
    Client["React / API Client"] -->|HTTP & SSE| API["FastAPI App (main.py)"]
    API --> Auth["src/authmodule"]
    API --> Users["src/usersmodule"]
    API --> Docs["src/documentsmodule"]
    API --> Chat["src/chatmodule"]
    API --> Worker["Redis Background Worker"]
    Auth & Users & Docs & Chat --> PG[("PostgreSQL + pgvector")]
    Auth & Users & Docs & Chat & Worker --> Redis[("Redis 7")]
    Docs & Chat & Worker --> Gemini["Google Gemini API (store=False)"]
```

### Project Structure

```text
main.py                    # FastAPI + Uvicorn entrypoint (lifespan, CORS, routers)
Dockerfile                 # Python 3.12-slim container image
docker-compose.yml         # postgres (pgvector:pg16), redis (7-alpine), api (:8000)
.env.example               # Minimal required secrets & connection URLs
src/
├── utils/
│   ├── database.py        # Async SQLAlchemy engine, Base, AsyncSessionLocal, get_db()
│   ├── redis.py           # Async Redis client & get_redis()
│   ├── rate_limit.py      # @rate_limit decorator (normal + failed-attempt lockouts)
│   ├── security.py        # bcrypt, JWT access/refresh tokens, revocation, Fernet crypto
│   ├── gemini.py          # google-genai client (store=False), embeddings & generation
│   └── parser.py          # PDF/DOCX extraction with page numbers, section hints & chunking
├── authmodule/            # /auth/*      (model, schema, AuthService, router)
├── usersmodule/           # /users/*     (model, schema, UserService, router)
├── documentsmodule/       # /documents/* (model, schema, DocumentService, router)
└── chatmodule/            # /chat/*      (model, schema, ChatService, router)
tests/
└── test_lexify.py         # Unit & mocked API integration tests
```

All PostgreSQL schemas (`auth`, `users`, `documents`, `chat`), the `pgvector` extension, and ORM tables are created automatically via SQLAlchemy inside `main.py`'s `lifespan` on startup.

---

## Quick Start

### Option 1: Docker Compose (Recommended)

1. **Clone the repository and switch to `version2`:**
   ```bash
   git clone <your-repo-url>
   cd Lexify-AI-Legal-Assistant
   git checkout version2
   ```

2. **Create `.env` from `.env.example`:**
   ```bash
   cp .env.example .env
   ```
   Generate secrets for `SECRET_KEY` and `FERNET_KEY`, and paste your `GEMINI_API_KEY`:
   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

3. **Build and start all services:**
   ```bash
   docker compose up --build
   ```

4. **Verify:**
   - Health check: `http://localhost:8000/health`
   - Swagger UI: `http://localhost:8000/docs`
   - ReDoc: `http://localhost:8000/redoc`

### Option 2: Local Development

Requires **Python 3.12+**, a running **PostgreSQL instance with `pgvector`**, and **Redis 7+**.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env with your local DATABASE_URL, REDIS_URL, SECRET_KEY, FERNET_KEY, and GEMINI_API_KEY
uvicorn main:app --host 0.0.0.0 --port 8000 --reload
```

---

## Environment Variables

Only secrets and connection URLs are configured via `.env`:

| Variable | Description |
|---|---|
| `DATABASE_URL` | Async PostgreSQL connection string (`postgresql+asyncpg://...`) |
| `REDIS_URL` | Redis connection string (`redis://...`) |
| `SECRET_KEY` | Signing secret for JWT access and refresh tokens |
| `FERNET_KEY` | Base64 Fernet key for encrypting stored documents & chat history |
| `GEMINI_API_KEY` | Google Gemini API key ([AI Studio](https://aistudio.google.com/)) |

---

## API Reference

> Protected endpoints require `Authorization: Bearer <access_token>`.

### System

| Method | Path | Description |
|---|---|---|
| `GET` | `/health` | Service health status and legal disclaimer |

### Auth (`/auth`)

| Method | Path | Rate Limit | Description |
|---|---|---|---|
| `POST` | `/auth/register` | 5 / 15m | Register user, returns `access_token` + `refresh_token` |
| `POST` | `/auth/login` | 3 failed / 15m (IP + email) | Authenticate user, returns token pair |
| `POST` | `/auth/refresh` | 10 / 1m | Rotate 7d refresh token and issue a new token pair |
| `POST` | `/auth/logout` | — | Revoke access token `jti` (and optional `refresh_token`) |

### Users & Clients (`/users`)

| Method | Path | Rate Limit | Description |
|---|---|---|---|
| `GET` | `/users/profile` | — | Get current user profile (Redis cached) |
| `PATCH` | `/users/profile` | — | Update display name (invalidates cache) |
| `POST` | `/users/clients` | — | Create a client/matter record |
| `GET` | `/users/clients` | — | List current user's clients |
| `DELETE` | `/users/clients/{client_id}` | — | Delete a client record |
| `GET` | `/users/audit-logs` | — | List metadata-only audit logs |
| `DELETE` | `/users/account` | 3 / 1h | Permanently delete account, data, and revoke token |

### Documents (`/documents`)

| Method | Path | Rate Limit | Description |
|---|---|---|---|
| `POST` | `/documents/analyze` | 10 / 1m | Queue async overview/dates/obligations job (`202` + `job_id`) |
| `POST` | `/documents/analyze/risks` | 10 / 1m | Risk & playbook checker (`PASS` / `FLAG` / `FAIL` + counter-wording) |
| `POST` | `/documents/compare` | 10 / 1m | Semantic diff (`mode=diff`) or conflict detection (`mode=conflict`) |
| `POST` | `/documents/clause-explanation` | 10 / 1m | Plain-text SSE streaming clause-by-clause explanation |
| `POST` | `/documents/clause-explanation/job` | 10 / 1m | Queue async clause explanation job (`202` + `job_id`) |
| `GET` | `/documents/jobs/{job_id}` | — | Poll Redis job status (`queued`/`processing`/`completed`/`failed`) |
| `GET` | `/documents` | — | List stored documents for current user |
| `GET` | `/documents/{document_id}/export` | — | Export analysis as `?format=json` or `?format=csv` |
| `DELETE` | `/documents/{document_id}` | — | Permanently delete document, analyses, and cache |

### Chat & RAG (`/chat`)

| Method | Path | Rate Limit | Description |
|---|---|---|---|
| `POST` | `/chat/sessions` | 20 / 1m | Upload PDF/DOCX, embed into `pgvector`, encrypt at rest |
| `POST` | `/chat/sessions/{session_id}/message` | 20 / 1m | Stream citation-grounded SSE answer (with refusal gate) |
| `POST` | `/chat/sessions/{session_id}/save` | — | Auto-generate chat title and mark session saved |
| `GET` | `/chat/sessions` | — | List sessions (`?saved_only=true` optional) |
| `GET` | `/chat/sessions/{session_id}` | — | Get decrypted session history and document text |
| `DELETE` | `/chat/sessions/{session_id}` | — | Permanently delete session, embeddings, and cache |

### SSE Streaming Format

Streaming endpoints return `Content-Type: text/event-stream` with three event types:
- `event: delta` — incremental plain-text chunks
- `event: metadata` — JSON containing `citations`, `confidence`, `refused`, and `disclaimer` (or `document_id`/`cached` for clause explanations)
- `event: done` — `[DONE]`

---

## Security & Privacy

- **Zero-retention LLM calls:** All Gemini `interactions.create(...)` requests set `store=False`.
- **Encryption at rest:** Stored document text and chat histories are encrypted using Fernet (`FERNET_KEY`).
- **Token hygiene:** Short-lived access JWTs (15 min), rotating refresh tokens (7 days in Redis), `type` claim isolation, and Redis `jti` revocation on logout/account deletion.
- **Tenant isolation:** Every database query is scoped to the authenticated `user_id`.
- **Metadata-only auditing:** Audit logs record user, module, action, resource ID, model version, and timestamp — never raw legal text.
- **Secrets management:** Never commit `.env` (already excluded in `.gitignore`).

---

## Running Tests

```bash
pytest -v
```

The test suite covers password hashing, JWT/refresh rotation and revocation, Fernet encryption, DOCX parsing/chunking, `@rate_limit` normal and 3-failed-login lockout behavior, unversioned routes, refusal gating, and plain-text SSE streaming using mocked external dependencies.

---

## Contributing

1. Fork the repository and create a feature branch from `version2`.
2. Keep changes focused, follow the 4-file module pattern (`model.py`, `schema.py`, `service.py`, `router.py`), and add/update tests.
3. Run `pytest -v` and `docker compose config --quiet` before opening a pull request.

## License

Licensed under the [Apache License 2.0](./LICENSE).
