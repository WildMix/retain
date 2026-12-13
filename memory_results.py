"""Presentation of ranked Redis chunks. Only explicit saves change memory relationships."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import cached_property

from redis.commands.search.query import Query

import memory_history as history


def nearest(r, namespace, scope, vector, count):
    query = (Query(f"({scope})=>[KNN {count} @embedding $vector AS distance]")
             .sort_by("distance").return_fields(*history.FIELDS, "distance")
             .paging(0, count).dialect(2))
    return r.ft(namespace.index).search(query, query_params={"vector": vector}).docs


@dataclass
class Hit:
    chunks: list
    same_title: list = field(default_factory=list)

    @property
    def best(self):
        return self.chunks[0]

    @cached_property
    def trigrams(self):
        phrases = set()
        for chunk in self.chunks:
            if history.field(chunk, "state") == "current":
                words = re.findall(r"\w+", chunk.content.casefold())
                phrases.update(zip(words, words[1:], words[2:]))
        return phrases


def passages_overlap(left, right):
    """Require repeated phrases across a substantial fraction of the shorter set."""
    a, b = left.trigrams, right.trigrams
    shared = len(a & b)
    return shared >= 5 and shared * 4 >= min(len(a), len(b))


def normalized_title(value):
    return " ".join(value.split()).casefold()


def select_hits(docs, view, limit, query):
    by_id = {}
    for doc in docs:
        key = (history.field(doc, "memory_id") or history.field(doc, "note_id")
               or history.field(doc, "content_sha") or doc.id)
        by_id.setdefault(key, []).append(doc)
    hits = [Hit(chunks) for chunks in by_id.values()]
    if view == "save_candidates":
        # Exact proposed titles take precedence within the semantic shortlist.
        proposed = normalized_title(query)
        hits.sort(key=lambda hit: normalized_title(history.field(hit.best, "heading")) != proposed)
    if view != "compact":
        return hits[:limit]

    selected = []
    by_title = {}
    for hit in hits:
        best = hit.best
        can_group = (best.kind == "note" and history.field(best, "state") == "current"
                     and not json.loads(history.field(best, "conflicts", "[]")))
        title = normalized_title(history.field(best, "heading")) if can_group else ""
        siblings = by_title.get(title, ())
        match = next((other for other in siblings if len(other.same_title) < 2 and passages_overlap(other, hit)), None)
        if match:
            match.same_title.append(best)
        elif len(selected) < limit:
            selected.append(hit)
            if title:
                by_title.setdefault(title, []).append(hit)
    return selected


def brief(value, limit):
    value = value.strip()
    return value if len(value) <= limit else value[:limit].rstrip() + "…"


def doc_location(doc) -> str:
    source = history.field(doc, "source", "unknown")
    start, end = history.field(doc, "start_line"), history.field(doc, "end_line")
    return f"{source}:{start}-{end}" if start and end else source


def compact(r, namespace, project, hit, vector, exact_title=False):
    matched = doc = hit.best
    match_state = history.field(matched, "state", "current")
    status = ""
    if match_state != "current":
        # The globally nearest chunk can be old. Rank only this memory's current
        # chunks to show a relevant, correctly cited passage even outside the shortlist.
        current = [chunk for chunk in hit.chunks if history.field(chunk, "state") == "current"]
        if not current:
            scope = history.scope(project, matched.memory_id) + " @state:{current}"
            current = nearest(r, namespace, scope, vector, 1)
        if current:
            doc = current[0]
            status = f"\nMatched via revision {matched.revision} ({match_state})."
        else:
            status = "\nNo current replacement is recorded."
    memory_id = history.identity(doc)
    rev = history.field(doc, "revision", "1")
    state = history.field(doc, "state", "current")
    date = history.field(doc, "updated_at")
    attribution = ""
    if history.field(doc, "agent"):
        attribution += f" by {history.inline_field(doc, 'agent')}"
    if history.field(doc, "branch"):
        attribution += f" on branch {doc.branch}"
    flag = " · exact title" if exact_title else ""
    lines = [f"{history.field(doc, 'kind')} {history.field(doc, 'heading')}  similarity {1 - float(matched.distance):.2f}{flag}",
             f"memory {memory_id}; revision {rev} ({state})" + (f" · {date}" if date else "") + attribution + status]
    conflicts = json.loads(history.field(doc, "conflicts", "[]"))
    if conflicts:
        lines.append("Unresolved conflicts: " + ", ".join(conflicts))
    for sibling in hit.same_title:
        sibling_date = history.field(sibling, "updated_at")
        relative = " (newer)" if date and sibling_date > date else ""
        lines.append(f"Also matched the same title: {sibling.memory_id} revision {sibling.revision}"
                     f" · {sibling_date}{relative}")
    if doc.kind == "doc":
        lines.append(doc_location(doc))
    if history.field(doc, "evidence"):
        lines.append("Evidence: " + history.inline_field(doc, "evidence"))
    passage = doc.content.strip()
    if doc.kind == "note" and int(history.field(doc, "parts", "1")) > 1:
        body = history.text(r, namespace, doc)
        # A citation can rank first on component names while the nearby prose carries the rule.
        # Keep the opening and exact matched passage. Avoid repeating text when they overlap.
        link_chars = sum(len(url) for url in re.findall(r"https?://\S+", passage))
        budget = 1450 if link_chars > len(passage) / 2 else 850
        opening = brief(body, budget)
        offset = body.find(passage)
        if len(body) <= budget or (0 <= offset and offset + len(passage) <= budget):
            lines.append(opening)
        elif 0 <= offset <= budget:
            lines.append(brief(body, offset + len(passage)))
        else:
            matched_line = "Matched passage: " + passage
            opening_line = "Opening: " + opening
            # A bounded CLI response should show the matched prose before optional context.
            lines.extend([opening_line, matched_line] if link_chars > len(passage) / 2
                         else [matched_line, opening_line])
    else:
        lines.append(passage)
    for sibling in hit.same_title:
        lines.append(f"{sibling.memory_id} preview — {brief(sibling.content, 260)}")
    return "\n".join(lines)
