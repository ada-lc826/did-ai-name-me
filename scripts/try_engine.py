"""Ask one question to one engine and print a short summary.

Usage:
    uv run python scripts/try_engine.py --engine perplexity
    uv run python scripts/try_engine.py --engine openai
    uv run python scripts/try_engine.py --engine claude --question "..." --country US --city Austin
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running the script directly without installing the project.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from geo.engines import ask_claude, ask_openai, ask_perplexity  # noqa: E402

ENGINES = {"perplexity": ask_perplexity, "openai": ask_openai, "claude": ask_claude}


def main() -> int:
    parser = argparse.ArgumentParser(description="Ask one engine one question.")
    parser.add_argument("--engine", required=True, choices=sorted(ENGINES))
    parser.add_argument("--question", default="What are the best coffee shops in Austin?")
    parser.add_argument("--country", default="US")
    parser.add_argument("--city", default="Austin")
    parser.add_argument("--timeout", type=float, default=12)
    args = parser.parse_args()

    res = ENGINES[args.engine](args.question, args.country, args.city, timeout_s=args.timeout)
    print(f"engine:       {res['engine']}")
    print(f"model:        {res['model']}")
    print(f"status:       {res['status']}" + (f" ({res['reason']})" if res.get("reason") else ""))
    print(f"text length:  {len(res['text'])} chars")
    print(f"citations:    {len(res['citations'])}")
    print(f"latency:      {res['latency_ms']} ms")
    if "web_search_requests" in res:
        print(f"web searches: {res['web_search_requests']}")
    if res["text"]:
        preview = res["text"][:200].replace("\n", " ")
        print(f"preview:      {preview}{'...' if len(res['text']) > 200 else ''}")
    return 0 if res["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
