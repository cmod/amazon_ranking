"""
Regression & feature tests for amazon.py, dashboard_template.html, and index_template.html.

Run:
    ./venv/bin/python -m unittest test_amazon.py -v
    # or
    ./venv/bin/python test_amazon.py
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from bs4 import BeautifulSoup
import requests

import amazon


def _soup(html: str) -> BeautifulSoup:
    return BeautifulSoup(html, "html.parser")


def _null_logger() -> logging.Logger:
    log = logging.getLogger("test_null")
    if not log.handlers:
        log.addHandler(logging.NullHandler())
    return log


class TestAmazonReviewCount(unittest.TestCase):
    def test_regression_star_rating_does_not_fuse_with_count(self):
        html = """
        <div data-hook="reviews-medley-widget">
            Customer reviews 4 out of 5 stars 4 out of 5
            <span data-hook="total-review-count">53 global ratings</span>
        </div>
        """
        self.assertEqual(amazon.get_amazon_review_count(_soup(html)), "53")

    def test_two_digit_count(self):
        html = '<span data-hook="total-review-count">34 global ratings</span>'
        self.assertEqual(amazon.get_amazon_review_count(_soup(html)), "34")

    def test_three_digit_count(self):
        html = '<span data-hook="total-review-count">299 global ratings</span>'
        self.assertEqual(amazon.get_amazon_review_count(_soup(html)), "299")

    def test_comma_separated_count(self):
        html = '<span data-hook="total-review-count">1,234 global ratings</span>'
        self.assertEqual(amazon.get_amazon_review_count(_soup(html)), "1234")

    def test_fallback_to_acr_element(self):
        html = '<span id="acrCustomerReviewText">(53)</span>'
        self.assertEqual(amazon.get_amazon_review_count(_soup(html)), "53")

    def test_returns_none_when_missing(self):
        self.assertIsNone(amazon.get_amazon_review_count(_soup("<p>nothing</p>")))


class TestAmazonExtraExtractors(unittest.TestCase):
    def test_star_rating_from_data_hook(self):
        html = '<span data-hook="rating-out-of-text">4.7 out of 5</span>'
        self.assertEqual(amazon.get_amazon_star_rating(_soup(html)), "4.7")

    def test_star_rating_from_acr_popover(self):
        html = '<span id="acrPopover" title="4.5 out of 5 stars"></span>'
        self.assertEqual(amazon.get_amazon_star_rating(_soup(html)), "4.5")

    def test_star_rating_missing(self):
        self.assertIsNone(amazon.get_amazon_star_rating(_soup("<p>none</p>")))

    def test_price_from_core_price(self):
        html = """
        <div id="corePriceDisplay_desktop_feature_div">
            <span class="a-price"><span class="a-offscreen">$24.99</span></span>
        </div>
        """
        self.assertEqual(amazon.get_amazon_price(_soup(html)), "24.99")

    def test_price_from_selected_swatch(self):
        html = """
        <div id="tmmSwatches">
            <li class="swatchElement selected"><span class="a-color-price">$18.50</span></li>
        </div>
        """
        self.assertEqual(amazon.get_amazon_price(_soup(html)), "18.50")

    def test_goodreads_avg_rating(self):
        html = '<div class="RatingStatistics__rating">4.28</div>'
        self.assertEqual(amazon.get_goodreads_avg_rating(_soup(html)), "4.28")

    def test_rankings_bullet_layout_with_nested_span_heading(self):
        # Regression: walking up only until any <span> existed stopped on the
        # heading span itself and missed sibling sub-category ranks.
        html = """
        <div id="detailBulletsWrapper_feature_div">
          <ul>
            <li>
              <span class="a-list-item">
                <span class="a-text-bold">Best Sellers Rank:</span>
                #17,031 in Books (See Top 100 in Books)
                <ul>
                  <li><span>#4 in <a href="#">General Japan Travel Guides</a></span></li>
                  <li><span>#63 in <a href="#">Traveler &amp; Explorer Biographies</a></span></li>
                </ul>
              </span>
            </li>
          </ul>
        </div>
        """
        ranks = amazon.get_all_rankings(_soup(html))
        self.assertEqual(ranks, [
            {"rank": "17031", "category": "Books"},
            {"rank": "4", "category": "General Japan Travel Guides"},
            {"rank": "63", "category": "Traveler & Explorer Biographies"},
        ])

    def test_rankings_table_layout(self):
        html = """
        <table id="productDetails_detailBullets_sections1">
          <tr>
            <th>Best Sellers Rank</th>
            <td>
              <span>#4,200 in Books (See Top 100 in Books)</span>
              <span>#12 in Photo Essays</span>
            </td>
          </tr>
        </table>
        """
        ranks = amazon.get_all_rankings(_soup(html))
        self.assertEqual(ranks, [
            {"rank": "4200", "category": "Books"},
            {"rank": "12", "category": "Photo Essays"},
        ])

    def test_captcha_detection(self):
        self.assertTrue(amazon.is_amazon_captcha("<title>Robot Check</title>"))
        self.assertTrue(amazon.is_amazon_captcha('<form action="/errors/validateCaptcha">'))
        self.assertFalse(amazon.is_amazon_captcha("<html><body>Best Sellers Rank #1 in Books</body></html>"))


class TestFetchDiagnostics(unittest.TestCase):
    def test_404_is_permanent_no_retry(self):
        resp = MagicMock(status_code=404)
        sess = MagicMock()
        sess.get.return_value = resp
        res = amazon.fetch_with_retry_detail("https://example.com", session=sess)
        self.assertIsNone(res.response)
        self.assertEqual(res.error, "http-404")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(sess.get.call_count, 1)

    def test_202_classified_as_waf(self):
        resp = MagicMock(status_code=202)
        sess = MagicMock()
        sess.get.return_value = resp
        with patch.object(amazon.time, "sleep"):
            res = amazon.fetch_with_retry_detail("https://example.com", session=sess)
        self.assertIsNone(res.response)
        self.assertEqual(res.error, "http-202-waf")
        self.assertEqual(res.status_code, 202)
        self.assertEqual(sess.get.call_count, amazon.FETCH_ATTEMPTS)

    def test_timeout_classified(self):
        sess = MagicMock()
        sess.get.side_effect = requests.Timeout("timed out")
        with patch.object(amazon.time, "sleep"):
            res = amazon.fetch_with_retry_detail("https://example.com", session=sess)
        self.assertIsNone(res.response)
        self.assertEqual(res.error, "timeout")


class TestEntrySignature(unittest.TestCase):
    def test_ranking_order_invariant(self):
        a = {"amazon_review_count": "100", "rankings": [
            {"rank": "5", "category": "B"}, {"rank": "3", "category": "A"}]}
        b = {"amazon_review_count": "100", "rankings": [
            {"rank": "3", "category": "A"}, {"rank": "5", "category": "B"}]}
        self.assertEqual(amazon.entry_signature(a, False),
                         amazon.entry_signature(b, False))

    def test_crossed_ranks_produce_distinct_signatures(self):
        a = {"amazon_review_count": "100", "rankings": [
            {"rank": "4", "category": "A"}, {"rank": "3", "category": "B"}]}
        b = {"amazon_review_count": "100", "rankings": [
            {"rank": "3", "category": "A"}, {"rank": "4", "category": "B"}]}
        self.assertNotEqual(amazon.entry_signature(a, False),
                            amazon.entry_signature(b, False))

    def test_norm_count_coerces_mixed_types(self):
        self.assertIsNone(amazon._norm_count(None))
        self.assertIsNone(amazon._norm_count(""))
        self.assertIsNone(amazon._norm_count("0"))
        self.assertIsNone(amazon._norm_count(0))
        self.assertEqual(amazon._norm_count("37"), 37)
        self.assertEqual(amazon._norm_count(37), 37)

    def test_has_goodreads_affects_signature(self):
        e = {"amazon_review_count": "100", "rankings": []}
        self.assertNotEqual(amazon.entry_signature(e, False),
                            amazon.entry_signature(e, True))


class TestGoodreadsFlappingAndAlerts(unittest.TestCase):
    def _scrape_runs(self, runs, alert_webhook=None, alert_threshold=2):
        book = {"slug": "sim", "display_name": "Sim",
                "amazon_url": "https://a", "goodreads_url": "https://g"}
        log = _null_logger()
        statuses = []
        with tempfile.TemporaryDirectory() as td:
            with patch.object(amazon, "DATA_DIR", Path(td)):
                for az, gr in runs:
                    with patch.object(amazon, "get_amazon_data", return_value=az), \
                         patch.object(amazon, "get_goodreads_data", return_value=gr):
                        amazon.scrape_book(
                            book, log,
                            alert_webhook=alert_webhook,
                            alert_threshold=alert_threshold,
                        )
                    env = json.loads((Path(td) / "sim.json").read_text())
                    statuses.append(env["last_attempt_status"])
        return statuses, env

    def test_failed_gr_fetch_is_not_a_change(self):
        az = {"amazon_review_count": "100", "rankings": [{"rank": "5", "category": "Books"}]}
        gr = {"goodreads_ratings_count": "47", "goodreads_reviews_count": "21"}
        statuses, env = self._scrape_runs([(az, gr), (az, None), (az, gr)])
        self.assertEqual(statuses, ["appended", "no-change", "no-change"])
        self.assertEqual(len(env["entries"]), 1)

    def test_real_gr_change_still_appends(self):
        az = {"amazon_review_count": "100", "rankings": [{"rank": "5", "category": "Books"}]}
        gr1 = {"goodreads_ratings_count": "47", "goodreads_reviews_count": "21"}
        gr2 = {"goodreads_ratings_count": "50", "goodreads_reviews_count": "22"}
        statuses, env = self._scrape_runs([(az, gr1), (az, None), (az, gr2)])
        self.assertEqual(statuses, ["appended", "no-change", "appended"])
        self.assertEqual(len(env["entries"]), 2)

    def test_gr_recovery_after_amazon_only_append_does_not_duplicate(self):
        # Run 1: Az=#5, GR=(47,21) -> append
        # Run 2: Az=#6, GR=WAF(None) -> append (entries[-1] has no GR fields)
        # Run 3: Az=#6, GR=(47,21) unchanged -> must be no-change!
        # Run 4: Az=#6, GR=(48,21) changed -> append!
        az1 = {"amazon_review_count": "100", "rankings": [{"rank": "5", "category": "Books"}]}
        az2 = {"amazon_review_count": "100", "rankings": [{"rank": "6", "category": "Books"}]}
        gr1 = {"goodreads_ratings_count": "47", "goodreads_reviews_count": "21"}
        gr2 = {"goodreads_ratings_count": "48", "goodreads_reviews_count": "21"}
        statuses, env = self._scrape_runs([(az1, gr1), (az2, None), (az2, gr1), (az2, gr2)])
        self.assertEqual(statuses, ["appended", "appended", "no-change", "appended"])
        self.assertEqual(len(env["entries"]), 3)

    def test_alert_webhook_fires_once_at_threshold_and_on_recovery(self):
        az_ok = {"amazon_review_count": "10", "rankings": [{"rank": "5", "category": "Books"}]}
        az_fail = {"error": "amazon-captcha", "http_status": 200}
        sent = []

        def fake_alert(url, payload, log):
            sent.append(payload)

        with patch.object(amazon, "send_alert_webhook", side_effect=fake_alert):
            statuses, env = self._scrape_runs(
                [(az_fail, None), (az_fail, None), (az_fail, None), (az_ok, None)],
                alert_webhook="https://hooks.example/test",
                alert_threshold=2,
            )
        self.assertEqual(statuses, ["failed", "failed", "failed", "appended"])
        self.assertEqual([p["event"] for p in sent], ["scrape_failed", "scrape_recovered"])
        self.assertEqual(sent[0]["consecutive_failures"], 2)
        self.assertEqual(env["consecutive_failures"], 0)


class TestPersistenceAndSafety(unittest.TestCase):
    def test_corrupt_json_raises_instead_of_wiping_history(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tbot.json"
            p.write_text("{corrupt json")
            with patch.object(amazon, "DATA_DIR", Path(td)):
                with self.assertRaises(ValueError):
                    amazon.load_envelope("tbot", "TBOT")
            # Original file must still be untouched
            self.assertEqual(p.read_text(), "{corrupt json")

    def test_write_atomic_sets_world_readable_permissions(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "out.html"
            amazon.write_atomic_text(p, "<h1>hi</h1>")
            mode = stat.S_IMODE(p.stat().st_mode)
            self.assertEqual(mode, 0o644)

    def test_scrape_lock_blocks_overlapping_runner(self):
        with tempfile.TemporaryDirectory() as td:
            lock = Path(td) / ".scrape.lock"
            with amazon.scrape_lock(lock) as first:
                self.assertTrue(first)
                with amazon.scrape_lock(lock) as second:
                    self.assertFalse(second)

    def test_safe_json_escapes_script_close(self):
        s = amazon._safe_json_for_script({"msg": "</script><script>alert(1)</script><!--"})
        self.assertNotIn("</script>", s)
        self.assertNotIn("<!--", s)


class TestDashboardPayload(unittest.TestCase):
    def test_preserves_intraday_best_and_merges_same_day_goodreads(self):
        env = {
            "slug": "b",
            "display_name": "Book",
            "last_successful_scrape": "2026-06-10T18:00:00+00:00",
            "entries": [
                {
                    "timestamp": "2026-06-09 09:00:00",
                    "amazon_review_count": "10",
                    "goodreads_ratings_count": "50",
                    "goodreads_reviews_count": "12",
                    "rankings": [{"rank": "100", "category": "Books"}],
                },
                {
                    "timestamp": "2026-06-09 21:00:00",
                    "amazon_review_count": "10",
                    # WAF hit at night: no Goodreads, worse rank
                    "rankings": [{"rank": "500", "category": "Books"}],
                },
            ],
        }
        book = {"slug": "b", "display_name": "Book", "amazon_url": "https://a"}
        payload = amazon.build_dashboard_payload(book, env)
        # All-time best must reflect the 09:00 intraday peak (#100), not EOD (#500)
        self.assertEqual(payload["best_rankings"]["Books"]["rank"], 100)
        # Daily entry must carry forward the 09:00 Goodreads data onto 2026-06-09
        self.assertEqual(len(payload["daily_entries"]), 1)
        self.assertEqual(payload["daily_entries"][0]["goodreads_ratings_count"], "50")


class TestSerpApiAdapter(unittest.TestCase):
    def test_extract_asin_and_domain(self):
        self.assertEqual(amazon.extract_asin("https://www.amazon.com/dp/0593732545"), "0593732545")
        self.assertEqual(amazon.extract_asin("https://amazon.co.jp/gp/product/B012345678?foo=bar"), "B012345678")
        self.assertIsNone(amazon.extract_asin("https://www.amazon.com/no-asin"))
        self.assertEqual(amazon.extract_amazon_domain("https://www.amazon.com/dp/0593732545"), "amazon.com")
        self.assertEqual(amazon.extract_amazon_domain("https://amazon.co.jp/dp/0593732545"), "amazon.co.jp")

    def test_parse_serpapi_amazon_response_matches_historical_categories(self):
        payload = {
            "product_results": {
                "reviews": 359,
                "rating": 4.5,
                "price": "$17.82",
                "extracted_price": 17.82,
            },
            "product_details": {
                "best_sellers_rank": [
                    {"text": "#60,030 in Books (See Top 100 in Books)", "extracted_rank": 60030},
                    {"text": "#27 in Photo Essays (Books)", "extracted_rank": 27},
                    {"text": "#36 in General Japan Travel Guides", "extracted_rank": 36},
                    {"text": "#52 in Emigrants & Immigrants Biographies", "extracted_rank": 52},
                ],
                "rating": 4.5,
                "reviews": 359,
            },
        }
        parsed = amazon.parse_serpapi_amazon_response(payload)
        self.assertEqual(parsed["amazon_review_count"], "359")
        self.assertEqual(parsed["amazon_star_rating"], "4.5")
        self.assertEqual(parsed["amazon_price"], "17.82")
        self.assertEqual(parsed["rankings"], [
            {"rank": "60030", "category": "Books"},
            {"rank": "27", "category": "Photo Essays"},
            {"rank": "36", "category": "General Japan Travel Guides"},
            {"rank": "52", "category": "Emigrants & Immigrants Biographies"},
        ])

    def test_parse_serpapi_error_payload(self):
        parsed = amazon.parse_serpapi_amazon_response({"error": "Your account has run out of searches."})
        self.assertIn("serpapi:", parsed["error"])

    def test_serpapi_quota_429_does_not_retry(self):
        sess = MagicMock()
        sess.get.return_value = MagicMock(status_code=429)
        res = amazon.get_amazon_data_serpapi("https://www.amazon.com/dp/0593732545", "k", session=sess)
        self.assertEqual(res["error"], "serpapi-http-429")
        self.assertEqual(sess.get.call_count, 1)

    def test_load_dotenv_sets_missing_vars_without_overwriting(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text('# comment\nTEST_AMAZON_FOO="bar"\nTEST_AMAZON_EXIST=new\n', encoding="utf-8")
            with patch.dict(os.environ, {"TEST_AMAZON_EXIST": "orig"}, clear=False):
                os.environ.pop("TEST_AMAZON_FOO", None)
                amazon.load_dotenv(env_file)
                self.assertEqual(os.environ["TEST_AMAZON_FOO"], "bar")
                self.assertEqual(os.environ["TEST_AMAZON_EXIST"], "orig")
                os.environ.pop("TEST_AMAZON_FOO", None)


class TestLoadBooksValidation(unittest.TestCase):
    """Validation is important because books.json is user-edited; a typo
    should fail loudly, not silently create an orphaned dashboard."""

    def _write_and_load(self, books):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "books.json"
            path.write_text(json.dumps({"books": books}), encoding="utf-8")
            with patch.object(amazon, "BOOKS_FILE", path):
                return amazon.load_books()

    def test_valid_book_with_optional_pub_date_and_events_loads(self):
        books = self._write_and_load([{
            "slug": "a",
            "display_name": "A",
            "amazon_url": "https://x",
            "pub_date": "2025-06-10",
            "events": [{"date": "2025-06-10", "label": "Pub day"}],
        }])
        self.assertEqual(len(books), 1)

    def test_invalid_pub_date_rejected(self):
        with self.assertRaises(SystemExit):
            self._write_and_load([{
                "slug": "a", "display_name": "A", "amazon_url": "https://x",
                "pub_date": "June 10 2025",
            }])

    def test_invalid_event_rejected(self):
        with self.assertRaises(SystemExit):
            self._write_and_load([{
                "slug": "a", "display_name": "A", "amazon_url": "https://x",
                "events": [{"date": "bad", "label": "Oops"}],
            }])

    def test_empty_books_list_rejected(self):
        with self.assertRaises(SystemExit):
            self._write_and_load([])

    def test_invalid_slug_rejected(self):
        with self.assertRaises(SystemExit):
            self._write_and_load([
                {"slug": "BAD_SLUG", "display_name": "x", "amazon_url": "y"},
            ])

    def test_duplicate_slug_rejected(self):
        with self.assertRaises(SystemExit):
            self._write_and_load([
                {"slug": "a", "display_name": "x", "amazon_url": "y"},
                {"slug": "a", "display_name": "z", "amazon_url": "w"},
            ])

    def test_missing_required_field_rejected(self):
        with self.assertRaises(SystemExit):
            self._write_and_load([
                {"slug": "a", "amazon_url": "y"},
            ])


class TestDashboardSmoke(unittest.TestCase):
    """Headless-render dashboard_template.html and index_template.html with
    synthetic data to catch JS errors and DOM regressions offline."""

    _MAC_CANDIDATES = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
    ]

    def _find_chrome(self):
        for name in ("google-chrome", "google-chrome-stable", "chromium",
                     "chromium-browser", "chrome"):
            found = shutil.which(name)
            if found:
                return found
        for path in self._MAC_CANDIDATES:
            if os.path.exists(path):
                return path
        return None

    def _run_chrome(self, chrome: str, html: str) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as td:
            page = Path(td) / "index.html"
            page.write_text(html, encoding="utf-8")
            proc = subprocess.run(
                [chrome, "--headless", "--disable-gpu", "--no-sandbox",
                 "--disable-dev-shm-usage", "--dump-dom",
                 "--enable-logging=stderr", "--v=0",
                 "--virtual-time-budget=8000", page.as_uri()],
                capture_output=True, text=True, timeout=60,
            )
        return proc.stdout, proc.stderr

    @staticmethod
    def _stub_chartjs(template: str) -> str:
        return re.sub(
            r'<script src="https://cdn\.jsdelivr\.net/npm/chart\.js[^"]*"></script>',
            "<script>window.Chart=function(el,cfg){window.__charts=window.__charts||[];"
            "window.__charts.push({id:el&&el.id,cfg:cfg});"
            "return{destroy:function(){},update:function(){}};};</script>",
            template,
        )

    @staticmethod
    def _container(dom: str, marker: str):
        i = dom.find(f'id="{marker}"')
        if i == -1:
            return None
        nxt = dom.find('id="', i + 1)
        return dom[i:nxt] if nxt != -1 else dom[i:i + 1500]

    def _synthetic_envelope(self):
        def entry(ts, reviews, books_rank, photo_rank, gr_ratings=None, gr_reviews=None):
            e = {
                "timestamp": ts,
                "amazon_review_count": str(reviews),
                "amazon_star_rating": "4.7",
                "amazon_price": "24.99",
                "rankings": [
                    {"rank": str(books_rank), "category": "Books"},
                    {"rank": str(photo_rank), "category": "Traveler & Explorer Biographies"},
                ],
            }
            if gr_ratings is not None:
                e["goodreads_ratings_count"] = str(gr_ratings)
            if gr_reviews is not None:
                e["goodreads_reviews_count"] = str(gr_reviews)
            return e

        return {
            "slug": "smoke",
            "display_name": "Smoke Test & Book",
            "amazon_url": "https://www.amazon.com/dp/0593732545",
            "goodreads_url": "https://www.goodreads.com/book/show/217245583",
            "events": [{"date": "2026-06-09", "label": "Newsletter"}],
            "last_successful_scrape": "2026-06-10T03:00:00+00:00",
            "last_error": None,
            "last_attempt_timestamp": "2026-06-10T03:00:00+00:00",
            "last_attempt_status": "no-change",
            "entries": [
                entry("2026-06-08 03:00:00", 100, 4174, 20),  # Day 1: no GR yet, intraday peak!
                entry("2026-06-08 15:00:00", 101, 4800, 19),
                entry("2026-06-09 03:00:00", 103, 4600, 17, gr_ratings=43, gr_reviews=19),
                entry("2026-06-10 03:00:00", 105, 4400, 15),  # WAF: no Goodreads
            ],
        }

    def test_dashboard_renders_without_js_errors(self):
        chrome = self._find_chrome()
        if not chrome:
            self.skipTest("no Chrome/Chromium binary found")

        template = self._stub_chartjs(Path(amazon.TEMPLATE_FILE).read_text(encoding="utf-8"))
        self.assertIn("window.Chart=function", template)
        html = template.replace("{{DATA_PLACEHOLDER}}",
                                amazon._safe_json_for_script(self._synthetic_envelope()))
        dom, logs = self._run_chrome(chrome, html)
        if not dom.strip():
            self.skipTest("Chrome produced empty DOM (likely sandboxed environment)")

        self.assertNotIn("Uncaught", logs, msg=f"JavaScript error during render:\n{logs}")

        for marker, label in (("amazonStats", "Amazon reviews"),
                              ("goodreadsStats", "Goodreads"),
                              ("rankingStats", "current rankings"),
                              ("bestRankingStats", "best rankings")):
            container = self._container(dom, marker)
            self.assertIsNotNone(container, f"{marker} container missing from DOM")
            self.assertIn("stat-value", container,
                          f"{label} stats did not populate")

        # Intraday peak #4,174 must survive in Best All-Time Rankings!
        best = self._container(dom, "bestRankingStats")
        self.assertIn("#4,174", best, "Intraday peak rank #4,174 lost in best rankings")

        # Goodreads fallback to last good fetch (43 / 19)
        gr = self._container(dom, "goodreadsStats")
        self.assertIn("43", gr)
        self.assertIn("19", gr)

        # Star rating & price cards present
        amz = self._container(dom, "amazonStats")
        self.assertIn("4.7", amz)
        self.assertIn("$24.99", amz)

    def test_index_template_renders_without_js_errors(self):
        chrome = self._find_chrome()
        if not chrome:
            self.skipTest("no Chrome/Chromium binary found")

        template = self._stub_chartjs(Path(amazon.INDEX_TEMPLATE_FILE).read_text(encoding="utf-8"))
        payload = {
            "generated_at": "2026-06-10T03:00:00+00:00",
            "books": [
                {
                    "slug": "tbot",
                    "display_name": "Things Become Other Things",
                    "amazon_url": "https://www.amazon.com/dp/0593732545",
                    "goodreads_url": "https://www.goodreads.com/book/show/217245583",
                    "pub_date": "2025-06-10",
                    "has_data": True,
                    "last_successful_scrape": "2026-06-10T03:00:00+00:00",
                    "last_goodreads_scrape": "2026-06-10T03:00:00+00:00",
                    "last_error": None,
                    "books_rank": 4400,
                    "books_rank_7d_delta": 600,
                    "best_books_rank": 4174,
                    "amazon_review_count": 299,
                    "amazon_review_30d_delta": 12,
                    "amazon_star_rating": "4.7",
                    "amazon_price": "24.99",
                    "goodreads_ratings_count": "1519",
                    "books_series": [["2026-06-08", 5000], ["2026-06-09", 4600], ["2026-06-10", 4400]],
                },
                {
                    "slug": "new-book",
                    "display_name": "Pending & Book",
                    "amazon_url": "https://www.amazon.com/dp/0000000000",
                    "has_data": False,
                    "books_series": [],
                },
            ],
        }
        html = template.replace("{{INDEX_DATA_PLACEHOLDER}}", amazon._safe_json_for_script(payload))
        dom, logs = self._run_chrome(chrome, html)
        if not dom.strip():
            self.skipTest("Chrome produced empty DOM (likely sandboxed environment)")

        self.assertNotIn("Uncaught", logs, msg=f"JavaScript error in index_template:\n{logs}")
        self.assertIn("Things Become Other Things", dom)
        self.assertIn("#4,400", dom)
        self.assertIn("Pending &amp; Book", dom)
        self.assertIn("<polyline", dom, "SVG sparkline did not render")


if __name__ == "__main__":
    unittest.main()
