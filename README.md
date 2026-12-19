# Did AI Name Me

**Did AI Name Me** asks AI search engines the questions a customer would ask ("What are the best dentists in Clapham, London?") and checks whether the answers name your business. It does not ask the AI to list names and does not put your brand in the question, so the answers show what a real customer would see. A quick scan asks the first three counted questions from the design doc, twice per question when only one engine is available, so it collects six answers. A deeper scan asks five unbranded questions three times each (15 answers) and costs about 2.5× the API credit of a quick one. Each answer is read by a model (Nebius if configured, else Claude, else code only) that extracts the businesses it recommends. Code then checks every extracted name against the answer text, drops names that are not there and drops generic phrases like "emergency dentist". It then decides whether your brand was named, at what rank, which competitors were named instead, and which sources were cited. The result is a single static lab-report page plus the raw run as JSON. Each run is also saved to a local history so the report can compare it with earlier scans of the same business, and fixable findings come with a paste-ready "Copy and adapt" block.

## How to run

Requires [uv](https://docs.astral.sh/uv/) and Python 3.12+.

```bash
uv sync
cp .env.example .env     # then fill in the keys you have; .env is git-ignored
uv run python -m geo.scan --brand "Bright Smile Dental" --category "dentists" --city "Clapham, London"
```

Options:

- `--brand` — your business name (required).
- `--category` — the plural noun a customer would type, e.g. `dentists`, `nail salons` (required).
- `--city` — a city or an area, e.g. `London` or `Clapham, London` (required).
- `--country` — two-letter country code, default `GB`.
- `--website` — your website or domain, e.g. `https://brightsmile.example` (optional; used to match your brand).
- `--depth quick|deep` — `quick` (default): 3 questions, 6 answers, about 15 seconds. `deep`: 5 questions × 3 runs, 15 answers, about 40 seconds and about 2.5× the API cost of a quick scan.

The scan prints a summary and writes two files:

- `reports/<brand>-<city>.html` — the report page (open it in any browser).
- `reports/<brand>-<city>.json` — the raw run: questions, answers, citations, reader output and counts.
- `reports/history/<slug>/<UTC timestamp>.json` — every real run is also saved here (git-ignored, like all real reports), so later scans can compare with earlier ones.

Real scans name real businesses, so `reports/*` is git-ignored except the fictional example. You can also try one engine directly:

```bash
uv run python scripts/try_engine.py --engine claude
uv run python scripts/try_engine.py --engine perplexity
uv run python scripts/try_engine.py --engine openai
```

Run the tests with:

```bash
uv run pytest
```

### Local web page

```bash
uv run python -m geo.web            # http://127.0.0.1:8000
uv run python -m geo.web --port 8080
```

A small local page (standard library only) with a form for business name, what you do, city or area, an optional website and a scan depth: "Quick: 6 answers, about 15 seconds" (default) or "Deeper: 15 answers, about 40 seconds, costs more API credit". Submitting it runs the same scan and shows the report page directly; `/example` serves the fictional example report. It listens on 127.0.0.1 only, runs one scan at a time and allows at most 10 scans per server start to protect the API budget; a deep scan counts as 2 against that limit.

### Keys and settings (`.env`)

| Variable | Used for | Notes |
|---|---|---|
| `CLAUDE_SCAN_API_KEY` | Claude engine, and the Claude reader | Separate from `ANTHROPIC_API_KEY`, which Claude Code uses. The client pins `https://api.anthropic.com`. |
| `CLAUDE_SCAN_MODEL` | Claude engine / reader model | Default `claude-haiku-5-5`. |
| `PERPLEXITY_API_KEY` | Perplexity engine | Empty key = engine skipped and named as skipped in the report. |
| `PERPLEXITY_SCAN_MODEL` | Perplexity model | Default `sonar`. |
| `OPENAI_API_KEY` | OpenAI engine | Empty key = engine skipped. |
| `OPENAI_SCAN_MODEL` | OpenAI model | Default `gpt-5.6-luna`. |
| `NEBIUS_API_KEY`, `NEBIUS_MODEL_ID` | Nebius reader | If both are set, Nebius reads the answers and the report shows the Nebius model / latency / tok/s badge. |
| `NEBIUS_BASE_URL` | Nebius endpoint | OpenAI-compatible base URL. |

- **Engines:** every engine with a key is asked, in parallel (at most 6 calls in flight at a time), under one hard time limit: 15 s for a quick scan, 75 s for a deep one. With only one engine available, each question is asked twice (three times for deep) so the scan still has the planned number of answers. Engines without a key are skipped and the report says so.
- **Readers:** the model that extracts business names runs in this order: Nebius if configured, else Claude if `CLAUDE_SCAN_API_KEY` is set, else code-only. The Nebius badge appears only when Nebius really did the reading.

## Example output

`reports/example.html` and `reports/example.json` are generated by `uv run python scripts/make_example.py` from a **fake run** with fictional data (brand "Bright Smile Dental", competitors "Clinic A/B/C") and are labelled "Example with fictional data" on the page. The terminal summary looks like this:

```text
Brand:   Bright Smile Dental (dentists, Clapham, London, GB)
Depth:   quick (3 questions)
Engines: openai, perplexity — 6 calls, 1 run(s) per question
Skipped: claude (no key)
Reader:  Claude claude-haiku-5-5 (1200 ms)

Named in 2 of 5 answers
Uncertain: 1 (not counted)   Timed out: 1   Errors: 0
Different results across engines: 2 of 2 questions
Best rank: #1
Fix first: [robots_blocked] Your robots.txt blocks OAI-SearchBot from crawling the site. Allowing OAI-SearchBot (and keeping OAI-SearchBot, PerplexityBot and Claude-SearchBot allowed) may help AI search engines read your pages. GPTBot rules do not matter here.
Also worth checking: [cited_elsewhere] AI answers that did not name you often cited these directory or review sites: directory.example (3 of 3 answers that did not name you); reviews.example (3 of 3 answers that did not name you). Checking or updating your listing there may help.
Also worth checking: [no_structured_data] No LocalBusiness, Organization or Product structured data (JSON-LD) was found on your homepage. Adding JSON-LD that describes your business may help search engines and AI systems understand it.
By engine:
  openai     asked 3, answered 3, named 2, uncertain 0, not named 1, best rank #1, timed out 0, errors 0
  perplexity asked 3, answered 2, named 0, uncertain 1, not named 1, best rank none, timed out 1, errors 0
Named instead of you:
   1. Clinic A — 3 of 5 answers
   2. Clinic B — 3 of 5 answers
   3. Clinic C — 2 of 5 answers

Total wall time: 0.0 s
Report: reports/example.html
Raw run: reports/example.json
```

The report page has the headline "Named in X of N answers" (or "Not named in these N answers" when nobody named you), a rough range (95% Wilson interval) once there are at least 6 counted answers, a line on how many questions got different results across the two runs, a "Fix first" section, a matrix of questions (rows) by engines (columns) where each cell says Named #k / Not named / Uncertain / No answer and opens to the full answer with clickable citations, "Named instead of you", "Websites AI cited" (each domain marked "your site", "a named business's site" or "directory / other"), a "Previous scans" section when there are earlier runs, the Nebius badge only when Nebius did the reading, and a method note naming the engines actually used, the depth chosen and how many answers were collected.

### "Fix first" checks

If you give a website, the scan also fetches your homepage and `/robots.txt` in parallel with the AI calls (with SSRF guards, a 4 s timeout and a 1 MB cap) and lists what to fix first, with the evidence for each finding. Findings are ordered, the first one is "Fix first" and the rest go under "Also worth checking":

1. `robots_blocked` — `robots.txt` blocks `/` for OAI-SearchBot, PerplexityBot or Claude-SearchBot (also via `User-agent: *` when a bot has no group of its own). A GPTBot-only block is not flagged: it is mainly a training crawler.
2. `thin_html` — the homepage has under about 100 words of visible text (scripts and styles stripped), which often means the content is rendered by JavaScript.
3. `no_what_where` — the homepage text mentions neither your category (singular or plural) nor the city/area.
4. `cited_elsewhere` — directory or review sites cited in answers that did not name you, top 3, with the URLs as evidence. A business's own website (yours, or a named competitor's) is never suggested here. This one comes from the scan itself and is also used when no website is given or it cannot be fetched (the report then says "We did not check your website").
5. `no_structured_data` — no JSON-LD with `LocalBusiness` (or a subtype such as `Dentist`), `Organization` or `Product`.

