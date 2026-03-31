"""CDN URL resolver — unified interface for browser/sync/async strategies.

Public API:
  fetch_cdn_url(url, use_browser=False)           → str  (sync)
  fetch_cdn_url_async(url, use_browser=True)       → str  (async, always browser)
  fetch_cdn_url_with_retry(url, retries=3)         → str  (sync, with exponential backoff)
  fetch_cdn_url_via_browser(url)                   → str  (browser, correct API flow)

CDN resolution flow (ctfile):
  URL format: /f/<uid>-<fid>-<share_id>?p=<passcode>
  1. GET getfile.php?path=f&f=<uid>-<fid>-<share_id>&passcode=<p>&r=<rand>
     → {code:200, file:{file_id, userid, file_chk, start_time, wait_seconds, verifycode, ...}}
  2. Wait wait_seconds if needed
  3. GET get_file_url.php with uid/fid/share_id/file_chk/start_time/verifycode/...
     → {code:200, downurl:"https://..."}
  4. Codes 216/217/218/219 → PermissionError (do-not-retry)
"""
import logging
import random
import re
import time
from typing import Optional

import httpx

from .config import (
    API_TIMEOUT,
    BROWSER_TIMEOUT_MS,
    RETRY_BASE, RETRY_MAX, RETRY_MULT, RETRY_JITTER,
)

log = logging.getLogger(__name__)

# ── constants ─────────────────────────────────────────────────────────────────
_API_BASE = "https://webapi.ctfile.com"

_USER_AGENTS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
]

# Permanent error codes — never retry
_PERMANENT_CODES = frozenset([216, 217, 218, 219])


