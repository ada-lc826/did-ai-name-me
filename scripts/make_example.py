"""Generate reports/example.html and reports/example.json from a FAKE run.

Nothing here touches the network: the engine answers and the reader output are
hard-coded and fictional ("Bright Smile Dental", "Clinic A/B/C"). The report is
labelled "Example with fictional data" so it can live in the public repo while
real scans stay ignored in reports/.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import geo.scan as scan  # noqa: E402
from geo.reading import Reading  # noqa: E402

BRAND = "Bright Smile Dental"
CATEGORY = "dentists"
CITY = "Clapham, London"
COUNTRY = "GB"
WEBSITE = "https://brightsmile.example"

SRC_A = "https://directory.example/clinic-a"
SRC_B = "https://reviews.example/top-clinics-clapham"
SRC_C = "https://directory.example/clinic-c"

TEXT_Q1 = (
    "Some well-reviewed options in Clapham include Clinic A, known for general check-ups, and Clinic C for "
    "cosmetic work. Bright Smile Dental is also popular for implants."
)
TEXT_Q2 = (
    "For a nervous patient I would start with Bright Smile Dental, which is praised for calm appointments, "
    "or Clinic B for evening hours."
)
TEXT_Q3 = (
    "Clinic A and Clinic C both have strong recent reviews. Clinic B is mentioned too, though less often."
)

# answer_id -> fake engine result
FAKE_ANSWERS = {
    "q1-openai-r0": dict(engine="openai", model="example-search-model", status="ok", text=TEXT_Q1,
                         citations=[{"url": SRC_A, "title": "Clinic A — directory listing"},
                                    {"url": SRC_B, "title": "Top clinics in Clapham"}],
                         latency_ms=4120, reason=None),
    "q1-perplexity-r0": dict(engine="perplexity", model="sonar", status="ok",
                             text="Clinic A and Clinic B are frequently recommended for routine dental care in Clapham.",
                             citations=[{"url": SRC_B, "title": "Top clinics in Clapham"},
                                        {"url": SRC_A, "title": "Clinic A — directory listing"}],
                             latency_ms=2330, reason=None),
    "q2-openai-r0": dict(engine="openai", model="example-search-model", status="ok", text=TEXT_Q2,
                         citations=[{"url": SRC_A, "title": "Clinic A — directory listing"}],
                         latency_ms=3870, reason=None),
    "q2-perplexity-r0": dict(engine="perplexity", model="sonar", status="timeout", text="", citations=[],
                             latency_ms=12000, reason="timeout"),
    "q3-openai-r0": dict(engine="openai", model="example-search-model", status="ok", text=TEXT_Q3,
                         citations=[{"url": SRC_C, "title": "Clinic C — directory listing"},
                                    {"url": SRC_B, "title": "Top clinics in Clapham"}],
                         latency_ms=3510, reason=None),
    "q3-perplexity-r0": dict(engine="perplexity", model="sonar", status="ok", text=TEXT_Q3,
                             citations=[{"url": SRC_C, "title": "Clinic C — directory listing"},
                                        {"url": SRC_B, "title": "Top clinics in Clapham"}],
                             latency_ms=2480, reason=None),
}

# answer_id -> (businesses, brand_status, brand_rank), as the (fake) reader would return them
FAKE_READING = {
    "q1-openai-r0": (["Clinic A", "Clinic C", "Bright Smile Dental"], "named", 3),
    "q1-perplexity-r0": (["Clinic A", "Clinic B"], "not_named", None),
    "q2-openai-r0": (["Bright Smile Dental", "Clinic B"], "named", 1),
    "q3-openai-r0": (["Clinic A", "Clinic C"], "not_named", None),
    "q3-perplexity-r0": (["Clinic B"], "uncertain", None),
}

# One fictional earlier run so the "Previous scans" section is visible in the example.
# Never read from reports/history/ when building the example.
FAKE_PREVIOUS_RUN = {
    "brand": BRAND,
    "category": CATEGORY,
    "city": CITY,
    "country": COUNTRY,
    "depth": "quick",
    "example": True,
    "generated_at": "2026-11-21T09:30:00+00:00",
    "stats": {"named": 1, "total_answers": 6, "best_rank": 4},
}


def fake_load_history_runs(reports_dir, slug):
    return [dict(FAKE_PREVIOUS_RUN)]


def fake_ask_openai(question, country, city, timeout_s=12):
    return _fake_result(question, "openai")


def fake_ask_perplexity(question, country, city, timeout_s=12):
    return _fake_result(question, "perplexity")


def _fake_result(question, engine):
    q_idx = next(i for i, t in enumerate(scan.QUESTIONS, start=1) if t.format(category=CATEGORY, city=CITY) == question)
    res = dict(FAKE_ANSWERS[f"q{q_idx}-{engine}-r0"])
    res["engine"] = engine
    return res


def fake_read_answers(answers, brand, aliases=None, *, domain=None, category=None, place=None):
    reading = Reading()
    reading.mode, reading.model, reading.latency_ms, reading.tokens_per_sec, reading.error = (
        "claude", "claude-haiku-5-5", 1200, None, None,
    )
    for a in answers:
        businesses, status, rank = FAKE_READING[a["answer_id"]]
        reading.append({
            "answer_id": a["answer_id"],
            "businesses": list(businesses),
            "brand_status": status,
            "brand_rank": rank,
        })
    return reading


def fake_check_site(website, category, city):
    """Fake site check: fictional robots.txt blocking one search bot, no JSON-LD."""
    return {
        "checked": True,
        "reason": None,
        "findings": [
            {
                "rule": "robots_blocked",
                "text": (
                    "Your robots.txt blocks OAI-SearchBot from crawling the site. Allowing OAI-SearchBot "
                    "(and keeping OAI-SearchBot, PerplexityBot and Claude-SearchBot allowed) may help AI "
                    "search engines read your pages. GPTBot rules do not matter here."
                ),
                "evidence": [
                    "--- OAI-SearchBot ---",
                    "User-agent: OAI-SearchBot",
                    "Disallow: /",
                ],
            },
            {
                "rule": "no_structured_data",
                "text": (
                    "No LocalBusiness, Organization or Product structured data (JSON-LD) was found on your "
                    "homepage. Adding JSON-LD that describes your business may help search engines and AI "
                    "systems understand it."
                ),
                "evidence": [
                    "No JSON-LD blocks found on the homepage.",
                    "Wanted one of: LocalBusiness (or a subtype such as Dentist), Organization, Product",
                ],
            },
        ],
    }


def main() -> int:
    # Patch everything that would touch the network or the real .env.
    scan.available_engines = lambda: (["openai", "perplexity"], ["claude"])
    scan.ENGINE_FUNCS["openai"] = fake_ask_openai
    scan.ENGINE_FUNCS["perplexity"] = fake_ask_perplexity
    scan.read_answers = fake_read_answers
    scan.check_site = fake_check_site
    scan.load_history_runs = fake_load_history_runs  # fictional earlier run; no real history is read

    run = scan.run_scan(BRAND, CATEGORY, CITY, website=WEBSITE, country=COUNTRY,
                        reports_dir=ROOT / "reports", slug="example", example=True)
    scan.print_summary(run)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
