import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
import uvicorn

from src.authmodule.router import router as auth_router
from src.chatmodule.router import router as chat_router
from src.documentsmodule.router import router as documents_router
from src.documentsmodule.service import run_document_worker
from src.usersmodule.router import router as users_router
from src.utils.database import Base, engine
from src.utils.gemini import LEGAL_DISCLAIMER
from src.utils.redis import redis_client


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await conn.execute(text('CREATE SCHEMA IF NOT EXISTS "auth"'))
        await conn.execute(text('CREATE SCHEMA IF NOT EXISTS "users"'))
        await conn.execute(text('CREATE SCHEMA IF NOT EXISTS "documents"'))
        await conn.execute(text('CREATE SCHEMA IF NOT EXISTS "chat"'))
        await conn.run_sync(Base.metadata.create_all)
    worker_task = asyncio.create_task(run_document_worker(redis_client))
    try:
        yield
    finally:
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass
        await redis_client.aclose()
        await engine.dispose()


app = FastAPI(
    title="Lexify AI Legal Assistant API",
    version="2.0.0",
    description=f"Pure FastAPI backend for legal document analysis and citation-grounded RAG chat. {LEGAL_DISCLAIMER}",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(users_router)
app.include_router(documents_router)
app.include_router(chat_router)


@app.get("/health", tags=["System"])
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "lexify-api", "disclaimer": LEGAL_DISCLAIMER}


if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=False)
