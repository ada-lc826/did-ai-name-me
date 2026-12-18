"""Site checks for "Fix first" (design doc sections 6.6 and 12.1).

safe_fetch(url, timeout_s=4, max_bytes=1_000_000) -> {status, final_url, text, reason}
    SSRF guards (12.1): http/https only, default ports only (80/443), resolve the host
    and refuse private / loopback / link-local / reserved / multicast / unspecified
    addresses (IPv4 and IPv6), at most 3 redirects with every hop re-checked, 4 s
    timeout, at most 1 MB read. The connection goes to the IP that was checked
    (Host header + TLS SNI carry the real hostname), so a second DNS answer cannot
    swap in a private address.

check_site(website, category, city) -> {checked, reason, findings}
    Fetches /robots.txt and the homepage and returns findings in design order:
    robots_blocked, thin_html, no_what_where, no_structured_data.
    The cited_elsewhere rule comes from the scan itself (see geo/scan.py).

Every finding is {rule, text, evidence}; wording says "may help", never promises ranking.
"""

from __future__ import annotations

import html
import ipaddress
import json
import re
import socket
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from geo.reading import category_words, normalise

USER_AGENT = "DidAINameMe-SiteCheck/0.1"
MAX_REDIRECTS = 3
MAX_BYTES_DEFAULT = 1_000_000

# Search / answer crawlers whose robots.txt rules matter for AI answers (section 6.6).
# GPTBot is deliberately NOT here: it is mainly for training and is not a finding.
SEARCH_BOTS = ["OAI-SearchBot", "PerplexityBot", "Claude-SearchBot"]

THIN_WORD_COUNT = 100

FINDING_ORDER = [
    "robots_blocked",
    "thin_html",
    "no_what_where",
    "cited_elsewhere",
    "no_structured_data",
]

# schema.org types accepted as structured data for a business homepage.
LOCALBUSINESS_TYPES = {
    "localbusiness", "dentist", "medicalbusiness", "medicalclinic", "physician",
    "medicalorganization", "healthandbeautybusiness", "beautysalon", "nailsalon",
    "hairsalon", "dayspa", "tattooparlor",
    "restaurant", "foodestablishment", "cafeorcoffeeshop", "bakery", "barorpub",
    "nightclub", "fastfoodrestaurant", "icecreamshop", "brewery", "winery",
    "store", "autodealer", "autorepair", "autopartsstore", "motorcyclerepair",
    "bikestore", "bookstore", "clothingstore", "conveniencestore", "electronicsstore",
    "florist", "furniturestore", "grocerystore", "hardwarestore", "hobbyshop",
    "jewelrystore", "liquorstore", "mobilephonestore", "officeequipmentstore",
    "outletstore", "petstore", "shoestore", "sportinggoodsstore", "toystore",
    "wholesalestore", "shoppingcenter",
    "legalservice", "attorney", "notary", "accountingservice", "accountant",
    "realestateagent", "travelagency", "insuranceagency", "financialservice",
    "employmentservice", "professionalservice", "plumber", "electrician", "locksmith",
    "movingcompany", "homeandconstructionbusiness",
    "generalcontractor", "hvacbusiness", "roofingcontractor", "veterinarycare",
    "physiotherapy", "optician", "pharmacy", "hospital", "sportsactivitylocation",
    "exercisegym", "lodgingbusiness", "hotel", "bedandbreakfast", "motel",
    "entertainmentbusiness", "childcare", "drycleaningorlaundry", "emergencyservice",
    "employmentagency", "recyclingcenter", "selfstorage", "shoppingcenter",
}
ORGANIZATION_TYPES = {
    "organization", "corporation", "ngo", "educationalorganization",
    "governmentorganization", "newsmediaorganization", "sportsorganization",
    "librarysystem", "consortium", "project", "researchorganization",
    "workersunion", "performinggroup", "onlinebusiness", "onlinestore",
}
PRODUCT_TYPES = {"product", "productgroup", "individualproduct", "productmodel", "someproducts"}


# --------------------------------------------------------------------------- #
# safe_fetch
# --------------------------------------------------------------------------- #

