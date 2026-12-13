"""Shell client regressions: output bounds, compact context listing, selector precedence,
native HTTP client behavior (zero MCP dependency), and smart routing retry hints."""
import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

import httpx

import memory_cli as cli
from retain.cli import HttpBackend, normalize_base_url

CATALOG = {
    'ok': True,
    'contexts': [
        {'context': 'reference', 'read_only': True, 'project_required': False, 'projects': ['nova']},
    ],
}


class BoundedTests(unittest.TestCase):
    def result(self, *entries):
        return 'header line\nsync line\n\n' + cli.ENTRY_SEPARATOR.join(entries)

    def test_short_or_unbounded_output_is_unchanged(self):
        text = self.result('[1] a', '[2] b')
        self.assertEqual(cli.bounded(text, 1000), text)
        self.assertEqual(cli.bounded(text * 50, 0), text * 50)

    def test_ranked_entries_retain_short_results_within_the_limit(self):
        long, short = '[1] doc A.md:1-2\n' + 'x' * 5000, '[2] doc B.md:3-4\nshort'
        out = cli.bounded(self.result(long, short, long.replace('[1]', '[3]')), 1500)
        header, _, body = out.partition('\n\n')
        entries = body.split(cli.ENTRY_SEPARATOR)
        self.assertEqual(header, 'header line\nsync line')
        self.assertEqual([e.split('\n')[0] for e in entries], ['[1] doc A.md:1-2', '[2] doc B.md:3-4', '[3] doc A.md:1-2'])
        self.assertEqual(entries[1], short)
        self.assertIn('--max-chars 0', out)
        self.assertGreater(len(entries[0]), len(entries[2]))
        self.assertLessEqual(len(out), 1500)

    def test_internal_markdown_divider_does_not_create_a_result_slot(self):
        text = self.result('[1] note\nopening' + cli.ENTRY_SEPARATOR + 'same note ' * 45, '[2] note\nhello')
        out = cli.bounded(text, 220)
        self.assertIn('[2] note\nhello', out)
        self.assertLessEqual(len(out), 220)

    def test_single_block_without_blank_line_still_bounds(self):
        out = cli.bounded('x' * 200, 50)
        self.assertLessEqual(len(out), 50)
        self.assertTrue(out.endswith('…'))


class ContextsTests(unittest.TestCase):
    def test_one_line_per_context(self):
        payload = json.dumps({'search_guidance': 'long text', 'contexts': [
            {'context': 'reference', 'read_only': True, 'project_required': False, 'projects': ['nova']},
            {'context': 'projects', 'read_only': False, 'project_required': True, 'projects': []}]})
        self.assertEqual(cli.describe_contexts(payload),
                         'reference (read-only, -c reference): nova\n'
                         'projects (writable, -c projects -p <project>): no projects yet')

    def test_document_topics_name_what_each_project_covers(self):
        payload = json.dumps({'contexts': [
            {'context': 'reference', 'read_only': True, 'project_required': False, 'projects': ['nova'],
             'resources': {'nova': ['CAT.md', 'docs/DUC.md']}},
            {'context': 'projects', 'read_only': False, 'project_required': True,
             'projects': ['scribe', 'hub', 'memory'],
             'resources': {'scribe': ['projects/Scribe.md'], 'hub': ['projects/hub.md', 'projects/api.md'], 'memory': []}}]})
        self.assertEqual(cli.describe_contexts(payload),
                         'reference (read-only, -c reference): nova [CAT, DUC]\n'
                         'projects (writable, -c projects -p <project>): scribe, hub [api], memory')

    def test_unrouted_server_message(self):
        self.assertEqual(cli.describe_contexts(json.dumps({'contexts': [], 'message': 'pass workdir'})), 'pass workdir')


class RecordingBackend:
    def __init__(self):
        self.calls = []

    def search(self, query, scope, *, view='compact'):
        self.calls.append(('search', query, scope, view))
        return {'ok': True, 'text': 'search ok', 'view': view}

    def save(self, title, content, scope, **kwargs):
        self.calls.append(('save', title, content, scope, kwargs))
        return {'ok': True, 'text': 'saved', 'memory_id': 'n-1', 'revision': 1, 'duplicate': False}

    def history(self, memory_id, scope, *, limit=1, before_revision=0):
        self.calls.append(('history', memory_id, scope, limit, before_revision))
        return {'ok': True, 'text': 'full note', 'memory_id': memory_id}

    def fetch(self, source, doc_id, scope):
        self.calls.append(('fetch', source, doc_id, scope))
        return {'ok': True, 'result': {'source': source, 'document': {'id': doc_id, 'title': 'Doc', 'content': 'Body'}}}


