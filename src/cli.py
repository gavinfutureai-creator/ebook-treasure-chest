#!/usr/bin/env python3
"""ebook-treasure-chest CLI — argument parsing and subcommand registration only."""
import argparse

# ── command implementations (moved to their home modules) ───────────────────────
from .database import cmd_init, cmd_status, cmd_retry, cmd_reset
from .parser   import cmd_parse
from .pipeline import cmd_run


# ── argument parser ────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(
        prog="ebook-treasure-chest",
        description="Batch downloader for ctfile-hosted ebooks.",
    )
    root.add_argument("-v", "--verbose", action="store_true",
                      help="Enable verbose (DEBUG) logging")
    sub = root.add_subparsers(dest="command", required=True)

    # parse
    p = sub.add_parser("parse", help="Parse md files and preview entries")
    p.add_argument("md_dir", help="Directory containing .md files")
    p.add_argument("-c", "--category", help="Filter by category subdir")
    p.add_argument("-n", "--limit", type=int, default=20,
                   help="Limit preview entries (default: 20)")
    p.set_defaults(func=cmd_parse)

    # init
    p = sub.add_parser("init", help="Initialize the SQLite database")
    p.set_defaults(func=cmd_init)

    # status
    p = sub.add_parser("status", help="Show task statistics")
    p.set_defaults(func=cmd_status)

    # run
    p = sub.add_parser("run", help="Run the full pipeline (parse → CDN → download)")
    p.add_argument("-d", "--md-dir", default="md",
                   help="Directory with .md files (default: md)")
    p.add_argument("-o", "--dest-dir", default="downloads",
                   help="Download destination (default: downloads)")
    p.add_argument("-c", "--category",
                   help="Process only this category (subdir name)")
    p.add_argument("-w", "--workers", type=int, default=5,
                   help="Concurrent workers (default: 5)")
    p.add_argument("-r", "--retry", type=int, default=3,
                   help="Max retries per task (default: 3)")
    p.add_argument("--use-browser", action="store_true",
                   help="Use Playwright instead of API for CDN fetching")
    p.set_defaults(func=cmd_run)

    # retry
    p = sub.add_parser("retry", help="Re-queue failed tasks for retry")
    p.set_defaults(func=cmd_retry)

    # reset
    p = sub.add_parser("reset", help="Reset all tasks to pending (full restart)")
    p.set_defaults(func=cmd_reset)

    return root


def main():
    from .config import setup_logging
    parser = build_parser()
    args = parser.parse_args()
    setup_logging(args.verbose)
    args.func(args)


if __name__ == "__main__":
    main()
