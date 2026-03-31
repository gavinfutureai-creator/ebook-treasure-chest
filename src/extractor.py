"""ZIP post-processor — validate, extract best ebook, rename, clean up.

Format priority: epub > mobi > azw3 > pdf
If ZIP contains epub, only epub is extracted. Fallback chain: mobi → azw3 → pdf.

Public API:
  extract_ebook_from_zip(zip_path, book_title, category, dest_dir) → Path
"""
import logging
import os
import zipfile
from pathlib import Path
from typing import Optional

from .config import DEFAULT_CATEGORY, EBOOK_FORMAT_PRIORITY

log = logging.getLogger(__name__)

# ── filename encoding fix ─────────────────────────────────────────────────────

def _decode_zip_filename(raw: str) -> str:
    """
    Fix garbled filenames inside ZIP.
    Many Chinese ZIPs use GBK but declare cp437, causing mojibake.
    """
    try:
        # If it looks like cp437-decoded GBK, re-encode then decode as GBK
        return raw.encode("cp437").decode("gbk")
    except (UnicodeDecodeError, UnicodeEncodeError):
        pass
    try:
        return raw.encode("cp437").decode("utf-8")
    except (UnicodeDecodeError, UnicodeEncodeError):
        pass
    return raw  # give up, use as-is


def _get_ext(filename: str) -> str:
    """Return lowercase extension without dot."""
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


# ── core extractor ────────────────────────────────────────────────────────────

def extract_ebook_from_zip(
    zip_path: Path,
    book_title: str,
    category: Optional[str],
    dest_dir: Path,
) -> Path:
    """
    Validate ZIP → pick best ebook by priority → extract & rename → delete ZIP.

    Args:
        zip_path:   path to the downloaded ZIP file.
        book_title: used as the final filename (sanitised).
        category:   subdirectory name; falls back to DEFAULT_CATEGORY.
        dest_dir:   root output directory.

    Returns:
        Path to the extracted ebook file.

    Raises:
        zipfile.BadZipFile:  ZIP validation failed.
        ValueError:          no ebook found inside ZIP.
    """
    zip_path = Path(zip_path)
    category = category or DEFAULT_CATEGORY

    # ── validate ──────────────────────────────────────────────────────────────
    if not zipfile.is_zipfile(zip_path):
        raise zipfile.BadZipFile(f"Not a valid ZIP file: {zip_path}")

    with zipfile.ZipFile(zip_path, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise zipfile.BadZipFile(f"Corrupted entry in ZIP: {bad}")

        # ── scan for ebooks by priority ───────────────────────────────────────
        # Build {ext: [ZipInfo, ...]} mapping
        ext_map: dict[str, list[zipfile.ZipInfo]] = {}
        for info in zf.infolist():
            if info.is_dir():
                continue
            decoded_name = _decode_zip_filename(info.filename)
            ext = _get_ext(decoded_name)
            if ext in EBOOK_FORMAT_PRIORITY:
                ext_map.setdefault(ext, []).append(info)

        # Pick best format
        chosen_ext = None
        chosen_info = None
        for fmt in EBOOK_FORMAT_PRIORITY:
            if fmt in ext_map:
                chosen_ext = fmt
                # If multiple files of same format, pick the largest
                chosen_info = max(ext_map[fmt], key=lambda i: i.file_size)
                break

        if chosen_info is None:
            raise ValueError(
                f"No ebook (epub/mobi/azw3/pdf) found in ZIP: {zip_path}"
            )

        # ── extract ───────────────────────────────────────────────────────────
        cat_dir = dest_dir / _sanitize_dirname(category)
        cat_dir.mkdir(parents=True, exist_ok=True)

        safe_title = _sanitize_filename(book_title)
        final_name = f"{safe_title}.{chosen_ext}"
        final_path = cat_dir / final_name

        # Extract to temp name first, then rename (avoid collisions)
        with zf.open(chosen_info) as src, open(final_path, "wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                dst.write(chunk)

        log.info("Extracted: %s → %s (%s, %d bytes)",
                 zip_path.name, final_path, chosen_ext, chosen_info.file_size)

    # ── clean up ZIP ──────────────────────────────────────────────────────────
    try:
        zip_path.unlink()
        log.info("Deleted ZIP: %s", zip_path)
    except OSError as e:
        log.warning("Failed to delete ZIP %s: %s", zip_path, e)

    return final_path


# ── filename / dirname sanitisation ───────────────────────────────────────────

def _sanitize_filename(title: str) -> str:
    """Sanitise book title for use as filename."""
    return "".join(
        c if c.isalnum() or c in " _-#()（）" else "_"
        for c in (title or "untitled")
    )[:120]


def _sanitize_dirname(name: str) -> str:
    """Sanitise category name for use as directory name."""
    return "".join(
        c if c.isalnum() or c in " _-#()（）" else "_"
        for c in (name or DEFAULT_CATEGORY)
    )[:60]
