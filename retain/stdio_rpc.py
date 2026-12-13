"""Protocol-agnostic JSON-RPC 2.0 over newline-delimited stdio for Retain.

Allows any tool, language runtime or agent that prefers a direct stdin/stdout pipe
to query and update Retain without MCP or a local HTTP server.
"""
from __future__ import annotations

import json
import sys
import threading

import anyio

from retain.service import MemoryService, parse_save_response, validate_workdir


def _rpc_error(req_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _rpc_result(req_id, result) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _require_str(params: dict, name: str, default: str = "", *, required: bool = False) -> str:
    value = params.get(name, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ValueError(f"Parameter '{name}' must be a string.")
    if required and not value.strip():
        raise ValueError(f"Parameter '{name}' is required.")
    return value


def _require_int(params: dict, name: str, default: int = 0) -> int:
    value = params.get(name, default)
    if value is None:
        return default
    if type(value) is not int:
        raise ValueError(f"Parameter '{name}' must be an integer.")
    return value


async def handle_request(service: MemoryService, request: dict) -> dict | None:
    """Process one decoded JSON-RPC 2.0 request object; returns None for notifications."""
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "Invalid JSON-RPC 2.0 request.")
    req_id = request.get("id")
    is_notification = "id" not in request
    method = request.get("method")
    params = request.get("params")
    if not isinstance(method, str):
        return None if is_notification else _rpc_error(req_id, -32600, "Missing or invalid method.")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return None if is_notification else _rpc_error(req_id, -32602, "params must be a JSON object.")

    try:
        if method == "health":
            result = service.health()
        elif method == "contexts":
            result = await anyio.to_thread.run_sync(service.list_contexts)
        elif method == "search":
            query = _require_str(params, "query", required=True)
            context = _require_str(params, "context")
            project = _require_str(params, "project")
            workdir = _require_str(params, "workdir")
            view = _require_str(params, "view", "compact")
            hint_style = _require_str(params, "hint_style", "cli")
            if hint_style not in ("cli", "http", "mcp"):
                raise ValueError("hint_style must be cli, http or mcp.")
            directory = "" if context or project else validate_workdir(workdir, allow_cwd=True)
            text = await service.search_async(
                query, directory, context=context, project=project, view=view, hint_style=hint_style
            )
            result = {"text": text, "view": view}
        elif method == "save":
            title = _require_str(params, "title", required=True)
            content = _require_str(params, "content", required=True)
            context = _require_str(params, "context")
            project = _require_str(params, "project")
            workdir = _require_str(params, "workdir")
            agent = _require_str(params, "agent")
            evidence = _require_str(params, "evidence")
            relationship = _require_str(params, "relationship")
            related_memory_id = _require_str(params, "related_memory_id")
            expected_revision = _require_int(params, "expected_revision", 0)
            directory = "" if context or project else validate_workdir(workdir, allow_cwd=True)
            text = await anyio.to_thread.run_sync(
                lambda: service.save(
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
            )
            result = parse_save_response(text)
        elif method == "history":
            memory_id = _require_str(params, "memory_id", required=True)
            context = _require_str(params, "context")
            project = _require_str(params, "project")
            workdir = _require_str(params, "workdir")
            before_revision = _require_int(params, "before_revision", 0)
            limit = _require_int(params, "limit", 5)
            directory = "" if context or project else validate_workdir(workdir, allow_cwd=True)
            text = await anyio.to_thread.run_sync(
                lambda: service.history(
                    memory_id,
                    directory,
                    context=context,
                    project=project,
                    before_revision=before_revision,
                    limit=limit,
                )
            )
            result = {"memory_id": memory_id, "text": text}
        elif method == "fetch":
            source = _require_str(params, "source", required=True)
            doc_id = _require_str(params, "id", required=True)
            context = _require_str(params, "context")
            project = _require_str(params, "project")
            workdir = _require_str(params, "workdir")
            directory = "" if context or project else validate_workdir(workdir, allow_cwd=True)
            result = await service.fetch_document_async(
                source, doc_id, directory, context=context, project=project
            )
        else:
            return None if is_notification else _rpc_error(req_id, -32601, f"Unknown method: {method}")
        return None if is_notification else _rpc_result(req_id, result)
    except ValueError as error:
        return None if is_notification else _rpc_error(req_id, -32602, str(error))
    except Exception as error:
        return None if is_notification else _rpc_error(req_id, -32000, str(error))


def serve_stdio(service: MemoryService, *, stdin=None, stdout=None, preload_model: bool = True) -> None:
    """Serve newline-delimited JSON-RPC 2.0 requests on stdin/stdout."""
    service.protocols = ["jsonrpc-stdio"]
    if preload_model:
        threading.Thread(target=service.embedding_model, name="model-loader", daemon=True).start()
    reader = stdin or sys.stdin
    writer = stdout or sys.stdout

    async def loop():
        while True:
            line = await anyio.to_thread.run_sync(reader.readline)
            if not line:
                break
            stripped = line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
            except ValueError:
                response = _rpc_error(None, -32700, "Parse error: invalid JSON.")
            else:
                response = await handle_request(service, payload)
            if response is not None:
                writer.write(json.dumps(response, ensure_ascii=False) + "\n")
                writer.flush()

    anyio.run(loop)
