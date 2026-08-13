"""Unit + integration tests. Run:  python -m unittest discover -s tests

No third-party test deps — uses stdlib unittest so it runs anywhere.
"""
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

os.environ.setdefault("LIQAGG_CONFIG", "/nonexistent")  # use built-in defaults

from liqagg.db import Database, set_db
from liqagg.repositories import Repo
from liqagg.models import Listing, Source, new_listing_id
from liqagg.util import parse_amount_inr, parse_date, days_until
from liqagg.extract.rules import extract_rule_based
from liqagg.extract.pipeline import extract_listings, coerce_record, route_for_confidence
from liqagg.valuation.reference_prices import seed_reference_prices
from liqagg.valuation.valuation import value_listing
from liqagg.dedup.dedup import hash_dedup, resolve_seller
from liqagg.discovery.discovery import discover_from_links, classify_link
from liqagg.index.search import hybrid_search
from liqagg.index.embeddings import embed_listing


class TestParsing(unittest.TestCase):
    def test_amount(self):
        self.assertEqual(parse_amount_inr("Rs. 2,50,000"), 250000)
        self.assertEqual(parse_amount_inr("68 lakh"), 6800000)
        self.assertEqual(parse_amount_inr("1.5 crore"), 15000000)
        # Grouped figure followed later by words must NOT be multiplied.
        self.assertEqual(parse_amount_inr("Rs. 68,00,000 (Rupees Sixty Eight Lakh only)"), 6800000)
        self.assertIsNone(parse_amount_inr("no price here"))

    def test_date(self):
        self.assertEqual(parse_date("09-07-2026"), "2026-07-09T00:00:00")
        # Idempotent on ISO (dayfirst must not flip it).
        self.assertEqual(parse_date("2026-07-09T00:00:00"), "2026-07-09T00:00:00")

    def test_days_until(self):
        self.assertIsNone(days_until(None))


class TestExtraction(unittest.TestCase):
    def test_rule_fields(self):
        text = ("STATE BANK OF INDIA SARFAESI e-Auction. 40 Nos. Dell PowerEdge R740 servers, "
                "used working. Reserve Price Rs. 2,50,000. EMD Rs. 25,000. "
                "Date of e-Auction: 20-07-2026. Location: Pune, Maharashtra.")
        recs = extract_rule_based(text, {"title": "SBI IT auction"})
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual(r["asset_category"], "it_hardware")
        self.assertEqual(r["reserve_price_inr"], 250000)
        self.assertEqual(r["location"]["state"], "Maharashtra")
        # And the coerced pipeline record flattens location to a top-level state.
        coerced = coerce_record(r)
        self.assertEqual(coerced["state"], "Maharashtra")

    def test_multilot(self):
        text = ("Seized vehicles auction, Nagpur.\n"
                "Lot No. 1: Used truck. Reserve Price Rs. 6,50,000.\n"
                "Lot No. 2: Used car sedan. Reserve Price Rs. 3,20,000.\n"
                "Lot No. 3: Motorcycle. Reserve Price Rs. 85,000.")
        recs = extract_rule_based(text, {"title": "vehicles"})
        self.assertEqual(len(recs), 3)
        reserves = sorted(r["reserve_price_inr"] for r in recs)
        self.assertEqual(reserves, [85000, 320000, 650000])
        for r in recs:
            self.assertEqual(r["asset_category"], "vehicle")

    def test_no_gpu_in_nagpur(self):
        recs = extract_rule_based("Auction at Nagpur, Maharashtra. Motorcycle lot.", {})
        self.assertNotEqual(recs[0]["asset_category"], "it_hardware")

    def test_route(self):
        self.assertEqual(route_for_confidence(0.9), "approved")
        self.assertEqual(route_for_confidence(0.6), "needs_review")
        self.assertEqual(route_for_confidence(0.2), "shelved")


