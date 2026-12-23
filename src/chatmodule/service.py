import asyncio
import json
import threading
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.chatmodule.model import ChatSession, SessionChunk
from src.chatmodule.schema import SessionDetailResponse, SessionResponse
from src.usersmodule.model import AuditLog
from src.utils.gemini import (
    GEMINI_MODEL,
    LEGAL_DISCLAIMER,
    embed_texts,
    gemini_client,
    generate_title,
)
from src.utils.parser import ParsedDocument
from src.utils.security import decrypt_text, encrypt_text

SESSION_CACHE_PREFIX = "chat:session:"
MAX_HISTORY_CHARS = 5000
REFUSAL_TEXT = "This information is not addressed in the provided document."


class ChatService:
    def __init__(self, db: AsyncSession, redis_client: Redis | None = None) -> None:
        self.db = db
        self.redis = redis_client
        self.cache_ttl = 3600
        self.min_similarity = 0.25
        self.top_k = 6

    async def create_session(
        self,
        user_id: str,
        parsed: ParsedDocument,
        client_id: str | None = None,
    ) -> SessionResponse:
        session = ChatSession(
            user_id=user_id,
            client_id=client_id,
            filename=parsed.filename,
            title="New Chat",
            encrypted_doc_text=encrypt_text(parsed.full_text),
            encrypted_history=encrypt_text(""),
            is_saved=False,
        )
        self.db.add(session)
        await self.db.flush()

        vectors = await embed_texts([c.content for c in parsed.chunks])
        for chunk, vector in zip(parsed.chunks, vectors):
            self.db.add(
                SessionChunk(
                    session_id=session.id,
                    chunk_index=chunk.chunk_index,
                    page_number=chunk.page_number,
                    section_hint=chunk.section_hint,
                    content=chunk.content,
                    embedding=vector,
                )
            )

        self.db.add(
            AuditLog(
                user_id=user_id,
                module="chat",
                action="create_session",
                resource_id=session.id,
                model_version=GEMINI_MODEL,
                metadata_json={"filename": parsed.filename, "chunks": len(parsed.chunks)},
            )
        )
        await self.db.commit()
        await self.db.refresh(session)

        if self.redis is not None:
            await self.redis.set(
                f"{SESSION_CACHE_PREFIX}{session.id}",
                json.dumps({"user_id": user_id, "filename": session.filename, "history": ""}),
                ex=self.cache_ttl,
            )
        return SessionResponse(
            session_id=session.id,
            client_id=session.client_id,
            filename=session.filename,
            title=session.title,
            is_saved=session.is_saved,
            chunk_count=len(parsed.chunks),
            updated_at=session.updated_at,
            created_at=session.created_at,
        )

    async def stream_message(
        self,
        user_id: str,
        session_id: str,
        query: str,
    ) -> AsyncIterator[str]:
        res = await self.db.execute(
            select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == user_id)
        )
        session = res.scalar_one_or_none()
        if session is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found")

        cache_key = f"{SESSION_CACHE_PREFIX}{session.id}"
        history: str | None = None
        if self.redis is not None:
            raw = await self.redis.get(cache_key)
            cached = json.loads(raw) if raw else None
            if cached and cached.get("user_id") == session.user_id and "history" in cached:
                history = cached["history"]
        if history is None:
            history = decrypt_text(session.encrypted_history)
            if self.redis is not None:
                await self.redis.set(
                    cache_key,
                    json.dumps({"user_id": session.user_id, "filename": session.filename, "history": history}),
                    ex=self.cache_ttl,
                )

        query_vectors = await embed_texts([query])
        retrieved: list[tuple[SessionChunk, float]] = []
        if query_vectors:
            distance = SessionChunk.embedding.cosine_distance(query_vectors[0]).label("distance")
            rows = await self.db.execute(
                select(SessionChunk, distance)
                .where(SessionChunk.session_id == session.id)
                .order_by(distance)
                .limit(self.top_k)
            )
            retrieved = [(chunk, max(0.0, min(1.0, 1.0 - float(dist)))) for chunk, dist in rows.all()]

        best_score = retrieved[0][1] if retrieved else 0.0
        if not retrieved or best_score < self.min_similarity:
            yield f"event: delta\ndata: {REFUSAL_TEXT}\n\n"
            metadata = {
                "citations": [],
                "confidence": round(best_score, 3),
                "refused": True,
                "disclaimer": LEGAL_DISCLAIMER,
            }
            yield f"event: metadata\ndata: {json.dumps(metadata)}\n\n"
            yield "event: done\ndata: [DONE]\n\n"
            self.db.add(
                AuditLog(
                    user_id=user_id,
                    module="chat",
                    action="chat_message_refused",
                    resource_id=session.id,
                    model_version=GEMINI_MODEL,
                    metadata_json={"confidence": round(best_score, 3)},
                )
            )
            await self.db.commit()
            return

        citations = [
            {
                "doc": session.filename,
                "page": chunk.page_number,
                "section": chunk.section_hint,
                "quote": chunk.content[:320],
            }
            for chunk, _ in retrieved
        ]
        context_blocks = "\n\n".join(
            f"[Page {chunk.page_number} | Section: {chunk.section_hint}]\n{chunk.content}"
            for chunk, _ in retrieved
        )
        prompt = f"""You are Lexify, a strictly grounded legal document assistant.
Answer the user's question (including "What if?" scenario questions) ONLY from the provided excerpts.

Rules:
- Cite exact [Page X, Section Y] for every factual claim.
- Quote the short exact clause text supporting your answer.
- If the excerpts do NOT contain enough information to answer, respond EXACTLY with:
  "{REFUSAL_TEXT}"
- Never fabricate terms, numbers, or legal outcomes.
- Output PLAIN TEXT ONLY (no HTML tags).
- End with one short reminder: Not legal advice.

Conversation history:
{history or "(none)"}

Retrieved document excerpts:
{context_blocks}

User question:
{query}
"""

        if gemini_client is None:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        collected: list[str] = []
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[str | Exception | None] = asyncio.Queue()

        def _produce() -> None:
            try:
                stream = gemini_client.interactions.create(
                    model=GEMINI_MODEL,
                    input=prompt,
                    store=False,
                    stream=True,
                )
                for event in stream:
                    if event.event_type == "step.delta" and getattr(event.delta, "type", None) == "text":
                        token = getattr(event.delta, "text", None)
                        if token:
                            loop.call_soon_threadsafe(queue.put_nowait, token)
            except Exception as exc:
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        threading.Thread(target=_produce, daemon=True).start()
        while True:
            token = await queue.get()
            if token is None:
                break
            if isinstance(token, Exception):
                raise token
            collected.append(token)
            yield "event: delta\n" + "\n".join(f"data: {line}" for line in token.splitlines() or [""]) + "\n\n"

        answer = "".join(collected).strip()
        refused = REFUSAL_TEXT.lower() in answer.lower()
        updated_history = (history + f"\nUser: {query}\nAssistant: {answer}\n")[-MAX_HISTORY_CHARS:]

        session.encrypted_history = encrypt_text(updated_history)
        session.updated_at = datetime.now(tz=timezone.utc)
        self.db.add(
            AuditLog(
                user_id=user_id,
                module="chat",
                action="chat_message",
                resource_id=session.id,
                model_version=GEMINI_MODEL,
                metadata_json={"refused": refused, "confidence": round(best_score, 3)},
            )
        )
        await self.db.commit()
        if self.redis is not None:
            await self.redis.set(
                cache_key,
                json.dumps({"user_id": user_id, "filename": session.filename, "history": updated_history}),
                ex=self.cache_ttl,
            )

        metadata = {
            "citations": [] if refused else citations,
            "confidence": round(best_score, 3),
            "refused": refused,
            "disclaimer": LEGAL_DISCLAIMER,
        }
        yield f"event: metadata\ndata: {json.dumps(metadata)}\n\n"
        yield "event: done\ndata: [DONE]\n\n"

    async def save_session(self, user_id: str, session_id: str) -> SessionResponse:
        res = await self.db.execute(
            select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == user_id)
        )
        session = res.scalar_one_or_none()
        if session is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found")

        cache_key = f"{SESSION_CACHE_PREFIX}{session.id}"
        history: str | None = None
        if self.redis is not None:
            raw = await self.redis.get(cache_key)
            cached = json.loads(raw) if raw else None
            if cached and cached.get("user_id") == session.user_id and "history" in cached:
                history = cached["history"]
        if history is None:
            history = decrypt_text(session.encrypted_history)

        session.title = await generate_title(history or f"Legal document: {session.filename}")
        session.is_saved = True
        session.updated_at = datetime.now(tz=timezone.utc)
        self.db.add(
            AuditLog(user_id=user_id, module="chat", action="save_session", resource_id=session.id)
        )
        await self.db.commit()
        await self.db.refresh(session)
        return SessionResponse(
            session_id=session.id,
            client_id=session.client_id,
            filename=session.filename,
            title=session.title,
            is_saved=session.is_saved,
            updated_at=session.updated_at,
            created_at=session.created_at,
        )

    async def list_sessions(self, user_id: str, *, saved_only: bool = False) -> list[SessionResponse]:
        stmt = select(ChatSession).where(ChatSession.user_id == user_id)
        if saved_only:
            stmt = stmt.where(ChatSession.is_saved.is_(True))
        stmt = stmt.order_by(ChatSession.updated_at.desc())
        result = await self.db.execute(stmt)
        return [
            SessionResponse(
                session_id=s.id,
                client_id=s.client_id,
                filename=s.filename,
                title=s.title,
                is_saved=s.is_saved,
                updated_at=s.updated_at,
                created_at=s.created_at,
            )
            for s in result.scalars().all()
        ]

    async def get_session(self, user_id: str, session_id: str) -> SessionDetailResponse:
        res = await self.db.execute(
            select(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == user_id)
        )
        session = res.scalar_one_or_none()
        if session is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found")
        return SessionDetailResponse(
            session_id=session.id,
            client_id=session.client_id,
            filename=session.filename,
            title=session.title,
            is_saved=session.is_saved,
            updated_at=session.updated_at,
            created_at=session.created_at,
            history=decrypt_text(session.encrypted_history),
            document_text=decrypt_text(session.encrypted_doc_text),
        )

    async def delete_session(self, user_id: str, session_id: str) -> dict[str, str]:
        result = await self.db.execute(
            delete(ChatSession).where(ChatSession.id == session_id, ChatSession.user_id == user_id)
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Chat session not found")
        if self.redis is not None:
            await self.redis.delete(f"{SESSION_CACHE_PREFIX}{session_id}")
        self.db.add(
            AuditLog(user_id=user_id, module="chat", action="delete_session", resource_id=session_id)
        )
        await self.db.commit()
        return {"message": "Chat session and embeddings permanently deleted"}
