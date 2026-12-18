import httpx
import pytest

from geo import sitecheck
from geo.reading import Reading
from geo.scan import build_fix_first, summarise, wilson_interval

PUBLIC_IP = "93.184.216.34"


def patch_resolver(monkeypatch, mapping):
    """Resolve names via mapping; IP literals resolve to themselves."""
    def resolve(host, port):
        if host in mapping:
            return list(mapping[host])
        return [host]

    monkeypatch.setattr(sitecheck, "_resolve", resolve)


def patch_http(monkeypatch, handler):
    """Fake transport. Returns the list of requests actually sent."""
    requests = []

    def wrapped(req):
        requests.append(req)
        return handler(req)

    def new_client(timeout):
        return httpx.Client(transport=httpx.MockTransport(wrapped), follow_redirects=False)

    monkeypatch.setattr(sitecheck, "_new_client", new_client)
    return requests


def refuse_to_connect(monkeypatch):
    def new_client(timeout):
        pytest.fail("no connection should be attempted")

    monkeypatch.setattr(sitecheck, "_new_client", new_client)


# --- SSRF refusals ----------------------------------------------------------

@pytest.mark.parametrize("url", [
    "http://127.0.0.1/",
    "http://127.0.0.1:80/admin",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::1]/",
    "http://10.0.0.5/",
    "http://192.168.1.1/",
    "http://172.16.0.1/",
    "http://0.0.0.0/",
    "http://[::ffff:127.0.0.1]/",
    "http://[fe80::1]/",
    "http://[fc00::1]/",
])
def test_ssrf_private_and_local_addresses_refused(monkeypatch, url):
    patch_resolver(monkeypatch, {})
    refuse_to_connect(monkeypatch)
    res = sitecheck.safe_fetch(url)
    assert res["status"] == "error"
    assert "not allowed" in res["reason"]
    assert res["text"] == ""


def test_ssrf_hostname_resolving_to_private_refused(monkeypatch):
    patch_resolver(monkeypatch, {"internal.example": ["10.0.0.5"], "mixed.example": [PUBLIC_IP, "10.0.0.5"]})
    refuse_to_connect(monkeypatch)
    assert "not allowed" in sitecheck.safe_fetch("http://internal.example/")["reason"]
    # If any resolved address is private, the whole host is refused.
    assert "not allowed" in sitecheck.safe_fetch("https://mixed.example/")["reason"]


@pytest.mark.parametrize("url", ["http://example.com:8080/", "https://example.com:8443/", "http://example.com:22/"])
def test_ssrf_non_default_port_refused(monkeypatch, url):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP]})
    refuse_to_connect(monkeypatch)
    res = sitecheck.safe_fetch(url)
    assert res["status"] == "error"
    assert "default port" in res["reason"]


@pytest.mark.parametrize("url", ["ftp://example.com/file", "file:///etc/passwd", "gopher://example.com/", "javascript:alert(1)"])
def test_ssrf_non_http_schemes_refused(monkeypatch, url):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP]})
    refuse_to_connect(monkeypatch)
    res = sitecheck.safe_fetch(url)
    assert res["status"] == "error"
    assert "http" in res["reason"]


def test_ssrf_redirect_to_private_address_refused(monkeypatch):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP], "10.0.0.5": ["10.0.0.5"]})

    def handler(req):
        if "93.184.216.34" in str(req.url):
            return httpx.Response(302, headers={"location": "http://10.0.0.5/secret"})
        pytest.fail("the private redirect target must never be fetched")

    requests = patch_http(monkeypatch, handler)
    res = sitecheck.safe_fetch("http://example.com/start")
    assert res["status"] == "error"
    assert "not allowed" in res["reason"]
    assert len(requests) == 1


def test_safe_fetch_connects_to_checked_ip_with_host_header(monkeypatch):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP]})

    def handler(req):
        return httpx.Response(200, text="<html>hello</html>", headers={"content-type": "text/html"})

    requests = patch_http(monkeypatch, handler)
    res = sitecheck.safe_fetch("http://example.com/page?x=1")
    assert res["status"] == "ok"
    assert res["final_url"] == "http://example.com/page?x=1"
    assert res["text"] == "<html>hello</html>"
    assert len(requests) == 1
    sent = requests[0]
    assert sent.url.host == PUBLIC_IP  # connected to the IP that was checked
    assert sent.headers["host"] == "example.com"
    assert sent.url.path == "/page"


