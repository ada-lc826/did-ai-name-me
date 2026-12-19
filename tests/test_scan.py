import json
import threading
import time

from geo.reading import Reading
from geo.scan import (
    DEEP_QUESTIONS,
    QUESTIONS,
    build_plan,
    competitor_key,
    comparison_sentence,
    summarise,
)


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


def _fake_scan(monkeypatch, tmp_path, *, website, named_status="not_named", site_result=None,
               brand="Bright Smile Dental", depth="quick"):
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
    return scan.run_scan(brand, "dentists", "Clapham, London", website=website,
                         reports_dir=tmp_path, slug="t", depth=depth)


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


# --- 6. deeper scan ---------------------------------------------------------

def test_deep_plan_is_15_answers_over_5_questions():
    plan = build_plan(["claude"], "dentists", "Clapham, London", depth="deep")
    assert len(plan) == 15
    assert len(DEEP_QUESTIONS) == 5
    assert sorted({p["question_index"] for p in plan}) == [1, 2, 3, 4, 5]
    # 3 runs per question with one engine.
    assert sorted({(p["question_index"], p["run_index"]) for p in plan}) == [
        (q, r) for q in range(1, 6) for r in range(3)]
    # 15 answers no matter how many engines are available.
    for engines in (["openai", "perplexity"], ["openai", "perplexity", "claude"]):
        plan_multi = build_plan(engines, "dentists", "Clapham, London", depth="deep")
        assert len(plan_multi) == 15
        assert len({p["answer_id"] for p in plan_multi}) == 15
    # Quick is unchanged.
    assert len(build_plan(["openai", "perplexity"], "dentists", "Clapham, London")) == 6


def test_deep_questions_are_unbranded_and_category_neutral():
    assert DEEP_QUESTIONS[:3] == QUESTIONS
    for template in DEEP_QUESTIONS[3:]:
        q = template.format(category="dentists", city="Clapham, London")
        assert "dentists" in q and "Clapham, London" in q
        assert "list" not in q.lower()
        # Same templates work for a non-medical category.
        assert template.format(category="nail salons", city="Leeds")


def test_deep_scan_respects_concurrency_cap(monkeypatch):
    import geo.scan as scan

    lock = threading.Lock()
    state = {"now": 0, "max": 0}

    def fake_engine(question, country, city, timeout_s=12):
        with lock:
            state["now"] += 1
            state["max"] = max(state["max"], state["now"])
        time.sleep(0.2)
        with lock:
            state["now"] -= 1
        return {"engine": "claude", "model": "m", "status": "ok", "text": "Clinic A.",
                "latency_ms": 200, "citations": []}

    monkeypatch.setattr(scan, "ENGINE_FUNCS", {**scan.ENGINE_FUNCS, "claude": fake_engine})
    plan = scan.build_plan(["claude"], "dentists", "Clapham, London", depth="deep")
    records, _ = scan.ask_all(plan, "GB", "Clapham, London", depth="deep")
    assert len(records) == 15
    assert all(r["status"] == "ok" for r in records)
    assert state["max"] == scan.MAX_CONCURRENT_CALLS == 6


def test_deep_scan_report_states_depth_and_small_sample(monkeypatch, tmp_path):
    run = _fake_scan(monkeypatch, tmp_path, website=None, depth="deep",
                     site_result={"checked": False, "reason": "no website was given", "findings": []})
    html = (tmp_path / "t.html").read_text(encoding="utf-8")
    assert run["depth"] == "deep"
    assert len(run["answers"]) == 15 and len(run["questions"]) == 5
    assert "Not named in these 15 answers" in html
    assert "Deeper scan · evidence report" in html
    assert "This was a deeper scan: 5 questions, each asked 3 times" in html
    assert "15 answers is still a small sample" in html
    assert "A quick scan is a small sample" not in html
    assert "got different results across the runs" in html


# --- 7. history -------------------------------------------------------------

def test_history_is_saved_and_previous_scan_is_shown(monkeypatch, tmp_path):
    first = _fake_scan(monkeypatch, tmp_path, website=None, named_status="named",
                       site_result={"checked": False, "reason": "no website was given", "findings": []})
    first_html = (tmp_path / "t.html").read_text(encoding="utf-8")
    assert "Previous scans" not in first_html  # no earlier run -> no section
    assert first["history"] == {"previous": [], "comparison": None}

    _fake_scan(monkeypatch, tmp_path, website=None, named_status="named",
               site_result={"checked": False, "reason": "no website was given", "findings": []})
    history_files = list((tmp_path / "history" / "t").glob("*.json"))
    assert len(history_files) == 2
    second_html = (tmp_path / "t.html").read_text(encoding="utf-8")
    assert "<h2>Previous scans</h2>" in second_html
    assert "No clear change: 6 of 6 then, 6 of 6 now. With samples this small, a difference like this can be chance." in second_html
    assert "named 6 of 6" in second_html
    assert "#1" in second_html
    assert ">Quick<" in second_html
    # The section sits after the result card and before "Fix first".
    assert second_html.index("Result</p>") < second_html.index("Previous scans") < second_html.index("<h2>Fix first</h2>")


def test_history_shows_at_most_last_five(monkeypatch, tmp_path):
    import geo.scan as scan

    reports = tmp_path
    slug = "t"
    for i in range(7):
        prev = {"generated_at": f"2026-11-0{i + 1}T09:00:00+00:00", "depth": "quick",
                "stats": {"named": i, "total_answers": 6, "best_rank": 1}}
        scan.save_history_run(reports, slug, prev, scan.datetime(2026, 11, i + 1, 9, 0, 0, tzinfo=scan.timezone.utc))
    loaded = scan.load_history_runs(reports, slug)
    view = scan.build_history_view(loaded, {"named": 6, "total_answers": 6, "best_rank": 1})
    assert len(view["previous"]) == 5
    assert [r["named"] for r in view["previous"]] == [6, 5, 4, 3, 2]  # newest first
    # Compared with the most recent earlier run (6 of 6 -> 6 of 6).
    assert view["comparison"].startswith("No clear change: 6 of 6 then, 6 of 6 now.")


