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


def _fake_scan(monkeypatch, tmp_path, *, website, named_status="not_named", site_result=None):
    import geo.scan as scan

    def fake_engine(question, country, city, timeout_s=12):
        return {"engine": "claude", "model": "claude-haiku-5-5", "status": "ok",
                "text": "Clinic A is good. See example.", "latency_ms": 10,
                "citations": [{"url": "https://dir.example/clinic-a", "title": "A"}]}

    def fake_read(answers, brand, aliases=None, *, domain=None, category=None, place=None):
        rows = [(a["answer_id"], ["Clinic A"], named_status, 1 if named_status == "named" else None) for a in answers]
        return reading_of(rows)

    monkeypatch.setattr(scan, "available_engines", lambda: (["claude"], ["openai", "perplexity"]))
    monkeypatch.setattr(scan, "ENGINE_FUNCS", {**scan.ENGINE_FUNCS, "claude": fake_engine})
    monkeypatch.setattr(scan, "read_answers", fake_read)
    if site_result is None:
        site_result = {"checked": True, "reason": None, "findings": [
            {"rule": "robots_blocked", "text": "Allowing the bot may help.",
             "evidence": ["User-agent: OAI-SearchBot", "Disallow: /", "<script>alert(1)</script>"]},
        ]}
    monkeypatch.setattr(scan, "check_site", lambda w, c, ci: site_result)
    return scan.run_scan("Bright Smile Dental", "dentists", "Clapham, London", website=website,
                         reports_dir=tmp_path, slug="t")


def test_report_has_fix_first_rough_range_and_zero_wording(monkeypatch, tmp_path):
    run = _fake_scan(monkeypatch, tmp_path, website="https://brightsmile.example")
    html = (tmp_path / "t.html").read_text(encoding="utf-8")
    assert "Not named in these 6 answers" in html
    assert "Named in 0 of 6 answers" not in html
    assert "Rough range:" in html  # 6 counted answers
    assert "got different results across the two runs" in html
    i_result, i_fix, i_matrix = html.index("Result</p>"), html.index("<h2>Fix first</h2>"), html.index("Answers by question and engine")
    assert i_result < i_fix < i_matrix  # Fix first right after the headline result
    assert "Also worth checking" in html  # cited_elsewhere follows robots_blocked
    assert "<script>alert(1)</script>" not in html and "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert [f["rule"] for f in run["fix_first"]["findings"]] == ["robots_blocked", "cited_elsewhere"]
    assert "<h2>Websites AI cited</h2>" in html
    assert "directory / other" in html
    assert "often cited these directory or review sites" in html


def test_report_without_website_says_not_checked_and_uses_cited_elsewhere(monkeypatch, tmp_path):
    run = _fake_scan(monkeypatch, tmp_path, website=None, site_result={"checked": False,
                                                                      "reason": "no website was given", "findings": []})
    html = (tmp_path / "t.html").read_text(encoding="utf-8")
    assert "We did not check your website" in html
    assert run["fix_first"]["checked"] is False
    assert [f["rule"] for f in run["fix_first"]["findings"]] == ["cited_elsewhere"]
    assert "dir.example" in run["fix_first"]["findings"][0]["text"]


def test_cited_directory_is_not_counted_as_competitor():
    records = [
        record("a1", "claude", citations=[{"url": "https://www.doctify.com/uk/dentist/a", "title": "A"}]),
        record("a2", "claude", citations=[{"url": "https://uk.trustpilot.com/review/x", "title": "X"}]),
    ]
    reading = reading_of([
        ("a1", ["Doctify", "Trustpilot", "Clinic A"], "not_named", None),
        ("a2", ["Doctify Ltd", "Yelp", "Clinic B"], "not_named", None),
    ])
    stats = summarise(records, reading, brand="Bright Smile Dental", website=None,
                      category="dentists", place="Clapham, London")
    names = [c["name"] for c in stats["competitors"]]
    # Doctify (doctify.com) and Trustpilot (trustpilot.com) were cited in this scan: not competitors.
    # Yelp was not cited in this scan, so it stays.
    assert names == ["Clinic A", "Clinic B", "Yelp"]
    assert stats["competitors"][-1]["answers"] == 1


def test_registrable_domain_name():
    from geo.scan import registrable_domain_name

    assert registrable_domain_name("www.doctify.com") == "doctify"
    assert registrable_domain_name("uk.trustpilot.com") == "trustpilot"
    assert registrable_domain_name("yelp.com:443") == "yelp"
    assert registrable_domain_name("blue-door.co.uk") == "blue door"
    assert registrable_domain_name("directory.example") == "directory"