class SelectionTests(unittest.TestCase):
    def test_flags_override_environment_and_directory(self):
        with patch.dict(os.environ, {'MEMORY_CONTEXT': 'projects', 'MEMORY_PROJECT': 'ds4',
                                     'RETAIN_CONTEXT': '', 'RETAIN_PROJECT': ''}):
            self.assertEqual(cli.selection('reference', ''), {'context': 'reference', 'project': ''})
            self.assertEqual(cli.selection('', ''), {'context': 'projects', 'project': 'ds4'})

    def test_directory_routing_without_selectors(self):
        with patch.dict(os.environ, {'MEMORY_CONTEXT': '', 'MEMORY_PROJECT': '',
                                     'RETAIN_CONTEXT': '', 'RETAIN_PROJECT': ''}):
            self.assertEqual(cli.selection('', ''), {'workdir': os.getcwd()})

    def test_legacy_mcp_url_is_normalized_to_base_url(self):
        self.assertEqual(normalize_base_url('http://127.0.0.1:8765/mcp'), 'http://127.0.0.1:8765')
        self.assertEqual(normalize_base_url('http://127.0.0.1:8765/mcp/'), 'http://127.0.0.1:8765')
        self.assertEqual(normalize_base_url('http://127.0.0.1:8765/'), 'http://127.0.0.1:8765')

    def test_save_forwards_explicit_relation_and_read_revision(self):
        backend = RecordingBackend()
        argv = ['save', 'Changed decision', '-c', 'projects', '-p', 'sample',
                '--relationship', 'supersedes', '--related-memory-id', 'n-other-author', '--expected-revision', '2']
        with patch('sys.stdin', io.StringIO('The accepted new behavior.')), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run(argv, backend=backend), 0)
        kind, title, content, scope, kwargs = backend.calls[0]
        self.assertEqual((kind, title, content, scope),
                         ('save', 'Changed decision', 'The accepted new behavior.', {'context': 'projects', 'project': 'sample'}))
        self.assertEqual(kwargs['relationship'], 'supersedes')
        self.assertEqual(kwargs['related_memory_id'], 'n-other-author')
        self.assertEqual(kwargs['expected_revision'], 2)

    def test_candidate_search_and_revision_evidence_are_forwarded(self):
        backend = RecordingBackend()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run(['search', '--view', 'save_candidates', 'queue'], backend=backend), 0)
        self.assertEqual(backend.calls[-1][3], 'save_candidates')
        with patch('sys.stdin', io.StringIO('Queue rule.')), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run(['save', 'Queue rule', '--evidence', 'queue.md@abc'], backend=backend), 0)
        self.assertEqual(backend.calls[-1][4]['evidence'], 'queue.md@abc')

    def test_history_defaults_to_complete_latest_note(self):
        backend = RecordingBackend()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.run(['history', 'n-other-author', '-c', 'projects', '-p', 'sample'], backend=backend), 0)
        self.assertEqual(backend.calls[0],
                         ('history', 'n-other-author', {'context': 'projects', 'project': 'sample'}, 1, 0))


class HttpRetryHintTests(unittest.TestCase):
    def backend_with(self, responses):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append((request.method, request.url.path))
            status, payload = responses[request.url.path]
            if isinstance(payload, str):
                return httpx.Response(status, text=payload)
            return httpx.Response(status, json=payload)

        transport = httpx.MockTransport(handler)
        backend = HttpBackend('http://127.0.0.1:8765')
        backend._client = lambda: httpx.Client(base_url='http://127.0.0.1:8765', transport=transport)
        return backend, calls

    def test_directory_routed_failure_lists_contexts(self):
        backend, calls = self.backend_with({
            '/v1/search': (400, {'ok': False, 'error': 'No memory route for this directory.'}),
            '/v1/contexts': (200, CATALOG),
        })
        with self.assertRaises(cli.ToolError) as raised:
            backend.search('q', {'workdir': '/tmp'})
        self.assertEqual(str(raised.exception), 'No memory route for this directory.\n'
                         'Retry with -c <context> -p <project>:\nreference (read-only, -c reference): nova')
        self.assertEqual(calls, [('POST', '/v1/search'), ('GET', '/v1/contexts')])

    def test_non_routing_workdir_failure_does_not_clutter_with_contexts(self):
        backend, calls = self.backend_with({
            '/v1/notes': (400, {'ok': False, 'error': 'This corpus is read-only.'}),
            '/v1/contexts': (200, CATALOG),
        })
        with self.assertRaises(cli.ToolError) as raised:
            backend.save('t', 'c', {'workdir': '/tmp'})
        self.assertEqual(str(raised.exception), 'This corpus is read-only.')
        self.assertEqual(calls, [('POST', '/v1/notes')])

    def test_explicit_selection_failure_is_left_alone(self):
        backend, calls = self.backend_with({
            '/v1/notes': (400, {'ok': False, 'error': 'This corpus is read-only.'}),
        })
        with self.assertRaises(cli.ToolError) as raised:
            backend.save('t', 'c', {'context': 'reference', 'project': ''})
        self.assertEqual(str(raised.exception), 'This corpus is read-only.')
        self.assertEqual(calls, [('POST', '/v1/notes')])

    def test_old_server_without_v1_api_reports_clear_upgrade_message(self):
        backend, _ = self.backend_with({'/v1/search': (404, 'Not Found')})
        with self.assertRaisesRegex(cli.ToolError, 'Retain HTTP API v1.*--direct'):
            backend.search('q', {'context': 'projects', 'project': 'demo'})

    def test_malformed_catalog_keeps_the_original_error(self):
        backend, _ = self.backend_with({
            '/v1/search': (400, {'ok': False, 'error': 'No memory route.'}),
            '/v1/contexts': (200, 'not json'),
        })
        with self.assertRaises(cli.ToolError) as raised:
            backend.search('q', {'workdir': '/tmp'})
        self.assertEqual(str(raised.exception), 'No memory route.')


if __name__ == '__main__':
    unittest.main()
