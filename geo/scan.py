"""Quick scan: ask the first 3 counted questions, read the answers, write a report.

Usage:
    uv run python -m geo.scan --brand "Crescent Lodge Dental" --category "dentist" --city "London" --website https://...

What it does (design doc sections 6.1-6.5):
  - Questions: the first 3 counted questions from 6.2, unchanged, no "list names" wording.
    Depth "deep" adds two more questions in the same style (5 questions, 3 answers each).
  - Engines: every engine whose key is configured. If only one engine is available,
    each question is asked twice (run_index 0 and 1) so the scan still has 6 answers.
  - All calls run in parallel (at most 6 at a time) under one hard time limit
    (15 s quick, 75 s deep); whatever came back is used.
  - Every real run is also saved to reports/history/<slug>/<UTC timestamp>.json so the
    report can compare with earlier scans of the same brand + category + city.
  - Answers are read with geo.reading.read_answers (model extracts, code checks).
  - Only successful answers are counted.
  - Writes reports/<slug>.html (static, all text escaped) and reports/<slug>.json (raw run).
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import html
import json
import math
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv

from geo.engines import ask_claude, ask_openai, ask_perplexity
from geo.reading import (
    GENERIC_DESCRIPTORS,
    brand_candidates,
    category_words,
    is_generic_name,
    normalise,
    read_answers,
)
from geo.sitecheck import SEARCH_BOTS, check_site, order_findings

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

HARD_LIMIT_S = 15.0
DEEP_LIMIT_S = 75.0
ENGINE_TIMEOUT_S = 12.0
# At most 6 engine calls in flight at once (any depth).
MAX_CONCURRENT_CALLS = 6

# Order used everywhere a list of engines is shown.
ENGINES = ["openai", "perplexity", "claude"]
ENGINE_KEYS = {
    "openai": "OPENAI_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
    "claude": "CLAUDE_SCAN_API_KEY",
}
ENGINE_FUNCS = {"openai": ask_openai, "perplexity": ask_perplexity, "claude": ask_claude}
ENGINE_LABEL = {
    "openai": "OpenAI web search (API)",
    "perplexity": "Perplexity API",
    "claude": "Claude API",
}
ENGINE_APP = {"openai": "OpenAI", "perplexity": "Perplexity", "claude": "Claude"}

# Section 6.2: the first 3 counted questions (quick scan).
# {category} is used exactly as the user typed it, as a plural noun ("dentists",
# "nail salons"), so the questions read the way a person would ask them.
QUESTIONS = [
    "What are the best {category} in {city}?",
    "I'm looking for {category} in {city}. Who would you recommend, and why?",
    "Which {category} in {city} have the best reviews?",
]

# Depth "deep": the 3 quick questions plus two more, same rules — no brand name,
# no "list names" wording, category-neutral. A deep scan is 5 questions x 3 answers = 15.
DEEP_EXTRA_QUESTIONS = [
    "I need {category} in {city} that take new patients or customers. Who should I contact?",
    "How do the best {category} in {city} compare on price and quality?",
]
DEEP_QUESTIONS = QUESTIONS + DEEP_EXTRA_QUESTIONS

DEPTHS = ("quick", "deep")
DEPTH_LABEL = {"quick": "Quick scan", "deep": "Deeper scan"}


def depth_limit_s(depth: str) -> float:
    """Overall time budget: 15 s for quick, 75 s for deep."""
    return DEEP_LIMIT_S if depth == "deep" else HARD_LIMIT_S


# --------------------------------------------------------------------------- #
# Asking
# --------------------------------------------------------------------------- #

def available_engines() -> tuple[list[str], list[str]]:
    avail, missing = [], []
    for e in ENGINES:
        if (os.getenv(ENGINE_KEYS[e]) or "").strip():
            avail.append(e)
        else:
            missing.append(e)
    return avail, missing


def build_plan(engines: list[str], category: str, city: str, depth: str = "quick") -> list[dict]:
    templates = DEEP_QUESTIONS if depth == "deep" else QUESTIONS
    if depth == "deep":
        # 3 answers per question (15 in total), spread across the engines in order.
        pairs = [(engines[i % len(engines)], i // len(engines)) for i in range(3)]
    else:
        runs = [0, 1] if len(engines) == 1 else [0]
        pairs = [(engine, run_index) for engine in engines for run_index in runs]
    plan = []
    for q_idx, template in enumerate(templates, start=1):
        question = template.format(category=category, city=city)
        for engine, run_index in pairs:
            plan.append({
                "answer_id": f"q{q_idx}-{engine}-r{run_index}",
                "question_index": q_idx,
                "question": question,
                "engine": engine,
                "run_index": run_index,
            })
    return plan


def ask_all(plan: list[dict], country: str, city: str, depth: str = "quick") -> tuple[list[dict], int]:
    """Ask every task in parallel (at most MAX_CONCURRENT_CALLS at a time).

    Returns (records in plan order, wall time ms)."""
    limit_s = depth_limit_s(depth)
    start = time.perf_counter()
    deadline = start + limit_s

    def run(task: dict) -> dict:
        fn = ENGINE_FUNCS[task["engine"]]
        return fn(task["question"], country, city, timeout_s=ENGINE_TIMEOUT_S)

    executor = cf.ThreadPoolExecutor(max_workers=max(1, min(len(plan), MAX_CONCURRENT_CALLS)))
    futures = {executor.submit(run, task): task for task in plan}
    done, pending = cf.wait(futures, timeout=max(0.0, deadline - time.perf_counter()))
    elapsed_ms = int(round((time.perf_counter() - start) * 1000))

    records: list[dict] = []
    for task in plan:
        fut = next((f for f, t in futures.items() if t is task), None)
        base = {**task, "status": "timeout", "model": None, "text": "", "citations": [],
                "latency_ms": elapsed_ms, "reason": f"overall {limit_s:.0f} s limit"}
        if fut is not None and fut in done:
            try:
                res = fut.result()
                base.update({
                    "status": res.get("status", "error"),
                    "model": res.get("model"),
                    "text": res.get("text") or "",
                    "citations": res.get("citations") or [],
                    "latency_ms": res.get("latency_ms", 0),
                    "reason": res.get("reason"),
                })
                if "web_search_requests" in res:
                    base["web_search_requests"] = res["web_search_requests"]
            except Exception as exc:  # noqa: BLE001
                base.update({"status": "error", "reason": f"{type(exc).__name__}: {exc}"})
        records.append(base)

    executor.shutdown(wait=False, cancel_futures=True)
    return records, elapsed_ms


# --------------------------------------------------------------------------- #
# Counting
# --------------------------------------------------------------------------- #

HONORIFICS = {"dr", "mr", "mrs", "ms", "miss", "mx", "prof", "sir"}


def competitor_key(name: str) -> str:
    """Grouping key for competitor names: no titles, case, punctuation or legal suffix."""
    tokens = normalise(name).split()
    while len(tokens) > 1 and tokens[0] in HONORIFICS:
        tokens = tokens[1:]
    return " ".join(tokens)


def _display_spelling(counter: Counter, order: list[str]) -> str:
    """Shortest spelling (fewest words); ties go to the most common, then the first seen."""
    first = {s: i for i, s in enumerate(order)}
    return min(order, key=lambda s: (len(s.split()), -counter[s], first[s]))


SECOND_LEVEL_LABELS = {"co", "com", "org", "net", "gov", "ac", "edu", "me", "ltd", "plc"}


def registrable_domain_name(host: str) -> str:
    """Normalised registrable name of a host: doctify.com -> "doctify", uk.yelp.com -> "yelp"."""
    host = (host or "").lower().split(":", 1)[0].strip(".")
    if host.startswith("www."):
        host = host[4:]
    labels = [l for l in host.split(".") if l]
    if not labels:
        return ""
    if len(labels) >= 3 and len(labels[-1]) == 2 and labels[-2] in SECOND_LEVEL_LABELS:
        name = labels[-3]
    elif len(labels) >= 2:
        name = labels[-2]
    else:
        name = labels[0]
    return normalise(name)


def cited_directory_names(records: list[dict]) -> set[str]:
    """Registrable names of every source domain cited in the successful answers."""
    names: set[str] = set()
    for r in records:
        if r.get("status") != "ok":
            continue
        for c in r.get("citations") or []:
            url = (c.get("url") or "").strip()
            if not re.match(r"^https?://", url, re.I):
                continue
            name = registrable_domain_name(urlparse(url).netloc)
            if name:
                names.add(name)
    return names


def canonical_competitor_key(key: str, place_words: set[str]) -> str:
    """Drop place/area words from a competitor key: "together dental clapham" -> "together dental"."""
    if not place_words:
        return key
    tokens = key.split()
    kept = [t for t in tokens if t not in place_words]
    return " ".join(kept) if kept else key


# How a cited source domain relates to the scan (shown in "Websites AI cited").
SITE_KIND_YOU = "your site"
SITE_KIND_BUSINESS = "a named business's site"
SITE_KIND_DIRECTORY = "directory / other"


def _compact(text: str) -> str:
    """Lowercase letters and digits only, no spaces or punctuation."""
    return "".join(normalise(text).split())


def _name_match_forms(name: str, generic_words: set[str]) -> list[str]:
    """Compact forms of a business name: all words, and with generic/category/place words removed."""
    tokens = normalise(name).split()
    if not tokens:
        return []
    forms: list[str] = []
    full = "".join(tokens)
    core = "".join(t for t in tokens if t not in generic_words)
    for f in (full, core):
        if f and f not in forms:
            forms.append(f)
    return forms


def _compact_match(a: str, b: str) -> bool:
    """Equal, or one contains the other. Very short strings only match exactly."""
    if not a or not b:
        return False
    if a == b:
        return len(a) >= 3
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return len(shorter) >= 4 and shorter in longer


def _site_generic_words(category: str | None, place: str | None) -> set[str]:
    return (
        set(GENERIC_DESCRIPTORS)
        | category_words(category)
        | set(normalise(place or "").split())
        | set(HONORIFICS)
    )


def _website_registrable(website: str | None) -> str:
    w = (website or "").strip()
    if not w:
        return ""
    if not re.match(r"^[a-z][a-z0-9+.-]*://", w, re.I):
        w = "https://" + w
    try:
        parsed = urlparse(w)
    except ValueError:
        return ""
    return registrable_domain_name(parsed.netloc or parsed.path)


def classify_source_domain(domain: str, brand: str, brand_website: str | None,
                           competitor_names: list[str] | None, category: str | None = None,
                           place: str | None = None) -> str:
    """Say whether a cited domain is the brand's site, a named business's site, or a directory."""
    reg = registrable_domain_name(domain)
    dom_compact = "".join(reg.split())
    if not dom_compact:
        return SITE_KIND_DIRECTORY
    brand_site = _website_registrable(brand_website)
    if brand_site and reg == brand_site:
        return SITE_KIND_YOU
    generic = _site_generic_words(category, place)
    if any(_compact_match(dom_compact, form) for form in _name_match_forms(brand, generic)):
        return SITE_KIND_YOU
    for name in competitor_names or []:
        if any(_compact_match(dom_compact, form) for form in _name_match_forms(name, generic)):
            return SITE_KIND_BUSINESS
    return SITE_KIND_DIRECTORY


def summarise(records: list[dict], reading, brand: str, website: str | None,
              category: str | None = None, place: str | None = None) -> dict:
    by_id = {r["answer_id"]: r for r in records}
    read_by_id = {row["answer_id"]: row for row in reading}

    ok_records = [r for r in records if r["status"] == "ok"]
    n_answers = len(ok_records)
    named = [r for r in ok_records if read_by_id.get(r["answer_id"], {}).get("brand_status") == "named"]
    uncertain = [r for r in ok_records if read_by_id.get(r["answer_id"], {}).get("brand_status") == "uncertain"]
    ranks = [read_by_id[r["answer_id"]]["brand_rank"] for r in named
             if read_by_id[r["answer_id"]].get("brand_rank") is not None]
    best_rank = min(ranks) if ranks else None

    engines_present = sorted({r["engine"] for r in records}, key=ENGINES.index)
    by_engine: dict[str, dict] = {}
    for engine in engines_present:
        rs = [r for r in records if r["engine"] == engine]
        ok = [r for r in rs if r["status"] == "ok"]
        e_named = [r for r in ok if read_by_id[r["answer_id"]]["brand_status"] == "named"]
        e_ranks = [read_by_id[r["answer_id"]]["brand_rank"] for r in e_named
                   if read_by_id[r["answer_id"]].get("brand_rank") is not None]
        by_engine[engine] = {
            "asked": len(rs),
            "answered": len(ok),
            "named": len(e_named),
            "uncertain": sum(1 for r in ok if read_by_id[r["answer_id"]]["brand_status"] == "uncertain"),
            "not_named": sum(1 for r in ok if read_by_id[r["answer_id"]]["brand_status"] == "not_named"),
            "best_rank": min(e_ranks) if e_ranks else None,
            "timed_out": sum(1 for r in rs if r["status"] == "timeout"),
            "errors": sum(1 for r in rs if r["status"] == "error"),
        }

    # Competitors: names in the checked lists, grouped by competitor_key (titles, case,
    # punctuation ignored) and with place/area words dropped ("Together Dental Clapham" and
    # "Together Dental" are one competitor). Brand excluded, and cited directories
    # (Doctify, Yelp, Trustpilot ...) are not competitors. Display the shortest spelling.
    candidates = brand_candidates(brand, [], website)
    place_words = set(normalise(place or "").split())
    directory_names = cited_directory_names(ok_records)
    comp_count: Counter[str] = Counter()
    comp_spellings: dict[str, Counter] = {}
    comp_order: dict[str, list[str]] = {}
    comp_engines: dict[str, set[str]] = {}
    for r in ok_records:
        seen_here: set[str] = set()
        for name in read_by_id[r["answer_id"]]["businesses"]:
            display_name = " ".join(name.split())
            if is_generic_name(display_name, category, place):
                continue  # generic phrase like "Emergency Dentist"
            key = competitor_key(display_name)
            if not key:
                continue
            key = canonical_competitor_key(key, place_words)
            if any(f" {c} " in f" {key} " or f" {key} " in f" {c} " for c in candidates):
                continue  # that's the brand itself
            if normalise(display_name) in directory_names or key in directory_names:
                continue  # a cited directory, not a competitor
            if key in seen_here:
                continue
            seen_here.add(key)
            comp_count[key] += 1
            spellings = comp_spellings.setdefault(key, Counter())
            order = comp_order.setdefault(key, [])
            if display_name not in spellings:
                order.append(display_name)
            spellings[display_name] += 1
            comp_engines.setdefault(key, set()).add(r["engine"])
    competitors = [
        {
            "name": _display_spelling(comp_spellings[k], comp_order[k]),
            "answers": c,
            "engines": sorted(comp_engines[k], key=ENGINES.index),
        }
        for k, c in sorted(comp_count.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    # Sources cited, grouped by domain. Count = citations across answers (a URL counts once
    # per answer); the link list keeps each URL only once per domain.
    domain_count: Counter[str] = Counter()
    domain_links: dict[str, list[dict]] = {}
    domain_urls: dict[str, set[str]] = {}
    for r in ok_records:
        seen_urls: set[str] = set()
        for c in r["citations"]:
            url = (c.get("url") or "").strip()
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            dom = (urlparse(url).netloc or "").lower()
            if dom.startswith("www."):
                dom = dom[4:]
            if not dom:
                continue
            domain_count[dom] += 1
            urls = domain_urls.setdefault(dom, set())
            if url not in urls:
                urls.add(url)
                domain_links.setdefault(dom, []).append({"url": url, "title": c.get("title"), "engine": r["engine"]})
    competitor_names = [c["name"] for c in competitors]
    sources = [
        {
            "domain": d,
            "count": c,
            "kind": classify_source_domain(d, brand, website, competitor_names, category, place),
            "links": domain_links[d],
        }
        for d, c in sorted(domain_count.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    # Section 6.5: Wilson 95% interval, only with at least 6 counted answers.
    # The two runs on one question are related, so the report calls it a rough range.
    wilson = None
    if n_answers >= 6:
        low, high = wilson_interval(len(named), n_answers)
        wilson = {"low": round(low, 4), "high": round(high, 4)}

    # Section 6.5: how many questions got different results across the two runs
    # (only questions with at least two successful answers can be compared).
    statuses_by_question: dict[int, list[str]] = {}
    for r in ok_records:
        statuses = statuses_by_question.setdefault(r["question_index"], [])
        statuses.append(read_by_id[r["answer_id"]]["brand_status"])
    compared = sum(1 for s in statuses_by_question.values() if len(s) >= 2)
    changed = sum(1 for s in statuses_by_question.values() if len(s) >= 2 and len(set(s)) > 1)

    return {
        "named": len(named),
        "total_answers": n_answers,
        "attempted": len(records),
        "uncertain": len(uncertain),
        "not_named": sum(1 for r in ok_records if read_by_id[r["answer_id"]]["brand_status"] == "not_named"),
        "best_rank": best_rank,
        "timed_out": sum(1 for r in records if r["status"] == "timeout"),
        "errors": sum(1 for r in records if r["status"] == "error"),
        "wilson": wilson,
        "changed_questions": changed,
        "compared_questions": compared,
        "by_engine": by_engine,
        "competitors": competitors,
        "sources": sources,
    }


def wilson_interval(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """Wilson score interval for k of n. 11 of 32 gives about 20%-52%."""
    if n <= 0:
        return (0.0, 0.0)
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


# --------------------------------------------------------------------------- #
# History: compare with the previous scan of the same slug
# --------------------------------------------------------------------------- #

def _history_dir(reports_dir: Path, slug: str) -> Path:
    return reports_dir / "history" / slug


def save_history_run(reports_dir: Path, slug: str, run: dict, ts: datetime) -> Path:
    """Save a run to reports/history/<slug>/<UTC timestamp>.json. Never raises for a bad slug."""
    d = _history_dir(reports_dir, slug)
    d.mkdir(parents=True, exist_ok=True)
    # Microseconds keep two runs in the same second apart; fixed width keeps sorting chronological.
    path = d / f"{ts.strftime('%Y%m%dT%H%M%S%fZ')}.json"
    path.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_history_runs(reports_dir: Path, slug: str) -> list[dict]:
    """Earlier runs for this slug, oldest first. Unreadable files are skipped."""
    runs: list[dict] = []
    for p in sorted(_history_dir(reports_dir, slug).glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            runs.append(data)
    return runs


def _history_date(generated_at) -> str:
    try:
        dt = datetime.fromisoformat(str(generated_at))
    except (TypeError, ValueError):
        return str(generated_at or "")
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def comparison_sentence(prev: dict, current: dict) -> str | None:
    """One honest sentence comparing this run with the most recent earlier one.

    Compares the 95% Wilson intervals: if they overlap, the difference can be chance
    and we say so; only when they do not overlap do we say "named more/less often".
    Never claims a fix worked.
    """
    ps, cs = prev.get("stats") or {}, current.get("stats") or {}
    pn, pt = ps.get("named", 0), ps.get("total_answers", 0)
    cn, ct = cs.get("named", 0), cs.get("total_answers", 0)
    if pt <= 0 or ct <= 0:
        return None
    pl, ph = wilson_interval(pn, pt)
    cl, ch = wilson_interval(cn, ct)
    counts = f"{pn} of {pt} then, {cn} of {ct} now"
    if cl <= ph and pl <= ch:
        return (f"No clear change: {counts}. With samples this small, "
                "a difference like this can be chance.")
    if cl > ph:
        return f"Named more often: {counts}."
    return f"Named less often: {counts}."


def build_history_view(previous_runs: list[dict], current_stats: dict) -> dict:
    """Rows for the "Previous scans" table (last 5, newest first) plus the comparison sentence."""
    rows = []
    for r in reversed(previous_runs[-5:]):
        s = r.get("stats") or {}
        rows.append({
            "date": _history_date(r.get("generated_at")),
            "depth": r.get("depth") or "quick",
            "named": s.get("named", 0),
            "total": s.get("total_answers", 0),
            "best_rank": s.get("best_rank"),
        })
    comparison = comparison_sentence(previous_runs[-1], {"stats": current_stats}) if previous_runs else None
    return {"previous": rows, "comparison": comparison}


# --------------------------------------------------------------------------- #
# "Fix first" findings (section 6.6)
# --------------------------------------------------------------------------- #

def cited_elsewhere_finding(records: list[dict], reading, brand: str, website: str | None = None,
                            *, competitor_names: list[str] | None = None, category: str | None = None,
                            place: str | None = None, top: int = 3, max_urls: int = 6) -> dict | None:
    """Design rule 4: directory/review domains cited in answers that did NOT name the brand, top 3.

    Domains that are a business's own site (the brand's site, or a named competitor's site)
    are excluded: "update your listing" advice only makes sense for directories and review sites.
    """
    read_by_id = {row["answer_id"]: row for row in reading}
    ok = [r for r in records if r["status"] == "ok"]
    not_named = [r for r in ok if read_by_id.get(r["answer_id"], {}).get("brand_status") != "named"]
    if not not_named:
        return None

    domain_answers: dict[str, set[str]] = {}
    domain_urls: dict[str, list[str]] = {}
    for r in not_named:
        seen_urls: set[str] = set()
        for c in r["citations"]:
            url = (c.get("url") or "").strip()
            if not url or url in seen_urls or not re.match(r"^https?://", url, re.I):
                continue
            seen_urls.add(url)
            dom = (urlparse(url).netloc or "").lower()
            if dom.startswith("www."):
                dom = dom[4:]
            if not dom:
                continue
            if classify_source_domain(dom, brand, website, competitor_names, category, place) != SITE_KIND_DIRECTORY:
                continue  # a business's own website, not a directory to list on
            domain_answers.setdefault(dom, set()).add(r["answer_id"])
            urls = domain_urls.setdefault(dom, [])
            if url not in urls:
                urls.append(url)
    if not domain_answers:
        return None

    ranked = sorted(domain_answers.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:top]
    evidence: list[str] = []
    parts: list[str] = []
    for dom, answers in ranked:
        parts.append(f"{dom} ({len(answers)} of {len(not_named)} answers that did not name you)")
        urls = domain_urls[dom]
        evidence.append(f"{dom} — cited in {len(answers)} of {len(not_named)} answers that did not name you")
        evidence.extend(urls[:max_urls])
        if len(urls) > max_urls:
            evidence.append(f"... and {len(urls) - max_urls} more from {dom}")
    return {
        "rule": "cited_elsewhere",
        "text": (
            "AI answers that did not name you often cited these directory or review sites: "
            + "; ".join(parts) + ". Checking or updating your listing there may help."
        ),
        "evidence": evidence,
    }


# --------------------------------------------------------------------------- #
# "Copy and adapt" blocks for the fixable findings
# --------------------------------------------------------------------------- #

PASTE_NOTE_SUFFIX = "This may help; we cannot promise it will change how AI answers describe you."


def _singular_category(category: str | None) -> str:
    """Naive singular for the example sentence: "dentists" -> "dentist", "nail salons" -> "nail salon"."""
    words = (category or "").strip().split()
    if words and len(words[-1]) > 3 and words[-1].lower().endswith("s"):
        words = words[:-1] + [words[-1][:-1]]
    return " ".join(words)


def _json_ld_paste(brand: str, website: str | None, city: str | None) -> dict:
    """JSON-LD LocalBusiness snippet. Only what we know is filled in; everything else
    is a clearly marked REPLACE: placeholder. No invented address, phone, rating or hours."""
    data = {
        "@context": "https://schema.org",
        "@type": "LocalBusiness",
        "name": brand,
        "url": website or "REPLACE: your website URL",
        "address": {
            "@type": "PostalAddress",
            "streetAddress": "REPLACE: street address",
            "addressLocality": city or "REPLACE: city or area",
        },
        "telephone": "REPLACE: phone",
    }
    body = json.dumps(data, ensure_ascii=False, indent=2)
    return {
        "label": "Copy and adapt: JSON-LD for your homepage",
        "content": f'<script type="application/ld+json">\n{body}\n</script>',
        "note": ("Fill in every REPLACE: part with your real details before publishing. "
                 + PASTE_NOTE_SUFFIX),
    }


def _robots_paste(finding: dict) -> dict | None:
    """The exact blocking lines we found (from the evidence) and the lines to use instead."""
    bots: list[str] = []
    blocking: dict[str, list[str]] = {}
    for line in (str(x) for x in (finding.get("evidence") or [])):
        m = re.match(r"^--- (.+?) ---$", line.strip())
        if m:
            bot = m.group(1)
            bots.append(bot)
            blocking.setdefault(bot, [])
        elif bots:
            blocking[bots[-1]].append(line)
    if not bots:
        return None
    lines = ["# What we found in your robots.txt (these lines block AI search crawlers):"]
    for bot in bots:
        lines.append(f"# {bot}")
        lines.extend(blocking.get(bot) or [f"User-agent: {bot}", "Disallow: /"])
    lines.append("")
    lines.append("# Lines that allow the AI search crawlers instead (you decide):")
    for bot in bots:
        lines.append(f"User-agent: {bot}")
        lines.append("Allow: /")
    return {
        "label": "Copy and adapt: robots.txt lines",
        "content": "\n".join(lines),
        "note": (f"This only covers the search crawlers we check ({', '.join(SEARCH_BOTS)}); "
                 "you decide what your robots.txt allows. " + PASTE_NOTE_SUFFIX),
    }


def _example_sentence_paste(brand: str, category: str | None, city: str | None) -> dict:
    sentence = f"{brand} is a {_singular_category(category)} in {city or 'REPLACE: city or area'}."
    return {
        "label": "Copy and adapt: one sentence for your homepage",
        "content": sentence,
        "note": ("An example sentence to adapt in your own words, near the top of your homepage. "
                 + PASTE_NOTE_SUFFIX),
    }


def _add_paste_blocks(findings: list[dict], brand: str, website: str | None,
                      category: str | None, city: str | None) -> None:
    """Attach a "Copy and adapt" block to each finding that has one."""
    for f in findings:
        rule = f.get("rule")
        if rule == "no_structured_data":
            f["paste"] = _json_ld_paste(brand, website, city)
        elif rule == "robots_blocked":
            paste = _robots_paste(f)
            if paste:
                f["paste"] = paste
        elif rule in ("thin_html", "no_what_where"):
            f["paste"] = _example_sentence_paste(brand, category, city)


def build_fix_first(site_result: dict, records: list[dict], reading, brand: str,
                    website: str | None, *, competitor_names: list[str] | None = None,
                    category: str | None = None, place: str | None = None,
                    city: str | None = None) -> dict:
    """Combine site findings and cited_elsewhere, in the design-doc order."""
    checked = bool(site_result.get("checked"))
    findings: list[dict] = []
    if checked:
        findings.extend(site_result.get("findings") or [])
    cited = cited_elsewhere_finding(records, reading, brand, website, competitor_names=competitor_names,
                                    category=category, place=place)
    if cited:
        findings.append(cited)
    findings = order_findings(findings)
    _add_paste_blocks(findings, brand, website, category, city if city is not None else place)
    return {
        "checked": checked,
        "reason": site_result.get("reason"),
        "findings": findings,
    }


# --------------------------------------------------------------------------- #
# Report (HTML)
# --------------------------------------------------------------------------- #

def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s or "scan"


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _safe_href(url: str) -> str | None:
    u = (url or "").strip()
    return u if re.match(r"^https?://", u, flags=re.I) else None


def _cell_state(record: dict | None, row: dict | None, code_only: bool) -> tuple[str, str]:
    """Return (css class, label) for one matrix cell."""
    if record is None:
        return "na", "Not asked"
    if record["status"] == "timeout":
        return "na", "No answer (timed out)"
    if record["status"] != "ok":
        return "na", "No answer (error)"
    if not (record.get("text") or "").strip():
        return "na", "No answer in text"
    if row is None:
        return "na", "No answer in text"
    status = row["brand_status"]
    if status == "named":
        rank = row.get("brand_rank")
        return "named", (f"Named #{rank}" if rank else "Named")
    if status == "uncertain":
        return "uncertain", "Uncertain"
    return "notnamed", "Not named"


def _method_note(used: list[str], skipped: list[str]) -> str:
    if used:
        if len(used) == 1:
            e = used[0]
            first = f"We ask through the {ENGINE_LABEL[e]} with web search on. What you see in the {ENGINE_APP[e]} app can differ."
        else:
            labels = [ENGINE_LABEL[e] for e in used]
            joined = " and ".join(labels)
            apps = " and ".join(ENGINE_APP[e] for e in used)
            first = f"We ask through the {joined} with web search on. What you see in the {apps} apps can differ."
    else:
        first = "No engine was available, so nothing was asked."
    return first


THEME_CSS = """
  :root {
    --bg: #fbfbfc; --wash: #f4f5f8; --ink: #0e0f12; --muted: #5d6679; --line: #e4e7ee;
    --panel: #ffffff; --accent: #0b7a52; --accent-soft: #e6f5ee; --warn: #8a5a00; --warn-soft: #fdf4dd;
    --serif: "Iowan Old Style", "Palatino Linotype", Palatino, Georgia, "Times New Roman", serif;
    --sans: Inter, "Segoe UI", system-ui, -apple-system, Roboto, "Helvetica Neue", Arial, sans-serif;
    --mono: ui-monospace, "Cascadia Mono", Consolas, monospace;
    --shadow: 0 1px 2px rgba(16, 24, 40, .04), 0 10px 30px rgba(16, 24, 40, .06);
  }
  * { box-sizing: border-box; }
  body { margin: 0; background: var(--bg); color: var(--ink); font: 16px/1.6 var(--sans);
    -webkit-font-smoothing: antialiased; }
  h1 { font: 400 46px/1.08 var(--serif); letter-spacing: -.025em; margin: 0 0 14px; text-wrap: balance; }
  .kicker { display: inline-block; font: 500 12px/1 var(--sans); letter-spacing: .02em; color: var(--muted);
    background: var(--panel); border: 1px solid var(--line); border-radius: 999px; padding: 7px 12px; margin: 0 0 20px; }
  a { color: var(--ink); text-decoration: underline; text-decoration-color: #b9c0cf; text-underline-offset: 3px; }
  a:hover { color: var(--accent); text-decoration-color: currentColor; }
  a:focus-visible, button:focus-visible, summary:focus-visible, input:focus-visible {
    outline: 2px solid var(--ink); outline-offset: 2px; border-radius: 6px; }
  footer { margin-top: 56px; padding-top: 16px; border-top: 1px solid var(--line);
    font: 12px/1.6 var(--mono); color: var(--muted); overflow-wrap: anywhere; }
  @media (max-width: 600px) { h1 { font-size: 34px; } }
"""

REPORT_CSS = """
  .page { max-width: 960px; margin: 0 auto; padding: 56px 24px 80px; }
  header { margin-bottom: 28px; }
  .subject { margin: 0; color: var(--muted); font-size: 17px; }
  h2 { font: 400 28px/1.2 var(--serif); letter-spacing: -.015em; margin: 60px 0 14px; }
  h3 { font: 600 15px/1.4 var(--sans); margin: 26px 0 10px; }
  section.result { background: var(--panel); border: 1px solid var(--line); border-radius: 22px;
    padding: 28px 28px 24px; box-shadow: var(--shadow); }
  section.result .kicker { background: var(--wash); border-color: transparent; margin-bottom: 14px; }
  .headline { display: flex; align-items: baseline; gap: 14px; flex-wrap: wrap; margin: 0 0 6px; }
  .headline .big { font: 400 40px/1.1 var(--serif); letter-spacing: -.02em; }
  .headline .sub { font: 500 13px/1 var(--sans); color: var(--accent); background: var(--accent-soft);
    border-radius: 999px; padding: 7px 12px; }
  .dots { display: flex; gap: 8px; margin: 14px 0 18px; }
  .dot { width: 18px; height: 18px; border-radius: 50%; border: 2px solid #c3c9d6; background: transparent; }
  .dot.named { background: var(--accent); border-color: var(--accent); }
  .dot.uncertain { border-color: var(--warn); border-style: dotted; }
  .dot.na { border-style: dashed; }
  .note { color: var(--muted); font-size: 14.5px; margin: 6px 0; }
  .facts { display: flex; flex-wrap: wrap; gap: 8px; margin: 18px 0 0; padding: 0; list-style: none;
    font: 13px/1.4 var(--sans); color: var(--muted); }
  .facts li { background: var(--wash); border-radius: 999px; padding: 7px 13px; }
  .facts strong { color: var(--ink); font-weight: 600; }
  table { width: 100%; border-collapse: separate; border-spacing: 0; background: var(--panel); font-size: 14.5px;
    border: 1px solid var(--line); border-radius: 16px; overflow: hidden; }
  th, td { padding: 12px 14px; text-align: left; vertical-align: top; border-bottom: 1px solid var(--line); }
  tr:last-child > td { border-bottom: 0; }
  th { font: 600 12.5px/1.4 var(--sans); color: var(--muted); background: var(--wash); }
  td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
  td { overflow-wrap: break-word; }
  .q { width: 38%; }
  .q .qn { font: 600 12px/1.4 var(--mono); color: var(--muted); display: block; margin-bottom: 3px; }
  details.cell + details.cell { margin-top: 12px; padding-top: 12px; border-top: 1px solid var(--line); }
  details.cell > summary { cursor: pointer; list-style: none; display: block; border-radius: 10px; }
  details.cell > summary::-webkit-details-marker { display: none; }
  .state { display: inline-block; font: 600 13px/1 var(--sans); padding: 7px 12px; border-radius: 999px;
    background: var(--wash); color: var(--ink); }
  .state::after { content: "  +"; color: var(--muted); font-weight: 400; white-space: pre; }
  details.cell[open] .state::after { content: "  \\2013"; }
  .named .state { background: var(--accent-soft); color: var(--accent); }
  .uncertain .state { background: var(--warn-soft); color: var(--warn); }
  .na .state { background: transparent; color: var(--muted); box-shadow: inset 0 0 0 1px var(--line); }
  details.cell > summary:hover .state { box-shadow: inset 0 0 0 1px #c3c9d6; }
  .meta { display: block; font: 12px/1.5 var(--mono); color: var(--muted); margin-top: 6px; }
  .answer { margin-top: 12px; padding: 14px 16px; background: var(--wash); border-radius: 12px; }
  .answer .text { white-space: pre-wrap; overflow-wrap: anywhere; font-size: 14.5px; }
  .answer h4 { margin: 14px 0 6px; font: 600 12.5px/1.4 var(--sans); color: var(--muted); }
  .answer h4:first-child { margin-top: 0; }
  .answer ol { margin: 0; padding-left: 20px; font-size: 14px; }
  .answer li { margin: 3px 0; overflow-wrap: anywhere; }
  .badge { display: inline-block; border: 1px solid var(--line); background: var(--panel); border-radius: 999px;
    padding: 7px 13px; font: 12px/1.5 var(--mono); margin: 0 0 12px; }
  .badge strong { font-weight: 600; }
  .method { background: var(--panel); border: 1px solid var(--line); border-radius: 16px; padding: 20px 22px;
    font-size: 15px; }
  .method p { margin: 0 0 10px; }
  .method p:last-child { margin-bottom: 0; }
  .empty { color: var(--muted); background: var(--wash); border-radius: 12px; padding: 14px 16px; }
  .example-banner { background: var(--warn-soft); color: var(--warn); border-radius: 12px; padding: 12px 16px;
    margin: 0 0 28px; font: 500 14px/1.5 var(--sans); }
  .finding { background: var(--panel); border: 1px solid var(--line); border-radius: 16px;
    padding: 18px 20px; margin: 0 0 12px; }
  .finding.first { border-color: var(--ink); box-shadow: var(--shadow); padding: 22px 24px; }
  .finding.first > p:not(.rule) { font-size: 18px; line-height: 1.5; }
  .finding p { margin: 0 0 10px; }
  .finding .rule { display: inline-block; font: 500 12px/1 var(--mono); color: var(--muted);
    background: var(--wash); border-radius: 999px; padding: 6px 10px; margin: 0 0 12px; }
  .finding pre { margin: 6px 0 0; padding: 12px 14px; background: var(--wash); border-radius: 10px;
    font: 12.5px/1.6 var(--mono); white-space: pre-wrap; overflow-wrap: anywhere; }
  .finding .pastelabel { font: 600 12.5px/1.4 var(--sans); color: var(--muted); margin: 14px 0 0; }
  button.copy { font: 600 12px/1 var(--sans); color: var(--ink); background: var(--panel);
    border: 1px solid var(--line); border-radius: 999px; padding: 7px 13px; cursor: pointer; margin: 8px 0 0; }
  button.copy:hover { border-color: #c3c9d6; }
  @media (max-width: 700px) {
    .page { padding-top: 32px; } .headline .big { font-size: 32px; } section.result { padding: 22px 20px; }
    table.matrix, table.matrix thead, table.matrix tbody,
    table.matrix th, table.matrix td, table.matrix tr { display: block; width: 100%; }
    table.matrix thead { display: none; }
    table.matrix td::before { content: attr(data-engine); display: block; font: 600 12px/1.4 var(--sans);
      color: var(--muted); margin-bottom: 6px; }
    table.matrix td.q::before { content: none; } }
"""


def render_html(run: dict) -> str:
    stats = run["stats"]
    reading_meta = run["reading"]
    records = run["answers"]
    read_by_id = {row["answer_id"]: row for row in run["results"]}
    used = run["engines"]["used"]
    skipped = run["engines"]["skipped"]
    code_only = reading_meta["mode"] == "code_only"
    deep = (run.get("depth") or "quick") == "deep"

    # Group records by (question_index, engine), in run_index order.
    cells: dict[tuple[int, str], list[dict]] = {}
    for r in records:
        cells.setdefault((r["question_index"], r["engine"]), []).append(r)
    questions = sorted({r["question_index"] for r in records}) or [1, 2, 3]
    question_text = {r["question_index"]: r["question"] for r in records}

    out: list[str] = []
    w = out.append

    w("<!DOCTYPE html>")
    w('<html lang="en">')
    w("<head>")
    w('<meta charset="utf-8">')
    w('<meta name="viewport" content="width=device-width, initial-scale=1">')
    example_label = " — Example with fictional data" if run.get("example") else ""
    scan_word = "deeper scan" if deep else "quick scan"
    w(f"<title>Did AI name {_esc(run['brand'])}? — {scan_word}{_esc(example_label)}</title>")
    w(f"<style>{THEME_CSS}{REPORT_CSS}</style>")
    w("</head>")
    w("<body><div class=\"page\">")

    if run.get("example"):
        w('<p class="example-banner">Example with fictional data. The brand, the clinics and the answers '
          "below are made up for illustration; this was not a live scan.</p>")

    # Header
    w("<header>")
    w(f'<p class="kicker">{DEPTH_LABEL["deep" if deep else "quick"]} · evidence report</p>')
    w(f"<h1>Did AI name {_esc(run['brand'])}?</h1>")
    w(f'<p class="subject">{_esc(run["category"].capitalize())} in {_esc(run["city"])}, {_esc(run["country"])}'
      + (f" · {_esc(run['website'])}" if run.get("website") else "") + "</p>")
    w("</header>")

    # Headline
    n_named, n_total = stats["named"], stats["total_answers"]
    w('<section class="result">')
    w('<p class="kicker">Result</p>')
    if n_named == 0:
        headline = f"Not named in these {n_total} answers"
    else:
        headline = f"Named in {n_named} of {n_total} answers"
    w(f'<div class="headline"><span class="big">{_esc(headline)}</span>'
      + (f'<span class="sub">best position #{stats["best_rank"]}</span>' if stats["best_rank"] else "")
      + "</div>")
    # One dot per answer asked, in question order. Decorative: the headline text carries the count.
    dots = []
    for r in sorted(records, key=lambda r: (r["question_index"], r["engine"], r["run_index"])):
        dot_cls, dot_label = _cell_state(r, read_by_id.get(r["answer_id"]), code_only)
        dots.append(f'<span class="dot {dot_cls}" title="{_esc(dot_label)}"></span>')
    if dots:
        w('<div class="dots" aria-hidden="true">' + "".join(dots) + "</div>")
    wilson = stats.get("wilson")
    if wilson:
        lo, hi = round(wilson["low"] * 100), round(wilson["high"] * 100)
        w(f'<p class="note">Rough range: {lo}%–{hi}% (95% Wilson interval for {n_named} of {n_total}). '
          "The two answers to one question are related, so treat this as a rough range, not a precise figure.</p>")
    w(f'<p class="note">Counted from {n_total} successful answers out of {stats["attempted"]} asked. '
      f'{stats["uncertain"]} uncertain (not counted). '
      f'{stats["timed_out"]} timed out, {stats["errors"]} failed.</p>')
    compared = stats.get("compared_questions", 0)
    if compared:
        changed = stats.get("changed_questions", 0)
        rpq = run["engines"]["runs_per_question"]
        across = "the two runs" if rpq == 2 else ("the runs" if rpq > 1 else "engines")
        w(f'<p class="note">{changed} of {compared} questions got different results across {across}: '
          "the same question can get a different answer each time.</p>")
    w('<ul class="facts">')
    for engine in used:
        s = stats["by_engine"].get(engine, {})
        w(f'<li><strong>{_esc(ENGINE_LABEL[engine])}</strong> · named {s.get("named", 0)} of {s.get("answered", 0)}'
          + (f' · best #{s["best_rank"]}' if s.get("best_rank") else "") + "</li>")
    w("</ul>")
    w("</section>")

    # Previous scans (only when there are earlier runs for the same slug)
    history = run.get("history") or {}
    prev_rows = history.get("previous") or []
    if prev_rows:
        w("<section>")
        w("<h2>Previous scans</h2>")
        comp = history.get("comparison")
        if comp:
            w(f'<p class="note">{_esc(comp)}</p>')
        w('<table><thead><tr><th>Date</th><th>Depth</th><th>Result</th><th>Best position</th></tr></thead><tbody>')
        for row in prev_rows:
            depth_lbl = "Deeper" if row["depth"] == "deep" else "Quick"
            best = f'#{row["best_rank"]}' if row.get("best_rank") else "—"
            w(f'<tr><td>{_esc(row["date"])}</td><td>{_esc(depth_lbl)}</td>'
              f'<td>named {_esc(row["named"])} of {_esc(row["total"])}</td><td>{_esc(best)}</td></tr>')
        w("</tbody></table>")
        w('<p class="note">Earlier scans of the same business, category and city. Samples are small, '
          "so read differences between scans with caution.</p>")
        w("</section>")

    # Fix first (section 6.6): right after the headline result
    ff = run.get("fix_first") or {"checked": False, "reason": "no website was given", "findings": []}
    ff_findings = ff.get("findings") or []
    has_paste = [False]

    def finding_block(f: dict, first: bool) -> None:
        w(f'<div class="finding{" first" if first else ""}">')
        w(f'<p class="rule">{_esc(f["rule"])}</p>')
        w(f'<p>{_esc(f["text"])}</p>')
        ev = f.get("evidence") or []
        if ev:
            w("<pre>" + _esc("\n".join(str(x) for x in ev)) + "</pre>")
        paste = f.get("paste")
        if paste:
            has_paste[0] = True
            w(f'<p class="pastelabel">{_esc(paste["label"])}</p>')
            w(f"<pre>{_esc(paste['content'])}</pre>")
            w('<button type="button" class="copy">Copy</button>')
            w(f'<p class="note">{_esc(paste["note"])}</p>')
        w("</div>")

    w("<section>")
    w("<h2>Fix first</h2>")
    if not ff.get("checked"):
        w(f'<p class="note">We did not check your website: {_esc(ff.get("reason") or "it could not be fetched")}. '
          "The finding below comes from the scan itself.</p>")
    if ff_findings:
        finding_block(ff_findings[0], first=True)
        rest = ff_findings[1:]
        if rest:
            w("<h3>Also worth checking</h3>")
            for f in rest:
                finding_block(f, first=False)
    elif ff.get("checked"):
        w('<p class="empty">No obvious problems found on your website from these checks, '
          "and no directory stood out in answers that did not name you.</p>")
    else:
        w('<p class="empty">Nothing to suggest from the scan itself.</p>')
    w('<p class="note">These are suggestions based on what we could detect. They may help; '
      "we cannot promise they will change how AI answers describe you.</p>")
    w("</section>")

    # Matrix
    w("<section>")
    w("<h2>Answers by question and engine</h2>")
    w('<p class="note">Each cell shows how the answer treated you. Click a cell to read the full answer and its sources. '
      "Counted answers: " + _esc(", ".join(f"{ENGINE_LABEL[e]} ({s.get('answered', 0)} of {s.get('asked', 0)} answered)"
                                         for e, s in stats["by_engine"].items())) + ".</p>")
    w('<table class="matrix"><thead><tr><th class="q">Question</th>')
    for engine in used:
        w(f"<th>{_esc(ENGINE_LABEL[engine])}</th>")
    w("</tr></thead><tbody>")
    for q_idx in questions:
        w('<tr><td class="q">')
        w(f'<span class="qn">Q{q_idx}</span>{_esc(question_text.get(q_idx, ""))}')
        w("</td>")
        for engine in used:
            w(f'<td data-engine="{_esc(ENGINE_LABEL[engine])}">')
            for record in sorted(cells.get((q_idx, engine), []), key=lambda r: r["run_index"]):
                row = read_by_id.get(record["answer_id"])
                cls, label = _cell_state(record, row, code_only)
                run_note = f'run {record["run_index"] + 1} · ' if record["run_index"] > 0 or len(cells.get((q_idx, engine), [])) > 1 else ""
                model = record.get("model") or ENGINE_LABEL[engine]
                w(f'<details class="cell {cls}"><summary><span class="state">{_esc(label)}</span>'
                  f'<span class="meta">{_esc(run_note)}{_esc(model)} · {int(record.get("latency_ms") or 0)} ms'
                  + (f' · {_esc(record["reason"])}' if record.get("reason") and record["status"] != "ok" else "")
                  + "</span></summary>")
                w('<div class="answer">')
                if row and row["businesses"]:
                    w('<h4>Businesses named, in order</h4><ol>')
                    for name in row["businesses"]:
                        w(f"<li>{_esc(name)}</li>")
                    w("</ol>")
                elif record["status"] == "ok" and record.get("text", "").strip():
                    w('<h4>Businesses named</h4><p class="note">Not listed'
                      + (" (code-only check: no reader model was available)." if code_only else ".") + "</p>")
                if record.get("text", "").strip():
                    w(f'<h4>Full answer</h4><div class="text">{_esc(record["text"])}</div>')
                cites = record.get("citations") or []
                if cites:
                    w("<h4>Sources cited in this answer</h4><ol>")
                    for c in cites:
                        href = _safe_href(c.get("url", ""))
                        title = c.get("title") or c.get("url") or "source"
                        if href:
                            w(f'<li><a href="{_esc(href)}" target="_blank" rel="noopener noreferrer">{_esc(title)}</a> '
                              f'<span class="meta">{_esc(href)}</span></li>')
                        else:
                            w(f"<li>{_esc(title)} <span class=\"meta\">{_esc(c.get('url', ''))}</span></li>")
                    w("</ol>")
                elif record["status"] == "ok":
                    w('<p class="note">No sources were cited in this answer.</p>')
                w("</div></details>")
            w("</td>")
        w("</tr>")
    w("</tbody></table>")
    w("</section>")

    # Named instead of you
    w("<section>")
    w("<h2>Named instead of you</h2>")
    if stats["competitors"]:
        w('<table><thead><tr><th>Business</th><th class="num">Answers naming it</th><th>Engines</th></tr></thead><tbody>')
        for c in stats["competitors"]:
            w(f'<tr><td>{_esc(c["name"])}</td><td class="num">{c["answers"]} of {stats["total_answers"]}</td>'
              f'<td>{_esc(", ".join(ENGINE_APP[e] for e in c["engines"]))}</td></tr>')
        w("</tbody></table>")
        w('<p class="note">Counted from the checked business lists of successful answers only. '
          "A name is only listed if it really appears in the answer text.</p>")
    elif code_only:
        w('<p class="empty">No business list: the answers were checked by code only (no reader model was available), '
          "so competitors cannot be listed.</p>")
    else:
        w('<p class="empty">No other businesses were named in the checked lists.</p>')
    w("</section>")

    # Websites AI cited (sources grouped by domain, with what kind of site each one is)
    w("<section>")
    w("<h2>Websites AI cited</h2>")
    if stats["sources"]:
        w('<table><thead><tr><th>Domain</th><th>Type</th><th class="num">Times cited</th><th>Links</th></tr></thead><tbody>')
        for s in stats["sources"]:
            links = []
            seen: set[str] = set()
            for link in s["links"]:
                if link["url"] in seen:
                    continue
                seen.add(link["url"])
                href = _safe_href(link["url"])
                label = link.get("title") or link["url"]
                if href:
                    links.append(f'<a href="{_esc(href)}" target="_blank" rel="noopener noreferrer">{_esc(label)}</a>')
                else:
                    links.append(_esc(label))
            kind = s.get("kind") or SITE_KIND_DIRECTORY
            w(f'<tr><td>{_esc(s["domain"])}</td><td>{_esc(kind)}</td>'
              f'<td class="num">{s["count"]}</td><td>{" · ".join(links)}</td></tr>')
        w("</tbody></table>")
        w('<p class="note">Type: "your site" is your own website; "a named business\'s site" is the website '
          'of a business named in the answers; "directory / other" is everything else, such as directories '
          "and review sites.</p>")
    else:
        w('<p class="empty">No sources were cited in the successful answers.</p>')
    w("</section>")

    # Method
    w("<section>")
    w("<h2>Method</h2>")
    if reading_meta["mode"] == "nebius":
        tps = f'{reading_meta["tokens_per_sec"]} tok/s' if reading_meta.get("tokens_per_sec") else "tok/s n/a"
        w(f'<p class="badge">Read by <strong>Nebius · {_esc(reading_meta["model"])}</strong> · '
          f'{_esc(reading_meta["latency_ms"])} ms · {_esc(tps)}</p>')
    w('<div class="method">')
    w(f"<p>{_esc(_method_note(used, skipped))}</p>")
    if used:
        if deep:
            depth_line = ("This was a deeper scan: 5 questions, each asked 3 times "
                          "(15 answers planned), so it costs more API credit than a quick scan.")
            rq = ("3 runs per question" if run["engines"]["runs_per_question"] > 1
                  else "3 answers per question, spread across the engines")
        else:
            depth_line = "This was a quick scan: 3 questions, 6 answers planned."
            rq = f"{run['engines']['runs_per_question']} run(s) per question"
        w(f"<p>{_esc(depth_line)}</p>")
        w(f"<p>Questions asked ({_esc(rq)}, "
          f"{_esc(', '.join(ENGINE_LABEL[e] for e in used))}, web search on, "
          f"location {_esc(run['city'])}, {_esc(run['country'])}). The questions do not contain the brand name "
          "and do not ask the AI to list names.</p>")
    if skipped:
        w("<p>Skipped: " + _esc(", ".join(ENGINE_LABEL[e] for e in skipped))
          + " — no API key configured. No answers were collected from "
          + _esc(" or ".join(ENGINE_APP[e] for e in skipped)) + ".</p>")
    if len(used) == 1:
        w("<p>Only one engine was available, so each question was asked twice (two independent runs) "
          "and both runs are counted.</p>")
    if code_only:
        w("<p>Reading was done by code only: no reader model was available or the reader call failed, so "
          "whether you were named is checked by matching your name, aliases and domain in the answer text. "
          "Competitors are not listed.</p>")
    else:
        w(f"<p>Answers were read by {_esc(reading_meta['model'])} (mode: {_esc(reading_meta['mode'])}), which "
          "extracts the business names it sees. Code then drops any name that does not appear in the answer text, "
          "drops generic phrases (such as \"emergency dentist\") that are not a specific business, and checks "
          "whether your brand is named.</p>")
    if deep:
        w(f"<p>Only successful answers are counted. {_esc(stats['total_answers'])} answers is still "
          "a small sample, even for a deeper scan. Results can change between runs.</p>")
    else:
        w("<p>Only successful answers are counted. A quick scan is a small sample: "
          f"{_esc(stats['total_answers'])} answers. Results can change between runs.</p>")
    w("</div>")
    w("</section>")

    w(f"<footer>Generated {_esc(run['generated_at'])} · wall time {run['wall_time_ms']} ms · "
      f"raw run: {_esc(run['files']['json'])}</footer>")
    if has_paste[0]:
        # Inline copy buttons (no external files). The page still works with scripts off;
        # the buttons simply do nothing then.
        w("<script>\n"
          "(function () {\n"
          "  document.querySelectorAll('button.copy').forEach(function (btn) {\n"
          "    btn.addEventListener('click', function () {\n"
          "      var pre = btn.previousElementSibling;\n"
          "      if (!pre || !navigator.clipboard) return;\n"
          "      navigator.clipboard.writeText(pre.textContent).then(function () {\n"
          "        var old = btn.textContent;\n"
          "        btn.textContent = 'Copied';\n"
          "        setTimeout(function () { btn.textContent = old; }, 1200);\n"
          "      });\n"
          "    });\n"
          "  });\n"
          "})();\n"
          "</script>")
    w("</div></body></html>")
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def run_scan(brand: str, category: str, city: str, website: str | None = None,
             country: str = "GB", reports_dir: Path | None = None, slug: str | None = None,
             example: bool = False, depth: str = "quick") -> dict:
    if depth not in DEPTHS:
        raise ValueError(f"depth must be one of {DEPTHS}")
    reports_dir = reports_dir or (ROOT / "reports")
    started = time.perf_counter()
    deep = depth == "deep"

    used, skipped = available_engines()
    plan = build_plan(used, category, city, depth)
    runs_per_question = (3 if deep else 2) if len(used) == 1 else 1
    limit_s = depth_limit_s(depth)

    # The site check runs in its own thread alongside the engine calls, so it adds no
    # wall time while the engines are waiting. It is still bounded by the same time limit.
    site_exec = cf.ThreadPoolExecutor(max_workers=1)
    site_future = site_exec.submit(check_site, website, category, city)
    try:
        records, _ask_wall_ms = ask_all(plan, country, city, depth)
        remaining = max(0.05, limit_s - (time.perf_counter() - started))
        try:
            site_result = site_future.result(timeout=remaining)
        except cf.TimeoutError:
            site_result = {"checked": False, "reason": "the website check timed out", "findings": []}
        except Exception as exc:  # noqa: BLE001 — a site check must never break the scan
            site_result = {"checked": False, "reason": f"the website check failed ({type(exc).__name__})", "findings": []}
    finally:
        site_exec.shutdown(wait=False, cancel_futures=True)

    ok_records = [r for r in records if r["status"] == "ok"]
    place = f"{city}, {country}"
    reading = read_answers(ok_records, brand, aliases=[], domain=website, category=category, place=place)
    stats = summarise(records, reading, brand, website, category=category, place=place)
    fix_first = build_fix_first(
        site_result, records, reading, brand, website,
        competitor_names=[c["name"] for c in stats["competitors"]],
        category=category, place=place, city=city,
    )

    wall_ms = int(round((time.perf_counter() - started) * 1000))
    slug = slug or slugify(f"{brand} {city}")
    html_path = reports_dir / f"{slug}.html"
    json_path = reports_dir / f"{slug}.json"

    # History: read earlier runs for this slug BEFORE saving this one, so the current
    # run is never compared with itself. Example runs never save (and make_example
    # patches this loader with a fictional earlier run).
    previous_runs = load_history_runs(reports_dir, slug)
    history_view = build_history_view(previous_runs, stats)
    ts = datetime.now(timezone.utc)

    run = {
        "brand": brand,
        "category": category,
        "city": city,
        "country": country,
        "website": website,
        "depth": depth,
        "example": example,
        "generated_at": ts.isoformat(timespec="seconds"),
        "wall_time_ms": wall_ms,
        "engines": {"used": used, "skipped": skipped, "runs_per_question": runs_per_question},
        "questions": [{"question_index": i, "question": t.format(category=category, city=city)}
                      for i, t in enumerate(DEEP_QUESTIONS if deep else QUESTIONS, start=1)],
        "answers": records,
        "results": list(reading),
        "reading": reading.meta(),
        "stats": stats,
        "fix_first": fix_first,
        "history": history_view,
        "files": {"html": f"reports/{slug}.html", "json": f"reports/{slug}.json"},
    }

    reports_dir.mkdir(parents=True, exist_ok=True)
    html_path.write_text(render_html(run), encoding="utf-8")
    json_path.write_text(json.dumps(run, ensure_ascii=False, indent=2), encoding="utf-8")
    if not example:
        save_history_run(reports_dir, slug, run, ts)
    return run


def print_summary(run: dict) -> None:
    s = run["stats"]
    depth = run.get("depth") or "quick"
    print(f"Brand:   {run['brand']} ({run['category']}, {run['city']}, {run['country']})")
    print(f"Depth:   {depth} ({'5 questions x 3 runs' if depth == 'deep' else '3 questions'})")
    used, skipped = run["engines"]["used"], run["engines"]["skipped"]
    print("Engines: " + (", ".join(used) or "none")
          + f" — {s['attempted']} calls, {run['engines']['runs_per_question']} run(s) per question")
    if skipped:
        print("Skipped: " + ", ".join(f"{e} (no key)" for e in skipped))
    r = run["reading"]
    if r["mode"] == "nebius":
        tps = f", {r['tokens_per_sec']} tok/s" if r.get("tokens_per_sec") else ""
        print(f"Reader:  Nebius {r['model']} ({r['latency_ms']} ms{tps})")
    elif r["mode"] == "claude":
        print(f"Reader:  Claude {r['model']} ({r['latency_ms']} ms)")
    else:
        print(f"Reader:  code only ({r.get('error') or 'no reader configured'})")

    print()
    if s["named"] == 0:
        print(f"Not named in these {s['total_answers']} answers")
    else:
        print(f"Named in {s['named']} of {s['total_answers']} answers")
    if s.get("wilson"):
        lo, hi = round(s["wilson"]["low"] * 100), round(s["wilson"]["high"] * 100)
        print(f"Rough range: {lo}%–{hi}% (95% Wilson interval; rough because the two answers to one question are related)")
    print(f"Uncertain: {s['uncertain']} (not counted)   Timed out: {s['timed_out']}   Errors: {s['errors']}")
    if s.get("compared_questions"):
        rpq = run["engines"]["runs_per_question"]
        across = "the two runs" if rpq == 2 else ("the runs" if rpq > 1 else "engines")
        print(f"Different results across {across}: {s['changed_questions']} of {s['compared_questions']} questions")
    print(f"Best rank: {('#' + str(s['best_rank'])) if s['best_rank'] else 'none'}")
    ff = run.get("fix_first") or {"checked": False, "reason": "no website was given", "findings": []}
    if not ff.get("checked"):
        print(f"Website: not checked ({ff.get('reason')})")
    ff_findings = ff.get("findings") or []
    if ff_findings:
        print(f"Fix first: [{ff_findings[0]['rule']}] {ff_findings[0]['text']}")
        for f in ff_findings[1:]:
            print(f"Also worth checking: [{f['rule']}] {f['text']}")
    else:
        print("Fix first: nothing obvious found.")
    print("By engine:")
    for engine, e in s["by_engine"].items():
        print(f"  {engine:<10} asked {e['asked']}, answered {e['answered']}, named {e['named']}, "
              f"uncertain {e['uncertain']}, not named {e['not_named']}, "
              f"best rank {('#' + str(e['best_rank'])) if e['best_rank'] else 'none'}, "
              f"timed out {e['timed_out']}, errors {e['errors']}")
    print("Named instead of you:")
    if s["competitors"]:
        for i, c in enumerate(s["competitors"], start=1):
            print(f"  {i:>2}. {c['name']} — {c['answers']} of {s['total_answers']} answers")
    else:
        print("  (none listed)")
    print()
    print(f"Total wall time: {run['wall_time_ms'] / 1000:.1f} s")
    print(f"Report: {run['files']['html']}")
    print(f"Raw run: {run['files']['json']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quick scan: did AI name this business?")
    parser.add_argument("--brand", required=True)
    parser.add_argument("--category", required=True,
                        help='plural noun as a customer would type it, e.g. "dentists", "nail salons"')
    parser.add_argument("--city", required=True,
                        help='city or area, e.g. "London" or "Clapham, London"')
    parser.add_argument("--country", default="GB")
    parser.add_argument("--website", default=None, help="brand website or domain (used for matching and reading)")
    parser.add_argument("--depth", choices=list(DEPTHS), default="quick",
                        help="quick: 3 questions, 6 answers (default); deep: 5 questions x 3 runs, 15 answers")
    args = parser.parse_args(argv)

    run = run_scan(args.brand, args.category, args.city, website=args.website, country=args.country,
                   depth=args.depth)
    print_summary(run)
    return 0 if run["engines"]["used"] else 2


if __name__ == "__main__":
    sys.exit(main())