Each finding says what "may help"; nothing promises a ranking change.

### Paste-ready fixes

Fixable findings come with a "Copy and adapt" block (a `<pre>` plus a small Copy button; the button uses `navigator.clipboard` from an inline script, and the page still works with scripts off):

- `no_structured_data` — a JSON-LD `LocalBusiness` snippet inside `<script type="application/ld+json">`, filled with your brand name, website URL and the area you typed. Anything we do not know is a clearly marked placeholder (`REPLACE: street address`, `REPLACE: phone`); no address, phone, rating or opening hours is ever invented. The snippet is built with `json.dumps` and HTML-escaped for display.
- `robots_blocked` — the exact blocking lines we found, and the lines to use instead so OAI-SearchBot, PerplexityBot and Claude-SearchBot are allowed. The note says this only covers the search crawlers we check and that the site owner decides.
- `thin_html` and `no_what_where` — one short example sentence built from your inputs ("<brand> is a <category> in <city>."), marked as an example to adapt.

Each block repeats the same note as elsewhere: these may help; we make no promise.

### Previous scans

Every real run is saved to `reports/history/<slug>/<UTC timestamp>.json` (git-ignored, like all real reports). When a report is rendered, earlier runs for the same brand + category + city are loaded and a "Previous scans" section appears after the result card: one sentence comparing this run with the most recent earlier one, then a small table (date, depth, "named X of N", best position) of at most the last 5. The sentence compares the 95% Wilson intervals of both runs: if they overlap it says "No clear change: … With samples this small, a difference like this can be chance."; only if they do not overlap does it say "Named more often" or "Named less often". It never says the fix worked. With no earlier run, the section is not shown. The fictional example includes one made-up earlier run; building the example never reads real history.

