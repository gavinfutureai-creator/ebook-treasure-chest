"""asyncio + httpx concurrent downloader.

Five-state machine:
  pending → downloading → completed
                         → failed  (retries exhausted)
                         → skipped (manual)

Resume: completed / skipped are skipped; pending / failed are processed.
"""
import asyncio
import logging
import random
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, parse_qs, unquote

import httpx
from rich.console import Console
from rich.progress import (
    Progress,
    SpinnerColumn,
    TextColumn,
    BarColumn,
    TaskProgressColumn,
    TimeRemainingColumn,
    DownloadColumn,
    TimeElapsedColumn,
)

from . import database as db
from .config import (
    DEFAULT_CHUNK_SIZE, DEFAULT_CONCURRENCY, DEFAULT_TIMEOUT, DEFAULT_RETRY,
    DELAY_ENABLED, DELAY_MIN_SECS, DELAY_MAX_SECS,
    RETRY_BASE, RETRY_MAX, RETRY_MULT, RETRY_JITTER,
)

log = logging.getLogger(__name__)
console = Console()

# ── exponential backoff helpers ────────────────────────────────────────────────

def _calc_delay(attempt: int) -> float:
    """Compute exponential backoff delay with optional jitter."""
    delay = RETRY_BASE * (RETRY_MULT ** (attempt - 1))
    delay = min(delay, RETRY_MAX)
    if RETRY_JITTER:
        delay = random.uniform(delay * 0.5, delay)
    return delay


def _smart_delay() -> float:
    """Return a random delay between DELAY_MIN_SECS and DELAY_MAX_SECS."""
    if not DELAY_ENABLED:
        return 0.0
    return random.uniform(DELAY_MIN_SECS, DELAY_MAX_SECS)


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
        parsed = urlparse(cdn_url)
        qs = parse_qs(parsed.query)
        fname_list = qs.get("fname", [])
        if not fname_list:
            return None
        fname = unquote(fname_list[0])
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
    progress: Optional[Progress] = None,
    file_task_id: Optional[int] = None,
) -> tuple[int, str, int]:
    """
    Download a single ZIP file, then extract the best ebook from it.
    Returns (task_id, final_ebook_path, file_size).
    """
    from .extractor import extract_ebook_from_zip

    task_id    = task["id"]
    cdn_url    = task["cdn_url"]
    book_title = task["book_title"]
    category   = task.get("category")
    filename   = _sanitize_filename(book_title)
    # CDN always serves ZIP; download to a temp location
    ext        = _extract_ext_from_fname(cdn_url) or "zip"
    zip_dest   = dest_dir / ".tmp_zips" / f"{filename}.{ext}"
    zip_dest.parent.mkdir(parents=True, exist_ok=True)

    async with sem:
        log.info("[%d] ▶ downloading ZIP: %s", task_id, cdn_url[:100])
        db.update_downloading(db.get_conn(), task_id, str(zip_dest))

        headers, already = {}, 0
        if zip_dest.exists():
            already = zip_dest.stat().st_size
            headers = {"Range": f"bytes={already}-"}
            log.info("[%d] ↳ resuming from byte %d", task_id, already)

        try:
            async with client.stream(
                "GET", cdn_url,
                headers=headers,
                timeout=httpx.Timeout(DEFAULT_TIMEOUT),
                follow_redirects=True,
            ) as resp:
                total_size = int(resp.headers.get("content-length", 0)) + already
                if progress and file_task_id is not None:
                    progress.update(
                        file_task_id,
                        description=f"[cyan]{book_title[:40]}",
                        total=total_size,
                        completed=already,
                        visible=True,
                    )
                mode = "ab" if already else "wb"
                with open(zip_dest, mode) as f:
                    async for chunk in resp.aiter_bytes(chunk_size=chunk_size):
                        f.write(chunk)
                        downloaded = f.tell()
                        if progress and file_task_id is not None:
                            progress.update(file_task_id, completed=downloaded)

            # ── post-download: extract ebook from ZIP ─────────────────────
            final_path = extract_ebook_from_zip(
                zip_path=zip_dest,
                book_title=book_title,
                category=category,
                dest_dir=dest_dir,
            )
            file_size = final_path.stat().st_size
            log.info("[%d] ✓ extracted: %s (%d bytes)", task_id, final_path, file_size)
            return task_id, str(final_path), file_size

        except Exception as exc:
            log.warning("[%d] ✗ failed: %s", task_id, exc)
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
    progress: Optional[Progress] = None,
    total_task_id: Optional[int] = None,
    file_task_id: Optional[int] = None,
):
    """
    Consumer: pull task dicts from queue, acquire CDN if needed,
    download, update DB. Uses exponential backoff on failures.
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
                        # anti-captcha: configurable smart delay
                        await asyncio.sleep(_smart_delay())
                        db.update_cdn(conn, task_id, cdn_url)
                        log.info("[worker-%d][%d] CDN acquired: %s",
                                 worker_id, task_id, cdn_url[:80])
                    except Exception as exc:
                        log.warning("[worker-%d][%d] CDN fetch failed: %s",
                                    worker_id, task_id, exc)
                        db.update_failed(conn, task_id, str(exc))
                        conn.close()
                        continue

                # ── download with exponential backoff ──────────────────────
                attempts = 0
                last_exc = None
                while attempts <= max_retries:
                    attempts += 1
                    try:
                        task_id_out, local_path, file_size = await _do_download(
                            client,
                            {**task, "cdn_url": cdn_url},
                            dest_dir,
                            sem,
                            progress=progress,
                            file_task_id=file_task_id,
                        )
                        db.update_completed(conn, task_id_out, local_path, file_size)
                        last_exc = None
                        break
                    except Exception as exc:
                        last_exc = exc
                        if attempts <= max_retries:
                            wait = _calc_delay(attempts)
                            log.warning(
                                "[worker-%d][%d] attempt %d failed: %s. "
                                "Retrying in %.1fs …",
                                worker_id, task_id, attempts, exc, wait
                            )
                            await asyncio.sleep(wait)
                        # else: fall through to update_failed

                if last_exc is not None:
                    raise last_exc

            except Exception as exc:
                log.error("[worker-%d][%d] download failed: %s",
                          worker_id, task_id, exc)
                db.update_failed(conn, task_id, str(exc))

            finally:
                # 无论成功/失败/跳过，总进度都推进一格
                if progress and total_task_id is not None:
                    progress.update(total_task_id, advance=1)
                # 隐藏单文件进度条，等待下一个任务
                if progress and file_task_id is not None:
                    progress.update(file_task_id, visible=False)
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
    Rich dual progress bar: overall task count + per-file download speed.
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

    with Progress(
        SpinnerColumn(),
        TextColumn("[bold blue]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TextColumn("({task.completed}/{task.total})"),
        TimeRemainingColumn(),
        console=console,
    ) as progress:
        total_task = progress.add_task(
            f"[cyan]总进度 ({len(tasks)} 个文件)", total=len(tasks)
        )
        # 每个 worker 独立的单文件进度条，初始隐藏
        file_tasks = [
            progress.add_task(f"[dim]Worker-{i}", total=0, visible=False)
            for i in range(concurrency)
        ]

        workers = [
            asyncio.create_task(
                download_worker(
                    i, queue, dest_dir, sem, use_browser, max_retries,
                    progress=progress,
                    total_task_id=total_task,
                    file_task_id=file_tasks[i],
                )
            )
            for i in range(concurrency)
        ]

        await queue.join()

        for _ in range(concurrency):
            queue.put_nowait(None)

        await asyncio.gather(*workers)

    log.info("All download workers finished.")
