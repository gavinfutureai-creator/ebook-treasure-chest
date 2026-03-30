"""Pipeline orchestrator — Phase 1 (parse → DB) + Phase 2 (CDN + download).

Phase 1 — populate_queue():
    Walk md/ directory → parse .md files → upsert tasks into SQLite DB.
    completed/skipped tasks are NOT re-processed.

Phase 2 — acquire_cdn_and_download():
    Pull pending/failed tasks → acquire CDN URL (browser or API) →
    stream-download file to dest_dir.
"""
import asyncio
import logging
from pathlib import Path
from typing import Optional

from . import database as db, downloader

log = logging.getLogger(__name__)


# ── Phase 1: populate queue ──────────────────────────────────────────────────

async def populate_queue(md_dir: Path,
                          category: Optional[str] = None,
                          max_retries: int = 3) -> int:
    """
    Parse all .md files in md_dir (optionally filtered by category),
    upsert tasks into DB (completed/skipped are NOT re-processed),
    return number of upserts.
    """
    from .parser import parse_md_dir
    conn = db.get_conn()
    count = 0
    for entry in parse_md_dir(md_dir, category=category):
        db.upsert_task(
            conn,
            book_title  = entry["title"],
            author      = entry.get("author"),
            category    = entry.get("category"),
            ctfile_url  = entry["ctfile_url"],
            format      = entry.get("format", "epub"),
            max_retries = max_retries,
        )
        count += 1
    conn.close()
    log.info("Phase 1: populated %d task(s) from %s", count, md_dir)
    return count


# ── Phase 2: CDN + download (combined) ────────────────────────────────────────

async def acquire_cdn_and_download(
    dest_dir: Path,
    concurrency: int = 5,
    max_retries: int = 3,
    category: Optional[str] = None,
    use_browser: bool = False,
):
    """
    Single-phase downloader that acquires CDN URLs inline.
    pending → downloading → completed / failed / skipped
    """
    await downloader.run_downloads(
        dest_dir    = dest_dir,
        concurrency = concurrency,
        max_retries = max_retries,
        category    = category,
        use_browser = use_browser,
    )


# ── backwards-compatible alias ────────────────────────────────────────────────

async def run_download_phase(
    dest_dir: Path,
    concurrency: int = 5,
    max_retries: int = 3,
    category: Optional[str] = None,
    use_browser: bool = False,
):
    """Alias for acquire_cdn_and_download (called by cli.run)."""
    await acquire_cdn_and_download(
        dest_dir, concurrency, max_retries, category, use_browser
    )


# ── deprecated (kept for compat, does nothing) ─────────────────────────────────
async def acquire_cdn_urls(concurrency: int = 5,
                           category: Optional[str] = None,
                           use_browser: bool = False,
                           max_retries: int = 3):
    """Deprecated: CDN acquisition is now inline in the download phase."""
    log.debug("acquire_cdn_urls called but is no-op (CDN acquired inline).")


# ── CLI command ───────────────────────────────────────────────────────────────

async def _run(args):
    """Internal async runner for the full pipeline."""
    md_dir    = Path(args.md_dir or "md").expanduser()
    dest_dir  = Path(args.dest_dir or "downloads").expanduser().absolute()
    category  = args.category
    workers   = args.workers
    retries   = args.retry
    use_browser = args.use_browser

    if not md_dir.exists():
        print(f"[!] md_dir not found: {md_dir}")
        return

    print(f"[+] md_dir   : {md_dir}")
    print(f"[+] dest_dir : {dest_dir}")
    print(f"[+] category : {category or 'all'}")
    print(f"[+] workers  : {workers}")
    print(f"[+] retries : {retries}")
    print(f"[+] browser : {use_browser}")

    # Phase 1: parse & populate DB
    print("\n=== Phase 1: Parsing md files ===")
    n = await populate_queue(md_dir, category=category, max_retries=retries)
    print(f"[+] Inserted/updated {n} tasks\n")

    # Phase 2: acquire CDN + download (combined phase)
    print("=== Phase 2: CDN acquisition + downloading ===")
    await acquire_cdn_and_download(
        dest_dir     = dest_dir,
        concurrency  = workers,
        max_retries  = retries,
        category     = category,
        use_browser  = use_browser,
    )

    # Final status
    conn = db.get_conn()
    stats = db.stats(conn)
    conn.close()
    print("\n=== Final status ===")
    for k, v in stats.items():
        print(f"  {k}: {v}")


def cmd_run(args):
    """CLI command: run the full pipeline (parse → CDN → download)."""
    asyncio.run(_run(args))