def test_competitor_variants_with_place_words_merge_and_show_shorter_name():
    records = [record("a1", "claude"), record("a2", "claude"), record("a3", "claude")]
    reading = reading_of([
        ("a1", ["Together Dental Clapham", "Clinic A"], "not_named", None),
        ("a2", ["Together Dental", "Together Dental Clapham"], "not_named", None),  # same answer: counted once
        ("a3", ["Together Dental London", "Clinic A"], "not_named", None),
    ])
    stats = summarise(records, reading, brand="Bright Smile Dental", website=None,
                      category="dentists", place="Clapham, London")
    together = [c for c in stats["competitors"] if "together" in c["name"].lower()]
    assert len(together) == 1
    assert together[0]["name"] == "Together Dental"  # shorter name shown
    assert together[0]["answers"] == 3
    assert stats["competitors"][0]["name"] == "Together Dental"


def test_cited_elsewhere_excludes_competitor_and_brand_sites():
    from geo.scan import build_fix_first

    records = [
        record("a1", "claude", citations=[
            {"url": "https://www.claphamsouthdental.co.uk/", "title": "CSD"},
            {"url": "https://www.doctify.com/uk/dentist/x", "title": "Doctify"},
            {"url": "https://brightsmile.example/", "title": "Our site"},
        ]),
        record("a2", "claude", citations=[
            {"url": "https://www.yelp.co.uk/biz/x", "title": "Yelp"},
            {"url": "https://claphamsouthdental.co.uk/about", "title": "CSD about"},
        ]),
    ]
    reading = reading_of([
        ("a1", ["Clapham South Dental Centre", "Doctify"], "not_named", None),
        ("a2", ["Clapham South Dental Centre", "Yelp"], "not_named", None),
    ])
    brand, website = "Bright Smile Dental", "https://brightsmile.example"
    stats = summarise(records, reading, brand=brand, website=website,
                      category="dentists", place="Clapham, London")
    comp_names = [c["name"] for c in stats["competitors"]]
    assert comp_names == ["Clapham South Dental Centre"]

    ff = build_fix_first({"checked": False, "reason": "no website was given", "findings": []}, records, reading,
                         brand, website, competitor_names=comp_names, category="dentists", place="Clapham, London")
    cited = [f for f in ff["findings"] if f["rule"] == "cited_elsewhere"]
    assert len(cited) == 1
    text = cited[0]["text"]
    assert text.startswith("AI answers that did not name you often cited these directory or review sites: ")
    assert text.endswith("Checking or updating your listing there may help.")
    assert "doctify.com" in text and "yelp.co.uk" in text
    assert "claphamsouthdental" not in text
    assert "brightsmile.example" not in text
    evidence = "\n".join(cited[0]["evidence"])
    assert "doctify.com" in evidence and "yelp.co.uk" in evidence
    assert "claphamsouthdental" not in evidence and "brightsmile.example" not in evidence


def test_cited_elsewhere_omitted_when_only_business_sites_are_cited():
    from geo.scan import build_fix_first

    records = [record("a1", "claude", citations=[
        {"url": "https://claphamsouthdental.co.uk/", "title": "Competitor site"},
        {"url": "https://www.brightsmiledental.co.uk/", "title": "Brand site matched by name"},
    ])]
    reading = reading_of([("a1", ["Clapham South Dental Centre"], "not_named", None)])
    brand = "Bright Smile Dental"
    stats = summarise(records, reading, brand=brand, website=None,
                      category="dentists", place="Clapham, London")
    ff = build_fix_first({"checked": False, "reason": "no website was given", "findings": []}, records, reading,
                         brand, None, competitor_names=[c["name"] for c in stats["competitors"]],
                         category="dentists", place="Clapham, London")
    assert ff["findings"] == []  # nothing left to suggest, so no cited_elsewhere finding at all


def test_source_domain_labels():
    from geo.scan import classify_source_domain

    records = [record("a1", "claude", citations=[
        {"url": "https://www.brightsmile.example/", "title": "ours"},
        {"url": "https://claphamsouthdental.co.uk/", "title": "them"},
        {"url": "https://www.doctify.com/uk/x", "title": "dir"},
        {"url": "https://someblog.example/post", "title": "other"},
    ])]
    reading = reading_of([("a1", ["Clapham South Dental Centre", "Doctify"], "not_named", None)])
    stats = summarise(records, reading, brand="Bright Smile Dental", website="https://brightsmile.example",
                      category="dentists", place="Clapham, London")
    kinds = {s["domain"]: s["kind"] for s in stats["sources"]}
    assert kinds == {
        "brightsmile.example": "your site",
        "claphamsouthdental.co.uk": "a named business's site",
        "doctify.com": "directory / other",
        "someblog.example": "directory / other",
    }
    # Brand's own site is recognised by name even when no website was given.
    assert classify_source_domain("brightsmiledental.co.uk", "Bright Smile Dental", None, []) == "your site"
    assert classify_source_domain("claphamsouthdental.co.uk", "Bright Smile Dental", None,
                                  ["Clapham South Dental Centre"], "dentists", "Clapham, London") == "a named business's site"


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