## Limitations

- **Small sample.** A quick scan is 6 answers (3 questions × 2 engines, or × 2 runs with one engine). A deep scan is 15 answers (5 questions × 3 runs) and costs about 2.5× the API credit of a quick one; 15 answers is still a small sample. It is a signal, not a ranking. Answers change between runs, so read it as a snapshot.
- **API results may differ from the apps.** We ask through the APIs with web search on. What you see in the Claude, OpenAI or Perplexity apps can differ (different models, memory, personalisation, search settings). The OpenAI engine uses the API's web search tool, shown as "OpenAI web search (API)", not the ChatGPT app.
- **No Gemini.** Gemini is not included because the Gemini API's additional terms do not allow caching and analysing results that include Google Search.
- **Reading is model-assisted, checking is by code.** The reader model can miss a business or return a generic phrase. Code drops names that do not appear in the answer text and drops generic phrases, but it cannot catch every mistake. If no reader model is available, the scan falls back to code-only matching: it still says whether you were named, but does not list competitors.
- **Name matching is approximate.** Brand matching ignores case, punctuation and legal suffixes (Ltd, Limited, LLP and similar) and also checks aliases and your domain. Common names or businesses in other cities are marked "uncertain" and are not counted.
- **Location is approximate.** Engines receive the city and country as a location hint; results are not tied to a precise address.

## How this was built

Project folder and step prompts set up 16 Dec 2026; all code written and committed on 18 Dec 2026. The core modules were written with Claude Code connected to Fireworks Nexus (Nexus Auto, open-weight models), one prompt per step, each followed by a run and a commit tagged `[built via Nexus]`:

| Commit | What it added |
|---|---|
| `97c9801` | feat: engine adapters for Perplexity and OpenAI |
| `37b1d4c` | feat: Claude engine with web search |
| `ecd647c` | feat: answer reading with code checks |
| `96a4718` | feat: quick scan and evidence report page |
| `ecdbd92` | fix: plural questions, merged names, no generic names, dedup sources, ignore real reports |
| `e98313e` | docs: README with run steps, limits and disclosure |
| `58f5c88` | docs: correct build dates, tools and events in README |
| `618a3a9` | feat: fix-first site checks with SSRF guards, rough range |
| `2b18099` | feat: local web page, directory and area-name fixes, README update |
| `a1bf2cf` | fix: fix-first only suggests directories, labels cited sites |
| `e15592e` | style: new look for the report and form pages (not tagged `[built via Nexus]`) |
| this commit | feat: deeper scan, history comparison, paste-ready fixes |

The same codebase is entered in the **Fireworks Ultra-fast Buildathon**.

## Disclosure

- Idea and research drafted 13 Dec 2026.
- Project folder, `.env.example`, `.gitignore` and the step prompts in `NEXUS-PROMPTS.md` set up 16 Dec 2026.
- All code written and committed 18 Dec 2026; deeper scan, history comparison and paste-ready fixes added and committed 19 Dec 2026.
- AI tools used: Claude Code (via Fireworks Nexus, Nexus Auto) to write the code, and Claude Code in the Claude desktop app to write the step prompts, review each step, run live checks, correct this README and restyle the report and form pages (CSS and small markup changes, 19 Dec; that commit is not tagged `[built via Nexus]`).
- Models in the product: Claude API (with web search on), plus Perplexity, OpenAI and Nebius when their keys are set.
