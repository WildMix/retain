"""Native protocol-agnostic HTTP/JSON daemon for Retain (with optional MCP mount).

Runs on loopback TCP (127.0.0.1) or a local Unix domain socket with built-in
DNS-rebinding protection across every route. Zero hard dependency on MCP: the
optional /mcp Streamable HTTP adapter is imported and mounted only when enabled.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import re
from urllib.parse import urlparse

import anyio
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from retain.service import MemoryService, parse_save_response, validate_workdir

MAX_BODY_BYTES = 262_144  # 256 KiB
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_HOST_PATTERN = re.compile(r"^(127\.0\.0\.1|localhost|\[::1\])(?::(\d{1,5}))?$", re.IGNORECASE)


def _valid_host(value: str) -> bool:
    match = _HOST_PATTERN.fullmatch(value.strip())
    if not match:
        return False
    port = match.group(2)
    return port is None or 1 <= int(port) <= 65535


def _valid_origin(value: str) -> bool:
    parsed = urlparse(value.strip())
    return (
        parsed.scheme in ("http", "https")
        and (parsed.hostname or "").lower() in _LOOPBACK_HOSTS
        and not parsed.username
        and not parsed.password
    )


class LoopbackSecurityMiddleware:
    """Reject DNS-rebinding Host and cross-origin browser Origin headers on all routes."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        hosts = []
        origins = []
        for raw_key, raw_val in scope.get("headers", ()):
            key = raw_key.lower()
            if key == b"host":
                hosts.append(raw_val.decode("latin-1"))
            elif key == b"origin":
                origins.append(raw_val.decode("latin-1"))
        if len(hosts) > 1 or any(not _valid_host(h) for h in hosts):
            response = JSONResponse(
                {"ok": False, "error": "Invalid Host header; only loopback hosts are allowed."},
                status_code=421,
            )
            await response(scope, receive, send)
            return
        if any(not _valid_origin(o) for o in origins):
            response = JSONResponse(
                {"ok": False, "error": "Invalid Origin header; cross-origin requests are forbidden."},
                status_code=403,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def _json_body(request: Request) -> dict:
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise ValueError("Request body exceeds maximum allowed size.")
    if not raw.strip():
        return {}
    try:
        payload = json.loads(raw)
    except ValueError as error:
        raise ValueError("Request body must be valid JSON.") from error
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return payload


def _str_field(payload: dict, name: str, default: str = "", *, required: bool = False) -> str:
    value = payload.get(name, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        raise ValueError(f"Field '{name}' must be a string.")
    if required and not value.strip():
        raise ValueError(f"Field '{name}' is required.")
    return value


def _int_field(payload: dict, name: str, default: int = 0) -> int:
    value = payload.get(name, default)
    if value is None:
        return default
    if type(value) is not int:
        raise ValueError(f"Field '{name}' must be an integer.")
    return value


def _query_int(params, name: str, default: int) -> int:
    raw = params.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError as error:
        raise ValueError(f"Query parameter '{name}' must be an integer.") from error


def _error_response(error: Exception) -> JSONResponse:
    if isinstance(error, ValueError):
        return JSONResponse({"ok": False, "error": str(error), "error_type": "validation"}, status_code=400)
    return JSONResponse({"ok": False, "error": str(error), "error_type": "service"}, status_code=503)


def create_app(
    service: MemoryService,
    *,
    enable_mcp: bool = False,
    mcp_server=None,
) -> Starlette:
    """Build the Starlette ASGI app serving Retain's native HTTP/JSON API (and optional /mcp)."""

    async def health(request: Request):
        payload = service.health()
        return JSONResponse(payload, status_code=200 if payload["model_loaded"] else 503)

    async def contexts(request: Request):
        try:
            payload = await anyio.to_thread.run_sync(service.list_contexts)
            return JSONResponse({"ok": True, **payload})
        except Exception as error:
            return _error_response(error)

    async def search(request: Request):
        try:
            body = await _json_body(request)
            query = _str_field(body, "query", required=True)
            context = _str_field(body, "context")
            project = _str_field(body, "project")
            workdir = _str_field(body, "workdir")
            view = _str_field(body, "view", "compact")
            hint_style = _str_field(body, "hint_style", "http")
            if hint_style not in ("cli", "http", "mcp"):
                raise ValueError("hint_style must be cli, http or mcp.")
            directory = "" if context or project else validate_workdir(workdir, allow_cwd=False)
            text = await service.search_async(
                query, directory, context=context, project=project, view=view, hint_style=hint_style
            )
            return JSONResponse({"ok": True, "text": text, "view": view})
        except Exception as error:
            return _error_response(error)

    async def save_note(request: Request):
        try:
            body = await _json_body(request)
            title = _str_field(body, "title", required=True)
            content = _str_field(body, "content", required=True)
            context = _str_field(body, "context")
            project = _str_field(body, "project")
            workdir = _str_field(body, "workdir")
            agent = _str_field(body, "agent")
            evidence = _str_field(body, "evidence")
            relationship = _str_field(body, "relationship")
            related_memory_id = _str_field(body, "related_memory_id")
            expected_revision = _int_field(body, "expected_revision", 0)
            directory = "" if context or project else validate_workdir(workdir, allow_cwd=False)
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
            return JSONResponse({"ok": True, **parse_save_response(text)})
        except Exception as error:
            return _error_response(error)

    async def get_history(request: Request):
        try:
            if request.method == "POST":
                body = await _json_body(request)
                memory_id = _str_field(body, "memory_id", required=True)
                context = _str_field(body, "context")
                project = _str_field(body, "project")
                workdir = _str_field(body, "workdir")
                before_revision = _int_field(body, "before_revision", 0)
                limit = _int_field(body, "limit", 5)
            else:
                memory_id = request.path_params["memory_id"]
                params = request.query_params
                context = params.get("context", "")
                project = params.get("project", "")
                workdir = params.get("workdir", "")
                before_revision = _query_int(params, "before_revision", 0)
                limit = _query_int(params, "limit", 5)
            directory = "" if context or project else validate_workdir(workdir, allow_cwd=False)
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
            return JSONResponse({"ok": True, "memory_id": memory_id, "text": text})
        except Exception as error:
            return _error_response(error)

    async def fetch_source(request: Request):
        try:
            body = await _json_body(request)
            source = _str_field(body, "source", required=True)
            doc_id = _str_field(body, "id", required=True)
            context = _str_field(body, "context")
            project = _str_field(body, "project")
            workdir = _str_field(body, "workdir")
            directory = "" if context or project else validate_workdir(workdir, allow_cwd=False)
            result = await service.fetch_document_async(
                source, doc_id, directory, context=context, project=project
            )
            return JSONResponse({"ok": True, "result": result})
        except Exception as error:
            return _error_response(error)

    routes: list = [
        Route("/health", endpoint=health, methods=["GET"]),
        Route("/v1/contexts", endpoint=contexts, methods=["GET"]),
        Route("/v1/search", endpoint=search, methods=["POST"]),
        Route("/v1/notes", endpoint=save_note, methods=["POST"]),
        Route("/v1/history", endpoint=get_history, methods=["POST"]),
        Route("/v1/history/{memory_id:str}", endpoint=get_history, methods=["GET"]),
        Route("/v1/sources/fetch", endpoint=fetch_source, methods=["POST"]),
    ]

    mcp_instance = None
    if enable_mcp or mcp_server is not None:
        if mcp_server is not None:
            mcp_instance = mcp_server
        else:
            from retain.mcp_adapter import build_mcp
            mcp_instance = build_mcp(service, shared_http=True)
        if "mcp" not in service.protocols:
            service.protocols.append("mcp")
        mcp_app = mcp_instance.streamable_http_app()
        # Attach only MCP's protocol route(s); Retain already owns /health and /v1/*.
        existing_paths = {route.path for route in routes}
        for route in mcp_app.routes:
            if getattr(route, "path", None) not in existing_paths:
                routes.append(route)

    @asynccontextmanager
    async def lifespan(_app):
        if mcp_instance is not None:
            async with mcp_instance.session_manager.run():
                yield
        else:
            yield

    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(LoopbackSecurityMiddleware)
    return app


def serve_http(
    service: MemoryService,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    unix_socket: str = "",
    enable_mcp: bool = False,
    mcp_server=None,
    warmup: bool = True,
) -> None:
    """Warm up the service and run the Retain HTTP daemon on loopback or a Unix socket."""
    import uvicorn

    if not unix_socket:
        if host.lower() not in _LOOPBACK_HOSTS:
            raise ValueError("Retain HTTP daemon binds to loopback only (127.0.0.1, localhost, or ::1).")
        if not 1 <= port <= 65535:
            raise ValueError("HTTP port must be between 1 and 65535.")

    protocols = ["http"]
    if unix_socket:
        protocols.append("unix-socket")
    if enable_mcp or mcp_server is not None:
        protocols.append("mcp")
    service.protocols = protocols

    elapsed = service.warmup() if warmup else 0.0
    app = create_app(service, enable_mcp=enable_mcp, mcp_server=mcp_server)

    if unix_socket:
        sock_path = Path(unix_socket)
        sock_path.parent.mkdir(parents=True, exist_ok=True)
        if sock_path.exists():
            if not sock_path.is_socket():
                raise ValueError(f"Refusing to overwrite non-socket file: {sock_path}")
            sock_path.unlink()
        endpoint = f"unix://{sock_path}"
        config = uvicorn.Config(app, uds=str(sock_path), log_level="warning")
    else:
        endpoint = f"http://{host}:{port}"
        config = uvicorn.Config(app, host=host, port=port, log_level="warning")

    proto_label = ", ".join(service.protocols)
    print(
        f"Model ready in {elapsed:.1f}s; serving {endpoint} "
        f"(protocols: {proto_label}; pid {os.getpid()})",
        flush=True,
    )
    uvicorn.Server(config).run()
