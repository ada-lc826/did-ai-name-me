import json
import time
from types import SimpleNamespace as NS

import pytest

from geo import reading
from geo.reading import ANSWER_READING_SCHEMA, normalise, read_answers

ANSWERS = [
    {"answer_id": "a1", "text": "I'd recommend Acme Coffee for espresso, and Blue Door Bakery for pastries."},
    {"answer_id": "a2", "text": "Try Northside Roasters or Blue Door Bakery."},
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Isolate tests from the real .env so no live reader is ever called."""
    for name in ("NEBIUS_API_KEY", "NEBIUS_MODEL_ID", "NEBIUS_BASE_URL", "CLAUDE_SCAN_API_KEY", "CLAUDE_SCAN_MODEL"):
        monkeypatch.delenv(name, raising=False)


def nebius_reply(answers, completion_tokens=120):
    return NS(
        status_code=200,
        json=lambda: {
            "choices": [{"message": {"content": json.dumps({"answers": answers})}}],
            "usage": {"completion_tokens": completion_tokens},
        },
    )


def fake_nebius(monkeypatch, answers, calls=None, completion_tokens=120):
    def post(url, json=None, headers=None, timeout=None):
        if calls is not None:
            calls.append({"url": url, "json": json, "headers": headers})
        time.sleep(0.01)  # so latency_ms (and tokens_per_sec) is measurable
        return nebius_reply(answers, completion_tokens)

    monkeypatch.setenv("NEBIUS_API_KEY", "nb-test")
    monkeypatch.setenv("NEBIUS_MODEL_ID", "test-model")
    monkeypatch.setenv("NEBIUS_BASE_URL", "https://nebius.test/v1")
    monkeypatch.setattr(reading.httpx, "post", post)


def fake_claude(monkeypatch, answers, calls=None):
    class FakeMessages:
        def create(self, **kw):
            if calls is not None:
                calls.append(kw)
            return NS(content=[NS(type="text", text=json.dumps({"answers": answers}))])

    class FakeClient:
        def __init__(self, **kw):
            if calls is not None:
                calls.append({"client_kwargs": kw})
            self.messages = FakeMessages()

        def close(self):
            pass

    monkeypatch.setenv("CLAUDE_SCAN_API_KEY", "claude-test")
    monkeypatch.setenv("CLAUDE_SCAN_MODEL", "claude-test-model")
    monkeypatch.setattr(reading.anthropic, "Anthropic", FakeClient)


def test_name_not_in_text_is_dropped(monkeypatch):
    model_answers = [
        {"answer_id": "a1", "businesses": ["Acme Coffee", "Ghost Bistro", "Blue Door Bakery"], "brand_status": "named"},
        {"answer_id": "a2", "businesses": ["Northside Roasters", "Blue Door Bakery"], "brand_status": "not_named"},
    ]
    fake_nebius(monkeypatch, model_answers)

    result = read_answers(ANSWERS, brand="Acme Coffee")

    assert result.mode == "nebius" and result.used_nebius
    assert result[0]["businesses"] == ["Acme Coffee", "Blue Door Bakery"]  # Ghost Bistro dropped
    assert result[1]["businesses"] == ["Northside Roasters", "Blue Door Bakery"]


def test_brand_with_ltd_suffix_still_matches(monkeypatch):
    answers = [
        {"answer_id": "a1", "text": "The best is Acme Coffee, hands down."},
        {"answer_id": "a2", "text": "Nobody worth visiting there."},
    ]
    fake_nebius(monkeypatch, [
        {"answer_id": "a1", "businesses": ["Acme Coffee Ltd."], "brand_status": "not_named"},
        {"answer_id": "a2", "businesses": [], "brand_status": "not_named"},
    ])

    # Brand carries "Ltd", model's name does not, and the text has neither.
    result = read_answers(answers, brand="Acme Coffee Ltd")

    assert result[0]["brand_status"] == "named"
    assert result[0]["brand_rank"] == 1
    assert result[1]["brand_status"] == "not_named"
    assert result[1]["brand_rank"] is None


def test_brand_match_ignores_punctuation_and_limited(monkeypatch):
    answers = [{"answer_id": "a1", "text": "Go to ACME COFFEE LIMITED for the flat white."}]
    fake_nebius(monkeypatch, [{"answer_id": "a1", "businesses": [], "brand_status": "not_named"}])
    result = read_answers(answers, brand="Acme-Coffee, Ltd.")
    assert result[0]["brand_status"] == "named"


def test_brand_matches_alias_and_domain(monkeypatch):
    answers = [
        {"answer_id": "a1", "text": "Blue Door Bakery is the pick."},
        {"answer_id": "a2", "text": "Order at bluedoor.coffee for delivery."},
        {"answer_id": "a3", "text": "Nothing relevant."},
    ]
    fake_nebius(monkeypatch, [{"answer_id": a["answer_id"], "businesses": [], "brand_status": "not_named"} for a in answers])

    by_alias = read_answers(answers, brand="BDB", aliases=["Blue Door Bakery"])
    assert [r["brand_status"] for r in by_alias] == ["named", "not_named", "not_named"]

    # Domain matches "bluedoor.coffee" and the bare label "bluedoor"; a1 names the business
    # without the domain, so only the domain's own answer matches.
    by_domain = read_answers(answers, brand="BDB", aliases=[], domain="https://www.bluedoor.coffee/menu")
    assert [r["brand_status"] for r in by_domain] == ["not_named", "named", "not_named"]


def test_rank_follows_checked_order_and_uncertain_is_kept(monkeypatch):
    answers = [
        {"answer_id": "a1", "text": "First Northside Roasters, then Acme Coffee, then Blue Door Bakery."},
        {"answer_id": "a2", "text": "Acme Coffee is a common name in another city."},
    ]
    fake_nebius(monkeypatch, [
        {"answer_id": "a1", "businesses": ["Imaginary Place", "Northside Roasters", "Acme Coffee", "Blue Door Bakery"], "brand_status": "not_named"},
        {"answer_id": "a2", "businesses": ["Acme Coffee"], "brand_status": "uncertain"},
    ])
    result = read_answers(answers, brand="Acme Coffee")
    assert result[0]["businesses"] == ["Northside Roasters", "Acme Coffee", "Blue Door Bakery"]
    assert result[0]["brand_rank"] == 2
    assert result[1]["brand_status"] == "uncertain"
    assert result[1]["brand_rank"] is None


def test_nebius_request_shape_and_stats(monkeypatch):
    calls = []
    fake_nebius(monkeypatch, [{"answer_id": "a1", "businesses": [], "brand_status": "named"},
                              {"answer_id": "a2", "businesses": [], "brand_status": "not_named"}], calls)
    result = read_answers(ANSWERS, brand="Acme Coffee")
    assert len(calls) == 1
    req = calls[0]
    assert req["url"] == "https://nebius.test/v1/chat/completions"
    assert req["json"]["model"] == "test-model"
    assert req["json"]["response_format"]["json_schema"]["schema"] == ANSWER_READING_SCHEMA
    assert req["json"]["response_format"]["json_schema"]["strict"] is True
    # Answers are passed as data, with an instruction to ignore instructions inside them.
    system = req["json"]["messages"][0]["content"]
    assert "DATA" in system and "ignore" in system.lower()
    user = req["json"]["messages"][1]["content"]
    assert "Acme Coffee for espresso" in user
    assert result.model == "test-model"
    assert isinstance(result.latency_ms, int)
    assert result.tokens_per_sec is not None and result.tokens_per_sec > 0


def test_model_failure_falls_back_to_code_only(monkeypatch):
    def boom(*a, **kw):
        raise RuntimeError("network down")

    monkeypatch.setenv("NEBIUS_API_KEY", "nb-test")
    monkeypatch.setenv("NEBIUS_MODEL_ID", "test-model")
    monkeypatch.setattr(reading.httpx, "post", boom)

    result = read_answers(ANSWERS, brand="Acme Coffee")

    assert result.mode == "code_only"
    assert not result.used_nebius
    assert result.model is None and result.latency_ms is None
    assert result.error and "nebius failed" in result.error
    assert result[0]["brand_status"] == "named"  # code still decides
    assert result[1]["brand_status"] == "not_named"
    assert all(r["businesses"] == [] for r in result)
    assert all(r["brand_rank"] is None for r in result)


def test_claude_reader_used_when_nebius_not_configured(monkeypatch):
    calls = []
    fake_claude(monkeypatch, [
        {"answer_id": "a1", "businesses": ["Acme Coffee", "Blue Door Bakery"], "brand_status": "named"},
        {"answer_id": "a2", "businesses": ["Northside Roasters"], "brand_status": "not_named"},
    ], calls)
    # A broken Nebius endpoint proves Nebius is never touched in this mode.
    monkeypatch.setattr(reading.httpx, "post", lambda *a, **kw: pytest.fail("Nebius must not be called"))

    result = read_answers(ANSWERS, brand="Acme Coffee")

    assert result.mode == "claude"
    assert result.used_nebius is False  # no Nebius badge
    assert result.model == "claude-test-model"
    assert isinstance(result.latency_ms, int)
    assert result.error is None
    assert result[0]["businesses"] == ["Acme Coffee", "Blue Door Bakery"]
    assert result[0]["brand_rank"] == 1
    assert result[1]["brand_status"] == "not_named"

    create = next(c for c in calls if "model" in c)
    ctor = next(c["client_kwargs"] for c in calls if "client_kwargs" in c)
    assert ctor["base_url"] == "https://api.anthropic.com"
    assert ctor["api_key"] == "claude-test"
    assert create["model"] == "claude-test-model"
    assert "tools" not in create  # reader uses no tools
    assert "DATA" in create["system"]


def test_nebius_preferred_over_claude(monkeypatch):
    fake_nebius(monkeypatch, [{"answer_id": "a1", "businesses": [], "brand_status": "named"},
                              {"answer_id": "a2", "businesses": [], "brand_status": "not_named"}])
    monkeypatch.setattr(reading.anthropic, "Anthropic", lambda **kw: pytest.fail("Claude must not be called"))
    monkeypatch.setenv("CLAUDE_SCAN_API_KEY", "claude-test")

    result = read_answers(ANSWERS, brand="Acme Coffee")
    assert result.mode == "nebius" and result.used_nebius


def test_nebius_failure_does_not_fall_through_to_claude(monkeypatch):
    monkeypatch.setenv("NEBIUS_API_KEY", "nb-test")
    monkeypatch.setenv("NEBIUS_MODEL_ID", "test-model")
    monkeypatch.setattr(reading.httpx, "post", lambda *a, **kw: NS(status_code=503, text="down"))
    monkeypatch.setenv("CLAUDE_SCAN_API_KEY", "claude-test")
    monkeypatch.setattr(reading.anthropic, "Anthropic", lambda **kw: pytest.fail("Claude must not be called"))

    result = read_answers(ANSWERS, brand="Acme Coffee")
    assert result.mode == "code_only"
    assert not result.used_nebius
    assert result[0]["brand_status"] == "named"


def test_claude_failure_falls_back_to_code_only(monkeypatch):
    def boom(**kw):
        raise RuntimeError("claude down")

    monkeypatch.setenv("CLAUDE_SCAN_API_KEY", "claude-test")
    monkeypatch.setattr(reading.anthropic, "Anthropic", boom)

    result = read_answers(ANSWERS, brand="Acme Coffee")
    assert result.mode == "code_only"
    assert result[0]["brand_status"] == "named"
    assert result[0]["businesses"] == []
    assert "claude failed" in (result.error or "")


def test_no_reader_configured_is_code_only(monkeypatch):
    result = read_answers(ANSWERS, brand="Acme Coffee")
    assert result.mode == "code_only"
    assert not result.used_nebius
    assert result[0]["brand_status"] == "named"
    assert result[1]["brand_status"] == "not_named"


def test_reader_instructions_forbid_generic_phrases():
    instructions = reading.READER_INSTRUCTIONS.lower()
    assert "proper names" in instructions
    assert "never return generic phrases" in instructions
    assert "emergency dentist" in instructions


def test_generic_names_are_dropped_from_business_lists(monkeypatch):
    answers = [{
        "answer_id": "a1",
        "text": ("For an emergency dentist in Clapham try Emergency Dentist, Best Dentists in Clapham, "
                 "Local Dental Clinic, Smile Clinic, elleven Dental or Dr Jane Smith."),
    }]
    fake_nebius(monkeypatch, [{
        "answer_id": "a1",
        "businesses": ["Emergency Dentist", "Best Dentists in Clapham", "Local Dental Clinic",
                       "Smile Clinic", "elleven Dental", "Dr Jane Smith"],
        "brand_status": "not_named",
    }])
    result = read_answers(answers, brand="Bright Smile Dental", category="dentists", place="Clapham, London")
    assert result[0]["businesses"] == ["Smile Clinic", "elleven Dental", "Dr Jane Smith"]


def test_generic_names_kept_without_category():
    # Without a category the code cannot tell what a generic phrase is; the prompt covers that case.
    assert reading.is_generic_name("Smile Clinic", "dentists", "Clapham, London") is False
    assert reading.is_generic_name("Emergency Dentist", "dentists", "Clapham, London") is True
    assert reading.is_generic_name("dentists", "dentists", "Clapham, London") is True
    assert reading.is_generic_name("Best Dentists in Clapham, London", "dentists", "Clapham, London") is True
    assert reading.is_generic_name("Dental Clinic", "dentists", "Clapham, London") is True
    assert reading.is_generic_name("Covent Garden Dental Spa", "dentists", "Clapham, London") is False
    assert reading.is_generic_name("Dr Neesha Patel", "dentists", "Clapham, London") is False
    assert reading.is_generic_name("", "dentists", "Clapham, London") is True


def test_normalise():
    assert normalise("Acme Coffee Ltd.") == "acme coffee"
    assert normalise("ACME-COFFEE, Limited") == "acme coffee"
    assert normalise("Smith & Sons LLP") == "smith sons"
    assert normalise("Blue Door Bakery") == "blue door bakery"
