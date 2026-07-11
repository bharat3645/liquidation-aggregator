# Liquidation & Tender Aggregator — single-machine edition

An automated system that scrapes Indian government / bank / court **liquidation
and auction listings**, pulls structured data out of messy PDF scans, values each
item against reference prices, and **alerts you when something is selling well
below what it's worth** — all running on one computer.

This is a faithful, runnable collapse of the full distributed architecture
(Temporal + Kafka + Kubernetes + MinIO + Postgres/pgvector + Redis + a proxy
fleet) onto **a single machine with no always-on services to manage**. The
pipeline logic is identical; only the plumbing is local.

```
discover → crawl → OCR → LLM-extract → dedup → value → index → alert
```

---

## Quickstart (60 seconds, zero heavy setup)

```bash
cd liquidation-aggregator
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt          # light deps only

python manage.py seed-demo                # builds the DB + crawls bundled samples
python manage.py serve                    # open http://127.0.0.1:8077
```

`seed-demo` runs the **entire pipeline** on bundled sample notices (bank SARFAESI,
MSTC, a scanned-style PDF, a multi-lot vehicle notice) so the dashboard has real
data immediately — including a cross-source duplicate that gets caught and two
deal alerts that fire. It works **before** you install PaddleOCR or Ollama,
because every engine has a fallback (see below).

Run the tests any time:

```bash
python -m unittest discover -s tests
```

---

## The core idea: "runs now, sharpens later"

Every heavy backend is **optional and auto-detected**. The system picks the best
engine available and silently falls back, so it always runs:

| Stage | Preferred backend (you chose) | Fallback (always works) |
|---|---|---|
| OCR | **PaddleOCR** + OpenCV preprocessing + table extraction | PDF text-layer extraction (pdfplumber / pypdf) |
| Extraction | **Local Ollama** (schema-forced JSON, two-pass) | Deterministic rule/regex extractor |
| Embeddings | **BGE-m3** (sentence-transformers) | Feature-hashing embedder (numpy) |
| JS portals | Playwright (browser render) | static HTTP fetch |
| Vector search | in-process cosine over stored vectors | same (pgvector-equivalent at this scale) |

Set engines explicitly in `config.yaml` (`auto` | `paddleocr`/`ollama`/`bge-m3` |
fallback name) if you want to force one.

### Turning on the preferred backends (recommended for real scans)

```bash
pip install -r requirements-full.txt      # paddleocr, opencv, sentence-transformers, playwright…
python -m playwright install chromium      # only if you'll scrape JS/SPA portals

# Local LLM extraction via Ollama (https://ollama.com):
brew install ollama            # or download the app
ollama serve                   # start the daemon
ollama pull llama3.1           # or qwen2.5 / mistral — set it in config.yaml
```

Nothing above is required to run; it just improves accuracy on genuinely scanned,
multilingual, or JS-rendered sources. The moment Ollama is reachable and PaddleOCR
is importable, the pipeline uses them automatically.

---

## Resale arbitrage — the flip layer

The point of the tool is to buy cheap at auction and resell at a multiple. That
turns on four things on top of the raw listings:

- **Flip engine (`liqagg/flip/`)** — the real edge. It computes the *net* number, not gross margin: `landed_cost = reserve + buyer's premium + transport + refurbishment + storage + EMD financing`, and `net resale = market_value × recovery_rate − marketplace/brokerage fee`. From those it derives `net_profit`, `net_multiple`, and a letter **deal grade** (A+ = hits your target multiple). Every assumption is a per-category knob in `config.yaml → flip.cost_profiles`. Example from the demo: a server lot with an 87% *gross* margin is a genuine **A+ at 3.56× net**, while a gold lot with a 20% gross margin collapses to **1.17× net (grade D)** once recovery haircut and costs are in — exactly the trap the net view exists to catch.
- **Buyer intelligence (`liqagg/buyers/`)** — no fabricated contacts. Three honest layers: a curated **channel map** per category (ITAD firms, refurbishers, recyclers, exporters, bullion dealers…), **directory-search links** into public B2B directories (IndiaMART / JustDial / TradeIndia) scoped to the asset and city, and your own **buyer CRM** (add manually, or scrape public business listings from a directory results page). `match_buyers()` ties all three to each listing.
- **Watchlist / portfolio (`liqagg/portfolio.py`)** — track each deal through watching → bid → won → sold, with realized and unrealized P&L and ROI. Your actual sold prices become ground truth for correcting valuations.
- **Deal-sheet PDF (`liqagg/dealsheet.py`)** — a one-page brief per opportunity (net economics + full cost breakdown, deadlines, and where to resell) so you can act fast. Served at `/api/listings/{id}/dealsheet`.

