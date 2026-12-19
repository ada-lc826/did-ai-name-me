import html
import http.client
import threading
from urllib.parse import urlencode

import pytest

from geo import web
from geo.reading import Reading

HOST = "127.0.0.1"


def _fake_run(monkeypatch, tmp_path, brand, category, city, website):
    """Run geo.scan.run_scan with fake engines/reader/site check (no network)."""
    import geo.scan as scan

    def fake_engine(question, country, c, timeout_s=12):
        return {"engine": "claude", "model": "claude-haiku-5-5", "status": "ok",
                "text": "Clinic A is good.", "latency_ms": 5,
                "citations": [{"url": "https://dir.example/clinic-a", "title": "A"}]}

    def fake_read(answers, brand_, aliases=None, *, domain=None, category=None, place=None):
        r = Reading()
        r.mode, r.model, r.latency_ms = "code_only", None, None
        for a in answers:
            r.append({"answer_id": a["answer_id"], "businesses": [],
                      "brand_status": "not_named", "brand_rank": None})
        return r

    monkeypatch.setattr(scan, "available_engines", lambda: (["claude"], ["openai", "perplexity"]))
    monkeypatch.setattr(scan, "ENGINE_FUNCS", {**scan.ENGINE_FUNCS, "claude": fake_engine})
    monkeypatch.setattr(scan, "read_answers", fake_read)
    monkeypatch.setattr(scan, "check_site", lambda w, c, ci: {
        "checked": False, "reason": "no website was given", "findings": []})
    return scan.run_scan(brand, category, city, website=website, reports_dir=tmp_path, slug="webtest")


def start_server(monkeypatch, tmp_path, max_scans=web.MAX_SCANS_PER_START, runner=None):
    calls = []

    def fake_web_run_scan(brand, category, city, website=None, **kw):
        calls.append({"brand": brand, "category": category, "city": city, "website": website,
                      "depth": kw.get("depth")})
        if runner is not None:
            return runner(brand, category, city, website)
        return _fake_run(monkeypatch, tmp_path, brand, category, city, website)

    monkeypatch.setattr(web, "run_scan", fake_web_run_scan)
    srv = web.make_server(port=0, max_scans=max_scans)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()

    def stop():
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)

    return srv, calls, stop


@pytest.fixture
def server(monkeypatch, tmp_path):
    srv, calls, stop = start_server(monkeypatch, tmp_path)
    yield srv, calls
    stop()