class TestDBFlows(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        db = Database(self.tmp.name)
        db.init_schema()
        set_db(db)
        self.repo = Repo(db)
        seed_reference_prices(self.repo)
        self.repo.upsert_source(Source(id="s1", name="S1", tier="bank_sarfaesi"))

    def _listing(self, **kw):
        base = dict(id=new_listing_id("s1", kw.get("external_id", "e1")), source_id="s1",
                    title="40 Nos Dell PowerEdge R740 servers",
                    asset_category="it_hardware", specific_items=["40 Nos Dell PowerEdge R740 servers"],
                    reserve_price_inr=250000, seller_entity="State Bank of India",
                    auction_date="2026-07-20", city="Pune", relevance_score=0.7, extraction_confidence=0.9)
        base.update(kw)
        return Listing(**base)

    def test_valuation(self):
        l = self._listing()
        mv, margin = value_listing(l, self.repo.all_reference_prices())
        self.assertIsNotNone(mv)
        self.assertGreater(mv, 250000)          # 40 servers worth well over reserve
        self.assertGreater(margin, 0.5)

    def test_seller_resolution(self):
        sid1 = resolve_seller(self.repo, "State Bank of India")
        sid2 = resolve_seller(self.repo, "STATE BANK OF INDIA, Pune Branch")
        self.assertEqual(sid1, sid2)            # fuzzy-resolved to same canonical seller

    def test_hash_dedup_mirror(self):
        a = self._listing(external_id="e1")
        a.content_hash = a.compute_hash()
        self.repo.upsert_listing(a)
        b = self._listing(external_id="e2", title="MSTC mirror of the same SBI auction",
                          specific_items=["Dell servers R740"])
        b.content_hash = b.compute_hash()        # same seller+date+reserve+cat+city
        mirror = hash_dedup(self.repo, b)
        self.assertEqual(mirror, a.id)

    def test_search_and_embed(self):
        l = self._listing()
        l.content_hash = l.compute_hash()
        self.repo.upsert_listing(l)
        self.repo.set_embedding(l.id, embed_listing(l))
        results = hybrid_search(self.repo, "dell servers pune", limit=5)
        self.assertTrue(any(r["listing"].id == l.id for r in results))

    def test_discovery_offline(self):
        # Isolate auto-generated adapter configs to a temp dir (don't touch the package).
        import liqagg.adapters.registry as reg
        self.addCleanup(setattr, reg, "CONFIG_DIR", reg.CONFIG_DIR)  # restore for other tests
        reg.CONFIG_DIR = __import__("pathlib").Path(tempfile.mkdtemp())
        links = [("https://mahatenders.gov.in/tender-disposal", "Disposal tenders"),
                 ("https://randomblog.example.com/post", "hello"),
                 ("https://state.tenderwizard.com/auction", "e-auction")]
        created = discover_from_links(self.repo, links, page_html="powered by tenderwizard")
        domains = {c["domain"] for c in created}
        self.assertIn("mahatenders.gov.in", domains)
        self.assertIn("state.tenderwizard.com", domains)
        self.assertNotIn("randomblog.example.com", domains)  # no auction keywords

    def test_classify_link(self):
        self.assertTrue(classify_link("https://x.gov.in/e-auction"))
        self.assertFalse(classify_link("https://x.com/about-us"))

    def test_multilot_document_links(self):
        # One multi-lot document must remain viewable from every sibling listing.
        from liqagg.models import Document
        self.repo.add_document(Document(id="doc1", listing_id=None, source_id="s1", local_path="/tmp/x.pdf"))
        self.repo.link_document("doc1", "lstA")
        self.repo.link_document("doc1", "lstB")
        self.assertEqual([d.id for d in self.repo.list_documents("lstA")], ["doc1"])
        self.assertEqual([d.id for d in self.repo.list_documents("lstB")], ["doc1"])

    def test_valuation_no_cross_category(self):
        # A category with no seed prices must not borrow another category's prices.
        l = self._listing(asset_category="real_estate", specific_items=["residential flat 2BHK"],
                          title="Flat auction")
        mv, margin = value_listing(l, self.repo.all_reference_prices())
        self.assertIsNone(mv)

    def test_flip_math(self):
        from liqagg.flip.engine import compute_flip
        l = self._listing(reserve_price_inr=250000)
        l.estimated_market_value_inr = 1929000
        f = compute_flip(l)
        self.assertIsNotNone(f)
        self.assertLess(f["landed_cost_inr"], f["resale_net_inr"])   # profitable
        self.assertGreater(f["net_multiple"], 2.5)
        self.assertEqual(f["deal_grade"], "A+")                       # 3.5x vs 3x target
        # A high gross margin can still be a weak *net* flip (recovery + fees).
        g = self._listing(asset_category="precious_metal", reserve_price_inr=6_800_000)
        g.estimated_market_value_inr = 8_520_000
        fg = compute_flip(g)
        self.assertLess(fg["net_multiple"], 1.5)

    def test_buyer_matching(self):
        from liqagg.buyers.directory import seed_buyers, match_buyers
        seed_buyers(self.repo)
        l = self._listing(city="Pune")
        m = match_buyers(self.repo, l)
        self.assertGreaterEqual(len(m["channels"]), 3)
        self.assertTrue(any("pune" in dl["url"].lower() for dl in m["directory_links"]))
        self.assertGreaterEqual(len(m["crm_buyers"]), 1)

    def test_portfolio_pnl(self):
        from liqagg.models import WatchItem
        from liqagg.portfolio import compute_portfolio
        l = self._listing()
        l.content_hash = l.compute_hash()
        self.repo.upsert_listing(l)
        self.repo.upsert_watch(WatchItem(id="w1", listing_id=l.id, stage="sold",
                               bought_price_inr=250000, extra_costs_inr=90000, sold_price_inr=1450000))
        p = compute_portfolio(self.repo)
        self.assertEqual(p["realized_profit"], 1110000)
        self.assertEqual(p["counts"]["sold"], 1)

    def test_serialize_tolerates_bad_date(self):
        # A non-ISO emd_deadline must not crash serialization (days_to_emd -> None).
        from liqagg.server.app import serialize_listing
        l = self._listing()
        l.emd_deadline = "09-07-2026"  # not ISO
        d = serialize_listing(l)
        self.assertIsNone(d["days_to_emd"])


class TestFlipGrades(unittest.TestCase):
    def test_grades_default_target(self):
        from liqagg.flip.engine import grade
        self.assertEqual(grade(3.5, 3.0), "A+")
        self.assertEqual(grade(2.5, 3.0), "A")
        self.assertEqual(grade(1.7, 3.0), "B")
        self.assertEqual(grade(0.9, 3.0), "F")
        self.assertEqual(grade(None, 3.0), "?")

    def test_grades_scale_with_target(self):
        from liqagg.flip.engine import grade
        # A lower target still yields a spread, and losses are never above F.
        self.assertEqual(grade(2.0, 2.0), "A+")
        self.assertEqual(grade(1.5, 2.0), "A")
        self.assertEqual(grade(0.95, 2.0), "F")


class TestLiveNotices(unittest.TestCase):
    """The captured real notices in live_samples/ must extract and value sanely.

    These pin the fix for the bug where only 1 of 10 item rows was matched
    (mv ₹8,000 on a lot containing 19 laptops + 50 CPUs + 50 monitors)."""

    @classmethod
    def setUpClass(cls):
        import pathlib
        cls.root = pathlib.Path(__file__).resolve().parent.parent / "live_samples"
        cls.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        db = Database(cls.tmp.name)
        db.init_schema()
        set_db(db)
        cls.repo = Repo(db)
        seed_reference_prices(cls.repo)

    def _value(self, rec):
        c = coerce_record(rec)
        l = Listing(id=new_listing_id("live", "x"), source_id="live",
                    title=c["title"], asset_category=c["asset_category"],
                    specific_items=c["specific_items"],
                    quantity_description=c.get("quantity_description") or "",
                    condition=c.get("condition") or "unknown",
                    reserve_price_inr=c.get("reserve_price_inr"))
        return value_listing(l, self.repo.all_reference_prices())

    def test_dgac_kolkata_full_item_list_valued(self):
        text = (self.root / "dgac_kolkata_ewaste.txt").read_text()
        recs = extract_rule_based(text)
        self.assertEqual(len(recs), 1)
        r = recs[0]
        self.assertEqual(r["asset_category"], "it_hardware")
        self.assertEqual(r["condition"], "scrap")
        self.assertEqual(r["reserve_price_inr"], 175493)
        self.assertEqual(r["emd_amount_inr"], 8700)
        self.assertEqual(r["location"]["city"], "Kolkata")
        # Every one of the 10 item rows is captured (scanners/keyboards/mice too).
        self.assertEqual(len(r["specific_items"]), 10)
        mv, margin = self._value(r)
        # 19 laptops + 50 CPUs + 50 monitors + 3 printers + 2 scanners + 6 UPS
        # + 25 keyboards + 26 mice + 279 cartridges, at scrap recovery (0.08):
        # 563,090 * 0.08 = 45,047.20 — not the old single-row ₹8,000.
        self.assertAlmostEqual(mv, 45047.20, places=2)
        self.assertLess(margin, 0)  # reserve exceeds recovery value: honest "no deal"

    def test_icar_kerala_enumeration_extracts_and_values(self):
        text = (self.root / "icar_cpcri_kerala_ewaste.txt").read_text()
        r = extract_rule_based(text)[0]
        self.assertEqual(r["asset_category"], "it_hardware")
        self.assertEqual(r["condition"], "scrap")
        self.assertEqual(r["reserve_price_inr"], 465500)
        self.assertEqual(r["emd_amount_inr"], 11600)
        self.assertEqual(r["location"]["city"], "Kayamkulam")
        self.assertEqual(r["location"]["state"], "Kerala")
        # EMD deadline is the *submission end* date, not the publishing date.
        self.assertEqual(r["emd_deadline"], "2026-03-09T00:00:00")
        # The single-line "Items: …" enumeration is split into real items.
        self.assertGreaterEqual(len(r["specific_items"]), 8)
        mv, margin = self._value(r)
        self.assertIsNotNone(mv)   # IT items valued (generator/AC/furniture aren't)
        self.assertLess(margin, 0)


class TestRegions(unittest.TestCase):
    def test_resolve_and_match(self):
        from liqagg.regions import resolve_region
        r = resolve_region("delhi")
        self.assertEqual(r.name, "Delhi NCR")
        self.assertTrue(r.matches("Noida", None))
        self.assertTrue(r.matches("gurgaon", None))          # case-insensitive
        self.assertTrue(r.matches(None, "Delhi"))            # state membership
        self.assertTrue(r.matches(None, None, "Plot 7, Sector 62, Noida"))  # free-text fallback
        self.assertFalse(r.matches("Pune", "Maharashtra", "SBI Pune auction"))

    def test_city_is_strict_but_crawls_parent_region_sources(self):
        from liqagg.regions import resolve_region, adapter_in_scope
        noida = resolve_region(city="Noida")
        self.assertTrue(noida.matches("Noida", None))
        self.assertFalse(noida.matches("New Delhi", None))   # strictly that city
        self.assertIn("delhi", noida.member_of)
        self.assertTrue(adapter_in_scope("delhi", noida))    # NCR sources still crawl
        self.assertTrue(adapter_in_scope("", noida))         # national sources too
        # Unscoped runs crawl only untagged (national) sources.
        self.assertTrue(adapter_in_scope("", None))
        self.assertFalse(adapter_in_scope("delhi", None))

    def test_unknown_region_raises(self):
        from liqagg.regions import resolve_region
        with self.assertRaises(ValueError):
            resolve_region("atlantis")


class TestContacts(unittest.TestCase):
    ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent

    def _contacts_of(self, relpath):
        recs = extract_rule_based((self.ROOT / relpath).read_text())
        return coerce_record(recs[0])["contacts"]

    def test_real_notice_kolkata(self):
        cs = self._contacts_of("live_samples/dgac_kolkata_ewaste.txt")
        self.assertTrue(cs)
        c = cs[0]
        self.assertEqual(c["name"], "Shri Sujit Kumar Ray")
        self.assertIn("Senior Audit Officer", c["designation"])
        self.assertIn("8820199596", c["phone"])
        self.assertEqual(c["email"], "dgacentralkolkata@cag.gov.in")

    def test_real_notice_kerala_parenthetical_designation(self):
        cs = self._contacts_of("live_samples/icar_cpcri_kerala_ewaste.txt")
        c = cs[0]
        self.assertEqual(c["name"], "Shri Narayana Naik")
        self.assertEqual(c["designation"], "AAO")
        self.assertIn("9495340026", c["phone"])

    def test_delhi_notice_full_block(self):
        cs = self._contacts_of("live_samples/delhi/nic_newdelhi_servers.txt")
        c = cs[0]
        self.assertEqual(c["name"], "Shri Anil Mehta")
        self.assertIn("Assistant Director", c["designation"])
        self.assertIn("9868012345", c["phone"])       # mobile
        self.assertIn("011-24305678", c["phone"])     # landline
        self.assertEqual(c["email"], "anil.mehta@nic.example.in")
        self.assertIn("CGO Complex", c["address"])
        self.assertIn("110003", c["address"])

    def test_deep_mode_keeps_more_item_rows(self):
        rows = "\n".join(f"Laptop batch {i} refurb lot — 1 no." for i in range(1, 16))
        text = f"IT disposal auction, New Delhi.\n{rows}\nReserve Price: Rs. 1,00,000"
        shallow = extract_rule_based(text, {})[0]["specific_items"]
        deep = extract_rule_based(text, {"deep": True})[0]["specific_items"]
        self.assertEqual(len(shallow), 12)
        self.assertEqual(len(deep), 15)


class TestDelhiScopedRun(unittest.TestCase):
    """Integration: a --region delhi sweep over the bundled sources.

    The bundled fixtures under live_samples/delhi/ are point-in-time
    captures with EMD/auction dates written into the document text
    (e.g. "EMD Submission End Date: 18-07-2026"). Anything that judges
    a listing "live" does so relative to wall-clock now, so real time
    marching past those dates would otherwise make this suite flaky
    depending on which day it happens to run. We freeze `now` for the
    duration of this test class so the crawl and every assertion see a
    fixed point in time that falls inside all the fixtures' windows.
    """

    _FROZEN_NOW = datetime(2026, 7, 10, tzinfo=timezone.utc)

    class _FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            frozen = TestDelhiScopedRun._FROZEN_NOW
            return frozen if tz else frozen.replace(tzinfo=None)

    @classmethod
    def setUpClass(cls):
        import pathlib
        cls._time_patcher = mock.patch("liqagg.util.datetime", cls._FrozenDateTime)
        cls._time_patcher.start()
        cls.tmpdir = tempfile.mkdtemp()
        cfg_path = pathlib.Path(cls.tmpdir) / "test.yaml"
        cfg_path.write_text(
            f"app:\n  data_dir: {cls.tmpdir}\n  documents_dir: {cls.tmpdir}/docs\n"
            f"  db_path: {cls.tmpdir}/liq.db\n", encoding="utf-8")
        cls._old_cfg = os.environ.get("LIQAGG_CONFIG")
        os.environ["LIQAGG_CONFIG"] = str(cfg_path)
        from liqagg.config import reload_config
        reload_config()
        # Belt and braces: make sure the adapter registry points at the real
        # package configs (another test may have redirected it).
        import liqagg.adapters.registry as reg
        reg.CONFIG_DIR = pathlib.Path(reg.__file__).resolve().parent / "configs"
        db = Database(f"{cls.tmpdir}/liq.db")
        db.init_schema()
        set_db(db)
        cls.repo = Repo(db)
        seed_reference_prices(cls.repo)
        from liqagg.orchestrator.worker import run_once
        cls.summary = run_once(repo=cls.repo, region="delhi")

    @classmethod
    def tearDownClass(cls):
        cls._time_patcher.stop()
        os.environ["LIQAGG_CONFIG"] = cls._old_cfg or "/nonexistent"
        from liqagg.config import reload_config
        reload_config()

    def _by_city(self):
        # repo.list_listings() defaults to best-ranked-first (order_by="rank"
        # DESC); keep the first (best) listing per city rather than the last.
        by_city = {}
        for l in self.repo.list_listings(limit=200):
            by_city.setdefault(l.city, l)
        return by_city

    def test_delhi_sources_and_national_sources_crawled(self):
        crawled = {s["source_id"] for s in self.summary["sources"]}
        self.assertIn("delhi_gov_disposal", crawled)     # region-tagged
        self.assertIn("live_gov_ewaste", crawled)        # national

    def test_delhi_listings_active_out_of_region_shelved(self):
        by_city = self._by_city()
        for city in ("New Delhi", "Noida", "Gurgaon", "Ghaziabad"):
            self.assertIn(city, by_city)
            self.assertNotEqual(by_city[city].status, "shelved", city)
        kolkata = by_city.get("Kolkata")
        self.assertIsNotNone(kolkata)
        self.assertEqual(kolkata.status, "shelved")
        self.assertIn("out_of_region", kolkata.flags)

    def test_top_deals_ranked_with_contacts(self):
        from liqagg.regions import resolve_region
        from liqagg.reports import top_deals
        deals = top_deals(self.repo, resolve_region("delhi"), limit=10)
        self.assertGreaterEqual(len(deals), 3)
        self.assertEqual(deals[0].deal_grade, "A+")          # NIC server lot
        self.assertEqual(deals[0].city, "New Delhi")
        self.assertGreaterEqual(deals[0].net_multiple, 3.0)
        grades = [GRADE for d in deals for GRADE in [d.deal_grade]]
        order = {"A+": 0, "A": 1, "B": 2, "C": 3, "D": 4, "F": 5}
        self.assertEqual(grades, sorted(grades, key=lambda g: order.get(g, 9)))
        # Every ranked deal stays in-region and the top deal is contactable.
        ncr = {"New Delhi", "Delhi", "Noida", "Greater Noida", "Gurugram",
               "Gurgaon", "Ghaziabad", "Faridabad"}
        self.assertTrue(all((d.city in ncr) or (d.state == "Delhi") for d in deals))
        self.assertTrue(deals[0].contacts and deals[0].contacts[0]["phone"])

    def test_top_deals_pdf_and_dealsheet_carry_contacts(self):
        from liqagg.regions import resolve_region
        from liqagg.reports import generate_top_deals_pdf
        from liqagg.dealsheet import generate_dealsheet
        pdf = generate_top_deals_pdf(self.repo, resolve_region("delhi"), limit=5)
        self.assertTrue(pdf.startswith(b"%PDF"))
        nic = self._by_city()["New Delhi"]
        sheet = generate_dealsheet(self.repo, nic.id)
        self.assertTrue(sheet.startswith(b"%PDF"))
        import io
        import pdfplumber
        text = pdfplumber.open(io.BytesIO(sheet)).pages[0].extract_text()
        self.assertIn("Anil Mehta", text)


class TestEauctionLiveAdapter(unittest.TestCase):
    """Offline validation of the live-enabled NIC eAuction adapter against the
    page structure captured from eauction.gov.in on 2026-07-07
    (live_samples/captured/eauction_bydate_page.html)."""

    ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent

    class _FakeClient:
        def __init__(self, html):
            self.html = html

        def get_text(self, url, timeout=30):
            return self.html

    def _adapter(self):
        from liqagg.adapters.registry import get_adapter
        ac = get_adapter("delhi_eauction_nic")
        self.assertIsNotNone(ac)
        self.assertTrue(ac.enabled)                       # live-enabled
        self.assertEqual(ac.region, "delhi")
        self.assertIn("FrontEndEauctionByDate", ac.fetch["listing_url"])
        return ac

    def test_rows_parsed_with_stable_ids_and_clean_urls(self):
        from liqagg.crawl.fetcher import _crawl_static_http
        html = (self.ROOT / "live_samples/captured/eauction_bydate_page.html").read_text()
        items = _crawl_static_http(self._adapter(), self._FakeClient(html))
        self.assertEqual(len(items), 3)                   # nav/header/footer rows dropped
        ids = {i.external_id for i in items}
        self.assertEqual(ids, {"2026_DJB_819403_1", "2026_NDMC_820115_1", "2026_PWDMH_821001_2"})
        for i in items:
            self.assertNotIn("jsessionid", i.url)         # session ids stripped -> stable dedup
            self.assertIn("eauction.gov.in", i.url)

    def test_empty_day_yields_no_items(self):
        # The live table shows "No Auction found." on days with nothing closing.
        from liqagg.crawl.fetcher import _crawl_static_http
        html = (self.ROOT / "live_samples/captured/eauction_bydate_page.html").read_text()
        head, sep, _ = html.partition('<tr class="even">')
        empty = head + "<tr><td colspan='6'>No Auction found.</td></tr></table></body></html>"
        items = _crawl_static_http(self._adapter(), self._FakeClient(empty))
        self.assertEqual(items, [])

    def test_row_text_extracts_into_a_delhi_listing(self):
        from liqagg.crawl.fetcher import _crawl_static_http
        html = (self.ROOT / "live_samples/captured/eauction_bydate_page.html").read_text()
        items = _crawl_static_http(self._adapter(), self._FakeClient(html))
        ndmc = next(i for i in items if i.external_id == "2026_NDMC_820115_1")
        rec = coerce_record(extract_rule_based(ndmc.text, {"title": ndmc.title})[0])
        self.assertEqual(rec["asset_category"], "it_hardware")   # computers/printers/UPS
        self.assertEqual(rec["city"], "New Delhi")
        self.assertIn("ambiguous_price", rec["flags"])    # row has no reserve -> honest flag
        from liqagg.regions import resolve_region
        r = resolve_region("delhi")
        self.assertTrue(r.matches(rec["city"], rec["state"], ndmc.text))


class TestApiStrategy(unittest.TestCase):
    """The 'api' fetch strategy must handle both GET and POST endpoints and
    ASP.NET WebMethod double-encoding — so a single DevTools capture is enough
    to enable the MSTC/IBAPI adapters whatever their endpoint shape is."""

    class _FakeClient:
        def __init__(self, payload):
            self.payload = payload
            self.calls = []

        def get(self, url, timeout=30):
            self.calls.append(("get", url, None))
            return 200, self.payload, url

        def post(self, url, json_body=None, headers=None, timeout=30):
            self.calls.append(("post", url, json_body))
            return 200, self.payload, url

    def _adapter(self, **fetch):
        from liqagg.adapters.base import AdapterConfig
        return AdapterConfig(source_id="t_api", name="t", fetch_strategy="api",
                             fetch=fetch)

    def test_get_with_items_path_and_field_map(self):
        from liqagg.crawl.fetcher import _crawl_api
        payload = (b'{"data": {"auctions": [{"no": "A1", "desc": "Lot one", '
                   b'"link": "https://x/1"}]}}')
        ad = self._adapter(endpoint="https://x/api", items_path="data.auctions",
                           field_map={"external_id": "no", "title": "desc",
                                      "text": "desc", "url": "link"})
        items = _crawl_api(ad, self._FakeClient(payload))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].external_id, "A1")
        self.assertEqual(items[0].title, "Lot one")
        self.assertEqual(items[0].url, "https://x/1")

    def test_post_with_aspnet_double_encoding(self):
        from liqagg.crawl.fetcher import _crawl_api
        payload = b'{"d": "[{\\"AuctionNo\\": \\"NRO123\\", \\"Lot\\": \\"Scrap, Delhi\\"}]"}'
        ad = self._adapter(endpoint="https://x/Page.aspx/GetAuctions", method="post",
                           post_json={"office": "NRO"}, items_path="d",
                           field_map={"external_id": "AuctionNo", "title": "Lot",
                                      "text": "Lot"})
        client = self._FakeClient(payload)
        items = _crawl_api(ad, client)
        self.assertEqual(client.calls[0][0], "post")
        self.assertEqual(client.calls[0][2], {"office": "NRO"})
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].external_id, "NRO123")

    def test_unconfigured_endpoint_is_a_clean_noop(self):
        from liqagg.crawl.fetcher import _crawl_api
        ad = self._adapter(endpoint="")     # a stub with no endpoint stays a no-op
        self.assertEqual(_crawl_api(ad, self._FakeClient(b"{}")), [])

    def test_dig_indexes_lists_and_templates_fill_with_filters(self):
        from liqagg.crawl.fetcher import _dig, _map_field
        data = [{"auction": [{"id": "7", "a": "<b>X</b>"}]}]
        self.assertEqual(_dig(data, "0.auction.0.id"), "7")
        self.assertIsNone(_dig(data, "5.auction"))          # out of range -> None
        self.assertIsNone(_dig(data, "nope.auction"))       # non-numeric on a list -> None
        row = {"id": "9", "Property ID": '<a id="btn_view">PUNB1</a>', "City": "DELHI"}
        self.assertEqual(_map_field(row, "{Property ID|striptags} @ {City}"), "PUNB1 @ DELHI")
        self.assertEqual(_map_field(row, "id"), "9")        # plain path unchanged
        self.assertEqual(_map_field(row, "{missing}x"), "x")


