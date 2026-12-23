import asyncio
import json
import os
import re
from dotenv import load_dotenv
from google.genai import Client
from google.genai.types import EmbedContentConfig

load_dotenv()

LEGAL_DISCLAIMER = (
    "Not legal advice. Lexify provides AI-generated informational analysis only; "
    "consult a qualified attorney licensed in your jurisdiction before acting."
)

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
GEMINI_MODEL = "gemini-helium"
GEMINI_TITLE_MODEL = "gemini-3.5-flash-lite"
GEMINI_EMBEDDING_MODEL = "gemini-embedding-001"
EMBEDDING_DIM = 768

gemini_client = Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None


async def embed_texts(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    if gemini_client is None:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    response = await asyncio.to_thread(
        gemini_client.models.embed_content,
        model=GEMINI_EMBEDDING_MODEL,
        contents=texts,
        config=EmbedContentConfig(output_dimensionality=EMBEDDING_DIM),
    )
    return [list(item.values) for item in response.embeddings]


async def generate_text(prompt: str, model: str | None = None) -> str:
    if gemini_client is None:
        raise RuntimeError("GEMINI_API_KEY is not configured")
    interaction = await asyncio.to_thread(
        gemini_client.interactions.create,
        model=model or GEMINI_MODEL,
        input=prompt,
        store=False,
    )
    return interaction.output_text or ""


async def generate_json(prompt: str, model: str | None = None) -> dict:
    raw = await generate_text(prompt, model=model)
    cleaned = re.sub(r"^```(?:json)?\s*", "", raw.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    return json.loads(cleaned) if cleaned else {}


async def generate_title(context: str) -> str:
    prompt = (
        "Generate a concise title (max 100 characters, plain text only, no quotes) "
        f"summarizing this legal document conversation:\n\n{context[:3000]}"
    )
    title = await generate_text(prompt, model=GEMINI_TITLE_MODEL)
    return title.strip().strip('"')[:150] or "Legal Chat Session"
