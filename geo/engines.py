"""Ask AI search engines one question and return a normalised answer dict.

Return shape (both engines):
    {
        "engine": "perplexity" | "openai",
        "model": str,
        "text": str,
        "citations": [{"url": str, "title": str | None}, ...],
        "latency_ms": int,
        "status": "ok" | "timeout" | "error",
        "reason": str,          # only on timeout / error
    }

Keys are read from .env and never printed or included in results.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import httpx
from dotenv import load_dotenv

# Load .env from the project root regardless of the current working directory.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

PERPLEXITY_URL = "https://api.perplexity.ai/chat/completions"
OPENAI_URL = "https://api.openai.com/v1/responses"


def _result(
    engine: str,
    model: str,
    *,
    text: str = "",
    citations: list[dict] | None = None,
    latency_ms: int = 0,
    status: str = "ok",
    reason: str | None = None,
) -> dict:
    out: dict = {
        "engine": engine,
        "model": model,
        "text": text,
        "citations": citations or [],
        "latency_ms": latency_ms,
        "status": status,
    }
    if reason is not None:
        out["reason"] = reason
    return out


def _elapsed_ms(start: float) -> int:
    return int(round((time.perf_counter() - start) * 1000))


def _redact(message: str, secret: str | None) -> str:
    """Make sure an error message can never leak the API key."""
    if secret:
        message = message.replace(secret, "[redacted]")
    return message


def _dedupe_citations(items: list[dict]) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for c in items:
        url = (c.get("url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        title = c.get("title")
        out.append({"url": url, "title": title.strip() if isinstance(title, str) and title.strip() else None})
    return out


def ask_perplexity(question: str, country: str, city: str = "", timeout_s: float = 12) -> dict:
    """Ask Perplexity's chat completions endpoint with web search on."""
    engine = "perplexity"
    model = os.getenv("PERPLEXITY_SCAN_MODEL") or "sonar"
    api_key = (os.getenv("PERPLEXITY_API_KEY") or "").strip()
    if not api_key:
        return _result(engine, model, status="error", reason="no key")

    location: dict = {"country": country}
    if city:
        location["city"] = city

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": question}],
        "web_search_options": {"user_location": location},
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    start = time.perf_counter()
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout_s)) as client:
            resp = client.post(PERPLEXITY_URL, json=payload, headers=headers)
    except httpx.TimeoutException:
        return _result(engine, model, latency_ms=_elapsed_ms(start), status="timeout", reason="timeout")
    except httpx.HTTPError as exc:
        return _result(
            engine, model, latency_ms=_elapsed_ms(start), status="error",
            reason=_redact(f"{type(exc).__name__}: {exc}", api_key),
        )

    latency = _elapsed_ms(start)
    if resp.status_code >= 400:
        return _result(
            engine, model, latency_ms=latency, status="error",
            reason=_redact(f"http {resp.status_code}: {resp.text[:300]}", api_key),
        )

    try:
        data = resp.json()
        text = (data["choices"][0]["message"].get("content") or "").strip()
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        return _result(engine, model, latency_ms=latency, status="error", reason=f"bad response: {exc}")

    # Prefer search_results ({title, url, date}); fall back to citations ([url, ...]).
    raw_citations: list[dict] = []
    if isinstance(data.get("search_results"), list):
        raw_citations = [c for c in data["search_results"] if isinstance(c, dict)]
    if not raw_citations and isinstance(data.get("citations"), list):
        raw_citations = [{"url": u} for u in data["citations"] if isinstance(u, str)]

    return _result(
        engine, model,
        text=text, citations=_dedupe_citations(raw_citations), latency_ms=latency, status="ok",
    )


def ask_openai(question: str, country: str, city: str = "", timeout_s: float = 12) -> dict:
    """Ask OpenAI's Responses API with the web_search tool on."""
    engine = "openai"
    model = os.getenv("OPENAI_SCAN_MODEL") or "gpt-5.6-luna"
    api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        return _result(engine, model, status="error", reason="no key")

    location: dict = {"type": "approximate", "country": country}
    if city:
        location["city"] = city

    payload = {
        "model": model,
        "input": question,
        "tools": [{"type": "web_search", "user_location": location}],
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    start = time.perf_counter()
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout_s)) as client:
            resp = client.post(OPENAI_URL, json=payload, headers=headers)
    except httpx.TimeoutException:
        return _result(engine, model, latency_ms=_elapsed_ms(start), status="timeout", reason="timeout")
    except httpx.HTTPError as exc:
        return _result(
            engine, model, latency_ms=_elapsed_ms(start), status="error",
            reason=_redact(f"{type(exc).__name__}: {exc}", api_key),
        )

    latency = _elapsed_ms(start)
    if resp.status_code >= 400:
        return _result(
            engine, model, latency_ms=latency, status="error",
            reason=_redact(f"http {resp.status_code}: {resp.text[:300]}", api_key),
        )

    try:
        data = resp.json()
    except ValueError as exc:
        return _result(engine, model, latency_ms=latency, status="error", reason=f"bad response: {exc}")

    # The Responses API may return output_text directly, or text inside message items.
    text_parts: list[str] = []
    raw_citations: list[dict] = []
    if isinstance(data.get("output_text"), str):
        text_parts.append(data["output_text"])
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for part in item.get("content") or []:
            if not isinstance(part, dict) or part.get("type") != "output_text":
                continue
            if not text_parts:
                text_parts.append(part.get("text") or "")
            for ann in part.get("annotations") or []:
                if isinstance(ann, dict) and ann.get("type") == "url_citation":
                    raw_citations.append({"url": ann.get("url"), "title": ann.get("title")})

    text = "\n".join(t for t in text_parts if t).strip()
    return _result(
        engine, model,
        text=text, citations=_dedupe_citations(raw_citations), latency_ms=latency, status="ok",
    )
