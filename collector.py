"""
collector.py — populate the urls queue from DuckDuckGo search results.

Usage
-----
  python collector.py "youth soccer coach contact email site:school.edu"
  python collector.py --file queries.txt
  python collector.py --file queries.txt --max-results 50

queries.txt format (one entry per line):
  high school athletic director email          # uses config default
  youth basketball coach contact | 10          # overrides max_results to 10
  # lines starting with # are ignored
"""

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Optional

from ddgs import DDGS

import db
from config import MAX_RESULTS_PER_QUERY, REQUEST_DELAY

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)


def _search(query: str, max_results: int) -> list[str]:
    """Run a DDG text search and return a deduplicated list of URLs."""
    urls: list[str] = []
    try:
        with DDGS() as ddgs:
            for result in ddgs.text(query, max_results=max_results):
                url = result.get("href") or result.get("url") or ""
                if url:
                    urls.append(url)
    except Exception as exc:
        log.error("DDG search failed for %r: %s", query, exc)
    return list(dict.fromkeys(urls))  # deduplicate while preserving order


def collect_for_query(query_id: int, query: str, max_results: int) -> int:
    log.info("Searching %r  (max %d results)", query, max_results)
    urls = _search(query, max_results)

    added = 0
    for url in urls:
        if db.add_url(url, query_id):
            added += 1

    log.info("  %d new URL(s) added  (%d returned by DDG)", added, len(urls))
    db.mark_query_done(query_id)
    return added


def run(queries: list[tuple[str, Optional[int]]], force: bool = False) -> None:
    db.init_db()

    for query_text, max_results in queries:
        if force:
            # Re-queue even if this query was already run
            db.ensure_pending(query_text, max_results)
        else:
            db.add_query(query_text, max_results)

    pending = db.get_pending_queries()
    if not pending:
        log.info("No pending queries — nothing to do.")
        return

    log.info("Processing %d pending query/queries...", len(pending))

    for idx, row in enumerate(pending):
        if idx > 0:
            time.sleep(REQUEST_DELAY)
        effective_max = row["max_results"] or MAX_RESULTS_PER_QUERY
        collect_for_query(row["id"], row["query"], effective_max)

    stats = db.get_stats()
    log.info(
        "Finished.  URLs in queue — pending: %d  done: %d",
        stats["urls"].get("pending", 0),
        stats["urls"].get("done", 0),
    )


def _load_file(path: str) -> list[tuple[str, Optional[int]]]:
    p = Path(path)
    if not p.exists():
        log.error("Query file not found: %s", path)
        sys.exit(1)

    entries: list[tuple[str, Optional[int]]] = []
    for raw_line in p.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            query_part, n_part = line.split("|", 1)
            query_text = query_part.strip()
            try:
                n = int(n_part.strip())
            except ValueError:
                log.warning("Could not parse max_results in line: %r — using default", line)
                n = None
            entries.append((query_text, n))
        else:
            entries.append((line, None))

    return entries


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Collect URLs for search queries and save them to the database.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    src = parser.add_mutually_exclusive_group()
    src.add_argument("query", nargs="?", help="Single search query string")
    src.add_argument(
        "--file", "-f",
        default="queries.txt",
        metavar="PATH",
        help="Text file with one query per line (default: queries.txt)",
    )
    parser.add_argument(
        "--max-results", "-n",
        type=int,
        default=None,
        metavar="N",
        help="Override max DDG results for every query in this run",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()

    if args.query:
        queries: list[tuple[str, Optional[int]]] = [(args.query, args.max_results)]
    else:
        queries = _load_file(args.file)
        if args.max_results is not None:
            queries = [(q, args.max_results) for q, _ in queries]

    if not queries:
        log.error("No queries found.")
        sys.exit(1)

    # CLI positional queries are always force-queued so re-running the same
    # term works even after it was previously marked done.
    run(queries, force=args.query is not None)
