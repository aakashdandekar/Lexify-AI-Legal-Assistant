import io
import json
import os
import pytest
from cryptography.fernet import Fernet
from docx import Document
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

os.environ.setdefault("SECRET_KEY", "test-jwt-secret-key-for-unit-tests-only")
os.environ.setdefault("FERNET_KEY", Fernet.generate_key().decode("utf-8"))

from src.utils.parser import parse_upload
from src.utils.rate_limit import rate_limit
from src.utils.security import (
    AuthenticatedUser,
    REFRESH_PREFIX,
    REVOKED_PREFIX,
    create_access_token,
    create_refresh_token,
    decode_access_token,
    decrypt_text,
    encrypt_text,
    hash_password,
    revoke_token,
    verify_password,
)


class FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key: str):
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None):
        self.kv[key] = value
        if ex is not None:
            self.ttls[key] = ex

    async def incr(self, key: str) -> int:
        val = int(self.kv.get(key, "0")) + 1
        self.kv[key] = str(val)
        return val

    async def expire(self, key: str, seconds: int) -> None:
        self.ttls[key] = seconds

    async def ttl(self, key: str) -> int:
        return self.ttls.get(key, -1)

    async def delete(self, *keys: str) -> None:
        for k in keys:
            self.kv.pop(k, None)
            self.hashes.pop(k, None)
            self.ttls.pop(k, None)

    async def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    async def hset(self, key: str, mapping: dict[str, str]) -> None:
        self.hashes.setdefault(key, {}).update(mapping)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    async def lpush(self, key: str, value: str) -> None:
        self.lists.setdefault(key, []).insert(0, value)

    async def aclose(self) -> None:
        return None


class FakeScalarResult:
    def __init__(self, obj=None, items=None):
        self._obj = obj
        self._items = items or []

    def scalar_one_or_none(self):
        return self._obj

    def scalars(self):
        return self

    def all(self):
        return self._items


class FakeDB:
    def __init__(self, execute_returns=None):
        self.added = []
        self.committed = False
        self._returns = list(execute_returns or [])

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None and hasattr(obj, "id"):
                obj.id = "fake-id-123"

    async def commit(self):
        self.committed = True

    async def rollback(self):
        pass

    async def refresh(self, obj):
        if getattr(obj, "id", None) is None and hasattr(obj, "id"):
            obj.id = "fake-id-123"

    async def execute(self, _stmt):
        if self._returns:
            return self._returns.pop(0)
        return FakeScalarResult(None, [])


def test_security_password_jwt_and_fernet():
    hashed = hash_password("SuperSecret123!")
    assert verify_password("SuperSecret123!", hashed)
    assert not verify_password("WrongPassword", hashed)

    token = create_access_token("user-abc")
    decoded = decode_access_token(token)
    assert decoded.user_id == "user-abc"
    assert decoded.jti

    cipher = encrypt_text("Sensitive NDA clause text")
    assert b"Sensitive" not in cipher
    assert decrypt_text(cipher) == "Sensitive NDA clause text"


@pytest.mark.asyncio
async def test_token_revocation():
    r = FakeRedis()
    tok = decode_access_token(create_access_token("u-1"))
    assert not await r.exists(f"{REVOKED_PREFIX}{tok.jti}")
    await revoke_token(r, tok.jti, tok.exp)
    assert await r.exists(f"{REVOKED_PREFIX}{tok.jti}")


@pytest.mark.asyncio
async def test_refresh_token_rotation_and_type_isolation():
    from src.authmodule.service import AuthService

    r = FakeRedis()
    db = FakeDB()
    refresh_tok, jti, ttl = create_refresh_token("u-99")
    await r.set(f"{REFRESH_PREFIX}{jti}", "u-99", ex=ttl)

    with pytest.raises(HTTPException) as exc:
        decode_access_token(refresh_tok, expected_type="access")
    assert exc.value.status_code == 401

    rotated = await AuthService(db, r).refresh(refresh_tok)
    assert rotated.access_token
    assert rotated.refresh_token != refresh_tok
    assert await r.get(f"{REFRESH_PREFIX}{jti}") is None

    with pytest.raises(HTTPException) as exc:
        await AuthService(db, r).refresh(refresh_tok)
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_parse_upload_docx():
    buf = io.BytesIO()
    doc = Document()
    doc.add_paragraph("Section 4.2 Liability")
    doc.add_paragraph("A " * 500)
    doc.save(buf)
    buf.seek(0)

    parsed = await parse_upload(UploadFile(filename="agreement.docx", file=buf))
    assert parsed.filename == "agreement.docx"
    assert len(parsed.pages) == 1
    assert len(parsed.chunks) >= 2
    assert parsed.chunks[0].page_number == 1
    assert parsed.chunks[0].section_hint == "Section 4.2 Liability"


