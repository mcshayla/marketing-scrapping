# Request timing
REQUEST_DELAY: float = 2.0          # seconds between HTTP requests
REQUEST_TIMEOUT: int = 15           # seconds before giving up on requests
PLAYWRIGHT_TIMEOUT: int = 20_000    # milliseconds for Playwright page load

# DuckDuckGo defaults
MAX_RESULTS_PER_QUERY: int = 30     # default; can be overridden per-query in queries.txt

# HTTP identity
USER_AGENT: str = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Storage
DB_FILE: str = "scraper.db"

# Pages with fewer visible characters than this are treated as JS-rendered
MIN_PAGE_TEXT_LENGTH: int = 500
