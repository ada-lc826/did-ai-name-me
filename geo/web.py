"""Local web page for the quick scan. Standard library only.

Run:
    uv run python -m geo.web            # http://127.0.0.1:8000
    uv run python -m geo.web --port 8080

Routes:
    GET  /         form (lab-report style)
    POST /scan     validate, run geo.scan.run_scan, return the report HTML directly
    GET  /example  the fictional example report (reports/example.html)

Limits (to protect the API budget): at most 1 scan running at a time and at most
10 scans per server start (a deeper scan counts as 2). No other files are served.
User input is never echoed unescaped, and errors are plain pages, never tracebacks.
"""

from __future__ import annotations

import argparse
import html
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from geo.scan import ROOT, THEME_CSS, render_html, run_scan

HOST = "127.0.0.1"
DEFAULT_PORT = 8000
MAX_SCANS_PER_START = 10
MAX_TEXT_LEN = 80
MAX_WEBSITE_LEN = 200
MAX_BODY_BYTES = 10_000
EXAMPLE_PATH = ROOT / "reports" / "example.html"

HONESTY_LINE = (
    "We measure, we don't manipulate. No fake mentions and no ranking promises. "
    "Every number links to the answer it came from."
)
SUBLINE = (
    "Customers now ask AI who to use. See whether it names your business, "
    "who it names instead, and what to fix first."
)


# --------------------------------------------------------------------------- #
# Scan limits
# --------------------------------------------------------------------------- #

class ScanState:
    """At most one scan running, at most `max_scans` scans per server start."""

    def __init__(self, max_scans: int = MAX_SCANS_PER_START) -> None:
        self._lock = threading.Lock()
        self.max_scans = max_scans
        self.scans_started = 0
        self.running = False

    def snapshot(self) -> tuple[bool, int, int]:
        with self._lock:
            return self.running, self.scans_started, self.max_scans

    def try_start(self, cost: int = 1) -> str | None:
        """Reserve a scan slot (a deeper scan costs 2). Returns None on success, else 'busy' or 'limit'."""
        with self._lock:
            if self.running:
                return "busy"
            if self.scans_started + cost > self.max_scans:
                return "limit"
            self.running = True
            self.scans_started += cost
            return None

    def finish(self) -> None:
        with self._lock:
            self.running = False


# --------------------------------------------------------------------------- #
# HTML
# --------------------------------------------------------------------------- #

BASE_CSS = THEME_CSS + """
  .page { max-width: 640px; margin: 0 auto; padding: 72px 24px 80px; }
  header { text-align: center; margin-bottom: 36px; }
  .sub { color: var(--muted); margin: 0 auto; font-size: 18px; line-height: 1.55; max-width: 520px;
    text-wrap: pretty; }
  form { background: var(--panel); border: 1px solid var(--line); border-radius: 22px;
    padding: 26px 26px 28px; box-shadow: var(--shadow); }
  .row { display: grid; grid-template-columns: 1fr 1fr; gap: 0 16px; }
  @media (max-width: 560px) { .row { grid-template-columns: 1fr; } .page { padding-top: 40px; } }
  label { display: block; font: 600 13.5px/1.4 var(--sans); color: var(--ink); margin: 0 0 6px; }
  .field { margin: 0 0 18px; }
  input[type=text] { width: 100%; padding: 12px 14px; font: 16px/1.4 var(--sans); color: var(--ink);
    background: var(--wash); border: 1px solid transparent; border-radius: 12px;
    transition: border-color .15s, background .15s; }
  input[type=text]:hover { border-color: var(--line); }
  input[type=text]:focus { outline: none; background: var(--panel); border-color: var(--ink); }
  .choice { display: flex; align-items: flex-start; gap: 9px; font: 400 14.5px/1.5 var(--sans);
    color: var(--ink); margin: 7px 0; cursor: pointer; }
  .choice input { margin: 4px 0 0; accent-color: var(--ink); }
  .choice span { text-wrap: pretty; }
  .hint { display: block; color: var(--muted); font-size: 13px; margin-top: 6px; }
  button { width: 100%; font: 600 16px/1.2 var(--sans); color: #fff; background: var(--ink);
    border: 0; border-radius: 999px; padding: 15px 22px; margin-top: 4px; cursor: pointer;
    transition: transform .08s, background .15s; }
  button:hover { background: #2a2c33; }
  button:active { transform: scale(.99); }
  button:disabled { background: #8b93a4; cursor: default; }
  .notice { background: var(--warn-soft); color: var(--warn); border-radius: 12px; padding: 12px 16px;
    margin: 0 0 18px; font-size: 14.5px; }
  .honesty { margin: 26px auto 10px; font-size: 14.5px; color: var(--muted); text-align: center; max-width: 520px; }
  .more { text-align: center; margin: 0; font-size: 15px; }
  footer { text-align: center; }
  ul.errors { margin: 8px 0 16px; padding-left: 20px; }
"""