def test_safe_fetch_follows_up_to_three_public_redirects(monkeypatch):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP], "www.example.com": [PUBLIC_IP]})

    def handler(req):
        path = req.url.path
        if path == "/a":
            return httpx.Response(301, headers={"location": "/b"})
        if path == "/b":
            return httpx.Response(302, headers={"location": "https://www.example.com/c"})
        if path == "/c":
            return httpx.Response(307, headers={"location": "http://example.com/final"})
        return httpx.Response(200, text="done")

    requests = patch_http(monkeypatch, handler)
    res = sitecheck.safe_fetch("http://example.com/a")
    assert res["status"] == "ok" and res["text"] == "done"
    assert res["final_url"] == "http://example.com/final"
    assert len(requests) == 4  # initial + 3 redirects


def test_safe_fetch_refuses_more_than_three_redirects(monkeypatch):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP]})
    patch_http(monkeypatch, lambda req: httpx.Response(302, headers={"location": "/again"}))
    res = sitecheck.safe_fetch("http://example.com/loop")
    assert res["status"] == "error"
    assert "too many redirects" in res["reason"]


def test_safe_fetch_reads_at_most_max_bytes(monkeypatch):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP]})
    patch_http(monkeypatch, lambda req: httpx.Response(200, content=b"a" * 5000))
    res = sitecheck.safe_fetch("http://example.com/", max_bytes=1000)
    assert res["status"] == "ok"
    assert len(res["text"]) == 1000


def test_safe_fetch_timeout(monkeypatch):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP]})

    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    patch_http(monkeypatch, handler)
    res = sitecheck.safe_fetch("http://example.com/", timeout_s=0.5)
    assert res["status"] == "error"
    assert res["reason"] == "timeout"


def test_safe_fetch_http_error(monkeypatch):
    patch_resolver(monkeypatch, {"example.com": [PUBLIC_IP]})
    patch_http(monkeypatch, lambda req: httpx.Response(404, text="nope"))
    res = sitecheck.safe_fetch("http://example.com/")
    assert res["status"] == "error" and res["reason"] == "http 404"


# --- robots.txt -------------------------------------------------------------

def test_robots_bot_disallow_root_is_flagged():
    f = sitecheck._robots_finding("User-agent: OAI-SearchBot\nDisallow: /\n")
    assert f and f["rule"] == "robots_blocked"
    assert "OAI-SearchBot" in f["text"]
    assert "User-agent: OAI-SearchBot" in f["evidence"]
    assert "Disallow: /" in f["evidence"]


def test_robots_perplexity_and_claude_flagged():
    text = "User-agent: PerplexityBot\nDisallow: /\n\nUser-agent: Claude-SearchBot\nDisallow: /\n"
    blocked = sitecheck.robots_blocked_bots(text)
    assert set(blocked) == {"PerplexityBot", "Claude-SearchBot"}


def test_robots_gptbot_only_is_not_flagged():
    text = "User-agent: GPTBot\nDisallow: /\n"
    assert sitecheck.robots_blocked_bots(text) == {}
    assert sitecheck._robots_finding(text) is None


def test_robots_star_disallow_applies_when_bot_has_no_own_group():
    text = "User-agent: *\nDisallow: /\n"
    blocked = sitecheck.robots_blocked_bots(text)
    assert set(blocked) == {"OAI-SearchBot", "PerplexityBot", "Claude-SearchBot"}
    assert any("no group of its own" in line for line in blocked["OAI-SearchBot"])
    f = sitecheck._robots_finding(text)
    assert f and "Disallow: /" in f["evidence"] and "User-agent: *" in f["evidence"]


def test_robots_own_group_overrides_star():
    text = (
        "User-agent: *\nDisallow: /\n\n"
        "User-agent: Claude-SearchBot\nAllow: /\n"
    )
    blocked = sitecheck.robots_blocked_bots(text)
    assert "Claude-SearchBot" not in blocked
    assert "OAI-SearchBot" in blocked and "PerplexityBot" in blocked


def test_robots_partial_disallow_and_comments_not_flagged():
    text = "# hello\nUser-agent: OAI-SearchBot  # search\nDisallow: /private  # only private\n"
    assert sitecheck.robots_blocked_bots(text) == {}


def test_robots_multiple_agents_share_group():
    text = "User-agent: OAI-SearchBot\nUser-agent: PerplexityBot\nDisallow: /\n"
    blocked = sitecheck.robots_blocked_bots(text)
    assert set(blocked) == {"OAI-SearchBot", "PerplexityBot"}


# --- visible text, thin html, structured data -------------------------------

