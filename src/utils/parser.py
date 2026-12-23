import asyncio
import hashlib
import re
from dataclasses import dataclass
from io import BytesIO
from docx import Document
from fastapi import HTTPException, UploadFile, status
from PyPDF2 import PdfReader

MAX_UPLOAD_BYTES = 15 * 1024 * 1024
SECTION_RE = re.compile(
    r"^(?:section|clause|article|schedule|annexure|part)\s+[\dA-Za-z.\-]+|^\d+(?:\.\d+)*[.)]\s+[A-Z]",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ParsedPage:
    page_number: int
    text: str


@dataclass(frozen=True)
class TextChunk:
    chunk_index: int
    page_number: int
    section_hint: str
    content: str


@dataclass(frozen=True)
class ParsedDocument:
    filename: str
    content_sha256: str
    pages: list[ParsedPage]
    full_text: str
    chunks: list[TextChunk]


async def parse_upload(file: UploadFile) -> ParsedDocument:
    filename = file.filename or "document"
    lower = filename.lower()
    if not (lower.endswith(".pdf") or lower.endswith(".docx")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only .pdf and .docx files are supported",
        )

    contents = await file.read()
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"File exceeds maximum size of {MAX_UPLOAD_BYTES} bytes",
        )

    def _extract() -> list[ParsedPage]:
        if lower.endswith(".pdf"):
            reader = PdfReader(BytesIO(contents))
            return [
                ParsedPage(page_number=idx, text=text)
                for idx, page in enumerate(reader.pages, start=1)
                if (text := (page.extract_text() or "").strip())
            ]
        doc = Document(BytesIO(contents))
        paragraphs = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        return [
            ParsedPage(page_number=(i // 12) + 1, text=page_text)
            for i in range(0, len(paragraphs), 12)
            if (page_text := "\n".join(paragraphs[i : i + 12]).strip())
        ]

    pages = await asyncio.to_thread(_extract)
    full_text = "\n\n".join(f"[Page {p.page_number}]\n{p.text}" for p in pages).strip()
    if not full_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Empty or unreadable document",
        )

    chunks: list[TextChunk] = []
    section_hint = "General"
    idx = 0
    for page in pages:
        for line in page.text.splitlines():
            candidate = line.strip()
            if candidate and SECTION_RE.match(candidate):
                section_hint = candidate[:120]
                break
        start = 0
        while start < len(page.text):
            piece = page.text[start : start + 800].strip()
            if piece:
                for line in piece.splitlines():
                    candidate = line.strip()
                    if candidate and SECTION_RE.match(candidate):
                        section_hint = candidate[:120]
                        break
                chunks.append(
                    TextChunk(
                        chunk_index=idx,
                        page_number=page.page_number,
                        section_hint=section_hint,
                        content=piece,
                    )
                )
                idx += 1
            if start + 800 >= len(page.text):
                break
            start += 650

    return ParsedDocument(
        filename=filename,
        content_sha256=hashlib.sha256(contents).hexdigest(),
        pages=pages,
        full_text=full_text,
        chunks=chunks,
    )
