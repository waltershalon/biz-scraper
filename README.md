# biz-scraper

A Streamlit-based local business discovery tool that scrapes Google Maps using Playwright — no API keys required.

![Python](https://img.shields.io/badge/Python-3.10+-blue)
![Streamlit](https://img.shields.io/badge/Streamlit-1.28+-red)
![License](https://img.shields.io/badge/License-MIT-green)

## Features

- **Google Maps Scraping** — Search for businesses by category and location using headless Chromium
- **Interactive Map Selection** — Draw a rectangle on a map to define your search area, with automatic grid subdivision for large regions
- **Website Enrichment** — Crawl discovered business websites to extract contact emails and social media links
- **Job Queue** — Queue multiple searches with persistent status tracking (pending, running, complete, paused, failed)
- **Dashboard** — Real-time metrics, map visualization with markers, and data filtering
- **Export** — Download results as CSV or Excel
- **Rate Limiting** — Configurable delays with jitter and daily budget caps
- **CAPTCHA Detection** — Automatically pauses when Google blocks requests
- **Anti-Detection** — Rotating user agents, viewport randomization, and human-like interaction delays

## Screenshot

After launching, the Streamlit UI provides a sidebar for creating search jobs and a main dashboard for viewing results on a map or table.

## Getting Started

### Prerequisites

- Python 3.10+

### Installation

```bash
# Clone the repository
git clone https://github.com/waltershalon/biz-scrapper.git
cd biz-scrapper

# Create a virtual environment
python -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Install Playwright browsers (Chromium)
playwright install chromium
```

### Run

```bash
streamlit run app.py
```

The app will open in your browser at `http://localhost:8501`.

## Usage

1. **Create a search job** — Enter a business category (e.g. "plumber") and a location (e.g. "Austin, TX") in the sidebar, or draw a rectangle on the map
2. **Add to queue** — Click "Add to Queue" to schedule the search
3. **Process** — The background worker automatically picks up pending jobs
4. **View results** — Switch between table and map views, apply filters (no website, has email, low rating, not enriched)
5. **Enrich** — Click "Enrich All" to crawl business websites for emails and social links
6. **Export** — Download filtered results as CSV or Excel

## Project Structure

```
biz-scraper/
├── app.py               # Streamlit UI and job orchestration
├── requirements.txt     # Python dependencies
├── .env.example         # Example environment variables
├── core/
│   ├── discovery.py     # Google Maps Playwright scraper
│   ├── enrichment.py    # Website crawler for emails & socials
│   ├── storage.py       # SQLite persistence layer
│   ├── stealth.py       # Anti-detection (user agents, viewports, delays)
│   └── throttle.py      # Rate limiter with jitter and backoff
└── utils/
    └── config.py        # Default configuration values
```

## Configuration

All defaults are set in `utils/config.py` and can be adjusted via the Streamlit sidebar at runtime:

| Setting | Default | Description |
|---------|---------|-------------|
| Scrape Delay | 10s | Seconds between Google Maps page loads |
| Daily Budget | 1,440 | Max scrape actions per day |
| Enrichment Delay | 3s | Seconds between website enrichment requests |
| Scroll Iterations | 3 | How many times to scroll the results panel (~20 results each) |
| Headless | true | Run Chromium without a visible window |

## Disclaimer

This tool is intended for educational and research purposes. Web scraping may violate the terms of service of the websites being scraped. Use responsibly, respect rate limits, and comply with all applicable laws and website terms of service. The authors are not responsible for any misuse.

## License

MIT
