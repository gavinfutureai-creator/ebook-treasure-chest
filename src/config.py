"""Centralised configuration constants and logging setup."""
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Union, List

import yaml

# ── config singleton ────────────────────────────────────────────────────────────

_CFG: Dict[str, Any] = {}

def load_config(config_path: Optional[Union[str, Path]] = None) -> Dict[str, Any]:
    """Load config.yaml and return the merged dict. Stores result in module-level CFG."""
    global _CFG
    if config_path is None:
        config_path = Path(__file__).parent.parent / "config.yaml"
    config_path = Path(config_path)

    if config_path.exists():
        with open(config_path, "r", encoding="utf-8") as f:
            _CFG = yaml.safe_load(f) or {}
    else:
        _CFG = {}

    return _CFG

def get_cfg() -> Dict[str, Any]:
    """Return the loaded config dict, loading from default path if not yet loaded."""
    if not _CFG:
        load_config()
    return _CFG


# ── derived constants (read from CFG) ─────────────────────────────────────────

def _g(d: Dict[str, Any], *keys, default=None) -> Any:
    """Safely navigate nested keys."""
    for k in keys:
        if isinstance(d, dict):
            d = d.get(k)
            if d is None:
                return default
        else:
            return default
    return d if d is not None else default


# ── paths ─────────────────────────────────────────────────────────────────────
DB_PATH = Path(__file__).parent.parent / _g(get_cfg(), "database", "path", default="data/ebook.db")

# ── downloader defaults ───────────────────────────────────────────────────────
DL_CFG = get_cfg().get("download", {})
DEFAULT_CHUNK_SIZE    = _g(DL_CFG, "chunk_size",    default=65536)
DEFAULT_CONCURRENCY   = _g(DL_CFG, "concurrency",   default=2)
DEFAULT_TIMEOUT       = _g(DL_CFG, "timeout",       default=300.0)
DEFAULT_RETRY         = _g(DL_CFG, "max_retries",   default=3)
DEST_DIR              = _g(DL_CFG, "dest_dir",      default="downloads")

# ── ebook extraction ───────────────────────────────────────────────────────────
EBOOK_CFG = get_cfg().get("ebook", {})
EBOOK_FORMAT_PRIORITY = _g(EBOOK_CFG, "format_priority", default=["epub", "mobi", "azw3", "pdf"])
DEFAULT_CATEGORY      = _g(EBOOK_CFG, "default_category", default="未分类")

# ── browser / CDN ──────────────────────────────────────────────────────────────
CDN_CFG = get_cfg().get("cdn", {})
BROWSER_WAIT_SECONDS  = _g(CDN_CFG, "browser_wait_seconds", default=22)
BROWSER_TIMEOUT_MS    = _g(CDN_CFG, "browser_timeout_ms",   default=60000)
API_TIMEOUT           = _g(CDN_CFG, "api_timeout",           default=30.0)

# ── smart delay ───────────────────────────────────────────────────────────────
DELAY_CFG = get_cfg().get("delay", {})
DELAY_ENABLED  = _g(DELAY_CFG, "enabled",    default=True)
DELAY_MIN_SECS = _g(DELAY_CFG, "min_seconds", default=3.0)
DELAY_MAX_SECS = _g(DELAY_CFG, "max_seconds", default=8.0)

# ── exponential backoff retry ─────────────────────────────────────────────────
RETRY_CFG    = get_cfg().get("retry", {})
RETRY_BASE   = _g(RETRY_CFG, "base_delay", default=5.0)
RETRY_MAX    = _g(RETRY_CFG, "max_delay",  default=120.0)
RETRY_MULT   = _g(RETRY_CFG, "multiplier", default=2.0)
RETRY_JITTER = _g(RETRY_CFG, "jitter",     default=True)

# ── logging ───────────────────────────────────────────────────────────────────

def setup_logging(verbose: bool = False):
    """Configure root logger based on verbosity level."""
    lvl = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=lvl,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