def _page(title: str, body: str, *, script: str = "") -> str:
    script_tag = f"<script>{script}</script>" if script else ""
    return (
        "<!DOCTYPE html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        f"<title>{html.escape(title, quote=True)}</title>"
        f"<style>{BASE_CSS}</style></head><body><div class=\"page\">{body}{script_tag}</div></body></html>"
    )


def _error_page(status: HTTPStatus, title: str, message: str, details: list[str] | None = None) -> str:
    items = ""
    if details:
        items = "<ul class=\"errors\">" + "".join(f"<li>{html.escape(d, quote=True)}</li>" for d in details) + "</ul>"
    body = (
        "<header><p class=\"kicker\">Did AI name you?</p>"
        f"<h1>{html.escape(title, quote=True)}</h1></header>"
        f"<div class=\"notice\">{html.escape(message, quote=True)}</div>"
        f"{items}"
        "<p><a href=\"/\">Back to the form</a></p>"
    )
    return _page(f"{title} — Did AI name you?", body)


def render_home(state: ScanState) -> str:
    running, started, max_scans = state.snapshot()
    limit_reached = started >= max_scans
    notices = []
    if limit_reached:
        notices.append(
            f"This server has reached its limit of {max_scans} scans since it was started. "
            "Restart the server to run more scans."
        )
    elif running:
        notices.append("A scan is running right now. Try again in a minute or so.")
    notice_html = "".join(f'<div class="notice">{html.escape(n, quote=True)}</div>' for n in notices)

    disabled = " disabled" if limit_reached else ""
    form = f"""
<form id="scan-form" action="/scan" method="post" autocomplete="off">
  <div class="field">
    <label for="brand">Business name</label>
    <input type="text" id="brand" name="brand" maxlength="{MAX_TEXT_LEN}" required>
  </div>
  <div class="row">
  <div class="field">
    <label for="category">What you do (plural, e.g. dentists)</label>
    <input type="text" id="category" name="category" maxlength="{MAX_TEXT_LEN}" placeholder="dentists" required>
  </div>
  <div class="field">
    <label for="city">City or area</label>
    <input type="text" id="city" name="city" maxlength="{MAX_TEXT_LEN}" placeholder="Clapham, London" required>
    <span class="hint">For example: London, or Clapham, London</span>
  </div>
  </div>
  <div class="field">
    <label for="website">Website (optional)</label>
    <input type="text" id="website" name="website" maxlength="{MAX_WEBSITE_LEN}">
    <span class="hint">Used to match your brand and for the "Fix first" website checks.</span>
  </div>
  <div class="field">
    <label>Scan depth</label>
    <label class="choice"><input type="radio" name="depth" value="quick" checked>
      <span>Quick: 6 answers, about 15 seconds</span></label>
    <label class="choice"><input type="radio" name="depth" value="deep">
      <span>Deeper: 15 answers, about 40 seconds, costs more API credit</span></label>
  </div>
  <button type="submit" id="scan-button"{disabled}>Scan my business</button>
</form>
"""
    script = """
(function () {
  var form = document.getElementById("scan-form");
  var button = document.getElementById("scan-button");
  var sent = false;
  if (!form || !button) return;
  form.addEventListener("submit", function (event) {
    if (sent) { event.preventDefault(); return false; }
    sent = true;
    var chosen = form.querySelector('input[name="depth"]:checked');
    var deep = chosen && chosen.value === "deep";
    button.disabled = true;
    button.textContent = deep ? "Scanning, about 40 seconds..." : "Scanning, about 15 seconds...";
    return true;
  });
})();
"""
    body = f"""
<header>
  <p class="kicker">Quick or deeper scan · 15-40 seconds</p>
  <h1>Did AI name you?</h1>
  <p class="sub">{html.escape(SUBLINE, quote=True)}</p>
</header>
{notice_html}
{form}
<p class="honesty">{html.escape(HONESTY_LINE, quote=True)}</p>
<p class="more"><a href="/example">See a fictional example report</a></p>
<footer>Scans run on this machine only (127.0.0.1). One scan at a time, up to {max_scans} scans
per server start (a deeper scan counts as two).</footer>
"""
    return _page("Did AI name you?", body, script=script)


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #

