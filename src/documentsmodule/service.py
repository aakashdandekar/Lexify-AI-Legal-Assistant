import asyncio
import csv
import hashlib
import io
import json
import threading
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from uuid import uuid4
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.documentsmodule.model import DocumentAnalysis, LegalDocument
from src.documentsmodule.schema import (
    CompareResponse,
    DocumentSummary,
    JobStatusResponse,
    RiskCheckResponse,
)
from src.usersmodule.model import AuditLog
from src.utils.database import AsyncSessionLocal
from src.utils.gemini import (
    GEMINI_MODEL,
    LEGAL_DISCLAIMER,
    gemini_client,
    generate_json,
    generate_text,
)
from src.utils.parser import ParsedDocument

DOCUMENT_JOB_QUEUE = "jobs:documents"
ANALYSIS_CACHE_PREFIX = "doc:analysis:"
CLAUSES_CACHE_PREFIX = "doc:clauses:"

DEFAULT_PLAYBOOK = [
    "Liability cap must be <= 1x annual contract value; flag uncapped liability.",
    "No one-sided indemnification without mutual carve-outs.",
    "Automatic renewal notice window must be <= 30 days.",
    "Termination for convenience should be balanced with fair notice.",
    "Flag aggressive IP assignment of pre-existing or unrelated work.",
    "Flag overly broad non-compete or non-solicitation restrictions.",
]

CLAUSE_EXPLANATION_PROMPT = """You are a clear, practical legal advisor explaining a contract to a business owner or citizen.
Output PLAIN TEXT ONLY. Do NOT return HTML tags or markdown code fences.

For every major clause, follow this clean plain-text structure:
CLAUSE [number]: [title] (Page [page])
- Original text: "[short verbatim quote]"
- What it actually means: [plain everyday language]
- Practical impact: [cost, rights, obligations, or flexibility]
- Risk level: [LOW | MEDIUM | HIGH] — [one sentence reason]
- Red flags: [concerns or "None identified"]
- Recommended action: [ACCEPT | NEGOTIATE | REJECT] — [reason and safer counter-wording if needed]

End with a brief DOCUMENT SUMMARY covering overall risk, top 3 clauses to watch, missing standard clauses, and:
{disclaimer}

Document:
{doc_text}
"""


