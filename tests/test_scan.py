from geo.reading import Reading
from geo.scan import QUESTIONS, build_plan, competitor_key, summarise


def record(answer_id, engine, *, status="ok", citations=None, question_index=1):
    return {
        "answer_id": answer_id, "question_index": question_index, "question": "Q?",
        "engine": engine, "run_index": 0, "status": status, "model": "m",
        "text": "text", "citations": citations or [], "latency_ms": 10, "reason": None,
    }


def reading_of(rows, mode="claude"):
    r = Reading()
    r.mode, r.model, r.latency_ms = mode, "reader-model", 100
    for answer_id, businesses, status, rank in rows:
        r.append({"answer_id": answer_id, "businesses": businesses, "brand_status": status, "brand_rank": rank})
    return r


# --- 2. plural questions ----------------------------------------------------

def test_questions_use_plural_category_and_area_city_as_typed():
    plan = build_plan(["openai", "perplexity"], "dentists", "Clapham, London")
    asked = {p["question"] for p in plan}
    assert "What are the best dentists in Clapham, London?" in asked
    assert "I'm looking for dentists in Clapham, London. Who would you recommend, and why?" in asked
    assert "Which dentists in Clapham, London have the best reviews?" in asked
    for q in asked:
        assert " a dentists" not in q and "best dentist in" not in q


def test_single_engine_asks_each_question_twice():
    plan = build_plan(["claude"], "dentists", "Clapham, London")
    assert len(plan) == 6
    assert sorted({(p["question_index"], p["run_index"]) for p in plan}) == [
        (1, 0), (1, 1), (2, 0), (2, 1), (3, 0), (3, 1)]


# --- 3. competitor name merging ---------------------------------------------

def test_competitor_key_strips_titles_case_and_punctuation():
    assert competitor_key("Ms Irene Kaimakamis") == competitor_key("Irene Kaimakamis") == "irene kaimakamis"
    assert competitor_key("Dr. Neesha Patel") == competitor_key("Dr Neesha Patel") == competitor_key("neesha patel")
    assert competitor_key("Prof. A. Smith-Ltd") == competitor_key("PROF A SMITH") == "a smith"


def test_competitors_merge_variants_and_show_most_common_spelling():
    records = [
        record("a1", "claude"),
        record("a2", "claude"),
        record("a3", "claude"),
        record("a4", "claude"),
    ]
    reading = reading_of([
        ("a1", ["Ms Irene Kaimakamis", "Dr. Neesha Patel", "Smile Clinic"], "not_named", None),
        ("a2", ["Irene Kaimakamis", "Dr Neesha Patel"], "not_named", None),
        ("a3", ["Irene Kaimakamis", "Dr. Neesha Patel"], "not_named", None),
        ("a4", ["Ms. Irene Kaimakamis", "DR NEESHA PATEL", "smile clinic"], "not_named", None),
    ])
    stats = summarise(records, reading, brand="Bright Smile Dental", website=None,
                      category="dentists", place="Clapham, London")
    comps = {c["name"]: c["answers"] for c in stats["competitors"]}

    # 4 mentions of Irene across 3 spellings -> one entry, most common spelling "Irene Kaimakamis".
    irene = [c for c in stats["competitors"] if "irene" in c["name"].lower()]
    assert len(irene) == 1
    assert irene[0]["name"] == "Irene Kaimakamis"  # seen twice; "Ms Irene..." and "Ms. Irene..." once each
    assert irene[0]["answers"] == 4

    # 4 mentions of Neesha across 4 spellings -> tie goes to the first spelling seen.
    neesha = [c for c in stats["competitors"] if "neesha" in c["name"].lower()]
    assert len(neesha) == 1
    assert neesha[0]["name"] == "Dr. Neesha Patel"
    assert neesha[0]["answers"] == 4

    # "Smile Clinic" and "smile clinic" are one competitor with 2 answers.
    assert comps["Smile Clinic"] == 2
    assert len(stats["competitors"]) == 3


def test_brand_itself_is_not_a_competitor():
    records = [record("a1", "claude")]
    reading = reading_of([("a1", ["Bright Smile Dental", "Clinic A"], "named", 1)])
    stats = summarise(records, reading, brand="Bright Smile Dental", website="https://brightsmile.example",
                      category="dentists", place="Clapham, London")
    assert [c["name"] for c in stats["competitors"]] == ["Clinic A"]
    assert stats["named"] == 1 and stats["best_rank"] == 1


# --- 4. generic names are not businesses ------------------------------------

def test_generic_phrase_is_not_counted_as_competitor():
    records = [record("a1", "claude"), record("a2", "claude")]
    reading = reading_of([
        ("a1", ["Emergency Dentist", "Clinic A", "Best Dentists in Clapham, London"], "not_named", None),
        ("a2", ["Emergency Dentist", "Local Dental Clinic", "Clinic B"], "not_named", None),
    ])
    stats = summarise(records, reading, brand="Bright Smile Dental", website=None,
                      category="dentists", place="Clapham, London")
    names = [c["name"] for c in stats["competitors"]]
    assert names == ["Clinic A", "Clinic B"]
    assert all("emergency" not in n.lower() and "best" not in n.lower() and "local" not in n.lower() for n in names)


# --- 5. sources de-duplicated per domain ------------------------------------

def test_sources_dedupe_urls_within_domain():
    url = "https://www.doctify.com/uk/dentist/london/clinic-a"
    other = "https://doctify.com/uk/dentist/london/clinic-b"
    records = [
        record("a1", "claude", citations=[{"url": url, "title": "A"}, {"url": url, "title": "A again"}]),
        record("a2", "claude", citations=[{"url": url, "title": "A"}, {"url": other, "title": "B"}]),
        record("a3", "claude", citations=[{"url": url, "title": "A"}]),
    ]
    reading = reading_of([(r["answer_id"], [], "not_named", None) for r in records])
    stats = summarise(records, reading, brand="Bright Smile Dental", website=None)
    doctify = next(s for s in stats["sources"] if s["domain"] == "doctify.com")
    urls = [l["url"] for l in doctify["links"]]
    assert len(urls) == 2 and len(set(urls)) == 2  # each URL listed once
    assert doctify["count"] == 4  # citations across answers: a1 once, a2 twice, a3 once


def test_timed_out_answers_are_not_counted():
    records = [
        record("a1", "claude", status="ok"),
        record("a2", "claude", status="timeout"),
        record("a3", "claude", status="error"),
    ]
    reading = reading_of([("a1", ["Clinic A"], "named", 1)])
    stats = summarise(records, reading, brand="Bright Smile Dental", website=None)
    assert stats["total_answers"] == 1 and stats["named"] == 1
    assert stats["timed_out"] == 1 and stats["errors"] == 1
