"""Protocol-agnostic core memory service for Retain.

This module owns all domain operations (context discovery, semantic search, note saves,
revision history and read-only external context retrieval) with zero dependency on MCP
or any web framework. Protocol adapters (CLI, native HTTP/JSON, stdio JSON-RPC, optional
MCP) wrap this service directly.
"""
from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import re
import threading
import time
from typing import Callable, Literal

import anyio
import numpy as np
from redis.commands.search.query import Query

import memory_history
import memory_results
import memory_sources
import memory_store as store
from memory_routing import Router, configured_router
from memory_store import (
    Chunk,
    Namespace,
    check_model,
    connect,
    embedding_text,
    encode,
    ensure_index,
    fit_chunks,
    git,
    index_exists,
    load_model,
    model_dimension,
    namespace_of,
    project_of,
    sync_status_key,
    tag,
    utc_timestamp,
)
from retain import API_VERSION, APP_NAME, VERSION

TOP_K = 3
# Every worktree holds its own copy of the shared docs, so the nearest neighbours are often one
# paragraph three times over. Fetch more candidates and fold identical chunks into one result.
CANDIDATES = 30
MAX_NOTE_CHARS = 6000
SearchView = Literal["compact", "full", "save_candidates"]
HintStyle = Literal["cli", "mcp", "http"]

RETRIEVAL_GUIDANCE = (
    "Search project memory before answering, planning or editing when required project knowledge "
    "is missing from the active conversation and files you have read. Reuse relevant retrieved "
    "facts and source references that are still available and sufficient; a new prompt or a longer "
    "conversation alone is not a reason to repeat a lookup. Search for uncovered topics or scopes, "
    "when freshness matters, when the user requests verification, or when evidence conflicts. "
    "After compaction or resume, reuse only details actually retained in the active context; "
    "a statement that a topic was previously searched is not the result itself. Retrieve missing "
    "details with a focused search or read a known memory ID from history. Do not "
    "assume a session-wide already-seen flag means the content is still available. Keep source "
    "IDs, context/project and revisions with reused facts; prior reads do not establish current "
    "revisions or write permissions. Reuse the context catalog while it covers the required scopes; "
    "refresh it for unknown scopes or current permissions. Do not guess missing project history."
)

SEARCH_GUIDANCE = (
    "For questions spanning multiple topics or projects, inspect available contexts and their "
    "resources to map each topic to the relevant context/project. A question spanning contexts or projects "
    "requires evidence from EVERY relevant context/project. Reuse sufficient evidence still in the active "
    "context; for uncovered or freshness-sensitive parts, make separate search calls "
    "with focused subqueries in each relevant context/project; "
    "do not send the whole mixed question to just one project or repeat it unchanged in every scope. "
    "Comparisons need evidence for each side, with additional focused searches if the top three "
    "results omit a part. Combine the findings, identifying each context/project and its sources. "
    "A miss in one scope says nothing about another. Multiple clearly requested scopes are not "
    "ambiguous intent: cover each relevant scope without asking the user to choose only one. "
    "Do not search unrelated scopes for a single-topic question."
)

_HISTORY_HINTS: dict[HintStyle, str] = {
    "cli": "Use 'retain history <memory_id>' for the full latest entry.",
    "http": "Use GET /v1/history/<memory_id> or 'retain history <memory_id>' for the full latest entry.",
    "mcp": "Use get_memory_history(memory_id, limit=1) for the full latest entry.",
}

_CANDIDATE_HINTS: dict[HintStyle, str] = {
    "cli": (
        "Current notes only. Exact titles in the shortlist rank first. "
        "Read a candidate with 'retain history <memory_id>' before relating a save."
    ),
    "http": (
        "Current notes only. Exact titles in the shortlist rank first. "
        "Read a candidate via GET /v1/history/<memory_id> before relating a save."
    ),
    "mcp": (
        "Current notes only. Exact titles in the shortlist rank first. "
        "Read a candidate with get_memory_history(limit=1) before relating a save."
    ),
}

_FETCH_HINTS: dict[HintStyle, str] = {
    "cli": "Use 'retain fetch <source> <id>' (with the same -c/-p) for a longer bounded page.",
    "http": "Use POST /v1/sources/fetch (with the same context/project) for a longer bounded page.",
    "mcp": "Use get_context_document(source, id, same context/project) for a longer bounded page.",
}


def _field(doc, name: str) -> str:
    return getattr(doc, name, "") or ""


def note_chunks(content: str, model, title: str) -> list[str]:
    """Exact slices of a note, including title tokens in each piece's budget."""
    return [chunk.text for chunk in fit_chunks(model, "note", "", [Chunk(title, content, 1, 1)])]