class DocumentService:
    def __init__(self, db: AsyncSession, redis_client: Redis | None = None) -> None:
        self.db = db
        self.redis = redis_client
        self.cache_ttl = 3600

    async def queue_overview_analysis(
        self,
        user_id: str,
        parsed: ParsedDocument,
        jurisdiction: str | None = None,
        client_id: str | None = None,
    ) -> JobStatusResponse:
        jurisdiction_hash = hashlib.sha256((jurisdiction or "").encode("utf-8")).hexdigest()[:12]
        cache_key = f"{ANALYSIS_CACHE_PREFIX}overview:{parsed.content_sha256}:{jurisdiction_hash}"
        job_id = str(uuid4())
        raw_cached = await self.redis.get(cache_key) if self.redis is not None else None
        cached = json.loads(raw_cached) if raw_cached else None

        doc = LegalDocument(
            user_id=user_id,
            client_id=client_id,
            filename=parsed.filename,
            content_sha256=parsed.content_sha256,
            page_count=len(parsed.pages),
        )
        self.db.add(doc)
        await self.db.flush()

        if cached is not None:
            self.db.add(
                DocumentAnalysis(
                    document_id=doc.id,
                    user_id=user_id,
                    analysis_type="overview",
                    jurisdiction=jurisdiction,
                    result_json=cached,
                    model_version=GEMINI_MODEL,
                )
            )
            self.db.add(
                AuditLog(
                    user_id=user_id,
                    module="documents",
                    action="analyze_overview_cached",
                    resource_id=doc.id,
                    model_version=GEMINI_MODEL,
                )
            )
            await self.db.commit()
            return JobStatusResponse(
                job_id=job_id,
                status="completed",
                cached=True,
                document_id=doc.id,
                result=cached,
                disclaimer=LEGAL_DISCLAIMER,
            )

        if self.redis is None:
            raise RuntimeError("Redis client is required to enqueue analysis jobs")

        await self.redis.hset(
            f"job:{job_id}",
            mapping={
                "job_id": job_id,
                "status": "queued",
                "updated_at": datetime.now(tz=timezone.utc).isoformat(),
            },
        )
        await self.redis.expire(f"job:{job_id}", self.cache_ttl)
        await self.redis.lpush(
            DOCUMENT_JOB_QUEUE,
            json.dumps({
                "job_id": job_id,
                "task": "overview",
                "user_id": user_id,
                "document_id": doc.id,
                "doc_text": parsed.full_text,
                "jurisdiction": jurisdiction,
                "cache_key": cache_key,
            }),
        )
        self.db.add(
            AuditLog(
                user_id=user_id,
                module="documents",
                action="analyze_overview_queued",
                resource_id=doc.id,
                model_version=GEMINI_MODEL,
                metadata_json={"job_id": job_id, "sha256": parsed.content_sha256},
            )
        )
        await self.db.commit()
        return JobStatusResponse(
            job_id=job_id,
            status="queued",
            document_id=doc.id,
            disclaimer=LEGAL_DISCLAIMER,
        )

    async def queue_clause_explanation_job(
        self,
        user_id: str,
        parsed: ParsedDocument,
        client_id: str | None = None,
    ) -> JobStatusResponse:
        cache_key = f"{CLAUSES_CACHE_PREFIX}{parsed.content_sha256}"
        job_id = str(uuid4())
        raw_cached = await self.redis.get(cache_key) if self.redis is not None else None
        cached = json.loads(raw_cached) if raw_cached else None

        doc = LegalDocument(
            user_id=user_id,
            client_id=client_id,
            filename=parsed.filename,
            content_sha256=parsed.content_sha256,
            page_count=len(parsed.pages),
        )
        self.db.add(doc)
        await self.db.flush()

        if cached is not None:
            text_result = cached.get("text", "") if isinstance(cached, dict) else str(cached)
            self.db.add(
                DocumentAnalysis(
                    document_id=doc.id,
                    user_id=user_id,
                    analysis_type="clause_explanation",
                    result_text=text_result,
                    model_version=GEMINI_MODEL,
                )
            )
            self.db.add(
                AuditLog(
                    user_id=user_id,
                    module="documents",
                    action="clause_explanation_cached",
                    resource_id=doc.id,
                    model_version=GEMINI_MODEL,
                )
            )
            await self.db.commit()
            return JobStatusResponse(
                job_id=job_id,
                status="completed",
                cached=True,
                document_id=doc.id,
                result={"text": text_result},
                disclaimer=LEGAL_DISCLAIMER,
            )

        if self.redis is None:
            raise RuntimeError("Redis client is required to enqueue jobs")

        await self.redis.hset(
            f"job:{job_id}",
            mapping={
                "job_id": job_id,
                "status": "queued",
                "updated_at": datetime.now(tz=timezone.utc).isoformat(),
            },
        )
        await self.redis.expire(f"job:{job_id}", self.cache_ttl)
        await self.redis.lpush(
            DOCUMENT_JOB_QUEUE,
            json.dumps({
                "job_id": job_id,
                "task": "clause_explanation",
                "user_id": user_id,
                "document_id": doc.id,
                "doc_text": parsed.full_text,
                "cache_key": cache_key,
            }),
        )
        self.db.add(
            AuditLog(
                user_id=user_id,
                module="documents",
                action="clause_explanation_queued",
                resource_id=doc.id,
                model_version=GEMINI_MODEL,
                metadata_json={"job_id": job_id},
            )
        )
        await self.db.commit()
        return JobStatusResponse(
            job_id=job_id,
            status="queued",
            document_id=doc.id,
            disclaimer=LEGAL_DISCLAIMER,
        )

    async def get_job(self, job_id: str) -> JobStatusResponse:
        if self.redis is None:
            raise RuntimeError("Redis client is required to inspect job status")
        raw_data = await self.redis.hgetall(f"job:{job_id}")
        if not raw_data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
        return JobStatusResponse(
            job_id=raw_data.get("job_id", job_id),
            status=raw_data.get("status", "unknown"),
            updated_at=raw_data.get("updated_at"),
            result=json.loads(raw_data["result"]) if "result" in raw_data else None,
            error=raw_data.get("error"),
            disclaimer=LEGAL_DISCLAIMER,
        )

    async def analyze_risks(
        self,
        user_id: str,
        parsed: ParsedDocument,
        *,
        jurisdiction: str | None = None,
        playbook: list[str] | None = None,
        client_id: str | None = None,
    ) -> RiskCheckResponse:
        rules = playbook if playbook else DEFAULT_PLAYBOOK
        fingerprint = hashlib.sha256(
            json.dumps({"j": jurisdiction or "", "p": rules}, sort_keys=True).encode("utf-8")
        ).hexdigest()[:16]
        cache_key = f"{ANALYSIS_CACHE_PREFIX}risks:{parsed.content_sha256}:{fingerprint}"
        raw_cached = await self.redis.get(cache_key) if self.redis is not None else None
        cached = json.loads(raw_cached) if raw_cached else None

        doc = LegalDocument(
            user_id=user_id,
            client_id=client_id,
            filename=parsed.filename,
            content_sha256=parsed.content_sha256,
            page_count=len(parsed.pages),
        )
        self.db.add(doc)
        await self.db.flush()

        if cached is not None:
            result_data = cached
            is_cached = True
        else:
            rules_block = "\n".join(f"- {rule}" for rule in rules)
            prompt = f"""You are a legal risk & playbook reviewer. Analyze the contract strictly from its text.
Jurisdiction: {jurisdiction or "Not specified"}

Playbook rules to score (PASS / FLAG / FAIL):
{rules_block}

Return VALID JSON only (no markdown fences):
{{
  "overall_risk_score": "LOW|MEDIUM|HIGH|CRITICAL",
  "risk_score_numeric": 0,
  "findings": [
    {{
      "clause_title": "string",
      "page": 1,
      "section": "string",
      "verbatim_quote": "string",
      "severity": "CRITICAL|HIGH|MEDIUM|LOW",
      "why_it_matters": "string",
      "suggested_counter_wording": "string",
      "negotiation_email_snippet": "string"
    }}
  ],
  "playbook_evaluation": [
    {{
      "rule": "string",
      "status": "PASS|FLAG|FAIL",
      "page": 1,
      "section": "string",
      "evidence_quote": "string",
      "notes": "string"
    }}
  ],
  "jurisdiction_warnings": ["string"],
  "disclaimer": "{LEGAL_DISCLAIMER}"
}}

Document:
{parsed.full_text[:30000]}
"""
            result_data = await generate_json(prompt)
            if self.redis is not None:
                await self.redis.set(cache_key, json.dumps(result_data, default=str), ex=self.cache_ttl)
            is_cached = False

        self.db.add(
            DocumentAnalysis(
                document_id=doc.id,
                user_id=user_id,
                analysis_type="risks",
                jurisdiction=jurisdiction,
                result_json=result_data,
                model_version=GEMINI_MODEL,
            )
        )
        self.db.add(
            AuditLog(
                user_id=user_id,
                module="documents",
                action="analyze_risks",
                resource_id=doc.id,
                model_version=GEMINI_MODEL,
                metadata_json={"cached": is_cached, "jurisdiction": jurisdiction, "rule_count": len(rules)},
            )
        )
        await self.db.commit()
        return RiskCheckResponse(
            document_id=doc.id,
            cached=is_cached,
            jurisdiction=jurisdiction,
            model_version=GEMINI_MODEL,
            result=result_data,
            disclaimer=LEGAL_DISCLAIMER,
        )

    async def compare_documents(
        self,
        user_id: str,
        doc_a: ParsedDocument,
        doc_b: ParsedDocument,
        *,
        mode: str = "diff",
    ) -> CompareResponse:
        if mode not in ("diff", "conflict"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="mode must be 'diff' or 'conflict'",
            )
        cache_key = (
            f"{ANALYSIS_CACHE_PREFIX}compare:{mode}:"
            f"{doc_a.content_sha256[:16]}:{doc_b.content_sha256[:16]}"
        )
        raw_cached = await self.redis.get(cache_key) if self.redis is not None else None
        cached = json.loads(raw_cached) if raw_cached else None
        if cached is not None:
            result_data = cached
        else:
            focus = (
                "Compare Document A (baseline/v1) and Document B (revision/v2). Highlight semantic legal risk shifts, quietly modified obligations, liability/indemnity/IP/termination changes."
                if mode == "diff"
                else "Detect cross-document hierarchy, overrides, and conflicts across Document A (e.g. MSA) and Document B (e.g. SOW/DPA/Addendum)."
            )
            prompt = f"""You are a senior contract lawyer. {focus}
Only state differences or conflicts supported by verbatim quotes from the provided texts.

Return VALID JSON only (no markdown fences):
{{
  "summary": "string",
  "overall_shift": "FAVORS_A|FAVORS_B|NEUTRAL|CONFLICT_PRESENT",
  "items": [
    {{
      "topic": "string",
      "change_type": "ADDED|REMOVED|MODIFIED|OVERRIDE|CONFLICT",
      "severity": "CRITICAL|HIGH|MEDIUM|LOW",
      "doc_a_ref": {{"doc": "{doc_a.filename}", "page": 1, "section": "string", "quote": "string"}},
      "doc_b_ref": {{"doc": "{doc_b.filename}", "page": 1, "section": "string", "quote": "string"}},
      "legal_impact": "string",
      "recommended_action": "string"
    }}
  ],
  "disclaimer": "{LEGAL_DISCLAIMER}"
}}

Document A ({doc_a.filename}):
{doc_a.full_text[:15000]}

Document B ({doc_b.filename}):
{doc_b.full_text[:15000]}
"""
            result_data = await generate_json(prompt)
            if self.redis is not None:
                await self.redis.set(cache_key, json.dumps(result_data, default=str), ex=self.cache_ttl)

        self.db.add(
            AuditLog(
                user_id=user_id,
                module="documents",
                action=f"compare_{mode}",
                model_version=GEMINI_MODEL,
                metadata_json={"doc_a": doc_a.filename, "doc_b": doc_b.filename},
            )
        )
        await self.db.commit()
        return CompareResponse(
            mode=mode,
            doc_a=doc_a.filename,
            doc_b=doc_b.filename,
            model_version=GEMINI_MODEL,
            result=result_data,
            disclaimer=LEGAL_DISCLAIMER,
        )

    async def stream_clause_explanation(
        self,
        user_id: str,
        parsed: ParsedDocument,
        client_id: str | None = None,
    ) -> AsyncIterator[str]:
        cache_key = f"{CLAUSES_CACHE_PREFIX}{parsed.content_sha256}"
        raw_cached = await self.redis.get(cache_key) if self.redis is not None else None
        cached = json.loads(raw_cached) if raw_cached else None

        doc = LegalDocument(
            user_id=user_id,
            client_id=client_id,
            filename=parsed.filename,
            content_sha256=parsed.content_sha256,
            page_count=len(parsed.pages),
        )
        self.db.add(doc)
        await self.db.flush()

        if cached is not None:
            await self.db.commit()
            text_result = cached.get("text", "") if isinstance(cached, dict) else str(cached)
            meta = json.dumps({"document_id": doc.id, "cached": True, "disclaimer": LEGAL_DISCLAIMER})
            yield "event: delta\n" + "\n".join(f"data: {line}" for line in text_result.splitlines() or [""]) + "\n\n"
            yield f"event: metadata\ndata: {meta}\n\n"
            yield "event: done\ndata: [DONE]\n\n"
            return

        if gemini_client is None:
            raise RuntimeError("GEMINI_API_KEY is not configured")
        collected: list[str] = []
        prompt = CLAUSE_EXPLANATION_PROMPT.format(
            disclaimer=LEGAL_DISCLAIMER,
            doc_text=parsed.full_text[:30000],
        )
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
                        chunk = getattr(event.delta, "text", None)
                        if chunk:
                            loop.call_soon_threadsafe(queue.put_nowait, chunk)
            except Exception as exc:
                loop.call_soon_threadsafe(queue.put_nowait, exc)
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None)

        threading.Thread(target=_produce, daemon=True).start()
        while True:
            chunk = await queue.get()
            if chunk is None:
                break
            if isinstance(chunk, Exception):
                raise chunk
            collected.append(chunk)
            yield "event: delta\n" + "\n".join(f"data: {line}" for line in chunk.splitlines() or [""]) + "\n\n"

        full_output = "".join(collected)
        if self.redis is not None:
            await self.redis.set(cache_key, json.dumps({"text": full_output}), ex=self.cache_ttl)
        self.db.add(
            DocumentAnalysis(
                document_id=doc.id,
                user_id=user_id,
                analysis_type="clause_explanation",
                result_text=full_output,
                model_version=GEMINI_MODEL,
            )
        )
        self.db.add(
            AuditLog(
                user_id=user_id,
                module="documents",
                action="clause_explanation_stream",
                resource_id=doc.id,
                model_version=GEMINI_MODEL,
            )
        )
        await self.db.commit()
        meta = json.dumps({"document_id": doc.id, "cached": False, "disclaimer": LEGAL_DISCLAIMER})
        yield f"event: metadata\ndata: {meta}\n\n"
        yield "event: done\ndata: [DONE]\n\n"

    async def list_documents(self, user_id: str) -> list[DocumentSummary]:
        result = await self.db.execute(
            select(LegalDocument)
            .where(LegalDocument.user_id == user_id)
            .order_by(LegalDocument.created_at.desc())
        )
        return [
            DocumentSummary(
                id=d.id,
                client_id=d.client_id,
                filename=d.filename,
                content_sha256=d.content_sha256,
                page_count=d.page_count,
                created_at=d.created_at,
            )
            for d in result.scalars().all()
        ]

    async def export_document(self, user_id: str, document_id: str, fmt: str = "json") -> tuple[str, str]:
        doc_result = await self.db.execute(
            select(LegalDocument).where(LegalDocument.id == document_id, LegalDocument.user_id == user_id)
        )
        doc = doc_result.scalar_one_or_none()
        if doc is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
        rows = await self.db.execute(
            select(DocumentAnalysis)
            .where(DocumentAnalysis.document_id == doc.id, DocumentAnalysis.user_id == user_id)
            .order_by(DocumentAnalysis.created_at.desc())
        )
        analyses = rows.scalars().all()

        if fmt == "json":
            payload = {
                "document": {
                    "id": doc.id,
                    "filename": doc.filename,
                    "page_count": doc.page_count,
                    "created_at": doc.created_at.isoformat(),
                },
                "analyses": [
                    {
                        "id": a.id,
                        "analysis_type": a.analysis_type,
                        "jurisdiction": a.jurisdiction,
                        "model_version": a.model_version,
                        "result_json": a.result_json,
                        "result_text": a.result_text,
                        "created_at": a.created_at.isoformat(),
                    }
                    for a in analyses
                ],
                "disclaimer": LEGAL_DISCLAIMER,
            }
            return json.dumps(payload, indent=2), "application/json"

        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                ["analysis_type", "section", "page", "severity", "issue_or_rule", "recommendation_or_notes"]
            )
            for a in analyses:
                rj = a.result_json or {}
                for finding in rj.get("findings", []) or rj.get("risks_and_red_flags", []):
                    writer.writerow([
                        a.analysis_type,
                        finding.get("section") or finding.get("clause_section", ""),
                        finding.get("page", ""),
                        finding.get("severity", ""),
                        finding.get("clause_title") or finding.get("why_it_matters", ""),
                        finding.get("suggested_counter_wording") or finding.get("recommendation", ""),
                    ])
                for rule in rj.get("playbook_evaluation", []):
                    writer.writerow([
                        "playbook",
                        rule.get("section", ""),
                        rule.get("page", ""),
                        rule.get("status", ""),
                        rule.get("rule", ""),
                        rule.get("notes", ""),
                    ])
            return buf.getvalue(), "text/csv"

        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="format must be 'json' or 'csv'",
        )

    async def delete_document(self, user_id: str, document_id: str) -> dict[str, str]:
        doc_result = await self.db.execute(
            select(LegalDocument).where(LegalDocument.id == document_id, LegalDocument.user_id == user_id)
        )
        doc = doc_result.scalar_one_or_none()
        if doc is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
        sha = doc.content_sha256
        await self.db.execute(
            delete(LegalDocument).where(LegalDocument.id == document_id, LegalDocument.user_id == user_id)
        )
        if self.redis is not None:
            await self.redis.delete(f"{CLAUSES_CACHE_PREFIX}{sha}")
        self.db.add(
            AuditLog(
                user_id=user_id,
                module="documents",
                action="delete_document",
                resource_id=document_id,
            )
        )
        await self.db.commit()
        return {"message": "Document and all analyses permanently deleted"}


