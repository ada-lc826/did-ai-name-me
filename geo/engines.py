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

import anthropic
import httpx
from dotenv import load_dotenv

# Load .env from the project root regardless of the current working directory.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

PERPLEXITY_URL = "https://api.perplexity.ai/chat/completions"
OPENAI_URL = "https://api.openai.com/v1/responses"
# Pinned explicitly: this shell sets ANTHROPIC_BASE_URL for Claude Code (Fireworks),
# so the SDK must never pick the endpoint or key up from ANTHROPIC_* env vars.
CLAUDE_BASE_URL = "https://api.anthropic.com"


def _result(
    engine: str,
    model: str,
    *,
    text: str = "",
    citations: list[dict] | None = None,
    latency_ms: int = 0,
    status: str = "ok",
    reason: str | None = None,
    web_search_requests: int | None = None,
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
    if web_search_requests is not None:
        out["web_search_requests"] = web_search_requests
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
    # Citations always come from the output_text annotations.
    output_text = data.get("output_text")
    raw_citations: list[dict] = []
    part_texts: list[str] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        for part in item.get("content") or []:
            if not isinstance(part, dict) or part.get("type") != "output_text":
                continue
            part_texts.append(part.get("text") or "")
            for ann in part.get("annotations") or []:
                if isinstance(ann, dict) and ann.get("type") == "url_citation":
                    raw_citations.append({"url": ann.get("url"), "title": ann.get("title")})

    if isinstance(output_text, str) and output_text.strip():
        text = output_text
    else:
        text = "\n".join(t for t in part_texts if t)
    text = text.strip()
    return _result(
        engine, model,
        text=text, citations=_dedupe_citations(raw_citations), latency_ms=latency, status="ok",
    )


def _field(obj, name: str, default=None):
    """Read a field from either an SDK model object or a plain dict."""
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def ask_claude(question: str, country: str, city: str = "", timeout_s: float = 12) -> dict:
    """Ask Claude with the server-side web_search tool on, via the anthropic SDK."""
    engine = "claude"
    model = os.getenv("CLAUDE_SCAN_MODEL") or "claude-haiku-5-5"
    api_key = (os.getenv("CLAUDE_SCAN_API_KEY") or "").strip()
    if not api_key:
        return _result(engine, model, status="error", reason="no key")

    location: dict = {"type": "approximate", "country": country}
    if city:
        location["city"] = city
    tools = [
        {
            "type": "web_search_20250305",
            "name": "web_search",
            "max_uses": 3,
            "user_location": location,
        }
    ]

    start = time.perf_counter()
    deadline = start + timeout_s
    messages: list[dict] = [{"role": "user", "content": question}]
    text_parts: list[str] = []
    raw_citations: list[dict] = []
    web_search_requests = 0

    client = anthropic.Anthropic(
        api_key=api_key,
        base_url=CLAUDE_BASE_URL,
        timeout=timeout_s,
        max_retries=0,
    )
    try:
        # At most two calls: the original request, plus one continuation on pause_turn.
        for attempt in range(2):
            remaining = deadline - time.perf_counter()
            if attempt > 0 and remaining <= 0.05:
                break  # out of time to continue; return what we have
            try:
                resp = client.messages.create(
                    model=model,
                    max_tokens=1024,
                    messages=messages,
                    tools=tools,
                    timeout=max(remaining, 0.05),
                )
            except anthropic.APITimeoutError:
                return _result(engine, model, text="\n".join(text_parts).strip(),
                               citations=_dedupe_citations(raw_citations),
                               latency_ms=_elapsed_ms(start), status="timeout", reason="timeout",
                               web_search_requests=web_search_requests)
            except anthropic.APIStatusError as exc:
                return _result(
                    engine, model, latency_ms=_elapsed_ms(start), status="error",
                    reason=_redact(f"http {exc.status_code}: {str(exc)[:300]}", api_key),
                )
            except (anthropic.APIConnectionError, anthropic.AnthropicError) as exc:
                return _result(
                    engine, model, latency_ms=_elapsed_ms(start), status="error",
                    reason=_redact(f"{type(exc).__name__}: {exc}", api_key),
                )

            for block in _field(resp, "content") or []:
                if _field(block, "type") != "text":
                    continue
                text_parts.append(_field(block, "text") or "")
                for cit in _field(block, "citations") or []:
                    if _field(cit, "type") == "web_search_result_location":
                        raw_citations.append({"url": _field(cit, "url"), "title": _field(cit, "title")})

            usage = _field(resp, "usage")
            server_tool_use = _field(usage, "server_tool_use") if usage is not None else None
            if server_tool_use is not None:
                web_search_requests += int(_field(server_tool_use, "web_search_requests", 0) or 0)

            if _field(resp, "stop_reason") == "pause_turn" and attempt == 0:
                messages.append({"role": "assistant", "content": _field(resp, "content")})
                continue
            break
    finally:
        client.close()

    text = "\n".join(t for t in text_parts if t).strip()
    return _result(
        engine, model,
        text=text, citations=_dedupe_citations(raw_citations),
        latency_ms=_elapsed_ms(start), status="ok",
        web_search_requests=web_search_requests,
    )