def test_comparison_sentences_overlap_more_less():
    def run(named, total):
        return {"stats": {"named": named, "total_answers": total}}

    overlap = comparison_sentence(run(2, 6), run(3, 6))
    assert overlap == ("No clear change: 2 of 6 then, 3 of 6 now. With samples this small, "
                       "a difference like this can be chance.")

    more = comparison_sentence(run(0, 6), run(6, 6))
    assert more == "Named more often: 0 of 6 then, 6 of 6 now."

    less = comparison_sentence(run(6, 6), run(0, 6))
    assert less == "Named less often: 6 of 6 then, 0 of 6 now."

    for sentence in (overlap, more, less):
        assert "worked" not in sentence.lower()
    assert comparison_sentence(run(0, 0), run(3, 6)) is None


# --- 8. paste-ready fixes ---------------------------------------------------

def _finding_fix(monkeypatch, tmp_path, finding, brand="Bright Smile Dental"):
    site_result = {"checked": True, "reason": None, "findings": [finding]}
    run = _fake_scan(monkeypatch, tmp_path, website="https://brightsmile.example", brand=brand,
                     site_result=site_result)
    return run, (tmp_path / "t.html").read_text(encoding="utf-8")


def test_json_ld_paste_is_valid_json_with_brand_and_placeholders(monkeypatch, tmp_path):
    finding = {"rule": "no_structured_data", "text": "No JSON-LD.", "evidence": ["No JSON-LD blocks found."]}
    run, html = _finding_fix(monkeypatch, tmp_path, finding)
    paste = next(f for f in run["fix_first"]["findings"] if f["rule"] == "no_structured_data")["paste"]
    content = paste["content"]
    assert content.startswith('<script type="application/ld+json">\n')
    assert content.endswith("\n</script>")
    data = json.loads(content.split("\n", 1)[1].rsplit("\n", 1)[0])  # valid JSON
    assert data["@type"] == "LocalBusiness"
    assert data["name"] == "Bright Smile Dental"
    assert data["url"] == "https://brightsmile.example"
    assert data["address"]["addressLocality"] == "Clapham, London"
    assert data["address"]["streetAddress"] == "REPLACE: street address"
    assert data["telephone"] == "REPLACE: phone"
    assert "REPLACE:" in content
    # Never invent an address, phone, rating or opening hours.
    assert "rating" not in content.lower() and "openingHours" not in content
    assert "REPLACE" not in data["name"]
    # Shown escaped in the page, with a Copy button and the may-help note.
    assert "&lt;script type=&quot;application/ld+json&quot;&gt;" in html
    assert '<script type="application/ld+json">' not in html
    assert 'class="copy"' in html
    assert "navigator.clipboard" in html
    assert "This may help; we cannot promise" in html


def test_json_ld_paste_is_html_escaped_for_hostile_brand(monkeypatch, tmp_path):
    brand = 'Evil <b>Dental</b> "Quoted"'
    finding = {"rule": "no_structured_data", "text": "No JSON-LD.", "evidence": ["No JSON-LD blocks found."]}
    run, html = _finding_fix(monkeypatch, tmp_path, finding, brand=brand)
    paste = next(f for f in run["fix_first"]["findings"] if f["rule"] == "no_structured_data")["paste"]
    data = json.loads(paste["content"].split("\n", 1)[1].rsplit("\n", 1)[0])
    assert data["name"] == brand  # the snippet itself keeps the real name
    assert "Evil <b>Dental</b>" not in html
    assert "Evil &lt;b&gt;Dental&lt;/b&gt; &quot;Quoted&quot;" in html


def test_robots_paste_shows_blocking_and_replacement_lines(monkeypatch, tmp_path):
    finding = {"rule": "robots_blocked", "text": "robots.txt blocks OAI-SearchBot.",
               "evidence": ["--- OAI-SearchBot ---", "User-agent: OAI-SearchBot", "Disallow: /"]}
    run, html = _finding_fix(monkeypatch, tmp_path, finding)
    paste = next(f for f in run["fix_first"]["findings"] if f["rule"] == "robots_blocked")["paste"]
    content = paste["content"]
    assert "User-agent: OAI-SearchBot\nDisallow: /" in content  # exact blocking lines found
    assert "User-agent: OAI-SearchBot\nAllow: /" in content  # lines to use instead
    assert "only covers the search crawlers" in paste["note"]
    assert "you decide" in paste["note"]
    assert "This may help; we cannot promise" in paste["note"]


def test_example_sentence_paste_for_thin_html_and_no_what_where(monkeypatch, tmp_path):
    for rule in ("thin_html", "no_what_where"):
        finding = {"rule": rule, "text": "Something to fix.", "evidence": ["detail"]}
        run, html = _finding_fix(monkeypatch, tmp_path, finding)
        paste = next(f for f in run["fix_first"]["findings"] if f["rule"] == rule)["paste"]
        assert paste["content"] == "Bright Smile Dental is a dentist in Clapham, London."
        assert "example" in paste["note"].lower() and "adapt" in paste["note"].lower()
        assert "This may help; we cannot promise" in paste["note"]
        assert "Bright Smile Dental is a dentist in Clapham, London." in html
