"""
scraper.py — pull pending URLs from the database, scrape contacts, save results.

Usage
-----
  python scraper.py                 # process all pending URLs
  python scraper.py --limit 20      # stop after 20 URLs
  python scraper.py --stats         # print queue/contact counts and exit
"""

import argparse
import logging
import re
import time
from typing import Optional
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup, Tag

import db
from config import (
    MIN_PAGE_TEXT_LENGTH,
    PLAYWRIGHT_TIMEOUT,
    REQUEST_DELAY,
    REQUEST_TIMEOUT,
    USER_AGENT,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ── constants ─────────────────────────────────────────────────────────────────

EMAIL_RE = re.compile(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b")

_TITLE_KW = re.compile(
    r"\b(athletic\s+director|head\s+coach|assistant\s+coach|"
    r"director\s+of\s+athletics|coach|coordinator|administrator|"
    r"manager|principal|superintendent|dean|advisor|trainer|"
    r"instructor|president|vice\s+president|secretary|staff)\b",
    re.IGNORECASE,
)

_NAME_RE = re.compile(
    r"^[A-Z][a-z]+"                                         # first name
    r"(?:\s+[A-Z]\.?)?"                                     # optional middle initial
    r"\s+[A-Z][a-z]+"                                       # last name
    r"(?:\s+(?:[A-Z][a-z]+|Jr\.?|Sr\.?|II|III|IV))?$"      # optional suffix
)

# Local-parts that almost never belong to a real person
_SKIP_LOCALS = {
    "noreply", "no-reply", "donotreply", "do-not-reply",
    "support", "info", "webmaster", "postmaster", "abuse",
    "spam", "admin", "help", "contact", "sales", "marketing",
    "hello", "newsletter", "unsubscribe", "privacy",
}

# Domains whose pages rarely contain staff emails worth collecting
_SKIP_DOMAINS = {
    "facebook.com", "twitter.com", "x.com", "instagram.com",
    "linkedin.com", "youtube.com", "tiktok.com", "pinterest.com",
    "reddit.com", "google.com", "bing.com", "yahoo.com",
    "wikipedia.org", "wikimedia.org", "amazon.com", "ebay.com",
}

_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# ── URL filtering ─────────────────────────────────────────────────────────────

def _should_skip(url: str) -> bool:
    try:
        netloc = urlparse(url).netloc.lower().lstrip("www.")
        return any(netloc == d or netloc.endswith("." + d) for d in _SKIP_DOMAINS)
    except Exception:
        return False


# ── HTTP fetching ─────────────────────────────────────────────────────────────

def _fetch_requests(url: str) -> Optional[str]:
    try:
        resp = requests.get(url, headers=_HEADERS, timeout=REQUEST_TIMEOUT, allow_redirects=True)
        resp.raise_for_status()
        ct = resp.headers.get("Content-Type", "")
        if "text/html" not in ct and "text/plain" not in ct:
            log.debug("Skipping non-HTML content-type %r for %s", ct, url)
            return None
        return resp.text
    except requests.RequestException as exc:
        log.debug("requests failed for %s: %s", url, exc)
        return None


def _is_js_rendered(html: str) -> bool:
    """Return True when the page appears to need JavaScript to populate content."""
    if not html:
        return True
    soup = BeautifulSoup(html, "html.parser")
    text = soup.get_text(separator=" ", strip=True)
    if len(text) < MIN_PAGE_TEXT_LENGTH:
        return True
    # Empty SPA shell (React / Next / Nuxt root with no server-side content)
    if soup.body:
        spa_roots = soup.body.find_all("div", id=re.compile(r"^(root|app|__next|__nuxt)$"))
        if spa_roots and len(text) < 1_000:
            return True
    return False


def _fetch_playwright(url: str) -> Optional[str]:
    try:
        from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright
    except ImportError:
        log.warning("playwright not installed — skipping JS fallback (run: pip install playwright && playwright install chromium)")
        return None

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(user_agent=USER_AGENT)
            page = ctx.new_page()
            try:
                page.goto(url, timeout=PLAYWRIGHT_TIMEOUT, wait_until="networkidle")
            except PWTimeout:
                log.debug("Playwright timed out for %s — using partial content", url)
            html = page.content()
            browser.close()
            return html
    except Exception as exc:
        log.debug("Playwright error for %s: %s", url, exc)
        return None


def fetch_page(url: str) -> Optional[str]:
    html = _fetch_requests(url)
    if html and not _is_js_rendered(html):
        return html
    log.debug("Falling back to Playwright for %s", url)
    pw_html = _fetch_playwright(url)
    return pw_html if pw_html else html  # prefer Playwright result; keep static as last resort


# ── contact extraction ────────────────────────────────────────────────────────

def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _looks_like_name(text: str) -> bool:
    text = text.strip()
    if not (4 <= len(text) <= 60):
        return False
    if any(c.isdigit() for c in text):
        return False
    return bool(_NAME_RE.match(text))


def _extract_name_from_container(container: Tag, email: str) -> Optional[str]:
    """Prefer heading / strong / bold tags inside the container block."""
    for tag in container.find_all(["h1", "h2", "h3", "h4", "strong", "b"]):
        text = _clean(tag.get_text())
        if email.lower() in text.lower():
            continue
        if _looks_like_name(text):
            return text
    return None


def _guess_name_from_text(text: str) -> Optional[str]:
    """Regex fallback: first Capitalised-word pair that looks like a name."""
    _STOP = {
        "United States", "New York", "Los Angeles", "High School", "Middle School",
        "Athletic Director", "Head Coach", "Email Address", "Phone Number",
        "Contact Us", "Learn More", "Click Here",
    }
    for m in re.finditer(
        r"\b([A-Z][a-z]{1,20}(?:\s+[A-Z]\.?)?\s+[A-Z][a-z]{1,20}"
        r"(?:\s+[A-Z][a-z]{1,20})?)\b",
        text,
    ):
        candidate = m.group(1).strip()
        if candidate not in _STOP and _looks_like_name(candidate):
            return candidate
    return None


def _extract_title_phrase(text: str, match: re.Match) -> str:
    """Expand left/right from a title keyword match to capture the full role phrase."""
    start, end = match.start(), match.end()
    for i in range(start - 1, max(-1, start - 80), -1):
        if text[i] in "|\n,;()":
            start = i + 1
            break
        if i == 0:
            start = 0
    for i in range(end, min(len(text), end + 80)):
        if text[i] in "|\n,;()":
            end = i
            break
    return _clean(text[start:end])


def _find_context_container(node) -> Tag:
    """Walk up the DOM to find a block-level element that wraps a staff entry."""
    container = node.parent or node
    for _ in range(5):
        if container.parent is None:
            break
        if container.name in ("li", "tr", "div", "section", "article", "td", "p", "span"):
            text = _clean(container.get_text())
            if len(text) > 30:
                break
        container = container.parent
    return container


def _extract_name_title(soup: BeautifulSoup, email: str) -> tuple[Optional[str], Optional[str]]:
    nodes = soup.find_all(string=re.compile(re.escape(email), re.IGNORECASE))
    if not nodes:
        return None, None

    container = _find_context_container(nodes[0])
    raw = _clean(container.get_text())
    ctx = raw.replace(email, "").strip()

    title: Optional[str] = None
    tm = _TITLE_KW.search(ctx)
    if tm:
        title = _extract_title_phrase(ctx, tm)

    name = _extract_name_from_container(container, email) or _guess_name_from_text(ctx)
    return name, title


def _page_organization(soup: BeautifulSoup) -> Optional[str]:
    tag = soup.find("title")
    if not tag:
        return None
    org = _clean(tag.get_text())
    for sep in (" | ", " - ", " – ", " — ", " :: "):
        if sep in org:
            org = org.split(sep)[0].strip()
            break
    return org or None


def extract_contacts(html: str, source_url: str, query_source: str) -> list[dict]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "meta", "link"]):
        tag.decompose()

    full_text = soup.get_text(separator="\n")
    raw_emails = set(EMAIL_RE.findall(full_text))

    emails: set[str] = set()
    for e in raw_emails:
        local = e.lower().split("@")[0]
        if local in _SKIP_LOCALS:
            continue
        if "@example" in e.lower():
            continue
        # Strip image filenames mistakenly caught by the regex
        if re.search(r"\.(png|jpg|jpeg|gif|svg|webp)$", e, re.IGNORECASE):
            continue
        emails.add(e)

    if not emails:
        return []

    org = _page_organization(soup)
    contacts = []
    for email in emails:
        name, title = _extract_name_title(soup, email)
        contacts.append(
            dict(
                email=email,
                name=name,
                title=title,
                organization=org,
                source_url=source_url,
                query_source=query_source,
            )
        )
    return contacts


