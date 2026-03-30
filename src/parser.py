"""Parse .md files from the ebook-treasure-chest GitHub repo.

Supports two formats per book entry in a .md file:

  1. Title-header format (legacy):
     # 书名 / 作者
     - [epub](https://...)
     - [mobi](https://...)
     - [azw3](https://...)

  2. Table format:
     | 书名 | 作者 | epub/mobi/azw3 |
     | 磨坊信札 | 阿尔封斯・都德 | [下载](https://url89.ctfile.com/f/...?p=8866) |
"""
import re
from pathlib import Path
from typing import Iterator, Optional

# ── regex patterns ─────────────────────────────────────────────────────────────

# Match header lines like: # 书名 / 作者名
_HEADER_RE = re.compile(r"^#\s*(.+?)(?:\s*/\s*(.+))?$")

# Match link lines
_LINK_RE = re.compile(r"- \[([^\]]+)\]\((https?://[^\)]+)\)")

# ctfile.net / z701.com / url89.ctfile.com patterns
_CTFILE_RE = re.compile(
    r"(https?://(?:www\.)?(?:url89\.ctfile\.com|ctfile\.net|z701\.com)"
    r"/[^\s\)\"\']+)"
)

# P0-1: Extract task_id and file_key from URL path like /f/USERID-FILEID-CHK
# Example: https://url89.ctfile.com/f/31084289-1357006945-240989?p=8866
#   → task_id=1357006945, file_key=240989
_CTFILE_PATH_RE = re.compile(
    r"/f/\d+-(\d+)-(\w+)"   # /f/USERID-TASKID-FILEKEY
)

# ── Table-format helpers ───────────────────────────────────────────────────────

# Detect table separator / header row (| 书名 | 作者 | epub/mobi/azw3 |)
_TABLE_HDR_RE = re.compile(r"^\|\s*书名\s*\|\s*作者\s*\|\s*.*?\s*\|?\s*$")

# Match a data row: | title | author | [fmt](url) |  (third cell may contain multiple links)
_TABLE_ROW_RE = re.compile(r"^\|\s*(.+?)\s*\|\s*(.+?)\s*\|\s*(.+?)\s*\|?\s*$")

# Extract [fmt](url) pairs from a cell that may contain multiple links
_TABLE_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\)]+)\)")


def _extract_ctfile_links(cell: str) -> list[tuple[str, str, str, str]]:
    """
    From a table cell like '[epub](url) [mobi](url2)' extract [(fmt, url, task_id, file_key), ...].
    Skips non-ctfile links and unknown formats.

    Returns:
        List of (format, url, task_id, file_key) tuples.
        task_id and file_key are empty string if not found in URL.
    """
    results = []
    for fmt, url in _TABLE_LINK_RE.findall(cell):
        fmt_lower = fmt.lower()
        # Accept "下载" as a generic link, or specific format names
        if fmt_lower not in ("epub", "mobi", "azw3", "zip", "下载"):
            continue
        if not _CTFILE_RE.match(url):
            continue
        # Normalise "下载" → "epub" as a sensible default (actual format is in the URL if needed)
        resolved_fmt = fmt_lower if fmt_lower != "下载" else ""

        # P0-1: Extract task_id and file_key from URL path
        m = _CTFILE_PATH_RE.search(url)
        if m:
            task_id, file_key = m.group(1), m.group(2)
        else:
            task_id, file_key = "", ""

        results.append((resolved_fmt, url, task_id, file_key))
    return results


def parse_md_file(path: Path) -> Iterator[dict]:
    """
    Yield dicts for each link found in the .md file.

    Fields: title, author, format, ctfile_url, category, task_id, file_key
    """
    category = path.stem  # 直接取文件名，md/文学.md → 文学

    current_title  = None
    current_author = None
    in_table       = False        # True once we see a table header row
    text = path.read_text(encoding="utf-8", errors="ignore")

    for line in text.splitlines():
        line_stripped = line.strip()
        if not line_stripped:
            continue

        # ── Table header row ──────────────────────────────────────────────────
        if _TABLE_HDR_RE.match(line_stripped):
            in_table = True
            current_title  = None
            current_author = None
            continue

        # ── Table data row ───────────────────────────────────────────────────
        if in_table:
            m = _TABLE_ROW_RE.match(line_stripped)
            if m:
                row_title  = m.group(1).strip()
                row_author = m.group(2).strip() or None
                links_cell = m.group(3).strip()
                for fmt, url, task_id, file_key in _extract_ctfile_links(links_cell):
                    yield {
                        "title":      row_title,
                        "author":     row_author,
                        "format":     fmt or "unknown",
                        "ctfile_url": url,
                        "category":   category,
                        "task_id":    task_id,
                        "file_key":   file_key,
                    }
                continue
            else:
                # End of table block (non-matching line after table rows)
                in_table = False

        # ── Title-header format ───────────────────────────────────────────────
        m = _HEADER_RE.match(line_stripped)
        if m:
            current_title  = m.group(1).strip()
            current_author = (m.group(2) or "").strip() or None
            continue

        # Link lines — capture all ctfile URLs on the line
        for fmt, url in _LINK_RE.findall(line_stripped):
            fmt_lower = fmt.lower()
            if fmt_lower not in ("epub", "mobi", "azw3", "zip"):
                continue          # skip unknown formats
            if not _CTFILE_RE.match(url):
                continue          # skip non-ctfile links
            # Also try to extract task_id/file_key for header-format links
            m_path = _CTFILE_PATH_RE.search(url)
            if m_path:
                task_id_h, file_key_h = m_path.group(1), m_path.group(2)
            else:
                task_id_h, file_key_h = "", ""
            yield {
                "title":      current_title  or path.stem,
                "author":     current_author,
                "format":     fmt_lower,
                "ctfile_url": url,
                "category":   category,
                "task_id":    task_id_h,
                "file_key":   file_key_h,
            }


def parse_md_dir(md_dir: Path,
                 category: Optional[str] = None) -> Iterator[dict]:
    """
    Recursively walk md_dir, parse every .md file.

    Args:
        md_dir:    root directory containing category subdirs.
        category:  if set, only that subdirectory is scanned.
    """
    md_dir = Path(md_dir)
    if category:
        # P0-2: add .md suffix so "文学" resolves to "文学.md"
        search = [md_dir / f"{category}.md"]
    else:
        search = list(md_dir.rglob("*.md"))

    for path in search:
        if not path.is_file():
            continue
        yield from parse_md_file(path)


# ── CLI helpers ───────────────────────────────────────────────────────────────

def print_parsed(md_dir: Path, category: Optional[str] = None, limit: int = 20):
    """Preview parsed entries (for --dry-run)."""
    count = 0
    for entry in parse_md_dir(md_dir, category=category):
        print(f"[{entry['category']}] {entry['title']} / {entry['author']} "
              f"→ {entry['format']} : {entry['ctfile_url']}"
              f" | task_id={entry['task_id']} file_key={entry['file_key']}")
        count += 1
        if limit and count >= limit:
            print(f"... (showing first {limit} entries, {count} total)")
            break
    if count == 0:
        print("No entries found.")
    else:
        print(f"Total entries found: {count}")


def cmd_parse(args):
    """CLI command: parse md files and preview entries."""
    from pathlib import Path as _Path
    md_dir = _Path(args.md_dir).expanduser()
    if not md_dir.exists():
        import sys
        sys.exit(f"md_dir not found: {md_dir}")
    print_parsed(md_dir, category=args.category, limit=args.limit)
