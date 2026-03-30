"""asyncio + httpx concurrent downloader.

Five-state machine:
  pending → downloading → completed
                         → failed  (retries exhausted)
                         → skipped (manual)

Resume: completed / skipped are skipped; pending / failed are processed.
"""
import asyncio
import logging
import re
from pathlib import Path
from typing import Optional

import httpx

from . import database as db
from .config import DEFAULT_CHUNK_SIZE, DEFAULT_CONCURRENCY, DEFAULT_TIMEOUT, DEFAULT_RETRY

log = logging.getLogger(__name__)

# ── filename sanitisation ──────────────────────────────────────────────────────

def _sanitize_filename(title: str) -> str:
    return "".join(
        c if c.isalnum() or c in " _-#" else "_"
        for c in (title or "untitled")
    )[:120]


def _extract_ext_from_fname(cdn_url: str) -> Optional[str]:
    """
    Extract file extension from the fname parameter in a ctfile CDN URL.
    Example: https://xxx?fname=磨坊信札.epub -> 'epub'
    Returns None if fname is not found or has no extension.
    """
    try:
        from urllib.parse import urlparse, parse_qs, unquote
        parsed = urlparse(cdn_url)
        qs = parse_qs(parsed.query)
        fname_list = qs.get("fname", [])
        if not fname_list:
            return None
        fname = unquote(fname_list[0])
        # Get extension from the decoded filename
        if "." in fname:
            return fname.rsplit(".", 1)[-1].lower()
    except Exception:
        pass
    return None


# ── single download coroutine ─────────────────────────────────────────────────

