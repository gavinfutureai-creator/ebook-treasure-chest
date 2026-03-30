"""Centralised configuration constants and logging setup."""
import logging
from pathlib import Path

# ── paths ─────────────────────────────────────────────────────────────────────
DB_PATH = Path(__file__).parent.parent / "data" / "ebook.db"

# ── downloader defaults ───────────────────────────────────────────────────────
DEFAULT_CHUNK_SIZE    = 65536          # 64 KB
DEFAULT_CONCURRENCY   = 2
DEFAULT_TIMEOUT       = 300.0         # seconds per download
DEFAULT_RETRY         = 3

# ── browser / CDN ──────────────────────────────────────────────────────────────
BROWSER_WAIT_SECONDS  = 22             # JS countdown wait
BROWSER_TIMEOUT_MS    = 60000         # navigation timeout

# ── API ────────────────────────────────────────────────────────────────────────
API_TIMEOUT           = 30.0           # seconds for ctfile API calls
API_RETRY_DELAY       = 5.0            # seconds between retries

# ── logging ───────────────────────────────────────────────────────────────────

def setup_logging(verbose: bool = False):
    """Configure root logger based on verbosity level."""
    lvl = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=lvl,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