def test_visible_text_strips_scripts_styles_and_tags():
    page = (
        "<html><head><style>.a{color:red}</style><script>var x = 'hidden words here';</script></head>"
        "<body><h1>Hello &amp; welcome</h1><!-- comment --><p>Real text.</p></body></html>"
    )
    text = sitecheck.visible_text(page)
    assert "hidden" not in text and "color:red" not in text and "comment" not in text
    assert text == "Hello & welcome Real text."


def test_json_ld_detection():
    def page(ld):
        return f'<script type="application/ld+json">{ld}</script>'

    assert sitecheck.has_structured_data(page('{"@type": "Dentist", "name": "X"}'))[0] is True
    assert sitecheck.has_structured_data(page('{"@type": "LocalBusiness"}'))[0] is True
    assert sitecheck.has_structured_data(page('{"@type": "Organization", "name": "X"}'))[0] is True
    assert sitecheck.has_structured_data(page('{"@type": ["Thing", "Product"]}'))[0] is True
    assert sitecheck.has_structured_data(page('{"@type": "https://schema.org/Dentist"}'))[0] is True
    assert sitecheck.has_structured_data(page('{"@graph": [{"@type": "WebSite"}, {"@type": "LocalBusiness"}]}'))[0] is True
    assert sitecheck.has_structured_data(page('[{"@type": "Dentist"}]'))[0] is True
    # Not accepted: unrelated types or broken JSON.
    assert sitecheck.has_structured_data(page('{"@type": "WebSite"}'))[0] is False
    assert sitecheck.has_structured_data(page('{"@type": "BreadcrumbList"}'))[0] is False
    assert sitecheck.has_structured_data(page("{not json"))[0] is False
    assert sitecheck.has_structured_data("<html><body>no ld</body></html>")[0] is False


def _rich_page(extra_head: str = "", words: int = 150) -> str:
    body = " ".join(["We are dentists in Clapham, London, offering gentle family care."] * words)
    return f"<html><head>{extra_head}</head><body><p>{body}</p></body></html>"


def _fake_fetch(responses):
    def fetch(url, timeout_s=4, max_bytes=1_000_000):
        return responses[url]
    return fetch


def test_check_site_findings_in_order(monkeypatch):
    robots = {"status": "ok", "final_url": "https://example.com/robots.txt",
              "text": "User-agent: *\nDisallow: /\n", "reason": None}
    thin = {"status": "ok", "final_url": "https://example.com/",
            "text": "<html><head><script>var a=1;</script></head><body><p>Hello there.</p></body></html>",
            "reason": None}
    monkeypatch.setattr(sitecheck, "safe_fetch", _fake_fetch({
        "https://example.com/robots.txt": robots,
        "https://example.com": thin,
    }))
    res = sitecheck.check_site("https://example.com", "dentists", "Clapham, London")
    assert res["checked"] is True
    assert [f["rule"] for f in res["findings"]] == [
        "robots_blocked", "thin_html", "no_what_where", "no_structured_data"]
    for f in res["findings"]:
        assert f["text"] and f["evidence"]
        assert "will improve" not in f["text"].lower() and "will rank" not in f["text"].lower()


def test_check_site_clean_site_has_no_findings(monkeypatch):
    robots = {"status": "ok", "final_url": "https://example.com/robots.txt",
              "text": "User-agent: *\nAllow: /\n", "reason": None}
    ld = '<script type="application/ld+json">{"@context":"https://schema.org","@type":"Dentist","name":"X"}</script>'
    home = {"status": "ok", "final_url": "https://example.com/", "text": _rich_page(ld), "reason": None}
    monkeypatch.setattr(sitecheck, "safe_fetch", _fake_fetch({
        "https://example.com/robots.txt": robots,
        "https://example.com": home,
    }))
    res = sitecheck.check_site("https://example.com", "dentists", "Clapham, London")
    assert res["checked"] is True and res["findings"] == []


def test_check_site_without_website_or_unreachable(monkeypatch):
    res = sitecheck.check_site(None, "dentists", "Clapham, London")
    assert res == {"checked": False, "reason": "no website was given", "findings": []}

    fail = {"status": "error", "final_url": "https://down.example/", "text": "", "reason": "timeout"}
    monkeypatch.setattr(sitecheck, "safe_fetch", _fake_fetch({"https://down.example/robots.txt": fail,
                                                              "https://down.example": fail}))
    res = sitecheck.check_site("https://down.example", "dentists", "Clapham, London")
    assert res["checked"] is False and "could not be fetched" in res["reason"] and res["findings"] == []