def _describe_note(doc) -> str:
    raw_created = _field(doc, "created") or 0
    try:
        created_ts = int(float(raw_created))
    except (TypeError, ValueError):
        created_ts = 0
    when = datetime.fromtimestamp(created_ts).strftime("%Y-%m-%d %H:%M")
    by = f" by {memory_history.inline_field(doc, 'agent')}" if _field(doc, "agent") else ""
    on = f" on branch {doc.branch}" if _field(doc, "branch") else ""
    where = f" in {doc.worktree}" if _field(doc, "worktree") else ""
    return f"note of {when}{by}{on}{where}"


def _note_text(r, doc, namespace: Namespace = Namespace()) -> str:
    """The whole note, whichever of its chunks matched."""
    keys = [f"{namespace.notes}{doc.note_id}:{n}" for n in range(int(_field(doc, "parts") or 1))]
    pipe = r.pipeline(transaction=False)
    for key in keys:
        pipe.hget(key, "content")
    parts = pipe.execute()
    if any(part is None for part in parts):
        raise RuntimeError(f"Note {doc.note_id} has missing chunks; retry after checking the stored records.")
    separator = "" if _field(doc, "join_mode") == "exact" else "\n\n"
    evidence = memory_history.inline_field(doc, "evidence")
    reference = f"Evidence: {evidence}\n" if evidence else ""
    return f"{reference}title: {doc.heading}\n\n" + separator.join(parts)


def _exact_title_candidates(r, namespace: Namespace, scope: str, query_text: str,
                            query_vector: np.ndarray, existing_docs: list) -> list:
    """Fallback lookup so exact-title note matches outside top-K KNN are still found."""
    proposed = memory_results.normalized_title(query_text)
    if not proposed:
        return []
    if any(memory_results.normalized_title(_field(doc, "heading")) == proposed for doc in existing_docs):
        return []
    tokens = [tok for tok in re.findall(r"[A-Za-z0-9]+", query_text) if tok]
    if not tokens:
        return []
    heading_expr = " ".join(tokens[:8])
    try:
        q = (Query(f"{scope} @heading:({heading_expr})")
             .return_fields(*memory_history.FIELDS)
             .paging(0, 50)
             .dialect(2))
        found = r.ft(namespace.index).search(q).docs
    except Exception:
        return []
    seen_ids = {doc.id for doc in existing_docs}
    extras = []
    for doc in found:
        if doc.id in seen_ids:
            continue
        if memory_results.normalized_title(_field(doc, "heading")) != proposed:
            continue
        # Compute real cosine distance from stored embedding when available.
        distance = 0.0
        try:
            raw = r.execute_command("HGET", doc.id, "embedding", NEVER_DECODE=True)
            if raw:
                stored = np.frombuffer(raw, dtype=np.float32)
                if stored.shape == query_vector.shape:
                    distance = max(0.0, float(1.0 - np.dot(query_vector, stored)))
        except Exception:
            pass
        doc.distance = str(distance)
        extras.append(doc)
        seen_ids.add(doc.id)
    return extras


def parse_save_response(text: str) -> dict:
    """Extract structured identifiers from commit_note's response string."""
    duplicate = text.startswith("Already remembered")
    match = re.search(r"[Mm]emory ([nd]-[A-Za-z0-9._-]+)(?: in project \"[^\"]*\")?,\s*revision (\d+)", text)
    return {
        "text": text,
        "memory_id": match.group(1) if match else "",
        "revision": int(match.group(2)) if match else 0,
        "duplicate": duplicate,
    }


def validate_workdir(workdir: str, *, allow_cwd: bool = False) -> str:
    """Resolve and validate a caller directory for directory-based routing."""
    cleaned = workdir.strip()
    if cleaned:
        if not allow_cwd:
            path = Path(cleaned)
            if not path.is_absolute() or not path.is_dir():
                raise ValueError("workdir must be an existing absolute project directory on this machine.")
        return cleaned
    if allow_cwd:
        return os.getcwd()
    raise ValueError(
        "Pass workdir with your absolute current project directory, or select context "
        "and project using contexts discovery."
    )