class _CapturePayloadClient:
    """Replays a captured live response for both GET and POST fetches."""

    def __init__(self, payload: bytes):
        self.payload = payload
        self.calls = []

    def get(self, url, timeout=30):
        self.calls.append(("get", url, None))
        return 200, self.payload, url

    def post(self, url, json_body=None, headers=None, timeout=30):
        self.calls.append(("post", url, json_body))
        return 200, self.payload, url


class TestMstcLiveAdapter(unittest.TestCase):
    """Offline validation of the live-enabled MSTC adapter against the
    verbatim getScrollMsg/NRO response captured from mstcindia.co.in on
    2026-07-11 (live_samples/captured/mstc_nro_getscrollmsg_20260711.json)."""

    ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent

    def _items(self):
        from liqagg.adapters.registry import get_adapter
        from liqagg.crawl.fetcher import _crawl_api
        ac = get_adapter("delhi_mstc_region")
        self.assertIsNotNone(ac)
        self.assertTrue(ac.enabled)                        # live-enabled
        self.assertEqual(ac.region, "delhi")
        self.assertIn("getScrollMsg/NRO", ac.fetch["endpoint"])
        payload = (self.ROOT / "live_samples/captured/mstc_nro_getscrollmsg_20260711.json").read_bytes()
        return _crawl_api(ac, _CapturePayloadClient(payload))

    def test_rows_parse_with_stable_ids(self):
        items = self._items()
        self.assertEqual(len(items), 9)
        ids = {i.external_id for i in items}
        self.assertIn("579588", ids)                       # Ministry of Mines, Delhi
        self.assertIn("588950", ids)                       # Delhi Police, Darya Ganj
        self.assertTrue(all(i.external_id for i in items))

    def test_bid_closing_date_reaches_the_extractor(self):
        items = self._items()
        mines = next(i for i in items if i.external_id == "579588")
        rec = coerce_record(extract_rule_based(mines.text, {"title": mines.title})[0])
        self.assertEqual(rec["emd_deadline"], "2026-07-21T00:00:00")
        self.assertEqual(rec["city"], "Delhi")
        self.assertEqual(rec["seller_entity"], "MSTC")
        self.assertIn("ambiguous_price", rec["flags"])     # feed has no reserve -> honest flag

    def test_region_filter_keeps_ncr_and_shelves_the_rest(self):
        from liqagg.regions import resolve_region
        r = resolve_region("delhi")
        keep, shelve = [], []
        for i in self._items():
            rec = coerce_record(extract_rule_based(i.text, {"title": i.title})[0])
            (keep if r.matches(rec["city"], rec["state"], i.text) else shelve).append(i.external_id)
        self.assertIn("579588", keep)                      # Delhi
        self.assertIn("587747", keep)                      # NOIDA — NCR stays in scope
        self.assertIn("582359", shelve)                    # Kotdwara (Uttarakhand)


