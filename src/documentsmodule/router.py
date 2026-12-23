import json
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from fastapi.responses import StreamingResponse
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from src.documentsmodule.schema import (
    CompareResponse,
    DocumentSummary,
    JobStatusResponse,
    RiskCheckResponse,
)
from src.documentsmodule.service import DocumentService
from src.utils.database import get_db
from src.utils.parser import parse_upload
from src.utils.rate_limit import rate_limit
from src.utils.redis import get_redis
from src.utils.security import AuthenticatedUser, get_current_user

router = APIRouter(tags=["Documents Module"])


@router.post("/analyze", response_model=JobStatusResponse, status_code=status.HTTP_202_ACCEPTED)
@rate_limit(max_requests=10, window_seconds=60, scope="doc_analyze")
async def analyze_document(
    request: Request,
    file: UploadFile = File(...),
    jurisdiction: str | None = Form(default=None),
    client_id: str | None = Form(default=None),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> JobStatusResponse:
    parsed = await parse_upload(file)
    return await DocumentService(db, redis_client).queue_overview_analysis(
        current_user.user_id,
        parsed,
        jurisdiction=jurisdiction,
        client_id=client_id,
    )


@router.post("/analyze/risks", response_model=RiskCheckResponse)
@rate_limit(max_requests=10, window_seconds=60, scope="doc_risks")
async def analyze_risks(
    request: Request,
    file: UploadFile = File(...),
    jurisdiction: str | None = Form(default=None),
    playbook: str | None = Form(default=None, description="Optional JSON array of rule strings"),
    client_id: str | None = Form(default=None),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> RiskCheckResponse:
    parsed_rules: list[str] | None = None
    if playbook:
        try:
            loaded = json.loads(playbook)
            if not isinstance(loaded, list) or not all(isinstance(r, str) for r in loaded):
                raise ValueError("playbook must be a JSON list of strings")
            parsed_rules = loaded
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    parsed = await parse_upload(file)
    return await DocumentService(db, redis_client).analyze_risks(
        current_user.user_id,
        parsed,
        jurisdiction=jurisdiction,
        playbook=parsed_rules,
        client_id=client_id,
    )


@router.post("/compare", response_model=CompareResponse)
@rate_limit(max_requests=10, window_seconds=60, scope="doc_compare")
async def compare_documents(
    request: Request,
    doc_a: UploadFile = File(...),
    doc_b: UploadFile = File(...),
    mode: str = Form(default="diff", description="'diff' (v1 vs v2) or 'conflict' (MSA/SOW/Addendum)"),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> CompareResponse:
    parsed_a = await parse_upload(doc_a)
    parsed_b = await parse_upload(doc_b)
    return await DocumentService(db, redis_client).compare_documents(
        current_user.user_id,
        parsed_a,
        parsed_b,
        mode=mode,
    )


@router.post("/clause-explanation")
@rate_limit(max_requests=10, window_seconds=60, scope="doc_clauses")
async def clause_explanation_stream(
    request: Request,
    file: UploadFile = File(...),
    client_id: str | None = Form(default=None),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> StreamingResponse:
    parsed = await parse_upload(file)
    service = DocumentService(db, redis_client)
    return StreamingResponse(
        service.stream_clause_explanation(current_user.user_id, parsed, client_id=client_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/clause-explanation/job", response_model=JobStatusResponse, status_code=status.HTTP_202_ACCEPTED)
@rate_limit(max_requests=10, window_seconds=60, scope="doc_clauses_job")
async def clause_explanation_job(
    request: Request,
    file: UploadFile = File(...),
    client_id: str | None = Form(default=None),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> JobStatusResponse:
    parsed = await parse_upload(file)
    return await DocumentService(db, redis_client).queue_clause_explanation_job(
        current_user.user_id,
        parsed,
        client_id=client_id,
    )


@router.get("/jobs/{job_id}", response_model=JobStatusResponse)
async def get_job_status(
    job_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> JobStatusResponse:
    return await DocumentService(db, redis_client).get_job(job_id)


@router.get("", response_model=list[DocumentSummary])
async def list_documents(
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> list[DocumentSummary]:
    return await DocumentService(db, redis_client).list_documents(current_user.user_id)


@router.get("/{document_id}/export")
async def export_document(
    document_id: str,
    format: str = Query(default="json", pattern="^(json|csv)$"),
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> Response:
    content, media_type = await DocumentService(db, redis_client).export_document(
        current_user.user_id,
        document_id,
        fmt=format,
    )
    ext = "json" if format == "json" else "csv"
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="lexify-export-{document_id}.{ext}"'},
    )


@router.delete("/{document_id}")
async def delete_document(
    document_id: str,
    current_user: AuthenticatedUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    redis_client: Redis = Depends(get_redis),
) -> dict[str, str]:
    return await DocumentService(db, redis_client).delete_document(current_user.user_id, document_id)
