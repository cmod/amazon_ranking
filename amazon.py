#!/usr/bin/env python3
"""
amazon.py — scrape Amazon (and optionally Goodreads) for one or more books
configured in books.json, append changed entries to per-book history files,
log every attempt, and render per-book dashboards plus a top-level index.
"""
from __future__ import annotations

import argparse
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import html as html_lib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import tempfile
import time

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
BOOKS_FILE = ROOT / "books.json"
ENV_FILE = ROOT / ".env"
DATA_DIR = ROOT / "data"
LOG_FILE = DATA_DIR / "scrape_log.jsonl"
LOCK_FILE = DATA_DIR / ".scrape.lock"
TEMPLATE_FILE = ROOT / "dashboard_template.html"
INDEX_TEMPLATE_FILE = ROOT / "index_template.html"

SLUG_RE = re.compile(r"^[a-z0-9-]+$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ASIN_RE = re.compile(r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?#]|$)", re.IGNORECASE)
SERPAPI_ENDPOINT = "https://serpapi.com/search.json"
INTER_BOOK_DELAY = 2.0       # seconds between books to avoid bot-detection bursts
FETCH_ATTEMPTS = 2
FETCH_BACKOFF = 2.0          # base for exponential backoff: 2s, 4s
DEFAULT_ALERT_THRESHOLD = 4

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/136.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,image/apng,*/*;q=0.8"
    ),
    "Accept-Language": "en-US,en;q=0.9",
    # No Accept-Encoding override: requests advertises only encodings it can
    # actually decode (br requires the brotli package; claiming it without
    # the decoder yields undecodable garbage that parses as an empty page).
    "Upgrade-Insecure-Requests": "1",
}

CAPTCHA_MARKERS = (
    "validateCaptcha",
    "Type the characters you see in this image",
    "Enter the characters you see below",
    "Sorry, we just need to make sure you're not a robot",
    "<title>Robot Check</title>",
)


@dataclass
class FetchResult:
    response: object | None
    error: str | None = None
    status_code: int | None = None


# ---------- Logging ----------

class JsonlFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "msg": record.getMessage(),
            **getattr(record, "extra_fields", {}),
        }
        return json.dumps(payload, ensure_ascii=False)


def get_logger() -> logging.Logger:
    log = logging.getLogger("scrape")
    if log.handlers:
        return log
    log.setLevel(logging.INFO)
    DATA_DIR.mkdir(exist_ok=True)
    handler = RotatingFileHandler(
        LOG_FILE, maxBytes=10 * 1024 * 1024, backupCount=5, encoding="utf-8",
    )
    handler.setFormatter(JsonlFormatter())
    log.addHandler(handler)
    return log


# ---------- Time helpers ----------

def now_iso() -> str:
    """Return current local time as an offset-aware ISO-8601 string."""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_timestamp(ts: str | None) -> datetime | None:
    """Parse either ISO-8601 (with/without tz) or legacy 'YYYY-MM-DD HH:MM:SS'."""
    if not ts or not isinstance(ts, str):
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    elif " " in s and "T" not in s:
        s = s.replace(" ", "T", 1)
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def timestamp_date_key(ts: str | None) -> str | None:
    """Extract YYYY-MM-DD calendar date key from a timestamp string."""
    if not ts or not isinstance(ts, str) or len(ts) < 10:
        return None
    d = ts[:10]
    return d if DATE_RE.match(d) else None


def format_age(ts: str | None, now: datetime | None = None) -> str:
    dt = parse_timestamp(ts)
    if dt is None:
        return "never"
    ref = now or datetime.now().astimezone()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ref.tzinfo)
    diff_sec = max(0.0, (ref - dt).total_seconds())
    mins = int(round(diff_sec / 60))
    if mins < 1:
        return "just now"
    if mins < 60:
        return f"{mins}m ago"
    hours = int(round(mins / 60))
    if hours < 24:
        return f"{hours}h ago"
    days = int(round(hours / 24))
    return f"{days}d ago"


# ---------- Environment (.env) ----------

def load_dotenv(path: Path | None = None) -> None:
    """Load KEY=VALUE pairs from a local .env file without overriding existing env vars."""
    env_path = path or ENV_FILE
    if not env_path.exists():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            os.environ.setdefault(key, val)


def extract_asin(url: str) -> str | None:
    m = ASIN_RE.search(url or "")
    return m.group(1).upper() if m else None


def extract_amazon_domain(url: str) -> str:
    m = re.match(r"^https?://(?:www\.)?([^/]+)", url or "", re.IGNORECASE)
    return m.group(1).lower() if m else "amazon.com"


# ---------- Books config ----------

def load_books() -> list[dict]:
    if not BOOKS_FILE.exists():
        raise SystemExit(f"error: {BOOKS_FILE} not found")
    config = json.loads(BOOKS_FILE.read_text(encoding="utf-8"))
    books = config.get("books", [])
    if not books:
        raise SystemExit(f"error: {BOOKS_FILE} has no books")
    seen_slugs = set()
    for b in books:
        slug = b.get("slug", "")
        if not SLUG_RE.match(slug):
            raise SystemExit(f"error: invalid slug {slug!r} (must match {SLUG_RE.pattern})")
        if slug in seen_slugs:
            raise SystemExit(f"error: duplicate slug {slug!r}")
        seen_slugs.add(slug)
        if not b.get("amazon_url"):
            raise SystemExit(f"error: book {slug!r} missing amazon_url")
        if not b.get("display_name"):
            raise SystemExit(f"error: book {slug!r} missing display_name")
        pub_date = b.get("pub_date")
        if pub_date is not None and not (isinstance(pub_date, str) and DATE_RE.match(pub_date)):
            raise SystemExit(f"error: book {slug!r} has invalid pub_date {pub_date!r} (use YYYY-MM-DD)")
        events = b.get("events")
        if events is not None:
            if not isinstance(events, list):
                raise SystemExit(f"error: book {slug!r} events must be a list")
            for ev in events:
                if not isinstance(ev, dict) or not DATE_RE.match(str(ev.get("date", ""))) or not ev.get("label"):
                    raise SystemExit(
                        f"error: book {slug!r} has invalid event {ev!r} (need date YYYY-MM-DD and label)"
                    )
    return books


# ---------- File lock ----------

@contextlib.contextmanager
def scrape_lock(lock_path: Path | None = None):
    """Non-blocking exclusive lock to prevent overlapping cron runs."""
    path = lock_path or LOCK_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        try:
            yield True
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ---------- HTTP ----------

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update(HEADERS)
    return s


def make_goodreads_session():
    """Prefer curl_cffi (Chrome TLS fingerprint) for Goodreads if installed."""
    try:
        from curl_cffi import requests as cffi_requests  # type: ignore
        return cffi_requests.Session(impersonate="chrome")
    except Exception:
        return None


def fetch_with_retry_detail(url: str, session=None) -> FetchResult:
    getter = session.get if session is not None else requests.get
    last_err = "unknown"
    last_status = None
    for i in range(FETCH_ATTEMPTS):
        try:
            kwargs = {"timeout": 30}
            if session is None:
                kwargs["headers"] = HEADERS
            r = getter(url, **kwargs)
            last_status = r.status_code
            if r.status_code == 404:
                return FetchResult(None, "http-404", 404)
            # Only a real 200 counts. Goodreads serves its AWS WAF bot
            # challenge as HTTP 202 — raise_for_status() lets that through
            # and the challenge page then parses as "no data".
            if r.status_code == 200:
                return FetchResult(r, None, 200)
            if r.status_code == 202:
                last_err = "http-202-waf"
            else:
                last_err = f"http-{r.status_code}"
        except requests.Timeout:
            last_err = "timeout"
        except Exception as e:
            last_err = f"request-error:{type(e).__name__}"
        if i == FETCH_ATTEMPTS - 1:
            return FetchResult(None, last_err, last_status)
        time.sleep(FETCH_BACKOFF * (2 ** i))
    return FetchResult(None, last_err, last_status)


def fetch_with_retry(url: str, session=None):
    """Backwards-compatible wrapper returning Response or None."""
    return fetch_with_retry_detail(url, session=session).response


def is_amazon_captcha(html_text: str) -> bool:
    return any(marker in html_text for marker in CAPTCHA_MARKERS)


# ---------- Page scraping ----------

def get_amazon_data(url: str, session=None) -> dict | None:
    res = fetch_with_retry_detail(url, session=session)
    if res.response is None:
        return {"error": res.error or "amazon-fetch", "http_status": res.status_code}
    raw_bytes = res.response.content
    text_preview = raw_bytes.decode("utf-8", errors="ignore")
    if is_amazon_captcha(text_preview):
        return {"error": "amazon-captcha", "http_status": res.status_code}
    soup = BeautifulSoup(raw_bytes, "html.parser")
    data = {
        "amazon_review_count": get_amazon_review_count(soup),
        "amazon_star_rating": get_amazon_star_rating(soup),
        "amazon_price": get_amazon_price(soup),
        "rankings": get_all_rankings(soup),
        "http_status": res.status_code,
    }
    return data


def parse_serpapi_amazon_response(payload: dict) -> dict:
    """Normalize a SerpApi `engine=amazon_product` JSON response."""
    if not isinstance(payload, dict):
        return {"error": "serpapi-invalid-json"}
    if payload.get("error"):
        return {"error": f"serpapi:{payload['error']}"}

    pr = payload.get("product_results") or {}
    pd = payload.get("product_details") or {}

    raw_reviews = pr.get("reviews")
    if raw_reviews is None:
        raw_reviews = pd.get("reviews")
    review_count = None
    if raw_reviews is not None:
        try:
            review_count = str(int(str(raw_reviews).replace(",", "")))
        except (TypeError, ValueError):
            review_count = None

    raw_rating = pr.get("rating")
    if raw_rating is None:
        raw_rating = pd.get("rating")
    star_rating = None
    if raw_rating is not None:
        try:
            val = float(raw_rating)
            if 0.0 < val <= 5.0:
                star_rating = f"{val:.1f}"
        except (TypeError, ValueError):
            star_rating = None

    price = None
    raw_price = pr.get("extracted_price")
    if raw_price is not None:
        try:
            val = float(raw_price)
            if val > 0:
                price = f"{val:.2f}"
        except (TypeError, ValueError):
            price = None
    elif isinstance(pr.get("price"), str):
        m = re.search(r"\$\s*([\d,]+(?:\.\d{2})?)", pr["price"])
        if m:
            val = float(m.group(1).replace(",", ""))
            if val > 0:
                price = f"{val:.2f}"

    raw_bsr = pd.get("best_sellers_rank") or pr.get("bestsellers_rank") or []
    rankings = []
    seen = set()
    if isinstance(raw_bsr, list):
        for item in raw_bsr:
            if not isinstance(item, dict):
                continue
            text = item.get("text") or ""
            parsed = _extract_rankings_from_text(text) if text else []
            if not parsed and item.get("extracted_rank") is not None and item.get("link_text"):
                cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", str(item["link_text"]).strip()).strip()
                if cleaned:
                    parsed = [{"rank": str(int(item["extracted_rank"])), "category": cleaned}]
            for r in parsed:
                if r["category"] not in seen:
                    seen.add(r["category"])
                    rankings.append(r)

    return {
        "amazon_review_count": review_count,
        "amazon_star_rating": star_rating,
        "amazon_price": price,
        "rankings": rankings,
        "http_status": 200,
    }


def get_amazon_data_serpapi(url: str, api_key: str, session=None) -> dict:
    asin = extract_asin(url)
    if not asin:
        return {"error": "serpapi-missing-asin"}
    params = {
        "engine": "amazon_product",
        "asin": asin,
        "amazon_domain": extract_amazon_domain(url),
        "api_key": api_key,
    }
    getter = session.get if session is not None else requests.get
    last_err = "serpapi-fetch"
    last_status = None
    for i in range(FETCH_ATTEMPTS):
        try:
            r = getter(SERPAPI_ENDPOINT, params=params, timeout=45)
            last_status = r.status_code
            if r.status_code in (401, 403, 429):
                return {"error": f"serpapi-http-{r.status_code}", "http_status": r.status_code}
            if r.status_code == 200:
                data = parse_serpapi_amazon_response(r.json())
                data.setdefault("http_status", 200)
                return data
            last_err = f"serpapi-http-{r.status_code}"
        except requests.Timeout:
            last_err = "serpapi-timeout"
        except Exception as e:
            last_err = f"serpapi-error:{type(e).__name__}"
        if i < FETCH_ATTEMPTS - 1:
            time.sleep(FETCH_BACKOFF * (2 ** i))
    return {"error": last_err, "http_status": last_status}


def get_goodreads_data(url: str, session=None) -> dict | None:
    res = fetch_with_retry_detail(url, session=session)
    if res.response is None:
        return {"error": res.error or "goodreads-fetch", "http_status": res.status_code}
    soup = BeautifulSoup(res.response.content, "html.parser")
    return {
        "goodreads_ratings_count": get_goodreads_ratings_count(soup),
        "goodreads_reviews_count": get_goodreads_reviews_count(soup),
        "goodreads_avg_rating": get_goodreads_avg_rating(soup),
        "http_status": res.status_code,
    }


def get_amazon_review_count(soup):
    # Amazon exposes the canonical count in two dedicated elements. The
    # older approach (fuzzy regex against the whole `reviews-medley-widget`
    # text) collapsed adjacent numbers like "4 out of 5" + "53 global ratings"
    # into "4 out of 553 global ratings" and captured 553 instead of 53.
    try:
        el = soup.find(attrs={"data-hook": "total-review-count"})
        if el:
            m = re.search(r"(\d{1,3}(?:,\d{3})*)", el.get_text())
            if m:
                return m.group(1).replace(",", "")

        el = soup.find(id="acrCustomerReviewText")
        if el:
            m = re.search(r"(\d{1,3}(?:,\d{3})*)", el.get_text())
            if m:
                return m.group(1).replace(",", "")

        return None
    except Exception as e:
        print(f"Error extracting Amazon review count: {e}", file=sys.stderr)
        return None


def get_amazon_star_rating(soup) -> str | None:
    try:
        candidates = []
        el = soup.find(attrs={"data-hook": "rating-out-of-text"})
        if el:
            candidates.append(el.get_text())
        el = soup.find(id="acrPopover")
        if el and el.get("title"):
            candidates.append(el.get("title"))
        el = soup.find(attrs={"data-hook": "average-star-rating"})
        if el:
            candidates.append(el.get_text())
        for text in candidates:
            m = re.search(r"(\d(?:\.\d+)?)\s+out of\s+5", text, re.IGNORECASE)
            if m:
                val = float(m.group(1))
                if 0.0 < val <= 5.0:
                    return f"{val:.1f}"
        return None
    except Exception as e:
        print(f"Error extracting Amazon star rating: {e}", file=sys.stderr)
        return None


def get_amazon_price(soup) -> str | None:
    try:
        selectors = [
            "#corePriceDisplay_desktop_feature_div .a-price .a-offscreen",
            "#corePrice_feature_div .a-price .a-offscreen",
            "#apex_desktop .a-price .a-offscreen",
            "#tmmSwatches .swatchElement.selected .a-color-price",
            "#tmmSwatches .swatchElement.selected .slot-price",
        ]
        for sel in selectors:
            el = soup.select_one(sel)
            if el:
                m = re.search(r"\$\s*([\d,]+(?:\.\d{2})?)", el.get_text())
                if m:
                    val = float(m.group(1).replace(",", ""))
                    if val > 0:
                        return f"{val:.2f}"
        return None
    except Exception as e:
        print(f"Error extracting Amazon price: {e}", file=sys.stderr)
        return None


def get_goodreads_ratings_count(soup):
    try:
        span = soup.find("span", {"data-testid": "ratingsCount"})
        if span:
            match = re.search(r"([\d,]+)", span.get_text())
            if match:
                return str(int(match.group(1).replace(",", "")))
        return None
    except Exception as e:
        print(f"Error extracting Goodreads ratings count: {e}", file=sys.stderr)
        return None


def get_goodreads_reviews_count(soup):
    try:
        span = soup.find("span", {"data-testid": "reviewsCount"})
        if span:
            match = re.search(r"([\d,]+)", span.get_text())
            if match:
                return str(int(match.group(1).replace(",", "")))
        return None
    except Exception as e:
        print(f"Error extracting Goodreads reviews count: {e}", file=sys.stderr)
        return None


def get_goodreads_avg_rating(soup) -> str | None:
    try:
        el = soup.find("div", class_="RatingStatistics__rating")
        if el:
            m = re.search(r"(\d(?:\.\d+)?)", el.get_text())
            if m:
                val = float(m.group(1))
                if 0.0 < val <= 5.0:
                    return f"{val:.2f}"
        return None
    except Exception as e:
        print(f"Error extracting Goodreads avg rating: {e}", file=sys.stderr)
        return None


def _extract_rankings_from_text(rank_text: str) -> list[dict]:
    rankings = []
    rank_pattern = r"#([\d,]+)\s+in\s+([^#\n]+?)(?=\s*(?:#|\s*$))"
    for rank_num, category in re.findall(rank_pattern, rank_text, re.MULTILINE | re.IGNORECASE):
        cleaned = re.sub(r"\s*\([^)]*\)\s*$", "", category.strip())
        cleaned = re.sub(r"\s*See Top 100.*$", "", cleaned, flags=re.IGNORECASE)
        cleaned = " ".join(cleaned.split()).strip()
        if cleaned and rank_num and len(cleaned) < 100:
            rankings.append({
                "rank": rank_num.replace(",", ""),
                "category": cleaned,
            })
    seen = set()
    return [r for r in rankings if not (r["category"] in seen or seen.add(r["category"]))]


def get_all_rankings(soup):
    try:
        # 1. Check Amazon's canonical product-detail containers first.
        candidate_roots = []
        for cid in (
            "detailBulletsWrapper_feature_div",
            "productDetails_detailBullets_sections1",
            "SalesRank",
        ):
            el = soup.find(id=cid)
            if el is not None:
                candidate_roots.append(el)
        candidate_roots.append(soup)

        for root in candidate_roots:
            rank_section = root.find(string=lambda t: t and "Best Sellers Rank" in t)
            if not rank_section:
                continue

            # Walk up until the container actually includes "#N in ..." rank text
            # (and prefer the surrounding <li> or <tr> so sibling sub-ranks are included).
            container = rank_section.parent
            best_text = None
            for _ in range(6):
                if container is None:
                    break
                txt = container.get_text("\n")
                if re.search(r"#[\d,]+\s+in\s+", txt, re.IGNORECASE):
                    best_text = txt
                    if container.name in ("li", "tr", "div"):
                        break
                container = container.parent

            if best_text:
                parsed = _extract_rankings_from_text(best_text)
                if parsed:
                    return parsed
        return []
    except Exception as e:
        print(f"Error extracting rankings: {e}", file=sys.stderr)
        return []


# ---------- Signatures & persistence ----------

def _norm_count(v):
    if v in (None, "", "0", 0):
        return None
    return int(v) if isinstance(v, str) else v


def _norm_float(v):
    if v in (None, ""):
        return None
    try:
        val = float(v)
        return round(val, 2) if val > 0 else None
    except (TypeError, ValueError):
        return None


def entry_signature(entry: dict, has_goodreads: bool) -> tuple:
    # Sort rankings by category (not rank) — categories are the stable identifier;
    # sorting by rank causes false "no change" signatures when ranks cross.
    rankings = tuple(sorted(
        (r["category"], int(r["rank"]))
        for r in entry.get("rankings", [])
    ))
    base = (
        _norm_count(entry.get("amazon_review_count")),
        _norm_float(entry.get("amazon_star_rating")),
        _norm_float(entry.get("amazon_price")),
        rankings,
    )
    if has_goodreads:
        base = base + (
            _norm_count(entry.get("goodreads_ratings_count")),
            _norm_count(entry.get("goodreads_reviews_count")),
            _norm_float(entry.get("goodreads_avg_rating")),
        )
    return base


def _reference_entry_for_compare(entries: list[dict], compare_gr: bool) -> dict:
    """Build the previous-state view for change detection.

    If `entries[-1]` was recorded during a Goodreads outage (no GR fields) and
    Goodreads has now recovered, pull the last known Goodreads values from
    earlier in history so an unchanged Goodreads recovery doesn't append a
    spurious duplicate entry.
    """
    prev = entries[-1]
    if not compare_gr:
        return prev
    has_prev_gr = (
        prev.get("goodreads_ratings_count") is not None
        or prev.get("goodreads_reviews_count") is not None
    )
    if has_prev_gr:
        return prev
    for e in reversed(entries[:-1]):
        if e.get("goodreads_ratings_count") is not None or e.get("goodreads_reviews_count") is not None:
            merged = dict(prev)
            for k in ("goodreads_ratings_count", "goodreads_reviews_count", "goodreads_avg_rating"):
                if k in e:
                    merged[k] = e[k]
            return merged
    return prev


def load_envelope(slug: str, display_name: str) -> dict:
    path = DATA_DIR / f"{slug}.json"
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as e:
            raise ValueError(f"Corrupt JSON in {path}: {e}") from e
        if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
            raise ValueError(f"Invalid envelope structure in {path}")
        data["slug"] = slug
        data["display_name"] = display_name  # books.json is source of truth
        data.setdefault("last_successful_scrape", None)
        data.setdefault("last_goodreads_scrape", None)
        data.setdefault("last_error", None)
        data.setdefault("last_attempt_timestamp", None)
        data.setdefault("last_attempt_status", None)
        data.setdefault("consecutive_failures", 0)
        return data
    return {
        "slug": slug,
        "display_name": display_name,
        "last_successful_scrape": None,
        "last_goodreads_scrape": None,
        "last_error": None,
        "last_attempt_timestamp": None,
        "last_attempt_status": None,
        "consecutive_failures": 0,
        "entries": [],
    }


def write_atomic_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        mode="w", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
        delete=False, encoding="utf-8",
    )
    try:
        tmp.write(text)
        tmp.flush()
        os.fsync(tmp.fileno())
    except Exception:
        tmp.close()
        with contextlib.suppress(OSError):
            os.unlink(tmp.name)
        raise
    else:
        tmp.close()
    os.chmod(tmp.name, mode)
    os.replace(tmp.name, path)


def write_atomic(path: Path, data, mode: int = 0o644) -> None:
    write_atomic_text(path, json.dumps(data, indent=2, ensure_ascii=False), mode=mode)


# ---------- Alerting ----------

def send_alert_webhook(url: str, payload: dict, log: logging.Logger) -> None:
    try:
        r = requests.post(url, json=payload, timeout=10)
        log.info("alert", extra={"extra_fields": {
            "event": payload.get("event"), "slug": payload.get("slug"),
            "http_status": r.status_code,
        }})
    except Exception as e:
        log.warning("alert failed", extra={"extra_fields": {
            "event": payload.get("event"), "slug": payload.get("slug"),
            "error": str(e),
        }})


# ---------- Per-book scrape ----------

def scrape_book(
    book: dict,
    log: logging.Logger,
    *,
    session=None,
    gr_session=None,
    serpapi_key: str | None = None,
    alert_webhook: str | None = None,
    alert_threshold: int = DEFAULT_ALERT_THRESHOLD,
) -> None:
    slug = book["slug"]
    display_name = book["display_name"]
    has_goodreads = bool(book.get("goodreads_url"))
    now = now_iso()

    envelope = load_envelope(slug, display_name)
    prev_failures = int(envelope.get("consecutive_failures") or 0)
    envelope["last_attempt_timestamp"] = now

    data_path = DATA_DIR / f"{slug}.json"

    if serpapi_key:
        amazon_source = "serpapi"
        amazon_data = get_amazon_data_serpapi(book["amazon_url"], serpapi_key, session=session)
    else:
        amazon_source = "direct"
        amazon_data = get_amazon_data(book["amazon_url"], session=session) if session is not None else get_amazon_data(book["amazon_url"])
    az_error = None
    az_status = None
    if amazon_data is None:
        az_error = "amazon-fetch"
    elif amazon_data.get("error"):
        az_error = amazon_data["error"]
        az_status = amazon_data.get("http_status")
    elif not amazon_data.get("rankings"):
        az_error = "no-rankings"
        az_status = amazon_data.get("http_status")

    if az_error is not None:
        failures = prev_failures + 1
        envelope["last_attempt_status"] = "failed"
        envelope["last_error"] = f"Amazon scrape failed ({az_error})"
        envelope["consecutive_failures"] = failures
        write_atomic(data_path, envelope)
        log.info("scrape", extra={"extra_fields": {
            "slug": slug, "status": "failed", "reason": az_error,
            "source": amazon_source,
            "http_status": az_status, "consecutive_failures": failures,
        }})
        print(f"[{slug}] failed: {az_error} (streak={failures})")
        if alert_webhook and alert_threshold > 0 and failures == alert_threshold:
            send_alert_webhook(alert_webhook, {
                "event": "scrape_failed",
                "slug": slug,
                "display_name": display_name,
                "reason": az_error,
                "consecutive_failures": failures,
                "last_successful_scrape": envelope.get("last_successful_scrape"),
                "timestamp": now,
            }, log)
        return

    arc = amazon_data.get("amazon_review_count")
    # Absent review widget on a valid product page (rankings parsed) = 0 reviews,
    # not a scrape failure. New releases have no review element at all.
    if arc is None or arc == 0:
        arc = "0"

    new_entry = {
        "timestamp": now,
        "amazon_review_count": str(arc),
        "rankings": amazon_data.get("rankings"),
    }
    if amazon_data.get("amazon_star_rating"):
        new_entry["amazon_star_rating"] = amazon_data["amazon_star_rating"]
    if amazon_data.get("amazon_price"):
        new_entry["amazon_price"] = amazon_data["amazon_price"]

    gr_fetched = False
    gr_error = None
    gr_http_status = None
    if has_goodreads:
        gr_s = gr_session if gr_session is not None else session
        gr_data = get_goodreads_data(book["goodreads_url"], session=gr_s) if gr_s is not None else get_goodreads_data(book["goodreads_url"])
        if gr_data and not gr_data.get("error"):
            ratings = gr_data.get("goodreads_ratings_count")
            reviews = gr_data.get("goodreads_reviews_count")
            avg_rating = gr_data.get("goodreads_avg_rating")
            if ratings is not None:
                new_entry["goodreads_ratings_count"] = ratings
            if reviews is not None:
                new_entry["goodreads_reviews_count"] = reviews
            if avg_rating is not None:
                new_entry["goodreads_avg_rating"] = avg_rating
            gr_fetched = ratings is not None or reviews is not None
            gr_http_status = gr_data.get("http_status")
            if not gr_fetched:
                gr_error = "goodreads-no-counts"
        else:
            gr_error = (gr_data or {}).get("error", "goodreads-fetch")
            gr_http_status = (gr_data or {}).get("http_status")
        # Goodreads fetch failure is not a scrape-level failure — omit and move on.

    entries = envelope["entries"]
    # When Goodreads was configured but this run couldn't fetch it (bot
    # challenge, outage), compare on Amazon data alone: "unknown" is not a
    # change, and treating it as one fills the history with flip-flop
    # entries that alternately have and lack Goodreads fields.
    compare_gr = has_goodreads and gr_fetched
    new_sig = entry_signature(new_entry, compare_gr)
    wrote_entry = False
    if not entries:
        entries.append(new_entry)
        wrote_entry = True
    else:
        ref_entry = _reference_entry_for_compare(entries, compare_gr)
        if entry_signature(ref_entry, compare_gr) != new_sig:
            entries.append(new_entry)
            wrote_entry = True

    envelope["last_successful_scrape"] = now
    if gr_fetched:
        envelope["last_goodreads_scrape"] = now
    envelope["last_error"] = None
    envelope["last_attempt_status"] = "appended" if wrote_entry else "no-change"
    envelope["consecutive_failures"] = 0
    envelope["entries"] = entries

    write_atomic(data_path, envelope)

    if alert_webhook and alert_threshold > 0 and prev_failures >= alert_threshold:
        send_alert_webhook(alert_webhook, {
            "event": "scrape_recovered",
            "slug": slug,
            "display_name": display_name,
            "previous_failures": prev_failures,
            "timestamp": now,
        }, log)

    gr_status = "n/a"
    if has_goodreads:
        gr_status = "yes" if gr_fetched else f"FAILED({gr_error})"

    log.info("scrape", extra={"extra_fields": {
        "slug": slug, "status": "success", "wrote_entry": wrote_entry,
        "reason": "appended" if wrote_entry else "no-change",
        "source": amazon_source,
        "goodreads": "yes" if gr_fetched else ("n/a" if not has_goodreads else "failed"),
        "goodreads_error": gr_error,
        "goodreads_http_status": gr_http_status,
    }})
    print(f"[{slug}] {'appended' if wrote_entry else 'no-change'}: "
          f"reviews={arc} rankings={len(new_entry['rankings'])} goodreads={gr_status}")


# ---------- Dashboard payload & aggregation ----------

def _safe_json_for_script(obj) -> str:
    """Serialize compact JSON safe for direct embedding inside <script> tags."""
    raw = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
           .replace("<!--", "<\\!--")
           .replace("\u2028", "\\u2028")
           .replace("\u2029", "\\u2029")
    )


def aggregate_entries_daily(entries: list[dict]) -> list[dict]:
    """Collapse raw entries to one entry per calendar day (latest of the day),
    carrying forward the latest non-null Goodreads / star / price fields from
    earlier scrapes on that same day so transient WAF failures don't punch
    holes in daily charts."""
    by_day: dict[str, list[dict]] = {}
    for e in entries:
        if e.get("amazon_review_count") in (None, ""):
            continue
        day = timestamp_date_key(e.get("timestamp"))
        if day is None:
            continue
        by_day.setdefault(day, []).append(e)

    daily = []
    for day in sorted(by_day.keys()):
        day_entries = sorted(by_day[day], key=lambda x: x.get("timestamp", ""))
        winner = dict(day_entries[-1])
        # Backfill Goodreads / star / price from earlier same-day scrapes if missing.
        for field in (
            "goodreads_ratings_count",
            "goodreads_reviews_count",
            "goodreads_avg_rating",
            "amazon_star_rating",
            "amazon_price",
        ):
            if winner.get(field) is None:
                for prev in reversed(day_entries[:-1]):
                    if prev.get(field) is not None:
                        winner[field] = prev[field]
                        break
        daily.append(winner)
    return daily


def compute_best_rankings(entries: list[dict]) -> dict[str, dict]:
    """Compute exact all-time best rank per category across ALL raw entries."""
    best: dict[str, dict] = {}
    for e in entries:
        ts = e.get("timestamp")
        for r in e.get("rankings") or []:
            cat = r.get("category")
            try:
                rank = int(r["rank"])
            except (KeyError, TypeError, ValueError):
                continue
            if cat and (cat not in best or rank < best[cat]["rank"]):
                best[cat] = {"rank": rank, "timestamp": ts}
    return best


def find_latest_goodreads(entries: list[dict]) -> dict | None:
    for e in reversed(entries):
        if e.get("goodreads_ratings_count") is not None or e.get("goodreads_reviews_count") is not None:
            return {
                "timestamp": e.get("timestamp"),
                "goodreads_ratings_count": e.get("goodreads_ratings_count"),
                "goodreads_reviews_count": e.get("goodreads_reviews_count"),
                "goodreads_avg_rating": e.get("goodreads_avg_rating"),
            }
    return None


def build_dashboard_payload(book: dict, envelope: dict) -> dict:
    """Build a compact, exact payload for a single book's dashboard."""
    raw_entries = envelope.get("entries") or []
    daily = aggregate_entries_daily(raw_entries)
    latest_gr = find_latest_goodreads(raw_entries)
    last_gr_ts = envelope.get("last_goodreads_scrape") or (latest_gr["timestamp"] if latest_gr else None)

    return {
        "slug": book["slug"],
        "display_name": book["display_name"],
        "amazon_url": book.get("amazon_url"),
        "goodreads_url": book.get("goodreads_url"),
        "pub_date": book.get("pub_date"),
        "events": book.get("events") or [],
        "last_successful_scrape": envelope.get("last_successful_scrape"),
        "last_goodreads_scrape": last_gr_ts,
        "last_error": envelope.get("last_error"),
        "last_attempt_timestamp": envelope.get("last_attempt_timestamp"),
        "last_attempt_status": envelope.get("last_attempt_status"),
        "consecutive_failures": int(envelope.get("consecutive_failures") or 0),
        "total_raw_entries": len(raw_entries),
        "latest_entry": raw_entries[-1] if raw_entries else None,
        "latest_goodreads": latest_gr,
        "best_rankings": compute_best_rankings(raw_entries),
        "daily_entries": daily,
    }


def _find_rank(entry: dict | None, category: str) -> int | None:
    if not entry:
        return None
    for r in entry.get("rankings") or []:
        if r.get("category") == category:
            try:
                return int(r["rank"])
            except (KeyError, TypeError, ValueError):
                return None
    return None


def _entry_n_days_ago(daily: list[dict], days: int) -> dict | None:
    if len(daily) < 2:
        return None
    latest_dt = parse_timestamp(daily[-1].get("timestamp"))
    if latest_dt is None:
        return None
    target_ts = latest_dt.timestamp() - days * 86400
    candidate = None
    for e in daily[:-1]:
        dt = parse_timestamp(e.get("timestamp"))
        if dt is None:
            continue
        if dt.tzinfo is None and latest_dt.tzinfo is not None:
            dt = dt.replace(tzinfo=latest_dt.tzinfo)
        elif dt.tzinfo is not None and latest_dt.tzinfo is None:
            dt = dt.replace(tzinfo=None)
        if dt.timestamp() <= target_ts:
            candidate = e
        else:
            break
    return candidate


def build_index_payload(books: list[dict]) -> dict:
    summaries = []
    for b in books:
        slug = b["slug"]
        data_path = DATA_DIR / f"{slug}.json"
        item = {
            "slug": slug,
            "display_name": b["display_name"],
            "amazon_url": b.get("amazon_url"),
            "goodreads_url": b.get("goodreads_url"),
            "pub_date": b.get("pub_date"),
            "has_data": False,
            "last_successful_scrape": None,
            "last_goodreads_scrape": None,
            "last_error": None,
            "consecutive_failures": 0,
            "books_rank": None,
            "books_rank_7d_delta": None,
            "books_rank_30d_delta": None,
            "best_books_rank": None,
            "amazon_review_count": None,
            "amazon_review_30d_delta": None,
            "amazon_star_rating": None,
            "amazon_price": None,
            "goodreads_ratings_count": None,
            "goodreads_reviews_count": None,
            "goodreads_avg_rating": None,
            "books_series": [],
        }
        if data_path.exists():
            try:
                env = load_envelope(slug, b["display_name"])
            except ValueError as e:
                item["last_error"] = str(e)
                summaries.append(item)
                continue

            raw = env.get("entries") or []
            daily = aggregate_entries_daily(raw)
            latest = raw[-1] if raw else None
            latest_gr = find_latest_goodreads(raw)
            best = compute_best_rankings(raw)

            cur_books = _find_rank(latest, "Books")
            cur_reviews = _norm_count(latest.get("amazon_review_count")) if latest else None
            if latest and latest.get("amazon_review_count") in ("0", 0):
                cur_reviews = 0

            e7 = _entry_n_days_ago(daily, 7)
            e30 = _entry_n_days_ago(daily, 30)
            r7 = _find_rank(e7, "Books")
            r30 = _find_rank(e30, "Books")
            rev30 = None
            if e30 is not None and e30.get("amazon_review_count") not in (None, ""):
                try:
                    rev30 = int(e30["amazon_review_count"])
                except ValueError:
                    rev30 = None

            series = []
            for d in daily:
                day = timestamp_date_key(d.get("timestamp"))
                rk = _find_rank(d, "Books")
                if day and rk is not None:
                    series.append([day, rk])

            item.update({
                "has_data": True,
                "last_successful_scrape": env.get("last_successful_scrape"),
                "last_goodreads_scrape": env.get("last_goodreads_scrape") or (latest_gr["timestamp"] if latest_gr else None),
                "last_error": env.get("last_error"),
                "consecutive_failures": int(env.get("consecutive_failures") or 0),
                "books_rank": cur_books,
                # Positive delta = rank improved (moved toward #1)
                "books_rank_7d_delta": (r7 - cur_books) if (cur_books is not None and r7 is not None) else None,
                "books_rank_30d_delta": (r30 - cur_books) if (cur_books is not None and r30 is not None) else None,
                "best_books_rank": best["Books"]["rank"] if "Books" in best else None,
                "amazon_review_count": cur_reviews,
                "amazon_review_30d_delta": (cur_reviews - rev30) if (cur_reviews is not None and rev30 is not None) else None,
                "amazon_star_rating": latest.get("amazon_star_rating") if latest else None,
                "amazon_price": latest.get("amazon_price") if latest else None,
                "goodreads_ratings_count": latest_gr.get("goodreads_ratings_count") if latest_gr else None,
                "goodreads_reviews_count": latest_gr.get("goodreads_reviews_count") if latest_gr else None,
                "goodreads_avg_rating": latest_gr.get("goodreads_avg_rating") if latest_gr else None,
                "books_series": series,
            })
        summaries.append(item)

    return {
        "generated_at": now_iso(),
        "books": summaries,
    }


# ---------- Dashboard generation ----------

def generate_book_dashboard(book: dict, output_dir: Path) -> bool:
    slug = book["slug"]
    data_path = DATA_DIR / f"{slug}.json"
    if not data_path.exists():
        return False
    envelope = load_envelope(slug, book["display_name"])
    payload = build_dashboard_payload(book, envelope)
    template = TEMPLATE_FILE.read_text(encoding="utf-8")
    html = template.replace("{{DATA_PLACEHOLDER}}", _safe_json_for_script(payload))
    dest = output_dir / slug / "index.html"
    write_atomic_text(dest, html, mode=0o644)
    return True


def generate_top_index(books: list[dict], output_dir: Path) -> None:
    if INDEX_TEMPLATE_FILE.exists():
        payload = build_index_payload(books)
        template = INDEX_TEMPLATE_FILE.read_text(encoding="utf-8")
        html = template.replace("{{INDEX_DATA_PLACEHOLDER}}", _safe_json_for_script(payload))
        write_atomic_text(output_dir / "index.html", html, mode=0o644)
        return

    # Minimal escaped fallback if index_template.html is absent
    rows = []
    for b in books:
        slug = b["slug"]
        name = html_lib.escape(b["display_name"])
        if (DATA_DIR / f"{slug}.json").exists():
            rows.append(f'      <li><a href="{slug}/">{name}</a></li>')
        else:
            rows.append(f'      <li>{name} <em>(pending first scrape)</em></li>')

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Book Tracking</title>
</head>
<body>
  <h1>Tracked Books</h1>
  <ul>
{chr(10).join(rows)}
  </ul>
</body>
</html>
"""
    write_atomic_text(output_dir / "index.html", html, mode=0o644)


# ---------- Status CLI ----------

def print_status_table(books: list[dict]) -> int:
    now = datetime.now().astimezone()
    header = f"{'SLUG':<18} {'STATE':<8} {'SCRAPED':<10} {'GR':<10} {'BOOKS':>9} {'REVIEWS':>8} {'ENTRIES':>8}"
    print(header)
    print("-" * len(header))
    for b in books:
        slug = b["slug"]
        path = DATA_DIR / f"{slug}.json"
        if not path.exists():
            print(f"{slug:<18} {'pending':<8} {'never':<10} {'-':<10} {'-':>9} {'-':>8} {'0':>8}")
            continue
        try:
            env = load_envelope(slug, b["display_name"])
        except ValueError as e:
            print(f"{slug:<18} {'CORRUPT':<8} {'-':<10} {'-':<10} {'-':>9} {'-':>8} {'-':>8}  {e}")
            continue
        entries = env.get("entries") or []
        latest = entries[-1] if entries else None
        latest_gr = find_latest_goodreads(entries)
        gr_ts = env.get("last_goodreads_scrape") or (latest_gr["timestamp"] if latest_gr else None)
        books_rk = _find_rank(latest, "Books")
        rev = latest.get("amazon_review_count") if latest else None
        fails = int(env.get("consecutive_failures") or 0)
        state = f"fail({fails})" if fails else "ok"
        books_str = f"#{books_rk:,}" if books_rk is not None else "-"
        rev_str = str(rev) if rev is not None else "-"
        gr_str = format_age(gr_ts, now) if b.get("goodreads_url") else "n/a"
        print(
            f"{slug:<18} {state:<8} {format_age(env.get('last_successful_scrape'), now):<10} "
            f"{gr_str:<10} {books_str:>9} {rev_str:>8} {len(entries):>8}"
        )
    return 0


# ---------- Main ----------

def main() -> int:
    load_dotenv()

    parser = argparse.ArgumentParser(description="Amazon Book Ranking Tracker")
    parser.add_argument("--output-dir", "-o", default=".",
                        help="Output directory for dashboards (default: current directory)")
    parser.add_argument("--skip-scrape", action="store_true",
                        help="Skip scraping; regenerate dashboards from existing data only")
    parser.add_argument("--book", action="append", dest="books", metavar="SLUG",
                        help="Limit scraping/rendering to specific book slug(s) (repeatable)")
    parser.add_argument("--status", action="store_true",
                        help="Print health and latest metrics for all configured books and exit")
    parser.add_argument("--serpapi-key", default=os.environ.get("SERPAPI_API_KEY"),
                        help="SerpApi API key for Amazon product data (defaults to SERPAPI_API_KEY env/.env)")
    parser.add_argument("--alert-webhook", default=os.environ.get("ALERT_WEBHOOK_URL"),
                        help="Webhook URL to POST when a book reaches --alert-threshold consecutive failures")
    parser.add_argument("--alert-threshold", type=int, default=DEFAULT_ALERT_THRESHOLD,
                        help=f"Consecutive Amazon failures before alerting (default: {DEFAULT_ALERT_THRESHOLD})")
    args = parser.parse_args()

    all_books = load_books()

    if args.status:
        return print_status_table(all_books)

    if args.books:
        by_slug = {b["slug"]: b for b in all_books}
        unknown = [s for s in args.books if s not in by_slug]
        if unknown:
            raise SystemExit(f"error: unknown book slug(s): {', '.join(unknown)}")
        target_books = [by_slug[s] for s in dict.fromkeys(args.books)]
    else:
        target_books = all_books

    log = get_logger()
    output_dir = Path(args.output_dir).resolve()

    if not args.skip_scrape:
        with scrape_lock() as acquired:
            if not acquired:
                log.info("scrape skipped", extra={"extra_fields": {"reason": "lock-busy"}})
                print("Another scrape is already running; exiting.", file=sys.stderr)
                return 0
            session = make_session()
            gr_session = make_goodreads_session()
            try:
                for i, book in enumerate(target_books):
                    try:
                        scrape_book(
                            book,
                            log,
                            session=session,
                            gr_session=gr_session,
                            serpapi_key=args.serpapi_key,
                            alert_webhook=args.alert_webhook,
                            alert_threshold=args.alert_threshold,
                        )
                    except Exception as e:
                        log.exception("scrape crash", extra={"extra_fields": {"slug": book["slug"]}})
                        print(f"[{book['slug']}] crash: {e}", file=sys.stderr)
                    if i < len(target_books) - 1:
                        time.sleep(INTER_BOOK_DELAY)
            finally:
                session.close()
                if gr_session is not None:
                    with contextlib.suppress(Exception):
                        gr_session.close()

    for book in target_books:
        try:
            if generate_book_dashboard(book, output_dir):
                print(f"[{book['slug']}] dashboard: {output_dir}/{book['slug']}/index.html")
        except Exception as e:
            log.exception("dashboard crash", extra={"extra_fields": {"slug": book["slug"]}})
            print(f"[{book['slug']}] dashboard error: {e}", file=sys.stderr)

    generate_top_index(all_books, output_dir)
    print(f"Top-level index: {output_dir}/index.html")
    return 0


if __name__ == "__main__":
    sys.exit(main())