async def run_document_worker(redis_client: Redis) -> None:
    cache_ttl = 3600
    while True:
        try:
            item = await redis_client.brpop(DOCUMENT_JOB_QUEUE, timeout=2)
            if not item:
                await asyncio.sleep(0.05)
                continue
            _, raw_payload = item
            payload = json.loads(raw_payload)
            job_id = payload["job_id"]
            task_type = payload["task"]
            await redis_client.hset(
                f"job:{job_id}",
                mapping={
                    "job_id": job_id,
                    "status": "processing",
                    "updated_at": datetime.now(tz=timezone.utc).isoformat(),
                },
            )
            await redis_client.expire(f"job:{job_id}", cache_ttl)

            try:
                async with AsyncSessionLocal() as db:
                    if task_type == "overview":
                        jurisdiction_note = payload.get("jurisdiction") or "Not specified (flag jurisdiction if inferable from text)"
                        prompt = f"""You are a senior legal document analyst. Analyze the document strictly from its text.
Jurisdiction context: {jurisdiction_note}

Rules:
- Never fabricate facts absent from the document.
- Cite exact page numbers (e.g. [Page 2]) and clause/section numbers.
- Plain English only; define legal terms briefly in brackets.
- Return VALID JSON only (no markdown fences).

Required JSON schema:
{{
  "document_overview": {{
    "type": "string",
    "purpose": "string",
    "governing_law": "string",
    "jurisdiction": "string",
    "execution_date": "string",
    "registration_status": "string",
    "document_status": "string",
    "financial_value": "string"
  }},
  "parties_involved": [
    {{"role": "string", "name": "string", "identifier": "string", "page": 1, "flags": "string"}}
  ],
  "key_dates_and_deadlines": [
    {{"event": "string", "date_or_trigger": "string", "notice_or_grace_period": "string", "consequence_if_missed": "string", "page": 1, "section": "string"}}
  ],
  "obligations_by_party": [
    {{"party": "string", "clause": "string", "page": 1, "obligation": "string"}}
  ],
  "risks_and_red_flags": [
    {{"clause_section": "string", "page": 1, "quote": "string", "severity": "CRITICAL|HIGH|MEDIUM|LOW", "why_it_matters": "string", "recommendation": "string"}}
  ],
  "jurisdiction_warnings": ["string"],
  "missing_information": [{{"element": "string", "why_it_matters": "string"}}],
  "plain_language_summary": "string",
  "glossary": [{{"term": "string", "meaning": "string"}}],
  "validity_checklist": {{
    "signatures": "PRESENT|MISSING|N/A",
    "witnesses": "PRESENT|MISSING|N/A",
    "notarization_or_registration": "PRESENT|MISSING|N/A",
    "stamp_duty": "PRESENT|MISSING|N/A",
    "date_and_place": "PRESENT|MISSING|N/A",
    "governing_law_and_disputes": "PRESENT|MISSING|N/A",
    "termination_clause": "PRESENT|MISSING|N/A"
  }},
  "recommended_next_steps": ["string"],
  "disclaimer": "{LEGAL_DISCLAIMER}"
}}

Document:
{payload["doc_text"][:30000]}
"""
                        result = await generate_json(prompt)
                        await redis_client.set(
                            payload["cache_key"],
                            json.dumps(result, default=str),
                            ex=cache_ttl,
                        )
                        db.add(
                            DocumentAnalysis(
                                document_id=payload["document_id"],
                                user_id=payload["user_id"],
                                analysis_type="overview",
                                jurisdiction=payload.get("jurisdiction"),
                                result_json=result,
                                model_version=GEMINI_MODEL,
                            )
                        )
                    else:
                        text_out = await generate_text(
                            CLAUSE_EXPLANATION_PROMPT.format(
                                disclaimer=LEGAL_DISCLAIMER,
                                doc_text=payload["doc_text"][:30000],
                            )
                        )
                        result = {"text": text_out}
                        await redis_client.set(
                            payload["cache_key"],
                            json.dumps(result),
                            ex=cache_ttl,
                        )
                        db.add(
                            DocumentAnalysis(
                                document_id=payload["document_id"],
                                user_id=payload["user_id"],
                                analysis_type="clause_explanation",
                                result_text=text_out,
                                model_version=GEMINI_MODEL,
                            )
                        )
                    await db.commit()
                await redis_client.hset(
                    f"job:{job_id}",
                    mapping={
                        "job_id": job_id,
                        "status": "completed",
                        "updated_at": datetime.now(tz=timezone.utc).isoformat(),
                        "result": json.dumps(result, default=str),
                    },
                )
                await redis_client.expire(f"job:{job_id}", cache_ttl)
            except Exception as exc:
                await redis_client.hset(
                    f"job:{job_id}",
                    mapping={
                        "job_id": job_id,
                        "status": "failed",
                        "updated_at": datetime.now(tz=timezone.utc).isoformat(),
                        "error": str(exc),
                    },
                )
                await redis_client.expire(f"job:{job_id}", cache_ttl)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(1)