# --- order with cited_elsewhere, wilson interval -----------------------------

def test_fix_first_order_includes_cited_elsewhere_between_what_where_and_structured():
    records = [
        {"answer_id": "a1", "question_index": 1, "engine": "claude", "run_index": 0, "status": "ok",
         "citations": [{"url": "https://dir.example/clinic-a", "title": "A"}], "text": "t"},
        {"answer_id": "a2", "question_index": 1, "engine": "claude", "run_index": 1, "status": "ok",
         "citations": [{"url": "https://dir.example/clinic-b", "title": "B"},
                       {"url": "https://other.example/x", "title": "X"}], "text": "t"},
    ]
    reading = Reading()
    reading.mode = "claude"
    reading.append({"answer_id": "a1", "businesses": [], "brand_status": "not_named", "brand_rank": None})
    reading.append({"answer_id": "a2", "businesses": [], "brand_status": "named", "brand_rank": 1})
    site = {"checked": True, "reason": None, "findings": [
        {"rule": "no_structured_data", "text": "sd", "evidence": ["e"]},
        {"rule": "no_what_where", "text": "ww", "evidence": ["e"]},
        {"rule": "robots_blocked", "text": "rb", "evidence": ["e"]},
        {"rule": "thin_html", "text": "th", "evidence": ["e"]},
    ]}
    ff = build_fix_first(site, records, reading, "Bright Smile Dental", None)
    assert ff["checked"] is True
    assert [f["rule"] for f in ff["findings"]] == [
        "robots_blocked", "thin_html", "no_what_where", "cited_elsewhere", "no_structured_data"]
    cited = ff["findings"][3]
    # Only a1 did not name the brand; only dir.example is cited there.
    assert "dir.example" in cited["text"]
    assert "https://dir.example/clinic-a" in cited["evidence"]
    assert not any("other.example" in e for e in cited["evidence"])


def test_fix_first_without_website_uses_cited_elsewhere_only():
    records = [{"answer_id": "a1", "question_index": 1, "engine": "claude", "run_index": 0, "status": "ok",
                "citations": [{"url": "https://dir.example/x", "title": "X"}], "text": "t"}]
    reading = Reading()
    reading.append({"answer_id": "a1", "businesses": [], "brand_status": "not_named", "brand_rank": None})
    ff = build_fix_first({"checked": False, "reason": "no website was given", "findings": []},
                         records, reading, "Bright Smile Dental", None)
    assert ff["checked"] is False
    assert [f["rule"] for f in ff["findings"]] == ["cited_elsewhere"]


def test_wilson_interval_11_of_32_is_about_20_to_52_percent():
    low, high = wilson_interval(11, 32)
    assert abs(low - 0.204) < 0.01
    assert abs(high - 0.517) < 0.01
    assert round(low * 100) == 20 and round(high * 100) == 52
    lo0, hi0 = wilson_interval(0, 6)
    assert lo0 == 0.0 and 0.3 < hi0 < 0.5


def test_summarise_wilson_only_with_six_or_more_answers_and_counts_changed_questions():
    def rec(i, q):
        return {"answer_id": f"a{i}", "question_index": q, "engine": "claude", "run_index": i % 2,
                "status": "ok", "citations": [], "text": "t"}

    # 5 answers: no Wilson interval.
    records5 = [rec(i, (i // 2) + 1) for i in range(5)]
    r5 = Reading()
    for i in range(5):
        r5.append({"answer_id": f"a{i}", "businesses": [], "brand_status": "named" if i < 2 else "not_named",
                   "brand_rank": 1 if i < 2 else None})
    s5 = summarise(records5, r5, "Brand", None)
    assert s5["wilson"] is None

    # 6 answers, two runs per question: Q1 same, Q2 different, Q3 same.
    records6 = [rec(i, (i // 2) + 1) for i in range(6)]
    statuses = ["named", "named", "named", "not_named", "not_named", "not_named"]
    r6 = Reading()
    for i, st in enumerate(statuses):
        r6.append({"answer_id": f"a{i}", "businesses": [], "brand_status": st,
                   "brand_rank": 1 if st == "named" else None})
    s6 = summarise(records6, r6, "Brand", None)
    assert s6["wilson"] is not None
    assert s6["wilson"]["low"] == round(wilson_interval(3, 6)[0], 4)
    assert s6["compared_questions"] == 3
    assert s6["changed_questions"] == 1