def _resolve(host: str, port: int) -> list[str]:
    """Resolve a host to IP strings. Monkeypatched in tests."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for info in infos:
        ip = info[4][0]
        if ip not in ips:
            ips.append(ip)
    return ips


def _new_client(timeout: float) -> httpx.Client:
    """HTTP client used for fetching. Monkeypatched in tests."""
    return httpx.Client(timeout=httpx.Timeout(timeout), follow_redirects=False, trust_env=False)


def _ip_disallowed(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # ::ffff:127.0.0.1 is loopback
    return (
        not ip.is_global
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _fail(url: str, reason: str) -> dict:
    return {"status": "error", "final_url": url, "text": "", "reason": reason}


def safe_fetch(url: str, timeout_s: float = 4, max_bytes: int = MAX_BYTES_DEFAULT) -> dict:
    """Fetch a user-supplied URL with SSRF guards. Never raises for bad input."""
    deadline = time.monotonic() + timeout_s
    current = (url or "").strip()
    if not current:
        return _fail(current, "empty url")

    for _hop in range(MAX_REDIRECTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return _fail(current, "timeout")

        try:
            parts = urlsplit(current)
            host = parts.hostname
            port = parts.port
        except ValueError:
            return _fail(current, "invalid url")
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https"):
            return _fail(current, "only http and https are allowed")
        if not host:
            return _fail(current, "missing host")
        default_port = 443 if scheme == "https" else 80
        if port is None:
            port = default_port
        elif port != default_port:
            return _fail(current, "only the default port is allowed")

        try:
            ips = _resolve(host, port)
        except OSError as exc:
            return _fail(current, f"could not resolve host ({exc})")
        if not ips:
            return _fail(current, "could not resolve host")
        if any(_ip_disallowed(ip) for ip in ips):
            return _fail(current, "address is not allowed")

        # Connect to the IP that was just checked; Host header and SNI carry the hostname.
        ip = ips[0]
        ip_host = f"[{ip}]" if ":" in ip else ip
        connect_url = urlunsplit((scheme, f"{ip_host}:{port}", parts.path or "/", parts.query, ""))
        headers = {
            "Host": host,
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        }
        extensions = {"sni_hostname": host} if scheme == "https" else {}

        try:
            with _new_client(timeout=min(remaining, timeout_s)) as client:
                with client.stream("GET", connect_url, headers=headers, extensions=extensions) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            return _fail(current, f"redirect without a location (http {resp.status_code})")
                        current = urljoin(current, location)
                        continue
                    if resp.status_code >= 400:
                        return _fail(current, f"http {resp.status_code}")
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in resp.iter_bytes():
                        chunks.append(chunk)
                        total += len(chunk)
                        if total >= max_bytes:
                            break
                    raw = b"".join(chunks)[:max_bytes]
                    encoding = resp.encoding or "utf-8"
                    try:
                        text = raw.decode(encoding, errors="replace")
                    except LookupError:
                        text = raw.decode("utf-8", errors="replace")
                    return {"status": "ok", "final_url": current, "text": text, "reason": None}
        except httpx.TimeoutException:
            return _fail(current, "timeout")
        except httpx.HTTPError as exc:
            return _fail(current, f"{type(exc).__name__}: {exc}")
        except Exception as exc:  # noqa: BLE001 — bad input must never crash the scan
            return _fail(current, f"{type(exc).__name__}")

    return _fail(current, "too many redirects")


# --------------------------------------------------------------------------- #
# Rule helpers
# --------------------------------------------------------------------------- #

def _parse_robots(text: str) -> list[dict]:
    """Parse robots.txt into groups: {"agents": [...], "rules": [(directive, value, raw_line)], "raw": [...]}."""
    groups: list[dict] = []
    current: dict | None = None
    in_agents = False
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip().lower()
        value = value.strip()
        if key == "user-agent":
            if current is None or not in_agents:
                current = {"agents": [], "rules": [], "raw": []}
                groups.append(current)
            current["agents"].append(value.lower())
            current["raw"].append(raw.strip())
            in_agents = True
        elif key in ("allow", "disallow"):
            if current is None:
                continue
            in_agents = False
            current["rules"].append((key, value, raw.strip()))
            current["raw"].append(raw.strip())
    return groups


def _group_blocks_root(group: dict) -> bool:
    disallow_root = any(d == "disallow" and v.strip() == "/" for d, v, _ in group["rules"])
    allow_root = any(d == "allow" and v.strip() == "/" for d, v, _ in group["rules"])
    return disallow_root and not allow_root


def robots_blocked_bots(text: str) -> dict[str, list[str]]:
    """Return {bot: evidence_lines} for each search bot blocked from "/"."""
    groups = _parse_robots(text)
    blocked: dict[str, list[str]] = {}
    for bot in SEARCH_BOTS:
        name = bot.lower()
        own = [g for g in groups if name in g["agents"]]
        if own:
            hits = [g for g in own if _group_blocks_root(g)]
            if hits:
                blocked[bot] = [line for g in hits for line in g["raw"]]
        else:
            stars = [g for g in groups if "*" in g["agents"]]
            hits = [g for g in stars if _group_blocks_root(g)]
            if hits:
                lines = [line for g in hits for line in g["raw"]]
                lines.append(f"({bot} has no group of its own, so 'User-agent: *' applies)")
                blocked[bot] = lines
    return blocked


def _robots_finding(robots_text: str) -> dict | None:
    blocked = robots_blocked_bots(robots_text)
    if not blocked:
        return None
    bots = list(blocked)
    evidence: list[str] = []
    for bot, lines in blocked.items():
        evidence.append(f"--- {bot} ---")
        evidence.extend(lines)
    bot_list = ", ".join(bots)
    return {
        "rule": "robots_blocked",
        "text": (
            f"Your robots.txt blocks {bot_list} from crawling the site. Allowing "
            f"{bot_list} (and keeping OAI-SearchBot, PerplexityBot and Claude-SearchBot allowed) "
            "may help AI search engines read your pages. GPTBot rules do not matter here."
        ),
        "evidence": evidence,
    }


def visible_text(html_text: str) -> str:
    """Homepage text a reader sees: scripts, styles and tags stripped."""
    t = re.sub(r"(?is)<script\b[^>]*>.*?</script\s*>", " ", html_text or "")
    t = re.sub(r"(?is)<style\b[^>]*>.*?</style\s*>", " ", t)
    t = re.sub(r"(?is)<noscript\b[^>]*>.*?</noscript\s*>", " ", t)
    t = re.sub(r"(?is)<template\b[^>]*>.*?</template\s*>", " ", t)
    t = re.sub(r"(?s)<!--.*?-->", " ", t)
    t = re.sub(r"(?s)<[^>]+>", " ", t)
    t = html.unescape(t)
    return " ".join(t.split())


def _json_ld_types(html_text: str) -> list[str]:
    """All @type names found in JSON-LD blocks, lowercased and without schema.org prefix."""
    types: list[str] = []
    pattern = re.compile(
        r"(?is)<script\b[^>]*\btype\s*=\s*[\"']?application/ld\+json[\"']?[^>]*>(.*?)</script\s*>"
    )
    for block in pattern.findall(html_text or ""):
        block = block.strip()
        if block.startswith("<!--"):
            block = block[4:]
        if block.endswith("-->"):
            block = block[:-3]
        try:
            data = json.loads(block.strip())
        except (json.JSONDecodeError, ValueError):
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                t = node.get("@type")
                if isinstance(t, str):
                    types.append(t)
                elif isinstance(t, list):
                    types.extend(x for x in t if isinstance(x, str))
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
    out = []
    for t in types:
        t = t.strip().lower()
        t = re.sub(r"^https?://schema\.org/", "", t)
        if t:
            out.append(t)
    return out


def has_structured_data(html_text: str) -> tuple[bool, list[str]]:
    """True if JSON-LD has LocalBusiness (or subtype), Organization or Product."""
    types = _json_ld_types(html_text)
    wanted = LOCALBUSINESS_TYPES | ORGANIZATION_TYPES | PRODUCT_TYPES
    return any(t in wanted for t in types), types


def _mentions_category(visible: str, category: str | None) -> bool:
    words = category_words(category)
    if not words:
        return False
    tokens = set(normalise(visible).split())
    return bool(words & tokens)


def _mentions_place(visible: str, city: str | None) -> bool:
    place_words = set(normalise(city or "").split())
    if not place_words:
        return False
    tokens = set(normalise(visible).split())
    return bool(place_words & tokens)


# --------------------------------------------------------------------------- #
# check_site
# --------------------------------------------------------------------------- #

def check_site(website: str | None, category: str, city: str) -> dict:
    """Check the business website. Returns {checked, reason, findings}."""
    site = (website or "").strip()
    if not site:
        return {"checked": False, "reason": "no website was given", "findings": []}
    if not re.match(r"^[a-z][a-z0-9+.-]*://", site, re.I):
        site = "https://" + site
    try:
        parts = urlsplit(site)
        valid = parts.scheme.lower() in ("http", "https") and bool(parts.hostname)
    except ValueError:
        valid = False
    if not valid:
        return {"checked": False, "reason": "the website address is not a valid http(s) URL", "findings": []}

    origin = urlunsplit((parts.scheme, parts.netloc, "", "", ""))
    robots_res = safe_fetch(origin + "/robots.txt")
    home = safe_fetch(site)
    if home["status"] != "ok":
        return {
            "checked": False,
            "reason": f"the homepage could not be fetched ({home['reason']})",
            "findings": [],
        }

    findings: list[dict] = []

    # 1. robots_blocked (only when robots.txt was actually readable)
    if robots_res["status"] == "ok":
        f = _robots_finding(robots_res["text"])
        if f:
            findings.append(f)

    visible = visible_text(home["text"])
    words = visible.split()

    # 2. thin_html
    if len(words) < THIN_WORD_COUNT:
        snippet = " ".join(words[:40])
        findings.append({
            "rule": "thin_html",
            "text": (
                f"Your homepage shows only about {len(words)} words of text without running JavaScript. "
                "If the content is rendered by JavaScript, crawlers may not see it; serving the text "
                "directly in the HTML may help."
            ),
            "evidence": [
                f"Visible text on {home['final_url']}: {len(words)} words (under {THIN_WORD_COUNT})",
                f"Start of visible text: {snippet!r}" if snippet else "No visible text found.",
            ],
        })

    # 3. no_what_where
    has_category = _mentions_category(visible, category)
    has_place = _mentions_place(visible, city)
    if not has_category and not has_place:
        findings.append({
            "rule": "no_what_where",
            "text": (
                f"Your homepage text does not mention {category} or {city}. Saying what you do and "
                "where you are near the top of the page may help."
            ),
            "evidence": [
                f"Looked for: {category} (any singular/plural form) — not found in visible text",
                f"Looked for: {city} — not found in visible text",
            ],
        })

    # 5. no_structured_data
    has_sd, found_types = has_structured_data(home["text"])
    if not has_sd:
        findings.append({
            "rule": "no_structured_data",
            "text": (
                "No LocalBusiness, Organization or Product structured data (JSON-LD) was found on your "
                "homepage. Adding JSON-LD that describes your business may help search engines and AI "
                "systems understand it."
            ),
            "evidence": [
                f"JSON-LD @type values found: {', '.join(sorted(set(found_types)))}" if found_types
                else "No JSON-LD blocks found on the homepage.",
                "Wanted one of: LocalBusiness (or a subtype such as Dentist), Organization, Product",
            ],
        })

    return {"checked": True, "reason": None, "findings": findings}


def order_findings(findings: list[dict]) -> list[dict]:
    """Order findings by the design-doc order (6.6). Unknown rules go last."""
    def key(f: dict) -> int:
        rule = f.get("rule")
        return FINDING_ORDER.index(rule) if rule in FINDING_ORDER else len(FINDING_ORDER)

    return sorted(findings, key=key)