@pytest.mark.asyncio
async def test_rate_limit_normal_mode():
    from types import SimpleNamespace

    r = FakeRedis()
    user = SimpleNamespace(user_id="u1")

    @rate_limit(max_requests=2, window_seconds=60, scope="test_normal")
    async def endpoint(current_user=None, redis_client=None):
        return {"ok": True}

    assert await endpoint(current_user=user, redis_client=r) == {"ok": True}
    assert await endpoint(current_user=user, redis_client=r) == {"ok": True}
    with pytest.raises(HTTPException) as exc:
        await endpoint(current_user=user, redis_client=r)
    assert exc.value.status_code == 429
    assert "Retry-After" in exc.value.headers


@pytest.mark.asyncio
async def test_rate_limit_login_lockout_and_reset():
    from types import SimpleNamespace

    r = FakeRedis()
    req = SimpleNamespace(client=SimpleNamespace(host="1.2.3.4"))

    @rate_limit(max_requests=3, window_seconds=900, scope="login", on_failure_only=True)
    async def fake_login(request=None, payload=None, ok: bool = False, redis_client=None):
        if not ok:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        return {"access_token": "tok"}

    alice = SimpleNamespace(email="alice@example.com")
    bob = SimpleNamespace(email="bob@example.com")
    carol = SimpleNamespace(email="carol@example.com")

    for _ in range(3):
        with pytest.raises(HTTPException) as exc:
            await fake_login(request=req, payload=alice, ok=False, redis_client=r)
        assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        await fake_login(request=req, payload=alice, ok=True, redis_client=r)
    assert exc.value.status_code == 429

    assert await fake_login(request=req, payload=bob, ok=True, redis_client=r) == {"access_token": "tok"}

    for _ in range(2):
        with pytest.raises(HTTPException):
            await fake_login(request=req, payload=carol, ok=False, redis_client=r)
    assert await fake_login(request=req, payload=carol, ok=True, redis_client=r) == {"access_token": "tok"}
    assert await r.get("ratelimit:login:1.2.3.4:carol@example.com") is None


def test_app_routes_unversioned_and_health():
    import main

    paths = {route.path for route in main.app.routes}
    assert "/health" in paths
    assert "/auth/register" in paths
    assert "/auth/login" in paths
    assert "/auth/refresh" in paths
    assert "/auth/logout" in paths
    assert "/users/profile" in paths
    assert "/users/clients" in paths
    assert "/users/audit-logs" in paths
    assert "/users/account" in paths
    assert "/documents" in paths
    assert "/documents/analyze" in paths
    assert "/documents/analyze/risks" in paths
    assert "/documents/compare" in paths
    assert "/documents/clause-explanation" in paths
    assert "/documents/jobs/{job_id}" in paths
    assert "/documents/{document_id}/export" in paths
    assert "/chat/sessions" in paths
    assert "/chat/sessions/{session_id}/message" in paths
    assert "/chat/sessions/{session_id}/save" in paths
    assert not any(p.startswith("/api/v1") for p in paths)