async def _do_download(
    client: httpx.AsyncClient,
    task: dict,
    dest_dir: Path,
    sem: asyncio.Semaphore,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> tuple[int, str, int]:
    """
    Download a single file with resume support.
    Returns (task_id, local_path, file_size).
    """
    task_id   = task["id"]
    cdn_url   = task["cdn_url"]
    filename  = _sanitize_filename(task["book_title"])
    # Priority: fname in CDN URL > task format > default epub
    ext       = _extract_ext_from_fname(cdn_url) or task.get("format") or "epub"
    dest      = dest_dir / f"{filename}.{ext}"

    async with sem:
        log.info("[%d] ▶ starting : %s → %s (ext=%s)", task_id, cdn_url, dest, ext)
        db.update_downloading(db.get_conn(), task_id, str(dest))

        headers, already = {}, 0
        if dest.exists():
            already   = dest.stat().st_size
            headers   = {"Range": f"bytes={already}-"}
            log.info("[%d] ↳ resuming from byte %d", task_id, already)

        try:
            async with client.stream(
                "GET", cdn_url,
                headers  = headers,
                timeout  = httpx.Timeout(DEFAULT_TIMEOUT),
                follow_redirects = True,
            ) as resp:
                total = int(resp.headers.get("content-length", 0)) + already
                mode  = "ab" if already else "wb"

                with open(dest, mode) as f:
                    async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                        f.write(chunk)
                        already += len(chunk)

                file_size = dest.stat().st_size

                # ── post-download: fix extension from Content-Disposition if needed ──
                if ext in ("unknown", "epub") or not ext:
                    cd = resp.headers.get("content-disposition", "")
                    m = re.search(r'filename[*]?=["\']?(?:UTF-8\'\')?([^"\';\n]+)', cd)
                    if m:
                        fname_header = re.sub(r'%([0-9A-Fa-f]{2})', lambda x: bytes.fromhex(x.group(1)).decode(), m.group(1))
                        if "." in fname_header:
                            new_ext = fname_header.rsplit(".", 1)[-1].lower()
                            if new_ext != ext:
                                new_dest = dest_dir / f"{filename}.{new_ext}"
                                dest.rename(new_dest)
                                dest = new_dest
                                log.info("[%d] ↳ extension corrected: %s", task_id, new_ext)
                log.info("[%d] ✓ completed : %s (%d bytes)",
                         task_id, dest, file_size)
                return task_id, str(dest), file_size

        except Exception as exc:
            # leave partial file for resume
            log.warning("[%d] ✗ failed : %s", task_id, exc)
            raise


# ── CDN URL acquisition (browser, fire-and-release) ───────────────────────────

async def _acquire_cdn_for_task(ctfile_url: str, use_browser: bool = True) -> str:
    """
    Get CDN URL using browser (Playwright, async) or sync httpx API.
    Browser is launched and closed per-task — no persistent connection.
    """
    from .cdn_resolver import fetch_cdn_url_async, fetch_cdn_url
    if use_browser:
        return await fetch_cdn_url_async(ctfile_url)
    else:
        # Sync CDN call inside a thread to avoid blocking the event loop
        return await asyncio.to_thread(fetch_cdn_url, ctfile_url, use_browser=False)


# ── download worker ───────────────────────────────────────────────────────────

async def download_worker(
    worker_id: int,
    queue: asyncio.Queue,
    dest_dir: Path,
    sem: asyncio.Semaphore,
    use_browser: bool,
    max_retries: int,
):
    """
    Consumer: pull task dicts from queue, acquire CDN if needed,
    download, update DB.
    """
    async with httpx.AsyncClient() as client:
        while True:
            task = await queue.get()
            if task is None:                     # sentinel
                queue.task_done()
                break

            task_id = task["id"]
            conn    = db.get_conn()

            try:
                # ── ensure CDN URL ──────────────────────────────────────────
                cdn_url = task.get("cdn_url")
                if not cdn_url:
                    log.info("[worker-%d][%d] fetching CDN URL …", worker_id, task_id)
                    try:
                        cdn_url = await _acquire_cdn_for_task(
                            task["ctfile_url"], use_browser
                        )
                        # anti-captcha: random delay after each CDN fetch
                        import random, asyncio
                        await asyncio.sleep(random.uniform(3.0, 8.0))
                        db.update_cdn(conn, task_id, cdn_url)
                        log.info("[worker-%d][%d] CDN acquired: %s",
                                 worker_id, task_id, cdn_url[:80])
                    except Exception as exc:
                        log.warning("[worker-%d][%d] CDN fetch failed: %s",
                                    worker_id, task_id, exc)
                        db.update_failed(conn, task_id, str(exc))
                        conn.close()
                        continue

                # ── download ─────────────────────────────────────────────────
                task_id_out, local_path, file_size = await _do_download(
                    client,
                    {**task, "cdn_url": cdn_url},
                    dest_dir,
                    sem,
                )
                db.update_completed(conn, task_id_out, local_path, file_size)

            except Exception as exc:
                log.error("[worker-%d][%d] download failed: %s",
                          worker_id, task_id, exc)
                db.update_failed(conn, task_id, str(exc))

            finally:
                conn.close()
                queue.task_done()   # only once per task


# ── public entry point ────────────────────────────────────────────────────────

async def run_downloads(
    dest_dir: Path,
    concurrency: int = DEFAULT_CONCURRENCY,
    max_retries: int = DEFAULT_RETRY,
    category: Optional[str] = None,
    use_browser: bool = False,
):
    """
    Pull all pending/failed tasks and download them.
    Completed and skipped tasks are automatically ignored (DB query filters them).
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    conn = db.get_conn()
    tasks = db.get_all_for_download(conn, category=category)
    conn.close()

    if not tasks:
        log.info("No tasks to download (all completed/skipped).")
        return

    log.info("Scheduling %d task(s) for download (workers=%d, retries=%d).",
             len(tasks), concurrency, max_retries)

    queue: asyncio.Queue = asyncio.Queue()
    for t in tasks:
        queue.put_nowait(t)

    sem = asyncio.Semaphore(concurrency)

    workers = [
        asyncio.create_task(
            download_worker(i, queue, dest_dir, sem, use_browser, max_retries)
        )
        for i in range(concurrency)
    ]

    await queue.join()

    for _ in range(concurrency):
        queue.put_nowait(None)

    await asyncio.gather(*workers)
    log.info("All download workers finished.")
