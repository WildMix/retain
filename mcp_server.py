"""Compatibility MCP entrypoint backed by Retain's protocol-agnostic core service.

Retain is not an MCP-only service: use `retain serve` (native HTTP/JSON API by default,
optional `--mcp`) and `bin/retain` (CLI, with `--direct` for serverless usage).
This module preserves the `mcp_server.py` CLI and Python API for existing MCP clients,
launch scripts and tests.

    python mcp_server.py                             # MCP over stdio
    python mcp_server.py --transport streamable-http # Retain HTTP API + optional /mcp
    python mcp_server.py --query "..."               # one-off terminal search
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from typing import Literal

import anyio
import memory_sources
from memory_routing import configured_router
from memory_store import (
    INDEX_NAME,
    PROJECT_OVERRIDE,
    check_model,
    connect,
    hold_wsl_open,
    load_model,
)
from retain.cli import _exit_with_parent
from retain.service import (
    CANDIDATES,
    MAX_NOTE_CHARS,
    MemoryService,
    RETRIEVAL_GUIDANCE,
    SEARCH_GUIDANCE,
    SearchView,
    TOP_K,
    note_chunks,
)

_model = None
_model_lock = threading.Lock()
_inference_lock = threading.Lock()
_shared_http = False
_router = None
_sources = None


def embedding_model():
    global _model
    with _model_lock:
        if _model is None:
            _model = load_model()
        return _model


class _CompatService(MemoryService):
    """Delegates Retain service calls while honoring module-level state and test patches."""

    def __init__(self):
        super().__init__(protocols=("http", "mcp"))
        self._inference_lock = _inference_lock

    @property
    def router(self):
        return _router

    @router.setter
    def router(self, value):
        global _router
        _router = value

    @property
    def sources(self):
        return _sources

    @sources.setter
    def sources(self, value):
        global _sources
        _sources = value

    @property
    def model_loaded(self) -> bool:
        return _model is not None

    def embedding_model(self):
        return embedding_model()

    def _connect(self):
        return connect()

    def source_scope(self, directory: str, context: str = "", project: str = "") -> tuple[str, str]:
        return source_scope(directory, context, project)

    def _local_search(self, query: str, directory: str, context: str = "", project: str = "",
                      view: SearchView = "compact", *, hint_style="mcp") -> str:
        if _local_search is not _default_local_search:
            return _local_search(query, directory, context, project, view)
        return super()._local_search(query, directory, context, project, view, hint_style=hint_style)


_service = _CompatService()


def destination(directory: str, *, writing: bool = False, context: str = "", project: str = ""):
    return MemoryService.destination(_service, directory, writing=writing, context=context, project=project)


def source_scope(directory: str, context: str = "", project: str = "") -> tuple[str, str]:
    return MemoryService.source_scope(_service, directory, context, project)


def _default_local_search(query: str, directory: str, context: str = "", project: str = "",
                          view: SearchView = "compact") -> str:
    return MemoryService._local_search(_service, query, directory, context, project, view, hint_style="mcp")


_local_search = _default_local_search


def _default_search(query: str, directory: str, context: str = "", project: str = "",
                    view: SearchView = "compact") -> str:
    return _service.search(query, directory, context=context, project=project, view=view, hint_style="mcp")


search = _default_search


def save(title: str, content: str, directory: str, agent: str, context: str = "", project: str = "",
         relationship: str = "", related_memory_id: str = "", expected_revision: int = 0, evidence: str = "") -> str:
    return _service.save(
        title,
        content,
        directory,
        agent,
        context=context,
        project=project,
        relationship=relationship,
        related_memory_id=related_memory_id,
        expected_revision=expected_revision,
        evidence=evidence,
    )


def history(memory_id: str, directory: str, context: str = "", project: str = "",
            before_revision: int = 0, limit: int = 5) -> str:
    return _service.history(
        memory_id,
        directory,
        context=context,
        project=project,
        before_revision=before_revision,
        limit=limit,
    )


async def _directory(ctx, workdir: str) -> str:
    from retain.mcp_adapter import resolve_mcp_directory
    return await resolve_mcp_directory(ctx, workdir, shared_http=_shared_http)


async def list_memory_contexts() -> str:
    payload = await anyio.to_thread.run_sync(_service.list_contexts)
    return json.dumps(payload)


async def search_project_memory(query: str, ctx, workdir: str = "", context: str = "",
                                project: str = "", view: SearchView = "compact") -> str:
    directory = "" if context or project else await _directory(ctx, workdir)
    if search is not _default_search:
        return await anyio.to_thread.run_sync(search, query, directory, context, project, view)
    return await _service.search_async(query, directory, context=context, project=project, view=view, hint_style="mcp")


async def get_context_document(source: str, id: str, ctx, workdir: str = "",
                               context: str = "", project: str = "") -> str:
    if not _sources:
        raise ValueError("No external context sources are configured")
    directory = "" if context or project else await _directory(ctx, workdir)
    payload = await _service.fetch_document_async(source, id, directory, context=context, project=project)
    return json.dumps(payload, ensure_ascii=False)


async def save_to_project_memory(title: str, content: str, ctx, workdir: str = "",
                                 context: str = "", project: str = "",
                                 relationship: Literal["", "supersedes", "contradicts"] = "",
                                 related_memory_id: str = "", expected_revision: int = 0,
                                 evidence: str = "") -> str:
    directory = "" if context or project else await _directory(ctx, workdir)
    client = ctx.session.client_params.clientInfo if ctx.session.client_params else None
    return await anyio.to_thread.run_sync(
        save,
        title,
        content,
        directory,
        client.name if client else "",
        context,
        project,
        relationship,
        related_memory_id,
        expected_revision,
        evidence,
    )


async def get_memory_history(memory_id: str, ctx, workdir: str = "", context: str = "",
                             project: str = "", before_revision: int = 0, limit: int = 5) -> str:
    directory = "" if context or project else await _directory(ctx, workdir)
    return await anyio.to_thread.run_sync(history, memory_id, directory, context, project, before_revision, limit)


def _build_compat_mcp():
    from retain.mcp_adapter import build_mcp
    return build_mcp(_service, shared_http_getter=lambda: _shared_http)


def main() -> None:
    global _shared_http, _router, _sources
    parser = argparse.ArgumentParser(description="Retain compatibility MCP server (stdio or HTTP + /mcp).")
    parser.add_argument("--query", help="print one search and exit instead of serving")
    parser.add_argument("--workdir", default=os.getcwd(), help="directory whose project --query searches")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--port", type=int, default=8765, help="local HTTP port (default: 8765)")
    parser.add_argument("--parent-pid", type=int, help="Windows HTTP worker PID; exit when that process ends")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    _shared_http = args.transport == "streamable-http"
    if _shared_http and (args.query is not None or PROJECT_OVERRIDE):
        parser.error("shared HTTP cannot use --query or MEMORY_PROJECT; use per-call workdir and repository IDs")
    _router = configured_router()
    if _router and PROJECT_OVERRIDE:
        parser.error("MEMORY_ROUTES cannot be combined with MEMORY_PROJECT")
    _sources = memory_sources.configured_sources(_router)
    if args.parent_pid is not None:
        if sys.platform != "win32" or not _shared_http or args.parent_pid <= 0:
            parser.error("--parent-pid requires Windows HTTP mode and a positive worker PID")
        _exit_with_parent(args.parent_pid)
    hold_wsl_open()
    if args.query is None:
        if _shared_http:
            from retain.http_api import serve_http
            serve_http(_service, host="127.0.0.1", port=args.port, enable_mcp=True, mcp_server=_build_compat_mcp())
            return
        from retain.mcp_adapter import serve_mcp_stdio
        serve_mcp_stdio(_service)
        return
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    try:
        print(search(args.query, args.workdir))
    except RuntimeError as e:
        sys.exit(str(e))


if __name__ == "__main__":
    main()