def validate_form(form: dict[str, list[str]]) -> tuple[dict, list[str]]:
    def get(name: str) -> str:
        return ((form.get(name) or [""])[0] or "").strip()

    values = {
        "brand": get("brand"),
        "category": get("category"),
        "city": get("city"),
        "website": get("website"),
        "depth": get("depth") or "quick",
    }
    errors: list[str] = []
    labels = {"brand": "Business name", "category": "What you do", "city": "City or area"}
    for key, label in labels.items():
        if not values[key]:
            errors.append(f"{label} is required.")
        elif len(values[key]) > MAX_TEXT_LEN:
            errors.append(f"{label} must be {MAX_TEXT_LEN} characters or fewer.")
    if len(values["website"]) > MAX_WEBSITE_LEN:
        errors.append(f"Website must be {MAX_WEBSITE_LEN} characters or fewer.")
    if values["depth"] not in ("quick", "deep"):
        errors.append("Scan depth must be Quick or Deeper.")
    return values, errors


# --------------------------------------------------------------------------- #
# HTTP handler
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    server_version = "DidAINameMe/0.1"
    sys_version = ""

    def log_message(self, format: str, *args) -> None:  # noqa: A002 — quiet, no user input in logs
        return

    # -- helpers -----------------------------------------------------------

    def _send(self, status: HTTPStatus, body: str, content_type: str = "text/html; charset=utf-8") -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _not_found(self) -> None:
        self._send(HTTPStatus.NOT_FOUND, _error_page(
            HTTPStatus.NOT_FOUND, "Not found", "There is no page at this address."))

    # -- routes ------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path == "/":
            self._send(HTTPStatus.OK, render_home(self.server.scan_state))  # type: ignore[attr-defined]
        elif path == "/example":
            try:
                body = EXAMPLE_PATH.read_text(encoding="utf-8")
            except OSError:
                self._send(HTTPStatus.NOT_FOUND, _error_page(
                    HTTPStatus.NOT_FOUND, "Example not found",
                    "The example report has not been generated yet. Run: uv run python scripts/make_example.py"))
                return
            self._send(HTTPStatus.OK, body)
        else:
            self._not_found()

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path
        if path != "/scan":
            self._not_found()
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length < 0 or length > MAX_BODY_BYTES:
            self._send(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, _error_page(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "Too large",
                "The form data is too large. Please go back and shorten your answers."))
            return
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        form = parse_qs(raw, keep_blank_values=True)
        values, errors = validate_form(form)
        if errors:
            self._send(HTTPStatus.BAD_REQUEST, _error_page(
                HTTPStatus.BAD_REQUEST, "Please check the form",
                "Some fields are missing or too long.", errors))
            return

        state: ScanState = self.server.scan_state  # type: ignore[attr-defined]
        refusal = state.try_start(2 if values["depth"] == "deep" else 1)
        if refusal == "busy":
            self._send(HTTPStatus.TOO_MANY_REQUESTS, _error_page(
                HTTPStatus.TOO_MANY_REQUESTS, "A scan is already running",
                "Only one scan runs at a time. Wait a minute or so, then try again."))
            return
        if refusal == "limit":
            self._send(HTTPStatus.TOO_MANY_REQUESTS, _error_page(
                HTTPStatus.TOO_MANY_REQUESTS, "Scan limit reached",
                f"This server has reached its limit of {state.max_scans} scans since it was started. "
                "Restart the server to run more scans."))
            return

        try:
            run = run_scan(
                values["brand"], values["category"], values["city"],
                website=values["website"] or None,
                depth=values["depth"],
            )
            body = render_html(run)
        except Exception:  # noqa: BLE001 — never show a traceback
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, _error_page(
                HTTPStatus.INTERNAL_SERVER_ERROR, "Something went wrong",
                "The scan could not be completed. Please try again later."))
            return
        finally:
            state.finish()
        self._send(HTTPStatus.OK, body)


class ScanHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], max_scans: int = MAX_SCANS_PER_START) -> None:
        super().__init__(address, Handler)
        self.scan_state = ScanState(max_scans=max_scans)


def make_server(host: str = HOST, port: int = DEFAULT_PORT, max_scans: int = MAX_SCANS_PER_START) -> ScanHTTPServer:
    return ScanHTTPServer((host, port), max_scans=max_scans)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local web page for the quick scan (binds 127.0.0.1 only).")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="port to listen on (default 8000)")
    args = parser.parse_args(argv)
    server = make_server(HOST, args.port)
    print(f"Did AI name you? running at http://{HOST}:{args.port}  (Ctrl+C to stop)")
    print(f"Limits: 1 scan at a time, {MAX_SCANS_PER_START} scans per server start "
          "(a deeper scan counts as two).")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
