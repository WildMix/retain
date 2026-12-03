"""Presentation of ranked Redis chunks. Only explicit saves change memory relationships."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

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


def passages_overlap(left, right):
    """Repeated prose on one exact title is a display hint, never a stored relationship."""
    def trigrams(hit):
        result = set()
        for chunk in hit.chunks:
            if history.field(chunk, "state") != "current":
                continue
            words = re.findall(r"\w+", chunk.content.casefold())
            result.update(zip(words, words[1:], words[2:]))
        return result

    a, b = trigrams(left), trigrams(right)
    return len(a & b) >= 5


def select_hits(docs, view, limit, query):
    by_id = {}
    for doc in docs:
        key = (history.field(doc, "memory_id") or history.field(doc, "note_id")
               or history.field(doc, "content_sha") or doc.id)
        by_id.setdefault(key, []).append(doc)
    hits = [Hit(chunks) for chunks in by_id.values()]
    if view == "save_candidates":
        # Exact proposed titles take precedence within the semantic shortlist.
        hits.sort(key=lambda hit: hit.best.heading.casefold() != query.casefold())
    if view != "compact":
        return hits[:limit]

    selected = []
    by_title = {}
    for hit in hits:
        best = hit.best
        can_group = (best.kind == "note" and history.field(best, "state") == "current"
                     and not json.loads(history.field(best, "conflicts", "[]")))
        title = best.heading.casefold() if can_group else ""
        siblings = by_title.get(title, ())
        match = next((other for other in siblings if passages_overlap(other, hit)), None)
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


def compact(r, namespace, project, hit, vector):
    matched = doc = hit.best
    match_state = history.field(matched, "state", "current")
    status = ""
    if match_state != "current":
        # The globally nearest chunk can be old. Rank only this memory's current
        # chunks to show a relevant, correctly cited passage even outside the shortlist.
        scope = history.scope(project, matched.memory_id) + " @state:{current}"
        current = nearest(r, namespace, scope, vector, 1)
        if current:
            doc = current[0]
            status = f"\nMatched via revision {matched.revision} ({match_state})."
        else:
            status = "\nRetired source. No current replacement is recorded."
    memory_id = history.identity(doc)
    rev = history.field(doc, "revision", "1")
    state = history.field(doc, "state", "current")
    date = history.field(doc, "updated_at")
    lines = [f"{doc.kind} {doc.heading}  similarity {1 - float(matched.distance):.2f}",
             f"memory {memory_id}; revision {rev} ({state})" + (f" · {date}" if date else "") + status]
    conflicts = json.loads(history.field(doc, "conflicts", "[]"))
    if conflicts:
        lines.append("Unresolved conflicts: " + ", ".join(conflicts))
    if doc.kind == "doc":
        lines.append(f"{doc.source}:{doc.start_line}-{doc.end_line}")
    if history.field(doc, "evidence"):
        lines.append("Evidence: " + doc.evidence)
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
            lines.append(body[:offset + len(passage)].strip())
        else:
            matched_line = "Matched passage: " + passage
            opening_line = "Opening: " + opening
            # A bounded CLI response should show the matched prose before optional context.
            lines.extend([opening_line, matched_line] if link_chars > len(passage) / 2
                         else [matched_line, opening_line])
    else:
        lines.append(passage)
    for sibling in hit.same_title[:2]:
        lines.append(f"Also matched the same title: {sibling.memory_id} revision {sibling.revision} "
                     f"— {brief(sibling.content, 160)}")
    if len(hit.same_title) > 2:
        lines.append(f"{len(hit.same_title) - 2} further same-title matches in the shortlist.")
    return "\n".join(lines)
