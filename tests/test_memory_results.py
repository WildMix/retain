"""Search presentation tests use exact ranked passages, independently of embedding weights."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from memory_cli import bounded
import memory_results as results


def note(key, title, content, **metadata):
    values = dict(id=key + ":0", memory_id=key, revision="1", kind="note", heading=title,
                  state="current", distance="0.1", content=content, parts="1", conflicts="[]")
    return SimpleNamespace(**{**values, **metadata})


def preview(body, passage):
    hit = results.Hit([note("n-a", "Lease", passage, parts="6")])
    with patch.object(results.history, "text", return_value=body):
        return results.compact(None, None, "demo", hit, b"")


class PresentationTests(unittest.TestCase):
    def test_match_inside_opening_and_across_boundary_appears_once(self):
        for start in [100, 840]:
            with self.subTest(start=start):
                passage = "Workers renew the lease before the deadline."
                body = "x" * start + passage + "z" * 1500
                text = preview(body, passage)
                self.assertEqual(text.count(passage), 1)
                self.assertNotIn("z" * 1500, text)
                self.assertNotIn("Matched passage:", text)

    def test_late_prose_and_link_heavy_matches_keep_the_conclusion(self):
        opening = "The lease owner renews it before issuing the next write."
        for passage, first in [("Lost lease is terminal.", "Matched passage:"),
                               ("https://example.net/decision/lease-renewal", "Opening:")]:
            with self.subTest(first=first):
                body = opening + "\n\n" + "Older supporting detail. " * 120 + passage
                text = preview(body, passage)
                self.assertIn(opening, text)
                self.assertIn(passage, text)
                self.assertLess(text.index(first), text.index("Opening:" if first.startswith("Match") else "Matched passage:"))
                self.assertLess(len(text), len(body))

    def test_exact_candidate_title_promoted_with_whitespace_and_case_normalized(self):
        a = note("n-a", "Lease duration", "Candidate A.")
        b = note("n-b", "Worker lease", "Candidate B.")
        hits = results.select_hits([a, b], "save_candidates", 2, "WORKER   lease")
        self.assertEqual([hit.best.memory_id for hit in hits], ["n-b", "n-a"])
        self.assertIn("exact title", results.compact(None, None, "demo", hits[0], b"", exact_title=True))

    def test_boilerplate_with_different_conclusions_retains_two_slots(self):
        prefix = "A project decision was recorded after the meeting yesterday. "
        a = note("n-a", "Release", prefix + "Only admins may open pull requests for package upgrades. "
                 + " ".join(f"schema{i}" for i in range(50)))
        b = note("n-b", "Release", prefix + "Every developer may stage a frontend deployment. "
                 + " ".join(f"stage{i}" for i in range(50)))
        self.assertEqual(len(results.select_hits([a, b], "compact", 3, "release")), 2)

    def test_limited_cli_preserves_newer_same_title_pointer_ahead_of_long_text(self):
        passage = "Workers read the current lease before each operation."
        primary = note("n-primary", "Lease", passage, parts="5", updated_at="2026-10-10")
        newer = note("n-newer", "Lease", passage + " Also check the region.", updated_at="2026-10-12")
        hit = results.Hit([primary], same_title=[newer])
        body = "Long background. " * 120 + passage
        with patch.object(results.history, "text", return_value=body):
            entry = results.compact(None, None, "demo", hit, b"")
        text = "Local results\n\n[1] first " + "x" * 1400 + "\n\n---\n\n[2] " + entry
        self.assertIn("n-newer revision 1 · 2026-10-12 (newer)", bounded(text, 1500))

    def test_newer_same_title_copy_is_labeled_and_attributed(self):
        a = note("n-a", "Deployment", "Only the on-call engineer may approve production changes. Route to A.",
                 updated_at="2026-10-10", branch="rollout", agent="worker")
        b = note("n-b", "Deployment", "Only the on-call engineer may approve production changes. Route to B.",
                 updated_at="2026-10-12")
        hits = results.select_hits([a, b], "compact", 3, "rollout")
        self.assertEqual(len(hits), 1)
        text = results.compact(None, None, "demo", hits[0], b"")
        self.assertIn("by worker on branch rollout", text)
        self.assertIn("n-b revision 1 · 2026-10-12 (newer)", text)
        self.assertIn("Route to B.", text)
