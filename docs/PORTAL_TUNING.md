# Delhi portal tuning — all three live portals are enabled

State as of the live browser inspection on **2026-07-11** (previous pass:
2026-07-07). All three portals below are now **tuned against the live sites
and enabled**; each adapter has an offline pinning test that replays a
verbatim captured response from `live_samples/captured/`.

| Portal | Adapter | Status |
|---|---|---|
| NIC eAuction India (eauction.gov.in) | `delhi_eauction_nic` | **ENABLED — live.** Captcha-free "Auctions By Closing Date" view. Re-verified 2026-07-11; structure unchanged since 2026-07-07. |
| MSTC (mstcindia.co.in) | `delhi_mstc_region` | **ENABLED — live.** NRO office feed via the un-gated `getScrollMsg` JSON endpoint (see below). |
| IBAPI (ibapi.in) | `delhi_ibapi_sarfaesi` | **ENABLED — live.** Public property-search WebMethod, State = DL (see below). |

Captures used by the pinning tests (all saved verbatim from the live sites on
2026-07-11):

- `live_samples/captured/eauction_bydate_live_20260711.html` — the ByDate
  table as served that day (two Maharashtra timber auctions closing; the
  region filter shelves them, which the test asserts).
- `live_samples/captured/eauction_bydate_page.html` — the 2026-07-07 curated
  three-row capture (kept: pins jsessionid-stripping and the empty-day path).
- `live_samples/captured/mstc_nro_getscrollmsg_20260711.json` — 9 verbatim
  rows of the 178 NRO returned (6 distinct Delhi sellers + Kotdwara/ITDC/
  Noida rows to exercise region shelving).
- `live_samples/captured/ibapi_button_search_delhi_20260711.json` — 4 verbatim
  rows of the 220 the DL query returned (rich + sparse rows).

## NIC eAuction — unchanged, still live

- `?page=FrontEndEauctionByDate&service=page` renders server-side on GET,
  no captcha. Default tab = auctions closing **today**. The adapter crawls it
  every sweep; run `worker --region delhi` daily and you catch every lot as
  it crosses its closing day.
- **Captcha-gated (deliberately not crawled):** Active Auctions, Auctions By
  Organisation (org list includes *GNCTD OF DELHI*), Results of Auction. The
  7/14-day tabs are session-bound form POSTs.
- Manual 7-day window: open the ByDate page in a browser, click "Closing
  within 7 days", save (Ctrl+S, "HTML only") into `live_samples/delhi/` — the
  local source ingests it on the next scoped run.
- robots.txt: empty. Rate-limited to 6 req/min, one page per sweep.

## MSTC — live via the getScrollMsg office feed

The 2026-07-07 note said "needs a 3-minute DevTools capture"; that capture
was done in a live browser session on 2026-07-11:

- The "Current & Forthcoming e-Auctions" page is a **Vue + axios** app (not
  AngularJS as previously guessed). Its only data feed is
  `GET https://www.mstcindia.co.in/mstcwebservice/Service.svc/getScrollMsg/<OFFICE>`
  — WCF REST, plain GET, **no captcha, no session**. Despite the name it
  returns the office's full forthcoming-auction list under
  `[0].auction`: `{id, text, opening, Closing, GeneralLots, HazardousWaste,
  RVSFLots, OFF_NAME, region}`.
- NRO (MSTC Delhi office) returned **178 forthcoming auctions** on
  2026-07-11, 35 with "Delhi" in the lot text; sellers include Delhi Police,
  GNCTD Excise, Custodian of Enemy Property, Bank of India, Ministry of
  Mines. Non-NCR rows (NRO covers the whole northern region) are shelved by
  the region filter.
- The feed carries **no reserve/EMD/catalogue link** — the catalogue sits
  behind the captcha-gated Event/Auction Search (`search.jsp`), which is
  **not crawled** (policy). Rows flag `ambiguous_price` honestly; the `text`
  field is a labelled template so the extractor reads the bid-closing date.
- Other offices: change `NRO` in the endpoint (HO, WRO, SRO, ERO… — 20
  offices observed). One adapter per office/region tag.

## IBAPI — live via the public search WebMethod

Also captured live on 2026-07-11:

- ibapi.in is **ASP.NET WebForms** (not an SPA shell as previously guessed —
  the homepage POSTs `form_search` to `/sale_info_home.aspx`). The search
  page is public: no captcha, no login. The UI gates the Search button behind
  an "I have read Terms & Conditions" checkbox; review the portal's terms if
  you plan higher-volume crawling.
- The search fires
  `POST https://ibapi.in/Sale_Info_Home.aspx/Button_search_Click` with body
  `{"key_val": [["State", "'DL'"]]}` (key/value pairs, values wrapped in
  literal single quotes — exactly what the portal's own JS sends). Response
  is the standard double-encoded `{"d": "<json>"}` (`items_path: d`).
- `["State", "'DL'"]` alone returned **220 Delhi properties** (2026-07-11).
  Row fields: Bank Name, Property ID (an `<a>` tag — the field_map strips it
  with `{Property ID|striptags}`), Branch, Property, Reserve Price (Rs),
  EMD (Rs), EMD/Auction date-time columns, State, District, City, ROWID.
- In this all-listings view the **date columns are null** for every row;
  reserve is set on ~75/220, EMD on ~214/220. Dates live in the "Notified"
  (bidding-month) view, which requires a `period` (YYYYMM) value — a
  moving-month parameter that doesn't fit a static config (and its result
  table froze a browser tab when rendered). Sparse rows are honestly
  flagged/shelved downstream.
- Detail enrichment (future): the `bind_modal_detail` WebMethod takes a
  `prop_id` and returns dates + notice PDF links. Other NCR cities: the
  portal also filters by District/City keys in the same key_val payload.

## Fetcher capabilities added for these portals (2026-07-11)

All in `liqagg/crawl/fetcher.py`, unit-tested in `tests/test_pipeline.py`:

- `_dig` accepts numeric path segments to index lists — `items_path:
  "0.auction"` (MSTC wraps its rows array in a one-element list).
- `field_map` values may be **templates**: `"{text} | Closing date:
  {Closing}"` combines several JSON fields into one labelled text field the
  rule-based extractor can read. Plain dotted paths behave as before.
- Template placeholders take a filter: `{Property ID|striptags}` strips
  embedded HTML (IBAPI wraps ids in `<a>` tags).
- City/state matching in the rule extractor is now case-insensitive
  (portals shout: "DELHI", "CHANDINI CHOWK") and returns canonical casing.

## Ground rules baked into all of this

- No captcha is ever solved or bypassed; captcha-gated views are simply not
  crawled (see README §Legal).
- No logins: everything above uses public, unauthenticated pages/endpoints.
- Keep the per-source `rate_limit_rpm` low (6) — these are shared public
  services.
