"""Compatibility CLI entrypoint delegating to Retain's protocol-agnostic CLI (retain.cli).

No MCP dependency: communicates over Retain's native HTTP/JSON API (or --direct).
Prefer `bin/retain` (or `python -m retain`) for new setups.
"""
from __future__ import annotations

from retain.cli import (
    CliError,
    DEFAULT_URL,
    DirectBackend,
    ENTRY_SEPARATOR,
    HttpBackend,
    ToolError,
    bounded,
    brief_cli,
    default_max_chars,
    default_url,
    describe_contexts,
    describe_project,
    format_fetched_document,
    format_status,
    main as _retain_main,
    normalize_base_url,
    run as _retain_run,
    selection,
)

URL = default_url()
MAX_CHARS = default_max_chars()


def run(argv=None, *, backend=None) -> int:
    return _retain_run(argv, prog="memory", backend=backend)


def main(argv=None) -> None:
    _retain_main(argv, prog="memory")


if __name__ == "__main__":
    main()