Set your bar with `flip.target_net_multiple` (the demo uses **3.0** = only surface 3×-net deals as "hot"). Alerts fire when a listing is relevant, within its deadline window, and clears **either** the margin floor **or** the net-multiple target.

Dashboard tabs: **Opportunities** (ranked by net profit, grade badges), **Compare** (side-by-side matrix — tick "compare" on cards), **Buyers** (channels + CRM + scrape), **Watchlist** (portfolio P&L), plus Calendar, Review, and Health. (The bundled dashboard sends no auth token, so keep `server.require_auth: false` for local use, or add a token to its fetch calls.)

New endpoints: `/api/compare`, `/api/buyers` (+ add/delete/scrape), `/api/listings/{id}/buyers`, `/api/watchlist` (+ delete), `/api/portfolio`, `/api/listings/{id}/dealsheet`.

---

## Adding real sources (the whole point)

Every source is a **config object, not code** (`liqagg/adapters/configs/*.yaml`).
Onboarding a new portal is ~15–30 lines of YAML. Copy a template (files starting
with `_` are disabled templates) and set `enabled: true`:

- `_template_static_http.yaml` — static HTML / exposed JSON (CPPP, many states). Cheapest, most stable.
- `_template_pdf_directory.yaml` — municipal / court sites that just dump PDF notices. Walks links, OCRs everything, lets the LLM decide relevance.
- `_template_api_vendor.yaml` — reverse-engineered vendor JSON API (Tenderwizard / Nextenders / Antares). **Write it once, reuse across every state on that vendor** — the big leverage point.
- `_template_browser_render.yaml` — JS/SPA portals (MSTC etc.) via Playwright.

Then:

```bash
python manage.py run-once --source your_source_id     # test one source
python manage.py run-once                              # crawl all active sources
```

The **discovery engine** finds new sources for you from directory pages:

```bash
python manage.py discover     # crawls config.yaml discovery.seeds, diffs vs known
```

Newly found domains on a *known vendor platform* get a starter adapter
auto-generated (disabled until you review it).

> Live scraping of a specific portal always needs a little per-site selector/API
> tuning against its real DOM — that's inherent to the design, not a limitation of
> this build. The framework, fallbacks, and one working example per strategy are
> all here.

---

## City-focused operation (Delhi NCR first)

Scope any run to a city or region — **deeper, not wider**:

```bash
python manage.py run-once --region delhi     # Delhi + NCR (Noida, Gurugram/Gurgaon, Ghaziabad, Faridabad…)
python manage.py run-once --city Noida       # strictly one city (NCR sources still crawl)
python manage.py top-deals --region delhi --pdf   # ranked best deals + who to call
python manage.py worker --region delhi       # continuous, scoped
```

What scoping changes:

- **Sources**: adapters carry an optional `region:` tag. Scoped runs crawl that region's sources *plus* untagged national ones; unscoped runs crawl only national sources, so region packs never pollute a normal sweep. The Delhi pack ships four enabled sources — three **live** portals tuned against the real sites on 2026-07-11 (`delhi_eauction_nic`: NIC eAuction's captcha-free "closing today" view; `delhi_mstc_region`: MSTC's un-gated NRO office JSON feed; `delhi_ibapi_sarfaesi`: IBAPI's public Delhi property-search WebMethod) plus `delhi_gov_disposal` (captured notices). Each live adapter is pinned by an offline test replaying a verbatim capture from `live_samples/captured/`. Captcha-gated views (MSTC's search UI, eAuction's richer tabs) are never crawled. Full portal status + endpoint notes: **`docs/PORTAL_TUNING.md`**.
- **Depth**: paginated fetch strategies crawl `region_mode.pages_multiplier`× more pages (or an explicit `fetch.pages_scoped`); extraction keeps up to `region_mode.items_cap` item rows per notice (24 vs 12).
- **Focus**: listings that don't match the region (by city, state, or free-text location) are stored but **shelved** with an `out_of_region` flag — no review-queue entry, no alert.
- **Output**: `top-deals` ranks by flip economics (grade → net multiple → net profit) and prints/PDFs each deal **with the notice's contact person**. The dashboard gets a Region filter (Opportunities tab), and `GET /api/topdeals?region=delhi` serves the same ranking as JSON.