def _random_headers(referer: str = "") -> dict:
    h = {
        "User-Agent": random.choice(_USER_AGENTS),
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    if referer:
        h["Referer"] = referer
    return h


# ── exponential backoff helpers ────────────────────────────────────────────────

def _calc_delay(attempt: int) -> float:
    """Compute exponential backoff delay with optional jitter."""
    delay = RETRY_BASE * (RETRY_MULT ** (attempt - 1))
    delay = min(delay, RETRY_MAX)
    if RETRY_JITTER:
        delay = random.uniform(delay * 0.5, delay)
    return delay


def _is_permanent_error(exc: Exception) -> bool:
    """Return True if exc is a permanent (non-retryable) error."""
    if isinstance(exc, PermissionError):
        return True
    # RuntimeError with permanent ctfile codes encoded in message
    if isinstance(exc, RuntimeError):
        msg = str(exc)
        for code in _PERMANENT_CODES:
            if f"error {code}" in msg or f"error code {code}" in msg:
                return True
    return False


# ── URL parsing ────────────────────────────────────────────────────────────────

def _parse_ctfile_url(url: str) -> dict:
    """
    Parse ctfile share URL into components.
    URL format: https://<host>/f/<uid>-<fid>-<share_id>?p=<passcode>
    Returns {host, uid, fid, share_id, passcode}.

    The path segment is <uid>-<fid>-<share_id> (3 numbers/tokens).
    """
    m = re.match(r'https?://([^/]+)/f/(\d+)-(\d+)-(\w+)', url)
    if not m:
        raise ValueError(f"Cannot parse ctfile URL: {url}")
    p = re.search(r'[?&]p=(\w+)', url)
    return {
        "host":     m.group(1),
        "uid":      m.group(2),       # user ID
        "fid":      m.group(3),       # file ID
        "share_id": m.group(4),       # share_id (3rd segment, NOT "chk")
        "passcode": p.group(1) if p else "",
    }


# ── Error classification ────────────────────────────────────────────────────────

def _classify_api_code(code: int) -> str:
    """Map API response codes to retry category."""
    if code in _PERMANENT_CODES:
        return "failed"      # permanent — do not retry
    if code in (220, 221, 222):
        return "wait"        # needs longer wait
    return "ok"


# ── Strategy 1: pure httpx (no browser) ───────────────────────────────────────

def fetch_cdn_url_sync(ctfile_url: str, timeout: float = None) -> str:
    """
    Two-step httpx flow (no Playwright):

    Step 1 — GET getfile.php?path=f&f=<uid>-<fid>-<share_id>&passcode=<p>&r=<rand>
             Returns {code, file:{file_id, userid, file_chk, start_time, wait_seconds, verifycode}}

    Step 2 — GET get_file_url.php?uid=&fid=&folder_id=0&share_id=&file_chk=&start_time=&wait_seconds=&mb=0&app=0&acheck=0&verifycode=&rd=
             Returns {code, downurl, file_name}

    Codes 216-219 raise PermissionError (permanent failure).
    """
    if timeout is None:
        timeout = API_TIMEOUT
    parsed = _parse_ctfile_url(ctfile_url)
    uid      = parsed["uid"]
    fid      = parsed["fid"]
    share_id = parsed["share_id"]
    pcode    = parsed["passcode"]

    # f param: the raw path segment "uid-fid-share_id"
    f_param = f"{uid}-{fid}-{share_id}"
    headers = _random_headers(referer=ctfile_url)

    with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
        # Step 1 — getfile.php (GET)
        r1 = client.get(
            f"{_API_BASE}/getfile.php",
            params={
                "path":     "f",
                "f":        f_param,
                "passcode": pcode,
                "r":        random.random(),
                "ref":      "",
            },
        )
        r1.raise_for_status()
        info = r1.json()

        code1 = int(info.get("code", 0))
        if code1 != 200:
            msg = info.get("message", info.get("msg", str(info)))
            raise RuntimeError(f"getfile.php error code {code1}: {msg}")

        file_info = info.get("file", {})
        wait = int(file_info.get("wait_seconds", 0))
        if wait > 0:
            time.sleep(wait)

        # Step 2 — get_file_url.php (GET)
        r2 = client.get(
            f"{_API_BASE}/get_file_url.php",
            params={
                "uid":          str(file_info.get("userid", uid)),
                "fid":          str(file_info.get("file_id", fid)),
                "folder_id":    0,
                "share_id":     share_id,
                "file_chk":     file_info.get("file_chk", ""),
                "start_time":   str(file_info.get("start_time", "")),
                "wait_seconds": wait,
                "mb":           0,
                "app":          0,
                "acheck":       0,
                "verifycode":   file_info.get("verifycode", ""),
                "rd":           random.random(),
            },
        )
        r2.raise_for_status()
        result = r2.json()

        code = int(result.get("code", 0))
        cat  = _classify_api_code(code)
        if cat == "failed":
            raise PermissionError(
                f"ctfile error {code}: {result.get('message', result.get('msg', ''))}"
            )
        if code != 200:
            raise RuntimeError(
                f"ctfile error {code}: {result.get('message', result.get('msg', ''))}"
            )

        down_url = result.get("downurl") or result.get("down_url")
        if not down_url:
            raise ValueError(f"No downurl in response: {result}")

        return down_url


# ── Strategy 2: Playwright browser (sync) ────────────────────────────────────

def fetch_cdn_url_via_browser(ctfile_url: str,
                               headless: bool = True,
                               timeout_ms: int = None) -> str:
    """
    Two-step AJAX flow via Playwright (handles passcode-protected URLs):

    Step 1 — GET getfile.php?path=f&f=<uid>-<fid>-<share_id>&passcode=<p>&r=<rand>
    Step 2 — GET get_file_url.php (with verifycode and share_id from Step 1)
    """
    from playwright.sync_api import sync_playwright

    if timeout_ms is None:
        timeout_ms = BROWSER_TIMEOUT_MS
    parsed   = _parse_ctfile_url(ctfile_url)
    uid      = parsed["uid"]
    fid      = parsed["fid"]
    share_id = parsed["share_id"]
    pcode    = parsed["passcode"]
    f_param  = f"{uid}-{fid}-{share_id}"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        page = browser.new_page()
        try:
            page.goto(ctfile_url, wait_until="domcontentloaded", timeout=timeout_ms)

            # Step 1: getfile.php via fetch inside browser (inherits session cookies)
            vars_result = page.evaluate(
                """async (args) => {
                    const [f_param, passcode] = args;
                    const params = new URLSearchParams({
                        path: 'f',
                        f: f_param,
                        passcode: passcode,
                        r: Math.random(),
                        ref: '',
                        url: window.location.href
                    });
                    const resp = await fetch(
                        'https://webapi.ctfile.com/getfile.php?' + params,
                        { credentials: 'include' }
                    );
                    if (!resp.ok) throw new Error('getfile.php HTTP ' + resp.status);
                    return await resp.json();
                }""",
                [f_param, pcode]
            )

            code1 = int(vars_result.get("code", 0))
            if code1 != 200:
                msg = vars_result.get("message", vars_result.get("msg", str(vars_result)))
                raise RuntimeError(f"getfile.php error {code1}: {msg}")

            file_info = vars_result.get("file", {})
            wait = int(file_info.get("wait_seconds", 0))
            if wait > 0:
                page.wait_for_timeout(wait * 1000)

            # Step 2: get_file_url.php (GET) via fetch inside browser
            down_result = page.evaluate(
                """async (args) => {
                    const [fi, share_id] = args;
                    const params = new URLSearchParams({
                        uid:          String(fi.userid      || ''),
                        fid:          String(fi.file_id     || ''),
                        folder_id:    '0',
                        share_id:     share_id,
                        file_chk:     fi.file_chk           || '',
                        start_time:   String(fi.start_time  || ''),
                        wait_seconds: String(fi.wait_seconds || 0),
                        mb:           '0',
                        app:          '0',
                        acheck:       '0',
                        verifycode:   fi.verifycode          || '',
                        rd:           String(Math.random()),
                    });
                    const resp = await fetch(
                        'https://webapi.ctfile.com/get_file_url.php?' + params,
                        { credentials: 'include' }
                    );
                    if (!resp.ok) throw new Error('get_file_url.php HTTP ' + resp.status);
                    return await resp.json();
                }""",
                [file_info, share_id]
            )

            code = int(down_result.get("code", 0))
            cat  = _classify_api_code(code)
            if cat == "failed":
                raise PermissionError(
                    f"ctfile error {code}: {down_result.get('message', down_result.get('msg', ''))}"
                )
            if code != 200:
                raise RuntimeError(
                    f"ctfile error {code}: {down_result.get('message', down_result.get('msg', ''))}"
                )

            down_url = down_result.get("downurl") or down_result.get("down_url")
            if not down_url:
                raise ValueError(f"No downurl in API response: {down_result}")

            return down_url

        finally:
            browser.close()


# ── Strategy 3: async Playwright ─────────────────────────────────────────────

async def fetch_cdn_url_via_browser_async(ctfile_url: str,
                                          headless: bool = True,
                                          timeout_ms: int = None) -> str:
    """Async version of fetch_cdn_url_via_browser."""
    from playwright.async_api import async_playwright

    if timeout_ms is None:
        timeout_ms = BROWSER_TIMEOUT_MS

    parsed   = _parse_ctfile_url(ctfile_url)
    uid      = parsed["uid"]
    fid      = parsed["fid"]
    share_id = parsed["share_id"]
    pcode    = parsed["passcode"]
    f_param  = f"{uid}-{fid}-{share_id}"

    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=headless)
        page = await browser.new_page()
        try:
            await page.goto(ctfile_url, wait_until="domcontentloaded", timeout=timeout_ms)

            vars_result = await page.evaluate(
                """async (args) => {
                    const [f_param, passcode] = args;
                    const params = new URLSearchParams({
                        path: 'f',
                        f: f_param,
                        passcode: passcode,
                        r: Math.random(),
                        ref: '',
                        url: window.location.href
                    });
                    const resp = await fetch(
                        'https://webapi.ctfile.com/getfile.php?' + params,
                        { credentials: 'include' }
                    );
                    if (!resp.ok) throw new Error('getfile.php HTTP ' + resp.status);
                    return await resp.json();
                }""",
                [f_param, pcode]
            )

            code1 = int(vars_result.get("code", 0))
            if code1 != 200:
                msg = vars_result.get("message", vars_result.get("msg", str(vars_result)))
                raise RuntimeError(f"getfile.php error {code1}: {msg}")

            file_info = vars_result.get("file", {})
            wait = int(file_info.get("wait_seconds", 0))
            if wait > 0:
                await page.wait_for_timeout(wait * 1000)

            down_result = await page.evaluate(
                """async (args) => {
                    const [fi, share_id] = args;
                    const params = new URLSearchParams({
                        uid:          String(fi.userid      || ''),
                        fid:          String(fi.file_id     || ''),
                        folder_id:    '0',
                        share_id:     share_id,
                        file_chk:     fi.file_chk           || '',
                        start_time:   String(fi.start_time  || ''),
                        wait_seconds: String(fi.wait_seconds || 0),
                        mb:           '0',
                        app:          '0',
                        acheck:       '0',
                        verifycode:   fi.verifycode          || '',
                        rd:           String(Math.random()),
                    });
                    const resp = await fetch(
                        'https://webapi.ctfile.com/get_file_url.php?' + params,
                        { credentials: 'include' }
                    );
                    if (!resp.ok) throw new Error('get_file_url.php HTTP ' + resp.status);
                    return await resp.json();
                }""",
                [file_info, share_id]
            )

            code = int(down_result.get("code", 0))
            cat = _classify_api_code(code)
            if cat == "failed":
                raise PermissionError(
                    f"ctfile error {code}: {down_result.get('message', down_result.get('msg', ''))}"
                )
            if code != 200:
                raise RuntimeError(
                    f"ctfile error {code}: {down_result.get('message', down_result.get('msg', ''))}"
                )

            down_url = down_result.get("downurl") or down_result.get("down_url")
            if not down_url:
                raise ValueError(f"No downurl in API response: {down_result}")

            return down_url

        finally:
            await browser.close()