class TestIbapiLiveAdapter(unittest.TestCase):
    """Offline validation of the live-enabled IBAPI adapter against the
    verbatim Button_search_Click response captured from ibapi.in on
    2026-07-11 (live_samples/captured/ibapi_button_search_delhi_20260711.json)."""

    ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent

    def _crawl(self):
        from liqagg.adapters.registry import get_adapter
        from liqagg.crawl.fetcher import _crawl_api
        ac = get_adapter("delhi_ibapi_sarfaesi")
        self.assertIsNotNone(ac)
        self.assertTrue(ac.enabled)                        # live-enabled
        self.assertEqual(ac.region, "delhi")
        payload = (self.ROOT / "live_samples/captured/ibapi_button_search_delhi_20260711.json").read_bytes()
        client = _CapturePayloadClient(payload)
        return _crawl_api(ac, client), client

    def test_posts_the_captured_delhi_query(self):
        items, client = self._crawl()
        method, url, body = client.calls[0]
        self.assertEqual(method, "post")
        self.assertIn("Button_search_Click", url)
        self.assertEqual(body, {"key_val": [["State", "'DL'"]]})
        self.assertEqual(len(items), 4)

    def test_html_wrapped_property_ids_come_out_clean(self):
        items, _ = self._crawl()
        ids = {i.external_id for i in items}
        self.assertEqual(ids, {"PUNB80751222", "CORP1297", "PUNB80751073", "CORP1723"})
        for i in items:
            self.assertNotIn("<", i.external_id)           # striptags applied
            self.assertNotIn("<", i.title)

    def test_reserve_emd_and_location_extract(self):
        from liqagg.regions import resolve_region
        items, _ = self._crawl()
        pnb = next(i for i in items if i.external_id == "PUNB80751222")
        rec = coerce_record(extract_rule_based(pnb.text, {"title": pnb.title})[0])
        self.assertEqual(rec["reserve_price_inr"], 1777000)
        self.assertEqual(rec["emd_amount_inr"], 180000)
        self.assertEqual(rec["city"], "Delhi")             # canonical casing from "DELHI"
        self.assertEqual(rec["asset_category"], "real_estate")
        self.assertTrue(resolve_region("delhi").matches(rec["city"], rec["state"], pnb.text))
        # Sparse rows (blank reserve) stay honest instead of inventing prices.
        sparse = next(i for i in items if i.external_id == "PUNB80751073")
        srec = coerce_record(extract_rule_based(sparse.text, {"title": sparse.title})[0])
        self.assertIsNone(srec["reserve_price_inr"])
        self.assertIn("ambiguous_price", srec["flags"])


class TestEauctionFreshCapture(unittest.TestCase):
    """The NIC adapter must keep parsing the ByDate page as re-captured live
    on 2026-07-11 (two Maharashtra timber auctions closing that day) —
    structure drift on the portal would surface here."""

    ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent

    class _FakeClient:
        def __init__(self, html):
            self.html = html

        def get_text(self, url, timeout=30):
            return self.html

    def test_fresh_capture_parses_and_non_ncr_rows_are_shelved(self):
        from liqagg.adapters.registry import get_adapter
        from liqagg.crawl.fetcher import _crawl_static_http
        from liqagg.regions import resolve_region
        html = (self.ROOT / "live_samples/captured/eauction_bydate_live_20260711.html").read_text()
        items = _crawl_static_http(get_adapter("delhi_eauction_nic"), self._FakeClient(html))
        self.assertEqual({i.external_id for i in items},
                         {"2026_MH_34889", "2026_MH_34968"})
        r = resolve_region("delhi")
        for i in items:                                    # timber depots in Maharashtra
            rec = coerce_record(extract_rule_based(i.text, {"title": i.title})[0])
            self.assertFalse(r.matches(rec["city"], rec["state"], i.text))


if __name__ == "__main__":
    unittest.main(verbosity=2)