Regions are plain config (`config.yaml → regions`); add your own city set in three lines. `--city X` for an unconfigured city builds an ad-hoc region on the fly.

**Contact extraction**: every notice is parsed for resource/nodal persons — name, designation, phone(s) (mobile + landline), email, and office address (nothing fabricated; missing fields stay empty). They appear on deal sheets, the top-deals report, alerts, the dashboard detail drawer, and `listings.contacts` in the API/DB.

---

## CLI

```
python manage.py init          # create DB, register sources, seed reference prices
python manage.py seed-demo     # init + crawl the bundled sample sources
python manage.py run-once      # one crawl+process sweep  [--source ID] [--region R | --city C] [--reprocess]
python manage.py worker        # run the crawl loop forever  [--region R | --city C]
python manage.py top-deals     # ranked best deals  [--region R | --city C] [--limit N] [--pdf [--out F]]
python manage.py serve         # dashboard + API   [--host H] [--port P]
python manage.py discover      # crawl discovery seeds for new sources
python manage.py health        # per-source health snapshot
python manage.py sources       # list configured sources (⌂ marks region-tagged)
python manage.py stats         # counts
python manage.py reset --yes   # delete the database
```

### Run it continuously

`python manage.py worker` loops forever. To run on a schedule instead, use cron or
macOS `launchd`, e.g. every 30 min:

```cron
*/30 * * * * cd /path/to/liquidation-aggregator && ./.venv/bin/python manage.py run-once
```

---

## Dashboard

`python manage.py serve` → http://127.0.0.1:8077. A single self-contained page
(no build step, no CDN — fully offline) with:

- **Live feed** — filter by region / category / state / status / min-margin / min-relevance, sorted by a blended score (relevance + margin + extraction confidence, so a huge margin on a shaky extraction doesn't top the list).
- **Detail drawer** — every extracted field, confidence/relevance bars, flags, the notice's contact persons (tap-to-call/mail), the OCR excerpt, and a link that opens the original source document inline; approve/reject from here.
- **Review queue** — the 0.5–0.85 confidence extractions, with quick edit + approve/reject.
- **Calendar** — all EMD / auction deadlines on a timeline (urgent ones flagged).
- **Source health** — per-source last-success, 24h count vs rolling baseline, status.
- **Duplicates** — probable-duplicate pairs for human confirm (never auto-merged).
- **Semantic search** — natural-language query over the hybrid index.
- **Crawl now** — trigger a sweep in the background.

To gate it behind a token (if the machine is ever reachable), set
`server.require_auth: true` and a `server.auth_token` in `config.yaml`.

---

## Configuration

Everything lives in `config.yaml` (defaults in `liqagg/config.py`; a few secrets
overridable via env vars — see `.env.example`). Highlights:

- `engines.*` — pick OCR / LLM / embedding backends (`auto` recommended).
- `extraction.auto_approve_threshold` / `review_low` — confidence routing (Section 7.3).
- `extraction.interests` — what "relevant" means for you (drives alerting).
- `alerting.rules` — `relevance_min` AND `margin_min` AND `deadline_within_days`; `channels` = console / discord / telegram / email.
- `crawl` — rate limits, user agents, proxies, robots.
- `discovery.seeds` / `vendor_signatures` — where to look for new sources.
- `health` — baseline window + degradation ratio.

---

## How it maps to the reference architecture

| Reference (distributed) | Here (single machine) |
|---|---|
| Temporal durable workflows | in-process staged pipeline + a durable `jobs` table with retry/backoff (`orchestrator/`) |
| Kafka topics / consumer groups | direct function calls; the `jobs` table is the retry queue |
| Postgres + pgvector | **SQLite** + `embedding` BLOB, cosine in numpy (swap-in Postgres left as a repository-layer change) |
| MinIO object store | local `data/documents/` folder |
| Redis (sessions, dedup set, rate buckets) | in-process token-bucket limiter + `processed_keys` table |
| Kubernetes / k3s worker fleet | one `worker` process (threaded) |
| FastAPI + gRPC services | stdlib `http.server` REST API (FastAPI port is trivial) |
| React + Vite + Tremor dashboard | one dependency-free HTML/JS file |
| Prometheus / Grafana / Loki | structured JSON logs + the in-app Source Health view |

Section-by-section source map:

| Doc § | Where |
|---|---|
| 2 Source taxonomy / 3.1 Adapters | `adapters/base.py`, `adapters/configs/*.yaml` |
| 3.2 Fetch strategies / 3.3 anti-bot / 3.4 CAPTCHA / 3.5 rate limit | `crawl/fetcher.py`, `crawl/antibot.py`, `crawl/captcha.py`, `crawl/rate_limit.py` |
| 4 Orchestration | `orchestrator/pipeline.py`, `orchestrator/worker.py` |
| 5 Discovery | `discovery/discovery.py` |
| 6 OCR | `ocr/engine.py`, `preprocess.py`, `tables.py`, `textlayer.py` |
| 7 LLM extraction (schema, two-pass, confidence, relevance, multi-lot) | `extract/llm.py`, `rules.py`, `pipeline.py`, `relevance.py` |
| 8 Dedup & entity resolution | `dedup/dedup.py` |
| 9 Semantic index & hybrid search | `index/embeddings.py`, `index/search.py` |
| 10 Valuation / arbitrage | `valuation/valuation.py`, `reference_prices.py` |
| 11 Alerting | `alerting/alerts.py` |
| 12 API / 13 Dashboard | `server/app.py`, `dashboard/index.html` |
| 14 Health & observability | `health/health.py`, `logging_setup.py` |
| 17 Data model | `db.py`, `models.py`, `repositories.py` |

---

## Project layout

```
liquidation-aggregator/
  manage.py               # CLI entrypoint
  config.yaml             # all settings
  requirements.txt        # light core deps
  requirements-full.txt   # optional heavy backends (paddleocr, ollama, bge-m3, playwright)
  liqagg/
    config.py logging_setup.py util.py models.py db.py repositories.py
    regions.py reports.py portfolio.py dealsheet.py
    adapters/  crawl/  ocr/  extract/  dedup/  index/  valuation/
    alerting/  discovery/  orchestrator/  health/  server/  flip/  buyers/
  dashboard/index.html    # single-file UI
  samples/                # demo notices (bank/, mstc/, buyers/)
  live_samples/           # captured real notices (+ delhi/ region fixtures)
  scripts/make_sample_pdf.py
  tests/test_pipeline.py
  data/                   # created at runtime: liqagg.db + documents/
```

---

## Legal & compliance (summary — see architecture §15)

Scraping **public** government tender/auction listings to inform your own bids is
generally defensible — it's data published for public access, and you're doing
what a manual bidder does, faster. But two areas are genuinely grey and are left
**off by default** here:

- **CAPTCHA circumvention** — a CAPTCHA is an explicit "don't automate" signal. The solver ships as an empty seam that returns "can't solve" (it skips such pages) rather than defeating anything. Prefer sources with open data/APIs.
- **Terms of Service / auth walls** — some portals restrict automated access even to public data, and you shouldn't scrape past a login you're not authorized to use. Review ToS for your highest-volume sources; register legitimately where required.

Rate-limit heavily, don't disguise traffic more than necessary, and keep this for
your own decision-making (not wholesale republishing). Nothing here is legal advice.

---

## Deliberate deviations from the reference doc

Made to satisfy "run independently on this system only" (you authorized sensible
improvisation):

1. **SQLite instead of Postgres+pgvector** — no server process; vectors stored as BLOBs, cosine done in numpy (fine at personal scale). The repository layer isolates SQL so Postgres is a drop-in later.
2. **stdlib `http.server` instead of FastAPI/gRPC** — one fewer dependency; the route surface is small and a FastAPI port is straightforward.
3. **Threaded in-process orchestrator + `jobs` table instead of Temporal+Kafka** — same durability/retry semantics, no cluster.
4. **Dependency-free vanilla-JS dashboard instead of React+Vite+Tremor** — single offline file, no build toolchain.
5. **argparse CLI instead of Typer.**

None change the pipeline's behavior; they remove operational weight.

---

## Limitations & sensible next steps

- **Reference prices are a seed catalog** — accurate valuation needs live feeds (IT-asset-disposition marketplaces, metal spot prices). Add them in `valuation/reference_prices.py` or via the `reference_prices` table; the manual-override in the dashboard becomes your training signal.
- **Real portals need per-site adapter tuning** — the templates and one working example per strategy are here; point them at real URLs and adjust selectors/field maps.
- **Rule-based extraction is conservative** (caps confidence ~0.8, so items land in review). Turn on Ollama for auto-approval-grade extraction.
- To scale up later: flip storage to Postgres+pgvector (repository layer), add residential proxies in `config.yaml`, and containerize per the reference §16.
```