# ── unified public API ─────────────────────────────────────────────────────────

def fetch_cdn_url(ctfile_url: str,
                  use_browser: bool = False,
                  timeout: float = None) -> str:
    """Synchronous entry point."""
    if use_browser:
        return fetch_cdn_url_via_browser(ctfile_url, headless=True, timeout_ms=BROWSER_TIMEOUT_MS)
    return fetch_cdn_url_sync(ctfile_url, timeout=timeout or API_TIMEOUT)


async def fetch_cdn_url_async(ctfile_url: str,
                               wait_seconds: int = 22) -> str:
    """Async entry point — always uses Playwright."""
    return await fetch_cdn_url_via_browser_async(
        ctfile_url, headless=True, timeout_ms=BROWSER_TIMEOUT_MS,
    )


def fetch_cdn_url_with_retry(ctfile_url: str,
                              retries: int = 3,
                              use_browser: bool = False) -> str:
    """
    Retry wrapper with exponential backoff.
    Skips retry for permanent errors (PermissionError / codes 216-219).
    """
    attempt = 0
    last_exc = None
    while True:
        attempt += 1
        try:
            return fetch_cdn_url(ctfile_url, use_browser=use_browser)
        except Exception as exc:
            if _is_permanent_error(exc) or attempt >= retries:
                raise
            wait = _calc_delay(attempt)
            log.warning(
                "[cdn_resolver] attempt %d/%d failed for %s: %s. Retrying in %.1fs …",
                attempt, retries, ctfile_url, exc, wait,
            )
            time.sleep(wait)
    raise RuntimeError("unreachable")
