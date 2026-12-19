# Amazon & Goodreads Book Ranking Tracker

Track Amazon Best Sellers Ranks, review counts, star ratings, prices, and Goodreads ratings/reviews across multiple books, generating lightweight static dashboards with Chart.js.

## Features

- **Multi-Book Support**: Configure any number of books in `books.json` — no code edits required.
- **Write-on-Change History**: Runs on a daily cron cadence while only appending entries when rankings, review counts, ratings, or prices actually change.
- **Amazon + Goodreads Metrics**: Captures overall `Books` rank, all sub-category rankings, Amazon review count, star rating, price, plus optional Goodreads ratings count, reviews count, and average rating.
- **Interactive Per-Book Dashboards**:
  - Time-range switcher (`30D`, `90D`, `1Y`, `All`) on a calendar-continuous X-axis.
  - Inverted ranking axes (higher = better) with dynamic log/linear scaling and per-chart scale toggles.
  - 7-day moving average overlays, combined sub-category chart, and optional milestone event annotations.
  - Exact all-time best rankings (computed across all intraday scrapes) and 7d/30d trend deltas.
  - Colorblind-safe Okabe-Ito palette and timezone-aware scrape health badges.
- **Top-Level Overview Page (`index.html`)**: Summary cards for every book with health dots, current/best rank, deltas, 90-day SVG sparklines, and a cross-book comparison chart (alignable by calendar date or days since `pub_date`).
- **Operational Safety**: Non-blocking `flock` cron overlap protection, atomic `0644` file writes, corrupt-JSON safeguards, rotating JSONL scrape logs (`data/scrape_log.jsonl`), CAPTCHA / AWS WAF diagnostics, and optional webhook alerts.

## Quick Start

1. **Install Dependencies**
   ```bash
   python3 -m venv venv
   ./venv/bin/pip install -r requirements.txt
   ```
   *(Optional)* If Goodreads serves AWS WAF challenges (`HTTP 202`) to `requests`, install `curl_cffi` (`./venv/bin/pip install curl_cffi`); `amazon.py` will automatically use it for Goodreads requests when present.

2. **Configure Books (`books.json`)**
   ```json
   {
     "books": [
       {
         "slug": "tbot",
         "display_name": "Things Become Other Things",
         "amazon_url": "https://www.amazon.com/dp/0593732545",
         "goodreads_url": "https://www.goodreads.com/book/show/217245583",
         "pub_date": "2025-06-10",
         "events": [
           { "date": "2025-06-10", "label": "Pub day" }
         ]
       }
     ]
   }
   ```
   - `slug` (required): lowercase `^[a-z0-9-]+$`, used for `data/{slug}.json` and `{output_dir}/{slug}/index.html`. Treat slugs as immutable once created.
   - `display_name` & `amazon_url` (required).
   - `goodreads_url`, `pub_date` (`YYYY-MM-DD`), and `events` (`[{date, label}]`) are all optional.

3. **Run the Tracker**
   ```bash
   # Scrape all books and generate dashboards into ./public
   ./venv/bin/python amazon.py --output-dir ./public

   # Regenerate dashboards from existing data without scraping
   ./venv/bin/python amazon.py --skip-scrape --output-dir ./public

   # Scrape/render a single book
   ./venv/bin/python amazon.py --book tbot --output-dir ./public

   # Print terminal health & metrics summary for all books
   ./venv/bin/python amazon.py --status
   ```

## CLI Options

| Flag | Description |
|---|---|
| `-o`, `--output-dir DIR` | Output directory for `index.html` and `{slug}/index.html` (default: `.`) |
| `--skip-scrape` | Skip HTTP requests; regenerate dashboards from existing `data/*.json` |
| `--book SLUG` | Limit scraping & per-book rendering to specific slug(s) (repeatable) |
| `--status` | Print a status table (health, scrape age, GR age, Books rank, reviews, entry count) and exit |
| `--serpapi-key KEY` | Use SerpApi (`engine=amazon_product`) for Amazon data. Automatically reads `SERPAPI_API_KEY` from env or gitignored `.env` |
| `--alert-webhook URL` | POST JSON alert when a book hits `--alert-threshold` consecutive Amazon failures (and on recovery). Also reads `ALERT_WEBHOOK_URL` env var |
| `--alert-threshold N` | Consecutive Amazon failures before firing alert (default: `4`) |

## Cron Deployment

Put `SERPAPI_API_KEY=...` in a gitignored `.env` file (`chmod 600 .env`) so Amazon data is fetched cleanly via SerpApi's `amazon_product` endpoint (5 books × 1/day = 150/250 free calls/month).

```cron
15 6 * * * cd /var/www/amazon_ranking && ./venv/bin/python amazon.py --output-dir /var/www/specialprojects.jp/public_html/amazon
```

- Overlapping cron runs exit cleanly via `data/.scrape.lock`.
- Removing a book from `books.json` removes it from `index.html` immediately without deleting its historical `data/{slug}.json`.

## Testing

```bash
./venv/bin/python -m unittest test_amazon.py -v
```

Includes HTML extraction tests, signature & Goodreads-flap tests, persistence/lock/XSS safety tests, and offline headless Chrome smoke tests for both `dashboard_template.html` and `index_template.html`.

## File Structure

```
amazon_ranking/
├── amazon.py                 # Scraper, persistence, payload builder, CLI
├── books.json                # Book configuration
├── dashboard_template.html   # Per-book interactive dashboard template
├── index_template.html       # Top-level multi-book overview template
├── test_amazon.py            # Unit + headless Chrome smoke tests
├── requirements.txt          # Python dependencies
├── scripts/                  # Historical one-shot migration/cleanup scripts
└── data/                     # Runtime data (gitignored)
    ├── <slug>.json           # Per-book canonical history envelope
    ├── scrape_log.jsonl      # Rotating structured scrape log
    └── .scrape.lock          # Cron overlap lockfile
```
