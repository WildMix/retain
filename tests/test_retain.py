"""Comprehensive tests for Retain: protocol-agnostic service, native HTTP/JSON API,
CLI (daemon HTTP, Unix socket, --direct serverless), stdio JSON-RPC, optional MCP mount,
and regression tests for reviewed bugs.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import numpy as np
import redis

import memory_history as history
import memory_results as results
import memory_sources as sources
import memory_store as store
from retain import APP_NAME, API_VERSION, VERSION
from retain.cli import DirectBackend, HttpBackend, format_fetched_document, format_status, run as cli_run
from retain.http_api import create_app
from retain.service import MemoryService, parse_save_response
from retain.stdio_rpc import handle_request, serve_stdio
from tests.support import TinyModel


class FakeService(MemoryService):
    """In-memory stub for fast, deterministic protocol adapter testing."""

    def __init__(self, *, model_loaded: bool = True, routed: bool = True):
        super().__init__(protocols=("http",))
        if model_loaded:
            self._model = TinyModel()
        self._routed = routed
        self.calls: list[tuple] = []

    def list_contexts(self) -> dict:
        self.calls.append(("contexts",))
        if not self._routed:
            return {"contexts": [], "message": "Unrouted."}
        return {
            "search_guidance": "Split multi-scope queries.",
            "contexts": [
                {
                    "context": "work",
                    "domain": "work",
                    "read_only": False,
                    "project_required": False,
                    "projects": ["nova"],
                    "resources": {"nova": ["CAT.md"]},
                    "context_sources": [{"id": "confluence", "projects": ["nova"], "read_only": True}],
                }
            ],
        }

    async def search_async(self, query, directory="", context="", project="", view="compact", *, hint_style="cli"):
        self.calls.append(("search", query, directory, context, project, view, hint_style))
        if directory and "unmapped" in directory:
            raise ValueError("No memory route for this directory.")
        return f'1 closest entry of project "{project or "nova"}" for "{query}":\nUse retain history n-abc123\n\n[1] note Result'

    def search(self, query, directory="", context="", project="", view="compact", *, hint_style="cli"):
        self.calls.append(("search", query, directory, context, project, view, hint_style))
        if directory and "unmapped" in directory:
            raise ValueError("No memory route for this directory.")
        return f'1 closest entry of project "{project or "nova"}" for "{query}":\n\n[1] note Result'

    def save(self, title, content, directory="", agent="", context="", project="",
             relationship="", related_memory_id="", expected_revision=0, evidence=""):
        self.calls.append(("save", title, content, directory, agent, context, project,
                           relationship, related_memory_id, expected_revision, evidence))
        return f'Saved note abcdef1234567890 to the memory of project "{project or "nova"}". Memory n-abcdef1234567890, revision 2.'

    def history(self, memory_id, directory="", context="", project="", before_revision=0, limit=5):
        self.calls.append(("history", memory_id, directory, context, project, before_revision, limit))
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError("limit must be an integer 1-10")
        return f'History of {memory_id} in project "{project or "nova"}".\n\nRevision 1 (current)\nBody'

    async def fetch_document_async(self, source, id, directory="", context="", project=""):
        self.calls.append(("fetch", source, id, directory, context, project))
        return {
            "source": source,
            "retrievedAt": "2026-12-13T12:00:00Z",
            "document": {
                "id": id,
                "title": "Architecture Page",
                "url": "https://wiki.example.org/pages/42",
                "content": "Reference page content.",
                "version": "5",
                "updatedAt": "2026-12-10T10:00:00Z",
                "truncated": False,
            },
        }


class NativeHttpApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_and_optional_mcp_disabled_by_default(self):
        loading = FakeService(model_loaded=False)
        app_loading = create_app(loading, enable_mcp=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_loading), base_url="http://127.0.0.1:8765") as client:
            resp = await client.get("/health")
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(resp.json()["service"], APP_NAME)
            self.assertEqual(resp.json()["status"], "loading")
            self.assertEqual(resp.json()["protocols"], ["http"])
            # MCP is not mounted unless opted in.
            self.assertEqual((await client.post("/mcp", json={})).status_code, 404)

        ready = FakeService(model_loaded=True)
        app_ready = create_app(ready, enable_mcp=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_ready), base_url="http://127.0.0.1:8765") as client:
            resp = await client.get("/health")
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["api_version"], API_VERSION)
            self.assertEqual(body["version"], VERSION)
            self.assertTrue(body["model_loaded"])
            self.assertNotIn("mcp", body["protocols"])

    async def test_optional_mcp_enabled_mounts_mcp_alongside_native_api(self):
        service = FakeService(model_loaded=True)
        app = create_app(service, enable_mcp=True)
        paths = {getattr(route, "path", None) for route in app.routes}
        self.assertIn("/v1/search", paths)
        self.assertIn("/mcp", paths)
        self.assertIn("mcp", service.protocols)
        # Verify the FastMCP tool registry has all 5 tools cleanly registered with valid signatures.
        from retain.mcp_adapter import build_mcp
        mcp = build_mcp(service, shared_http=True)
        tools = {tool.name for tool in await mcp.list_tools()}
        self.assertEqual(tools, {
            "list_memory_contexts",
            "search_project_memory",
            "get_context_document",
            "save_to_project_memory",
            "get_memory_history",
        })
        # Also verify native endpoints still work when MCP is mounted.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
            health = await client.get("/health")
            self.assertEqual(health.status_code, 200)
            self.assertEqual(health.json()["protocols"], ["http", "mcp"])
            search = await client.post("/v1/search", json={"query": "retry", "context": "work"})
            self.assertEqual(search.status_code, 200)
            self.assertIn("retry", search.json()["text"])

    async def test_loopback_dns_rebinding_protection_on_all_routes(self):
        app = create_app(FakeService(), enable_mcp=False)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
            self.assertEqual((await client.get("/health", headers={"Host": "evil.example"})).status_code, 421)
            self.assertEqual((await client.post("/v1/search", headers={"Host": "evil.example:8765"}, json={"query": "x"})).status_code, 421)
            self.assertEqual((await client.post("/v1/search", headers={"Origin": "https://evil.example"}, json={"query": "x"})).status_code, 403)
            self.assertEqual((await client.get("/health", headers={"Origin": "http://localhost:3000"})).status_code, 200)
            self.assertEqual((await client.get("/health", headers={"Host": "localhost"})).status_code, 200)

    async def test_native_v1_endpoints_roundtrip_and_validation(self):
        service = FakeService()
        app = create_app(service, enable_mcp=False)
        with tempfile.TemporaryDirectory() as tmp:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8765") as client:
                ctx = await client.get("/v1/contexts")
                self.assertEqual(ctx.status_code, 200)
                self.assertEqual(ctx.json()["contexts"][0]["context"], "work")

                found = await client.post("/v1/search", json={"query": "retry policy", "context": "work", "hint_style": "cli"})
                self.assertEqual(found.status_code, 200)
                self.assertTrue(found.json()["ok"])
                self.assertIn("retry policy", found.json()["text"])

                saved = await client.post("/v1/notes", json={
                    "title": "Retry", "content": "Retry twice.", "context": "work",
                    "agent": "test-agent", "evidence": "worker.py@abc",
                    "relationship": "supersedes", "related_memory_id": "n-old", "expected_revision": 1,
                })
                self.assertEqual(saved.status_code, 200)
                self.assertEqual(saved.json()["memory_id"], "n-abcdef1234567890")
                self.assertEqual(saved.json()["revision"], 2)
                self.assertFalse(saved.json()["duplicate"])

                hist_get = await client.get("/v1/history/n-abcdef1234567890", params={"context": "work", "limit": "2"})
                self.assertEqual(hist_get.status_code, 200)
                self.assertIn("History of n-abcdef1234567890", hist_get.json()["text"])

                hist_post = await client.post("/v1/history", json={"memory_id": "n-abcdef1234567890", "workdir": tmp, "limit": 1})
                self.assertEqual(hist_post.status_code, 200)

                fetched = await client.post("/v1/sources/fetch", json={"source": "confluence", "id": "42", "context": "work"})
                self.assertEqual(fetched.status_code, 200)
                self.assertEqual(fetched.json()["result"]["document"]["title"], "Architecture Page")

                # Validation checks
                self.assertEqual((await client.post("/v1/search", json={"query": "q"})).status_code, 400)
                self.assertEqual((await client.post("/v1/search", json={"query": "q", "workdir": "relative/path"})).status_code, 400)
                self.assertEqual((await client.post("/v1/notes", json={"title": "T", "content": "C", "context": "work", "expected_revision": True})).status_code, 400)
                self.assertEqual((await client.post("/v1/history", json={"memory_id": "n-1", "context": "work", "limit": True})).status_code, 400)
                self.assertEqual((await client.post("/v1/search", content=b"{not json", headers={"Content-Type": "application/json"})).status_code, 400)


class DirectAndCliFeatureTests(unittest.TestCase):
    def test_direct_backend_runs_all_operations_without_server(self):
        service = FakeService()
        backend = DirectBackend(service=service)

        for argv, expected in [
            (["status"], "retain"),
            (["contexts"], "work (writable, -c work): nova [CAT] (sources: confluence)"),
            (["search", "retry", "policy", "-c", "work"], "retry policy"),
            (["save", "Decision", "-m", "Use native HTTP.", "-c", "work", "--evidence", "README.md"], "Saved note"),
            (["history", "n-abcdef1234567890", "-c", "work"], "History of n-abcdef1234567890"),
            (["fetch", "confluence", "42", "-c", "work"], "Architecture Page"),
            (["fetch", "confluence", "42", "-c", "work", "--json"], '"version": "5"'),
        ]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = cli_run(argv, backend=backend)
            self.assertEqual(code, 0, f"failed for {argv}")
            self.assertIn(expected, out.getvalue())

    def test_save_accepts_file_and_rejects_multiple_content_sources(self):
        backend = DirectBackend(service=FakeService())
        with tempfile.TemporaryDirectory() as tmp:
            note_file = Path(tmp) / "note.md"
            note_file.write_text("Stored from a file.", encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli_run(["save", "From file", "--file", str(note_file), "-c", "work"], backend=backend), 0)
            self.assertIn("Saved note", out.getvalue())
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(cli_run(["save", "Both", "-m", "inline", "--file", str(note_file), "-c", "work"], backend=backend), 1)
            self.assertIn("not multiple content sources", err.getvalue())

    def test_json_output_mode_across_commands(self):
        backend = DirectBackend(service=FakeService())
        for argv, key in [
            (["status", "--json"], "service"),
            (["contexts", "--json"], "contexts"),
            (["search", "topic", "-c", "work", "--json"], "text"),
            (["save", "T", "-m", "Body", "-c", "work", "--json"], "memory_id"),
            (["history", "n-1", "-c", "work", "--json"], "memory_id"),
        ]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli_run(argv, backend=backend), 0)
            parsed = json.loads(out.getvalue())
            self.assertIn(key, parsed)

    @unittest.skipIf(os.name == "nt", "POSIX symlink test")
    def test_symlinked_bin_wrappers_resolve_repo_root(self):
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("retain", "memory"):
                link = Path(tmp) / name
                link.symlink_to(repo / "bin" / name)
                proc = subprocess.run([str(link), "--version"], capture_output=True, text=True, timeout=15)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(VERSION, proc.stdout)

    def test_global_flags_work_before_and_after_subcommand(self):
        from retain.cli import _build_parser
        parser = _build_parser()
        a = parser.parse_args(["--direct", "--json", "search", "retry", "-c", "work"])
        b = parser.parse_args(["search", "retry", "-c", "work", "--direct", "--json"])
        self.assertTrue(a.direct and a.json and b.direct and b.json)
        s1 = parser.parse_args(["--routes", "/tmp/r.json", "serve", "--mcp"])
        s2 = parser.parse_args(["serve", "--routes", "/tmp/r.json", "--mcp"])
        self.assertEqual(s1.routes, Path("/tmp/r.json"))
        self.assertEqual(s2.routes, Path("/tmp/r.json"))
        self.assertTrue(s1.mcp and s2.mcp)

    def test_format_helpers(self):
        self.assertIn("External source 'wiki' error: timeout", format_fetched_document({"source": "wiki", "error": "timeout"}))
        self.assertIn("protocols: http, mcp", format_status({"service": "retain", "version": "2.0.0", "status": "ready", "protocols": ["http", "mcp"], "routed": True, "context_sources": 1, "pid": 99}))


class StdioJsonRpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_jsonrpc_methods_and_errors(self):
        service = FakeService()
        resp = await handle_request(service, {"jsonrpc": "2.0", "id": 1, "method": "health"})
        self.assertEqual(resp["result"]["service"], APP_NAME)

        resp = await handle_request(service, {"jsonrpc": "2.0", "id": 2, "method": "search", "params": {"query": "q", "context": "work"}})
        self.assertIn("q", resp["result"]["text"])

        resp = await handle_request(service, {"jsonrpc": "2.0", "id": 3, "method": "save", "params": {"title": "T", "content": "C", "context": "work"}})
        self.assertEqual(resp["result"]["memory_id"], "n-abcdef1234567890")

        resp = await handle_request(service, {"jsonrpc": "2.0", "id": 4, "method": "history", "params": {"memory_id": "n-1", "context": "work"}})
        self.assertIn("History of n-1", resp["result"]["text"])

        resp = await handle_request(service, {"jsonrpc": "2.0", "id": 5, "method": "fetch", "params": {"source": "confluence", "id": "42", "context": "work"}})
        self.assertEqual(resp["result"]["document"]["id"], "42")

        # Notification produces no response.
        self.assertIsNone(await handle_request(service, {"jsonrpc": "2.0", "method": "health"}))

        # Unknown method and invalid params return JSON-RPC error codes.
        self.assertEqual((await handle_request(service, {"jsonrpc": "2.0", "id": 6, "method": "nope"}))["error"]["code"], -32601)
        self.assertEqual((await handle_request(service, {"jsonrpc": "2.0", "id": 7, "method": "search", "params": {}}))["error"]["code"], -32602)

    def test_stdio_loop_processes_ndjson_and_parse_errors(self):
        service = FakeService()
        inp = io.StringIO(
            '{"jsonrpc":"2.0","id":1,"method":"contexts"}\n'
            'not-json\n'
            '{"jsonrpc":"2.0","method":"health"}\n'
        )
        out = io.StringIO()
        serve_stdio(service, stdin=inp, stdout=out, preload_model=False)
        lines = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["id"], 1)
        self.assertEqual(lines[0]["result"]["contexts"][0]["context"], "work")
        self.assertEqual(lines[1]["error"]["code"], -32700)


class BugFixRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_async_works_inside_running_event_loop_with_external_sources(self):
        """Regression for nested anyio.run() crash when called from an active async event loop."""
        registry = SimpleNamespace(
            selected=MagicMock(return_value=[SimpleNamespace(id="wiki")]),
            gather=AsyncMock(return_value=[{"source": "wiki", "retrievedAt": "now", "results": [], "errors": []}]),
        )
        service = MemoryService(sources=registry)
        with patch.object(service, "source_scope", return_value=("work", "platform")), \
                patch.object(service, "_local_search", return_value="Local match"):
            output = await service.search_async("topic", "", context="work", hint_style="cli")
        self.assertIn("Local match", output)
        self.assertIn("retain fetch <source> <id>", output)

    async def test_confluence_adapter_handles_missing_base_url_without_failing(self):
        """Regression: empty _links.base + relative webui must yield url=None, not invalid_response."""
        cfg = sources.SourceConfig(
            id="wiki", context="work", projects=["nova"], adapter="confluence",
            connection={"transport": "stdio", "command": "unused"},
            search_tool="confluence_searchContent", fetch_tool="confluence_getContent",
            allowed_tools=list(sources.READ_TOOLS),
        )
        search_payload = {"success": True, "data": {"results": [
            {"content": {"id": "7", "title": "Page", "_links": {"webui": "/pages/7"}}, "excerpt": "hello"}
        ]}}
        fetch_payload = {"success": True, "data": {
            "id": "7", "status": "current", "title": "Page", "space": {"key": "NOVA"},
            "body": {"text": {"value": "Body", "truncated": False}}, "version": {"number": 1},
            "_links": {"webui": "/pages/7"},
        }}
        client = SimpleNamespace(call=AsyncMock(side_effect=[search_payload, fetch_payload]))
        adapter = sources.ConfluenceAdapter(cfg, client)
        matches = await adapter.search("hello", 3)
        self.assertEqual(len(matches), 1)
        self.assertIsNone(matches[0].url)
        doc = await adapter.fetch("7")
        self.assertIsNone(doc.url)

    def test_history_rejects_bool_args_and_omits_pagination_hint_at_revision_1(self):
        for kwargs in ({"limit": True}, {"before_revision": False}):
            with self.assertRaises(ValueError):
                history.history(MagicMock(), store.Namespace(), "demo", "n-abc", **kwargs)
        doc = SimpleNamespace(
            id="k", kind="note", project="demo", memory_id="n-abc", note_id="abc",
            revision="1", state="current", heading="Title", content="Body",
            parts="1", join_mode="exact", updated_at="2026-12-13T00:00:00Z",
            source="note abc", agent="tester", conflicts="[]",
        )
        with patch.object(history, "records", side_effect=[[doc], []]), \
                patch.object(history, "text", return_value="Body"):
            text = history.history(MagicMock(), store.Namespace(), "demo", "n-abc", limit=5)
        self.assertNotIn("before_revision=1", text)

    def test_doc_location_handles_missing_line_numbers(self):
        doc = SimpleNamespace(id="d:0", kind="doc", source="guide.md", heading="Intro", content="Body",
                              memory_id="d-1", revision="1", state="current", distance="0.1", conflicts="[]")
        self.assertEqual(results.doc_location(doc), "guide.md")
        rendered = results.compact(None, None, "demo", results.Hit([doc]), b"")
        self.assertIn("guide.md", rendered)

    def test_mutate_prepare_runs_inside_watch_and_retries_on_watch_error(self):
        attempts = []
        pipe = MagicMock()
        pipe.__enter__.return_value = pipe
        pipe.hget.return_value = ""
        pipe.execute.side_effect = [redis.WatchError(), None]
        r = MagicMock()
        r.pipeline.return_value = pipe

        def prepare(_p):
            attempts.append("prepare")
            return f"state-{len(attempts)}"

        seen_states = []

        def queue(_p, state):
            seen_states.append(state)

        store.mutate(r, store.Namespace(), queue, prepare=prepare)
        self.assertEqual(attempts, ["prepare", "prepare"])
        self.assertEqual(seen_states, ["state-1", "state-2"])

    def test_parse_save_response_extracts_new_and_duplicate_metadata(self):
        created = parse_save_response('Saved note abc to the memory of project "demo". Memory n-abc, revision 3.')
        self.assertEqual((created["memory_id"], created["revision"], created["duplicate"]), ("n-abc", 3, False))
        dup = parse_save_response('Already remembered as memory n-abc in project "demo", revision 3; no duplicate saved.')
        self.assertEqual((dup["memory_id"], dup["revision"], dup["duplicate"]), ("n-abc", 3, True))

    def test_exported_bundle_runtime_includes_all_required_modules(self):
        """Regression for export_curated.py missing memory_results.py and retain package."""
        repo = Path(__file__).resolve().parents[1]
        export_src = (repo / "scripts" / "export_curated.py").read_text(encoding="utf-8")
        for required in ("memory_results.py", "retain_cli.py", "memory_cli.py", "mcp_server.py", '"retain"'):
            self.assertIn(required, export_src)

    def test_save_with_explicit_project_clears_directory_provenance(self):
        router = SimpleNamespace(
            select=MagicMock(return_value=(SimpleNamespace(read_only=False), "alpha")),
            connect=MagicMock(return_value=MagicMock()),
        )
        service = MemoryService(router=router, model_loader=TinyModel)
        with patch("retain.service.ensure_index", return_value=store.Namespace()), \
                patch("retain.service.git", side_effect=AssertionError("git should not be called for explicit project")), \
                patch("retain.service.memory_history.commit_note", return_value="Saved note a. Memory n-a, revision 1.") as commit:
            service.save("Title", "Body", directory="/unrelated/repo", agent="cli", context="projects", project="alpha")
        metadata = commit.call_args.args[7]
        self.assertEqual((metadata["branch"], metadata["worktree"]), ("", ""))


class UnixSocketTests(unittest.TestCase):
    def test_http_backend_configures_uds_transport_and_target_label(self):
        backend = HttpBackend(unix_socket="/tmp/retain-test.sock")
        self.assertEqual(backend.base_url, "http://localhost")
        self.assertEqual(backend._target_label(), "unix:///tmp/retain-test.sock")
        client = backend._client()
        try:
            self.assertIsInstance(client._transport, httpx.HTTPTransport)
        finally:
            client.close()

    @unittest.skipUnless(os.name == "posix" and os.environ.get("MEMORY_RUN_INTEGRATION") == "1",
                         "set MEMORY_RUN_INTEGRATION=1 for live Unix domain socket test")
    def test_cli_http_backend_works_over_unix_domain_socket(self):
        import threading
        import time
        import uvicorn

        service = FakeService()
        app = create_app(service, enable_mcp=False)
        with tempfile.TemporaryDirectory(prefix="retain-uds-") as tmp:
            sock_path = str(Path(tmp) / "retain.sock")
            config = uvicorn.Config(app, uds=sock_path, log_level="error")
            server = uvicorn.Server(config)
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(0.02)
                self.assertTrue(server.started)
                backend = HttpBackend(unix_socket=sock_path)
                self.assertEqual(backend.health()["service"], APP_NAME)
                self.assertIn("retry", backend.search("retry", {"context": "work"})["text"])
                self.assertEqual(backend.save("T", "Body", {"context": "work"})["revision"], 2)
                self.assertEqual(backend.fetch("confluence", "9", {"context": "work"})["result"]["document"]["id"], "9")
            finally:
                server.should_exit = True
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