def test_login_lockout_chat_refusal_and_streaming(monkeypatch):
    import main
    from src.chatmodule import service as chat_svc
    from src.chatmodule.model import ChatSession, SessionChunk
    from src.documentsmodule import service as doc_svc
    from src.utils.database import get_db
    from src.utils.redis import get_redis
    from src.utils.security import get_current_user

    fake_redis = FakeRedis()
    fake_db = FakeDB()
    fake_user = AuthenticatedUser(user_id="user-1", jti="jti-1", exp=9999999999)

    async def override_db():
        yield fake_db

    class FakeConn:
        async def execute(self, *_args, **_kwargs):
            return None

        async def run_sync(self, *_args, **_kwargs):
            return None

    class FakeEngine:
        def begin(self):
            class _Ctx:
                async def __aenter__(self):
                    return FakeConn()

                async def __aexit__(self, *_args):
                    return False

            return _Ctx()

        async def dispose(self):
            return None

    async def fake_worker(_redis):
        return None

    monkeypatch.setattr(main, "engine", FakeEngine())
    monkeypatch.setattr(main, "redis_client", fake_redis)
    monkeypatch.setattr(main, "run_document_worker", fake_worker)
    main.app.dependency_overrides[get_db] = override_db
    main.app.dependency_overrides[get_redis] = lambda: fake_redis
    main.app.dependency_overrides[get_current_user] = lambda: fake_user

    try:
        with TestClient(main.app) as client:
            health = client.get("/health")
            assert health.status_code == 200
            assert "Not legal advice" in health.json()["disclaimer"]

            for _ in range(3):
                resp = client.post(
                    "/auth/login",
                    json={"email": "victim@example.com", "password": "wrong"},
                )
                assert resp.status_code == 401
            blocked = client.post(
                "/auth/login",
                json={"email": "victim@example.com", "password": "wrong"},
            )
            assert blocked.status_code == 429

            fake_session = ChatSession(
                id="sess-1",
                user_id="user-1",
                filename="lease.pdf",
                title="Lease",
                encrypted_doc_text=encrypt_text("Rent is 1000"),
                encrypted_history=encrypt_text(""),
                is_saved=False,
            )

            async def fake_embed(_texts):
                return [[0.0] * 768]

            monkeypatch.setattr(chat_svc, "embed_texts", fake_embed)
            fake_db._returns = [FakeScalarResult(fake_session), FakeScalarResult(None, [])]

            refused_resp = client.post(
                "/chat/sessions/sess-1/message",
                json={"query": "What is the capital of Mars?"},
            )
            assert refused_resp.status_code == 200
            assert "text/event-stream" in refused_resp.headers["content-type"]
            assert "This information is not addressed in the provided document." in refused_resp.text
            assert '"refused": true' in refused_resp.text

            chunk = SessionChunk(
                id="c-1",
                session_id="sess-1",
                chunk_index=0,
                page_number=3,
                section_hint="Clause 4.2 Notice",
                content="Tenant must provide 30 days written notice before termination.",
                embedding=[0.0] * 768,
            )

            class FakeRowResult:
                def all(self):
                    return [(chunk, 0.09)]

            class FakeDelta:
                def __init__(self, text):
                    self.type = "text"
                    self.text = text

            class FakeEvent:
                def __init__(self, text):
                    self.event_type = "step.delta"
                    self.delta = FakeDelta(text)

            class FakeInteractions:
                def __init__(self, chunks):
                    self._chunks = chunks

                def create(self, **_kwargs):
                    return [FakeEvent(c) for c in self._chunks]

            class FakeGemini:
                def __init__(self, chunks):
                    self.interactions = FakeInteractions(chunks)

            fake_db._returns = [FakeScalarResult(fake_session), FakeRowResult()]
            monkeypatch.setattr(
                chat_svc,
                "gemini_client",
                FakeGemini([
                    "You must give 30 days written notice [Page 3, Clause 4.2 Notice]. ",
                    "Not legal advice.",
                ]),
            )

            ok_resp = client.post(
                "/chat/sessions/sess-1/message",
                json={"query": "What notice do I need to terminate?"},
            )
            assert ok_resp.status_code == 200
            text = ok_resp.text
            assert "event: delta" in text
            assert "event: metadata" in text
            assert "event: done" in text
            assert "<section" not in text
            for line in text.splitlines():
                if line.startswith("data: {"):
                    meta = json.loads(line[6:])
                    assert meta["refused"] is False
                    assert meta["citations"][0]["page"] == 3
                    assert meta["citations"][0]["doc"] == "lease.pdf"
                    assert "Not legal advice" in meta["disclaimer"]

            monkeypatch.setattr(
                doc_svc,
                "gemini_client",
                FakeGemini(["CLAUSE 1: Payment (Page 1)\n", "- Risk level: LOW"]),
            )
            fake_db._returns = []

            buf = io.BytesIO()
            d = Document()
            d.add_paragraph("Clause 1: Payment is due within 30 days.")
            d.save(buf)

            clause_resp = client.post(
                "/documents/clause-explanation",
                files={"file": ("contract.docx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")},
            )
            assert clause_resp.status_code == 200
            assert "text/event-stream" in clause_resp.headers["content-type"]
            assert "CLAUSE 1: Payment" in clause_resp.text
            assert "<section" not in clause_resp.text
            assert "event: done" in clause_resp.text
    finally:
        main.app.dependency_overrides.clear()
