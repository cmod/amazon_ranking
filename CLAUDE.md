# CLAUDE.md

Guidance for coding agents working in this repository.

## Project Overview

Multi-book Amazon + Goodreads ranking and review tracker written in Python, generating static HTML dashboards with Chart.js. Runs on a daily cron job (`15 6 * * *` JST) in production (`45.55.137.82:/var/www/amazon_ranking`, outputting static HTML to `/var/www/specialprojects.jp/public_html/amazon`).

## Architecture

- **`amazon.py`**: Single-file scraper, persistence layer, payload builder, and CLI.
  - `load_books()`: Reads and validates `books.json` (`slug`, `display_name`, `amazon_url`, optional `goodreads_url`, `pub_date`, `events`).
  - `get_amazon_data_serpapi()` / `parse_serpapi_amazon_response()`: Primary Amazon backend when `SERPAPI_API_KEY` is set (loaded from env or gitignored `.env` via `load_dotenv()`). Fetches `engine=amazon_product` JSON (ranks, review count, star rating, price).
  - `fetch_with_retry_detail()` / `get_amazon_data()` / `get_goodreads_data()`: Direct HTTP fallback + Goodreads scraper; reuses a `requests.Session()` (plus optional `curl_cffi` session for Goodreads if installed). Only HTTP 200 counts (Goodreads serves AWS WAF challenges as HTTP 202). Detects Amazon CAPTCHA pages and logs structured failure reasons.
  - Extractors: `get_amazon_review_count()`, `get_amazon_star_rating()`, `get_amazon_price()`, `get_all_rankings()`, `get_goodreads_ratings_count()`, `get_goodreads_reviews_count()`, `get_goodreads_avg_rating()`.
  - Write-on-change persistence: `entry_signature()` + `_reference_entry_for_compare()` prevent both duplicate entries and Goodreads WAF flap noise. `load_envelope()` raises `ValueError` on corrupt JSON rather than wiping history. `write_atomic()` / `write_atomic_text()` write atomically with `0o644` permissions.
  - `scrape_lock()`: Non-blocking `fcntl.flock` on `data/.scrape.lock` prevents overlapping cron runs.
  - `build_dashboard_payload()` / `build_index_payload()`: Pre-aggregates daily chart points (carrying forward same-day Goodreads values) while computing exact all-time best ranks across all raw entries, keeping embedded HTML payloads compact (~90 KB instead of multi-MB) and script-tag safe (`_safe_json_for_script()`).
  - `generate_book_dashboard()` / `generate_top_index()`: Renders `{output_dir}/{slug}/index.html` and `{output_dir}/index.html`.
- **`books.json`**: Source of truth for tracked books and optional `pub_date` / `events` milestones.
- **`dashboard_template.html`**: Per-book dashboard template (`{{DATA_PLACEHOLDER}}`). Supports both pre-aggregated payloads and raw envelopes; includes time-range controls, dynamic log/linear toggles, 7-day moving average, event annotations, combined sub-category chart, and timezone-aware scrape badges.
- **`index_template.html`**: Multi-book overview template (`{{INDEX_DATA_PLACEHOLDER}}`) with summary cards, 90-day SVG sparklines, and cross-book comparison chart (calendar date or days since `pub_date`).
- **`test_amazon.py`**: Unit + offline headless Chrome smoke tests.
- **`scripts/`**: Historical one-shot migration/cleanup scripts (`migrate_history.py`, `clean_goodreads_data.py`).
- **`data/`** (gitignored): Per-book envelopes (`data/<slug>.json`), rotating JSONL log (`data/scrape_log.jsonl`), and `.scrape.lock`.

## Development Commands

```bash
# Run full test suite (unit + headless Chrome smoke tests)
./venv/bin/python -m unittest test_amazon.py -v

# Check status of all tracked books
./venv/bin/python amazon.py --status

# Regenerate dashboards from existing data into a temp dir
./venv/bin/python amazon.py --skip-scrape -o /tmp/amazon_preview

# Scrape & render a single book
./venv/bin/python amazon.py --book tbot -o /tmp/amazon_preview
```

## Key Conventions

- Always store offset-aware ISO-8601 timestamps (`now_iso()`) for new data so browser staleness badges are timezone-accurate; keep legacy `"YYYY-MM-DD HH:MM:SS"` parsing intact for historical entries.
- Never use raw `innerHTML` with scraped strings (`ranking.category`, `last_error`, `display_name`).
- Always use `write_atomic` / `write_atomic_text` with `0o644` permissions so web servers (`www-data`) can read generated files.
- Keep `TestLoadBooksValidation` isolated in `TemporaryDirectory` — never mutate the repo's `books.json` in tests.
- When editing `dashboard_template.html` or `index_template.html`, verify with `TestDashboardSmoke` (real headless Chrome).