class MemoryService:
    """Protocol-agnostic shared memory engine."""

    def __init__(
        self,
        *,
        router: Router | None = None,
        sources: memory_sources.SourceRegistry | None = None,
        connect_fn: Callable[[], object] | None = None,
        model_loader: Callable[[], object] | None = None,
        protocols: tuple[str, ...] = ("http",),
    ):
        self.router = router
        self.sources = sources
        self._connect_fn = connect_fn
        self._model_loader = model_loader
        self.protocols = list(protocols)
        self._model = None
        self._model_lock = threading.Lock()
        # SentenceTransformer/tokenizers may mutate internal state during encode/tokenization.
        # Share one model across requests, but serialize inference and chunk tokenization.
        self._inference_lock = threading.Lock()

    @classmethod
    def from_environment(
        cls,
        *,
        routes_path: Path | None = None,
        sources_path: Path | None = None,
        protocols: tuple[str, ...] = ("http",),
    ) -> "MemoryService":
        router = Router(routes_path) if routes_path is not None else configured_router()
        if sources_path is not None:
            sources = memory_sources.SourceRegistry(sources_path, router)
        else:
            sources = memory_sources.configured_sources(router)
        return cls(router=router, sources=sources, protocols=protocols)

    @property
    def model_loaded(self) -> bool:
        return self._model is not None

    def embedding_model(self):
        with self._model_lock:
            if self._model is None:
                loader = self._model_loader or load_model
                self._model = loader()
            return self._model

    def warmup(self) -> float:
        """Load the model, run one warmup inference, and verify Redis connectivity."""
        started = time.monotonic()
        with self._inference_lock:
            encode(self.embedding_model(), ["Retain memory startup"])
        if self.router:
            for target in self.router.targets.values():
                self.router.connect(target)
        else:
            check_model(self._connect())
        return time.monotonic() - started

    def _connect(self):
        return (self._connect_fn or connect)()

    def health(self) -> dict:
        ready = self.model_loaded
        return {
            "service": APP_NAME,
            "version": VERSION,
            "api_version": API_VERSION,
            "status": "ready" if ready else "loading",
            "model_loaded": ready,
            "pid": os.getpid(),
            "protocols": list(self.protocols),
            "routed": self.router is not None,
            "memory_history": 1,
            "context_sources": len(self.sources.sources) if self.sources else 0,
            "memory_relationships": "explicit",
            "relation_model": "off",
        }

    def destination(self, directory: str, *, writing: bool = False, context: str = "", project: str = ""):
        if self.router is None:
            if context or project:
                raise ValueError("Explicit contexts require MEMORY_ROUTES (or RETAIN_ROUTES). Use workdir with this unrouted server.")
            return project_of(directory), self._connect()
        target, selected = self.router.select(context, project) if context or project else self.router.resolve(directory)
        if writing and target.read_only:
            raise ValueError("This corpus is read-only. Edit and publish its curated Markdown instead.")
        return selected, self.router.connect(target)

    def source_scope(self, directory: str, context: str = "", project: str = "") -> tuple[str, str]:
        """Validate the same selection as Redis before making any outbound source request."""
        if self.router:
            target, selected = self.router.select(context, project) if context or project else self.router.resolve(directory)
            return target.name, selected
        if context or project:
            raise ValueError("Explicit contexts require MEMORY_ROUTES (or RETAIN_ROUTES). Use workdir with this unrouted server.")
        return "", project_of(directory)

    def list_contexts(self) -> dict:
        if self.router is None:
            return {
                "contexts": [],
                "message": "This server uses directory selection. Configure RETAIN_ROUTES / MEMORY_ROUTES "
                           "to enable explicit contexts, or pass workdir.",
            }
        contexts = self.router.contexts()
        if self.sources:
            for item in contexts:
                configured = self.sources.catalog(item["context"])
                if configured:
                    item["context_sources"] = configured
        return {"search_guidance": SEARCH_GUIDANCE, "contexts": contexts}

    def _local_search(
        self,
        query: str,
        directory: str,
        context: str = "",
        project: str = "",
        view: SearchView = "compact",
        *,
        hint_style: HintStyle = "cli",
    ) -> str:
        query = query.strip()
        if not query:
            return "Empty query: ask a question or name a topic."
        selected_project, r = self.destination(directory, context=context, project=project)
        for _ in range(3):
            namespace = namespace_of(r)
            revision = r.hget(store.META_KEY, "revision")
            try:
                if not index_exists(r, namespace.index):
                    result = "The project memory is empty: nothing has been saved or imported yet."
                else:
                    check_model(r)
                    result = self._search_index(query, selected_project, r, namespace, view, hint_style=hint_style)
            except Exception:
                if namespace_of(r) != namespace or r.hget(store.META_KEY, "revision") != revision:
                    continue
                raise
            if namespace_of(r) == namespace and r.hget(store.META_KEY, "revision") == revision:
                return result
        raise RuntimeError("The memory changed repeatedly during this search; retry it.")

    def _search_index(
        self,
        query: str,
        project: str,
        r,
        namespace: Namespace,
        view: SearchView = "compact",
        *,
        hint_style: HintStyle = "cli",
    ) -> str:
        with self._inference_lock:
            query_vec = encode(self.embedding_model(), [query])[0]
        vector = query_vec.tobytes()
        scope = f"@project:{{{tag(project)}}}"
        if view == "save_candidates":
            scope += " @kind:{note} @state:{current}"
        candidates = CANDIDATES
        while True:
            docs = memory_results.nearest(r, namespace, scope, vector, candidates)
            if view == "save_candidates":
                extras = _exact_title_candidates(r, namespace, scope, query, query_vec, docs)
                if extras:
                    docs = [*extras, *docs]
            hits = memory_results.select_hits(docs, view, TOP_K, query)
            if len(hits) >= TOP_K or len(docs) < candidates or candidates >= 960:
                break
            candidates *= 2
        if not hits:
            if view == "save_candidates":
                return f'No current agent notes found in project "{project}".'
            return f'Nothing in the memory of project "{project}" yet.'

        parts = []
        for i, hit in enumerate(hits, 1):
            best, *copies = hit.chunks
            if view != "full" and _field(best, "memory_id"):
                exact = (
                    view == "save_candidates"
                    and memory_results.normalized_title(query)
                    == memory_results.normalized_title(_field(best, "heading"))
                )
                parts.append(f"[{i}] " + memory_results.compact(r, namespace, project, hit, vector, exact))
                continue
            similarity = f"similarity {1 - float(best.distance):.2f}"
            version = memory_history.describe(r, namespace, project, best)
            if _field(best, "kind") == "note":
                parts.append(f"[{i}] {_describe_note(best)}  {similarity}\n{version}\n{_note_text(r, best, namespace)}")
                continue
            lines = [f"[{i}] doc {memory_results.doc_location(best)}  {similarity}"]
            lines.append(version)
            if _field(best, "updated_at"):
                lines.append(
                    f"updated in Redis: {best.updated_at}; "
                    f"source modified: {_field(best, 'source_modified_at') or 'unknown'}"
                )
            heading = _field(best, "heading")
            if heading:
                lines.append(f"section: {heading}")
            copies = [
                c for c in copies
                if _field(c, "revision") == _field(best, "revision")
                and _field(c, "content_sha") == _field(best, "content_sha")
            ]
            if copies:
                lines.append("same text in: " + ", ".join(memory_results.doc_location(c) for c in copies))
            parts.append("\n".join(lines) + "\n\n" + best.content)

        count = f"{len(hits)} closest entr{'y' if len(hits) == 1 else 'ies'}"
        header = f'{count} of project "{project}" for "{query}" (cosine similarity, 1.0 = same meaning):'
        if view == "save_candidates":
            header += "\n" + _CANDIDATE_HINTS[hint_style]
        elif view == "compact":
            header += "\n" + _HISTORY_HINTS[hint_style]
        if view != "save_candidates":
            status = r.hgetall(sync_status_key(project))
            if status.get("last_success_completed_at"):
                header += (
                    f"\nLast successful document sync: {status['last_success_completed_at']} "
                    f"(latest attempt: {status.get('status', 'unknown')})."
                )
        return header + "\n\n" + "\n\n---\n\n".join(parts)

    async def search_async(
        self,
        query: str,
        directory: str = "",
        context: str = "",
        project: str = "",
        view: SearchView = "compact",
        *,
        hint_style: HintStyle = "cli",
    ) -> str:
        """Async search avoiding nested event loops when external sources are enabled."""
        query = query.strip()
        if not query:
            return "Empty query: ask a question or name a topic."
        if view not in ("compact", "full", "save_candidates"):
            raise ValueError("Unknown search view")
        if view == "save_candidates" or not self.sources:
            return await anyio.to_thread.run_sync(
                lambda: self._local_search(query, directory, context, project, view, hint_style=hint_style)
            )
        selected_context, selected_project = await anyio.to_thread.run_sync(
            self.source_scope, directory, context, project
        )
        configs = self.sources.selected(selected_context, selected_project)
        if not configs:
            return await anyio.to_thread.run_sync(
                lambda: self._local_search(query, directory, context, project, view, hint_style=hint_style)
            )

        local = ""
        external = []

        async def read_local():
            nonlocal local
            try:
                local = await anyio.to_thread.run_sync(
                    lambda: self._local_search(query, directory, context, project, view, hint_style=hint_style)
                )
            except Exception:
                local = "Local Redis memory is unavailable; external results below do not replace its history."

        async def read_external():
            nonlocal external
            external = await self.sources.gather(configs, query)

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(read_local)
            tasks.start_soon(read_external)
        return local + memory_sources.format_results(
            external, compact=view == "compact", fetch_hint=_FETCH_HINTS[hint_style]
        )

    def search(
        self,
        query: str,
        directory: str = "",
        context: str = "",
        project: str = "",
        view: SearchView = "compact",
        *,
        hint_style: HintStyle = "cli",
    ) -> str:
        """Synchronous search entry point."""
        query = query.strip()
        if not query:
            return "Empty query: ask a question or name a topic."
        if view not in ("compact", "full", "save_candidates"):
            raise ValueError("Unknown search view")
        if view == "save_candidates" or not self.sources:
            return self._local_search(query, directory, context, project, view, hint_style=hint_style)
        selected_context, selected_project = self.source_scope(directory, context, project)
        configs = self.sources.selected(selected_context, selected_project)
        if not configs:
            return self._local_search(query, directory, context, project, view, hint_style=hint_style)

        async def gather():
            local, external = "", []

            async def read_local():
                nonlocal local
                try:
                    local = await anyio.to_thread.run_sync(
                        lambda: self._local_search(query, directory, context, project, view, hint_style=hint_style)
                    )
                except Exception:
                    local = "Local Redis memory is unavailable; external results below do not replace its history."

            async def read_external():
                nonlocal external
                external = await self.sources.gather(configs, query)

            async with anyio.create_task_group() as tasks:
                tasks.start_soon(read_local)
                tasks.start_soon(read_external)
            return local + memory_sources.format_results(
                external, compact=view == "compact", fetch_hint=_FETCH_HINTS[hint_style]
            )

        return anyio.run(gather)

    def save(
        self,
        title: str,
        content: str,
        directory: str = "",
        agent: str = "",
        context: str = "",
        project: str = "",
        relationship: str = "",
        related_memory_id: str = "",
        expected_revision: int = 0,
        evidence: str = "",
    ) -> str:
        title, content = " ".join(title.split()), content.strip()
        if not title or not content:
            raise ValueError("A note needs both a title and content.")
        evidence = " ".join(evidence.split())
        if len(evidence) > 500:
            raise ValueError("Keep the evidence reference within 500 characters.")
        if len(content) > MAX_NOTE_CHARS:
            raise ValueError(
                f"The note has {len(content)} characters; condense it to what another agent needs "
                f"to know, under {MAX_NOTE_CHARS}."
            )
        memory_history.validate_relationship(relationship, related_memory_id, expected_revision)
        selected_project, r = self.destination(directory, writing=True, context=context, project=project)
        if context or project:
            # Explicit selection may come from an unrelated repo; never attach its branch or worktree.
            directory = ""
        model = self.embedding_model()
        namespace = ensure_index(r, model_dimension(model))

        with self._inference_lock:
            pieces = note_chunks(content, model, title)
            vectors = encode(model, [embedding_text("note", "", title, piece) for piece in pieces])
        now = time.time()
        worktree = git(directory, "rev-parse", "--show-toplevel") if directory else ""
        branch = git(directory, "branch", "--show-current") if directory else ""
        return memory_history.commit_note(
            r,
            namespace,
            title,
            content,
            selected_project,
            pieces,
            vectors,
            {
                "created": int(now),
                "updated_at": utc_timestamp(now),
                "agent": agent,
                "evidence": evidence,
                "branch": branch,
                "worktree": str(Path(worktree)) if worktree else directory,
            },
            relationship,
            related_memory_id,
            expected_revision,
        )

    def history(
        self,
        memory_id: str,
        directory: str = "",
        context: str = "",
        project: str = "",
        before_revision: int = 0,
        limit: int = 5,
    ) -> str:
        selected_project, r = self.destination(directory, context=context, project=project)
        namespace = namespace_of(r)
        if not index_exists(r, namespace.index):
            return "The project memory is empty."
        return memory_history.history(r, namespace, selected_project, memory_id, before_revision, limit)

    async def fetch_document_async(
        self,
        source: str,
        id: str,
        directory: str = "",
        context: str = "",
        project: str = "",
    ) -> dict:
        if not self.sources:
            raise ValueError("No external context sources are configured")
        selected_context, selected_project = await anyio.to_thread.run_sync(
            self.source_scope, directory, context, project
        )
        return await self.sources.fetch(source, id, selected_context, selected_project)

    def fetch_document(
        self,
        source: str,
        id: str,
        directory: str = "",
        context: str = "",
        project: str = "",
    ) -> dict:
        return anyio.run(
            lambda: self.fetch_document_async(source, id, directory, context, project)
        )