def request(srv, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection(HOST, srv.server_address[1], timeout=10)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read().decode("utf-8")
        return resp.status, data, dict(resp.getheaders())
    finally:
        conn.close()


def post_scan(srv, fields):
    body = urlencode(fields)
    return request(srv, "POST", "/scan", body=body,
                   headers={"Content-Type": "application/x-www-form-urlencoded"})


def test_server_binds_localhost_only():
    srv = web.make_server(port=0)
    try:
        assert srv.server_address[0] == "127.0.0.1"
        assert web.HOST == "127.0.0.1" and web.DEFAULT_PORT == 8000
        assert web.MAX_SCANS_PER_START == 10
    finally:
        srv.server_close()


def test_get_home_has_form_honesty_line_and_example_link(server):
    srv, _ = server
    status, body, headers = request(srv, "GET", "/")
    assert status == 200
    assert headers.get("Content-Type", "").startswith("text/html")
    text = html.unescape(body)
    assert "<h1>Did AI name you?</h1>" in text
    assert web.SUBLINE in text
    assert web.HONESTY_LINE in text
    for field in ('name="brand"', 'name="category"', 'name="city"', 'name="website"'):
        assert field in text
    assert "What you do (plural, e.g. dentists)" in text
    assert "City or area" in text
    assert "Website (optional)" in text
    assert ">Scan my business</button>" in text
    assert 'href="/example"' in text
    assert "Scanning, about 15 seconds..." in body  # inline JS for the button state


def test_get_example_serves_fictional_example(server):
    srv, _ = server
    status, body, _ = request(srv, "GET", "/example")
    assert status == 200
    assert "Example with fictional data" in body
    assert body == web.EXAMPLE_PATH.read_text(encoding="utf-8")


@pytest.mark.parametrize("method,path", [
    ("GET", "/nope"),
    ("GET", "/geo/web.py"),
    ("GET", "/reports/example.html"),
    ("GET", "/reports/crescent-lodge-dental-clapham-london.html"),
    ("GET", "/example/../.env"),
    ("POST", "/nope"),
    ("POST", "/"),
])
def test_unknown_paths_return_404(server, method, path):
    srv, calls = server
    status, body, _ = request(srv, method, path, body="brand=x" if method == "POST" else None)
    assert status == 404
    assert "Not found" in body
    assert calls == []


def test_validation_errors_are_plain_pages(server):
    srv, calls = server
    status, body, _ = post_scan(srv, {"brand": "  ", "category": "", "city": "London", "website": ""})
    assert status == 400
    assert "Business name is required." in body
    assert "What you do is required." in body
    assert calls == []

    status, body, _ = post_scan(srv, {"brand": "A" * 81, "category": "dentists", "city": "London"})
    assert status == 400
    assert "Business name must be 80 characters or fewer." in body

    status, body, _ = post_scan(srv, {"brand": "X", "category": "dentists", "city": "London",
                                      "website": "https://example.com/" + "a" * 190})
    assert status == 400
    assert "Website must be 200 characters or fewer." in body
    assert calls == []

    status, body, _ = post_scan(srv, {"brand": "X", "category": "dentists", "city": " "})
    assert status == 400 and "City or area is required." in body


def test_scan_trims_input_and_returns_report(server):
    srv, calls = server
    status, body, headers = post_scan(srv, {
        "brand": "  Bright Smile Dental  ", "category": " dentists ", "city": " Clapham, London ",
        "website": "   ",
    })
    assert status == 200
    assert headers.get("Content-Type", "").startswith("text/html")
    assert calls == [{"brand": "Bright Smile Dental", "category": "dentists",
                      "city": "Clapham, London", "website": None, "depth": "quick"}]
    assert "Did AI name Bright Smile Dental?" in body
    assert "Not named in these 6 answers" in body


def test_script_in_brand_is_escaped_in_report(server):
    srv, calls = server
    evil = "<script>alert(1)</script>"
    status, body, _ = post_scan(srv, {"brand": evil, "category": "dentists", "city": "London"})
    assert status == 200
    assert calls[0]["brand"] == evil
    assert "<script>alert(1)</script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body


def test_validation_error_does_not_echo_input(server):
    srv, _ = server
    evil = "<script>alert(1)</script>" + "x" * 80
    status, body, _ = post_scan(srv, {"brand": evil, "category": "dentists", "city": "London"})
    assert status == 400
    assert "<script>alert(1)</script>" not in body
    assert "alert(1)" not in body


def test_scan_cap_per_server_start(monkeypatch, tmp_path):
    srv, calls, stop = start_server(monkeypatch, tmp_path, max_scans=2)
    try:
        ok = {"brand": "Bright Smile Dental", "category": "dentists", "city": "London"}
        assert post_scan(srv, ok)[0] == 200
        assert post_scan(srv, ok)[0] == 200
        status, body, _ = post_scan(srv, ok)
        assert status == 429
        assert "limit of 2 scans" in body
        assert len(calls) == 2
        # The home page says the limit was reached and disables the button.
        status, home, _ = request(srv, "GET", "/")
        assert "reached its limit of 2 scans" in home
        assert "disabled" in home
    finally:
        stop()


def test_only_one_scan_runs_at_a_time(monkeypatch, tmp_path):
    started = threading.Event()
    release = threading.Event()

    def slow_run(brand, category, city, website):
        started.set()
        release.wait(timeout=10)
        return _fake_run(monkeypatch, tmp_path, brand, category, city, website)

    srv, calls, stop = start_server(monkeypatch, tmp_path, runner=slow_run)
    result = {}

    def first_scan():
        result["first"] = post_scan(srv, {"brand": "Bright Smile Dental", "category": "dentists", "city": "London"})

    t = threading.Thread(target=first_scan, daemon=True)
    t.start()
    try:
        assert started.wait(timeout=5)
        status, body, _ = post_scan(srv, {"brand": "Other Dental", "category": "dentists", "city": "London"})
        assert status == 429
        assert "already running" in body
        status, home, _ = request(srv, "GET", "/")
        assert "A scan is running right now" in home
        assert len(calls) == 1  # the refused request never started a scan
    finally:
        release.set()
        t.join(timeout=10)
        stop()
    assert result["first"][0] == 200
    assert "Did AI name Bright Smile Dental?" in result["first"][1]


def test_home_has_depth_radios_and_waiting_text(server):
    srv, _ = server
    status, body, _ = request(srv, "GET", "/")
    assert status == 200
    text = html.unescape(body)
    assert 'type="radio" name="depth" value="quick" checked' in text
    assert 'type="radio" name="depth" value="deep"' in text
    assert "Quick: 6 answers, about 15 seconds" in text
    assert "Deeper: 15 answers, about 40 seconds, costs more API credit" in text
    assert "Scanning, about 40 seconds..." in body  # button text follows the chosen depth


def test_unknown_depth_is_rejected_with_400(server):
    srv, calls = server
    status, body, _ = post_scan(srv, {"brand": "Bright Smile Dental", "category": "dentists",
                                      "city": "London", "depth": "turbo"})
    assert status == 400
    assert "Scan depth must be Quick or Deeper." in body
    assert calls == []


def test_deep_depth_is_passed_through(server):
    srv, calls = server
    status, body, _ = post_scan(srv, {"brand": "Bright Smile Dental", "category": "dentists",
                                      "city": "London", "depth": "deep"})
    assert status == 200
    assert calls[0]["depth"] == "deep"
    assert "Did AI name Bright Smile Dental?" in body


def test_deep_scan_counts_as_two_against_limit(monkeypatch, tmp_path):
    srv, calls, stop = start_server(monkeypatch, tmp_path, max_scans=2)
    try:
        quick = {"brand": "Bright Smile Dental", "category": "dentists", "city": "London", "depth": "quick"}
        deep = {**quick, "depth": "deep"}
        assert post_scan(srv, quick)[0] == 200  # 1 of 2 used
        status, body, _ = post_scan(srv, deep)  # needs 2 more -> over the limit
        assert status == 429
        assert "limit of 2 scans" in body
        assert post_scan(srv, quick)[0] == 200  # 2 of 2 used
        assert post_scan(srv, quick)[0] == 429
        assert len(calls) == 2
    finally:
        stop()


def test_scan_state_charges_deep_twice():
    state = web.ScanState(max_scans=3)
    assert state.try_start() is None
    state.finish()
    assert state.try_start(2) is None  # 3 of 3 used
    state.finish()
    assert state.try_start() == "limit"
    state2 = web.ScanState(max_scans=1)
    assert state2.try_start(2) == "limit"  # a deep scan does not fit at all
    assert state2.scans_started == 0


def test_scan_failure_returns_plain_error_page(monkeypatch, tmp_path):
    def boom(brand, category, city, website):
        raise RuntimeError("secret internal detail")

    srv, calls, stop = start_server(monkeypatch, tmp_path, runner=boom)
    try:
        status, body, _ = post_scan(srv, {"brand": "Bright Smile Dental", "category": "dentists", "city": "London"})
        assert status == 500
        assert "Something went wrong" in body
        assert "Traceback" not in body and "secret internal detail" not in body
        # A failed scan still releases the slot, so the next attempt is allowed.
        status2, _, _ = post_scan(srv, {"brand": "Bright Smile Dental", "category": "dentists", "city": "London"})
        assert status2 == 500
        assert len(calls) == 2
    finally:
        stop()