# ── stats display ─────────────────────────────────────────────────────────────

def print_stats() -> None:
    db.init_db()
    s = db.get_stats()
    u = s["urls"]
    q = s["queries"]
    print()
    print("=== Scraper Stats ===")
    print(f"  Queries  — pending: {q.get('pending', 0):>6}  done: {q.get('done', 0):>6}")
    print(
        f"  URLs     — pending: {u.get('pending', 0):>6}  "
        f"done: {u.get('done', 0):>6}  failed: {u.get('failed', 0):>6}"
    )
    print(f"  Contacts — collected: {s['contacts']:>5}")
    print()


# ── main scrape loop ──────────────────────────────────────────────────────────

def run_scraper(limit: Optional[int] = None) -> None:
    db.init_db()
    processed = 0

    while True:
        if limit is not None and processed >= limit:
            log.info("Reached --limit %d, stopping.", limit)
            break

        row = db.get_pending_url()
        if row is None:
            log.info("No pending URLs — queue is empty.")
            break

        url_id: int = row["id"]
        url: str = row["url"]
        query_id: int = row["query_id"]
        query_source: str = db.get_query_text(query_id) or str(query_id)

        if _should_skip(url):
            log.info("Skipping blocked domain: %s", url)
            db.mark_url_failed(url_id)
            processed += 1
            continue

        log.info("[%d] %s", url_id, url)

        html = fetch_page(url)
        if not html:
            log.warning("  Could not fetch page — marking failed")
            db.mark_url_failed(url_id)
            processed += 1
            time.sleep(REQUEST_DELAY)
            continue

        try:
            contacts = extract_contacts(html, url, query_source)
        except Exception as exc:
            log.error("  Parse error: %s", exc)
            db.mark_url_failed(url_id)
            processed += 1
            time.sleep(REQUEST_DELAY)
            continue

        saved = sum(1 for c in contacts if db.save_contact(**c))
        if contacts:
            log.info("  %d email(s) found — %d new contact(s) saved", len(contacts), saved)
        else:
            log.info("  No emails found")

        db.mark_url_done(url_id)
        processed += 1
        time.sleep(REQUEST_DELAY)

    log.info("Done.  Processed %d URL(s) this run.", processed)


# ── CLI ───────────────────────────────────────────────────────────────────────

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape contacts from queued URLs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "--stats", action="store_true",
        help="Print queue and contact counts then exit",
    )
    parser.add_argument(
        "--limit", "-n",
        type=int,
        default=None,
        metavar="N",
        help="Stop after processing N URLs (default: process all pending)",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    if args.stats:
        print_stats()
    else:
        run_scraper(limit=args.limit)
