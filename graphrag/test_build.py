"""Offline regression checks for graph recovery and concurrent source work."""

from collections import Counter
from contextlib import redirect_stdout, redirect_stderr
from hashlib import sha256
from io import StringIO
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from graphrag import build as runner
from graphrag import paper_inbox
from graphrag.checkpoint import digest
from graphrag.recovery import ProviderPaused, ProviderRecovery
from graphrag.graph import source_catalogue


def perfect_decision(name, _state, _instructions, criteria, **_kwargs):
    selected = 'studied' if name == 'relevance' else 'true'
    return {value: float(value == selected) for value in criteria}, {'model': 'fixture-decider'}


def passage_reply(prompt):
    body = prompt.split('PAPER TEXT:\n', 1)[1]
    location, passage = re.search(r'^\[(p: .+?)\]\n(Fixture .+?\.)', body, re.M).groups()
    statement = {key: type_() for key, type_ in runner.extraction.extraction_fields(runner.VERSION).items()}
    statement.update(idea_text=passage, passage=passage, location=location, attribution='own',
                     organism='Saccharomyces cerevisiae', kind='result', about_target=True)
    return {'summary': '', 'experimental_design': [], 'methods': [], 'statements': [statement]}, {
        'model': 'fixture-extractor',
    }


def group_reply(prompt):
    entries = runner.json.loads(prompt[prompt.rindex('[{'):])
    return {'groups': [], 'ungrouped': [{'idea_id': row['id'], 'reason': 'fixture'} for row in entries]}, {
        'model': 'fixture-grouper',
    }


def embedding_reply(texts, model):
    return [[1.0, 0.0] for _ in texts], {'dimensions': 2, 'model': model}


class GraphRunTests(unittest.TestCase):
    def setUp(self):
        runner.DATA.mkdir(parents=True, exist_ok=True)
        self.temp = TemporaryDirectory(prefix='graph-recovery-test-', dir=runner.DATA)
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.ids = ['PMC100000001', 'PMC100000002', 'PMC100000003']
        self.brief = self.directory / 'brief.json'
        runner.dump(self.brief, {'target': {'label': 'Hsp42', 'organism': 'Saccharomyces cerevisiae'},
                                 'allow_external_public_text': True, 'allow_external_supplied_text': True,
                                 'pmcids': self.ids})
        for pmcid in self.ids:
            xml = f"""<article><front><article-meta><article-id pub-id-type="pmcid">{pmcid}</article-id>
<title-group><article-title>Public literature test fixture {pmcid}</article-title></title-group>
<permissions><license license-type="fixture"/></permissions></article-meta></front>
<body><sec><title>Results</title><p>Fixture {pmcid} A mentions Hsp42.</p>
<p>Fixture {pmcid} B mentions Hsp42.</p></sec></body></article>"""
            runner.dump(self.directory / f'{pmcid}.json', {
                'response': xml, 'sha256': sha256(xml.encode()).hexdigest(),
                'retrieved_at': '2026-11-20T00:00:00+00:00', 'url': runner.FULL_TEXT.format(pmcid), 'status': 200,
            })

    def test_source_without_licence_is_accepted_and_marked(self):
        pmcid = 'PMC100000009'
        xml = f"""<article><front><article-meta><article-id pub-id-type="pmcid">{pmcid}</article-id>
<title-group><article-title>No licence fixture</article-title></title-group></article-meta></front>
<body><sec><p>Fixture text without a permissions block.</p></sec></body></article>"""
        record = {'response': xml, 'sha256': sha256(xml.encode()).hexdigest(),
                  'retrieved_at': '2026-11-20T00:00:00+00:00',
                  'url': runner.FULL_TEXT.format(pmcid), 'status': 200}
        paper = runner.source_record(pmcid, record)
        self.assertEqual(paper['licence_status'], 'not declared')
        self.assertEqual(paper['licence_declarations'], [])

    def test_out_of_scope_source_is_resolved(self):
        self.assertTrue(runner.source_resolved({'status': 'out_of_scope'}))
        self.assertTrue(runner.source_resolved({'status': 'screened_out'}))
        self.assertFalse(runner.source_resolved({'status': 'full_text_unavailable', 'http_status': 500}))

    def invoke(self, output, generate, *, resume=False, discover=False, decision=perfect_decision,
               orca_alerts=False, watch=False, route='luna', discover_only=False):
        argv = ['rehearse_graph', '--input', str(self.brief), '--output', str(output),
                '--workers', '1', '--screen-workers', '1', '--smoke', '--allow-paid', '--generation-route', route]
        if route == 'openrouter':
            argv.extend(['--generation-model', 'fixture/model'])
        if resume:
            argv.append('--resume')
        if discover:
            argv.append('--discover')
        if discover_only:
            argv.append('--discover-only')
        if not resume and not discover:
            for pmcid in self.ids:
                argv.extend(['--cached-xml', str(self.directory / f'{pmcid}.json')])
        if orca_alerts:
            argv.append('--orca-alerts')
        if watch:
            argv.append('--watch-paper-inbox')
        def generate_reply(prompt):
            return generate(prompt) if 'PAPER TEXT:\n' in prompt else group_reply(prompt)

        def hosted_reply(prompt, *, model, max_tokens):
            self.assertEqual(model, 'fixture/model')
            self.assertGreater(max_tokens, 0)
            return generate_reply(prompt)

        with patch.object(sys, 'argv', argv), patch.dict('os.environ', {'OPENROUTER_API_KEY': 'fixture'}), \
             patch.object(runner, 'LunaSubscription') as oauth, patch.object(runner, 'decide', decision), \
             patch.object(runner, 'hosted_generation', side_effect=hosted_reply), \
             patch.object(runner, 'embeddings', embedding_reply), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            oauth.return_value.__enter__.return_value.side_effect = generate_reply
            result = runner.main()
            if route == 'openrouter':
                oauth.assert_not_called()
            return result

    def test_default_hosted_generation_publishes_without_subscription_client(self):
        output = self.directory / 'hosted'
        self.assertEqual(self.invoke(output, passage_reply, route='openrouter'), 0)
        self.assertEqual(runner.load(output / 'coverage.json')['state'], 'complete')

    def test_live_build_checks_paid_permission_before_creating_output(self):
        output = self.directory / 'unauthorized'
        args = ['build', '--input', str(self.brief), '--output', str(output), '--generation-model', 'fixture/model']
        with patch.object(sys, 'argv', args), patch.object(runner, 'run_selected') as start, redirect_stderr(StringIO()):
            with self.assertRaises(SystemExit) as error:
                runner.main()
        self.assertEqual(error.exception.code, 2)
        start.assert_not_called()
        self.assertFalse(output.exists())

    def test_invalid_brief_leaves_no_directory_and_same_command_can_be_retried(self):
        output = self.directory / 'preflight-retry'
        good = runner.load(self.brief)
        args = ['build', '--input', str(self.brief), '--output', str(output), '--discover-only']
        for text, expected in (
            ('{', 'Brief JSON is invalid at line'),
            (runner.json.dumps(good | {'target': {'label': ''}}), 'Provide target.label, target.organism'),
            (runner.json.dumps(good | {'allow_external_public_text': False}), 'must explicitly allow'),
            (runner.json.dumps(good | {'research_questions': ['invalid']}), 'needs question and query text'),
        ):
            with self.subTest(expected=expected):
                self.brief.write_text(text, encoding='utf-8')
                stderr = StringIO()
                with patch.object(sys, 'argv', args), redirect_stderr(stderr):
                    self.assertEqual(runner.main(), 2)
                self.assertIn(expected, stderr.getvalue())
                self.assertFalse(output.exists())
        runner.dump(self.brief, good)
        with patch.object(sys, 'argv', args), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            self.assertEqual(runner.main(), 0)
        self.assertTrue((output / 'sources.json').is_file())

    def test_local_xml_requires_external_supplied_text_permission_on_live_and_resume(self):
        brief = runner.load(self.brief)
        brief['allow_external_supplied_text'] = False
        runner.dump(self.brief, brief)
        output = self.directory / 'xml-discovery'
        unexpected = lambda *args, **kwargs: self.fail('Model called without permission to send local XML')
        live = self.directory / 'xml-live'
        self.assertEqual(self.invoke(live, unexpected, decision=unexpected), 2)
        self.assertFalse(live.exists())
        self.assertEqual(self.invoke(output, unexpected, decision=unexpected, discover_only=True), 0)
        self.assertEqual(self.invoke(output, unexpected, decision=unexpected, resume=True), 2)
        self.assertFalse((output / 'graph.json').exists())

    def test_resume_discovery_reuses_sources_after_local_edits(self):
        original = runner.load(self.brief) | {'task': 'Original', 'allow_external_supplied_text': False}
        for legacy in (False, True):
            with self.subTest(legacy_checkpoint=legacy):
                runner.dump(self.brief, original)
                output = self.directory / f'discovery-edits-{legacy}'
                self.assertEqual(self.invoke(output, passage_reply, discover_only=True), 0)
                checkpoint = output / 'checkpoint' / 'run.json'
                if legacy:
                    state = runner.load(checkpoint)
                    state['signature'].update(version=1, brief=digest(original))
                    runner.dump(checkpoint, state)
                amended = original | {'task': 'Revised local task', 'allow_external_supplied_text': True}
                runner.dump(self.brief, amended)
                with patch.object(runner, 'discover', side_effect=AssertionError('Discovery repeated')) as discover:
                    self.assertEqual(self.invoke(output, passage_reply, resume=True), 0)
                    discover.assert_not_called()
                self.assertTrue((output / 'graph.json').is_file())
                self.assertEqual(runner.load(output / 'brief.json')['task'], 'Revised local task')
                self.assertTrue(runner.load(checkpoint)['allow_external_supplied_text'])

    def test_resume_accepts_task_edits_but_rejects_retrieval_or_live_permission_changes(self):
        output = self.directory / 'finished'
        self.assertEqual(self.invoke(output, passage_reply), 0)
        brief = runner.load(self.brief) | {'task': 'Updated research notes'}
        runner.dump(self.brief, brief)
        unexpected = lambda *args, **kwargs: self.fail('Model called while checking the checkpoint')
        self.assertEqual(self.invoke(output, unexpected, decision=unexpected, resume=True), 0)
        for change in ({'pmcids': self.ids[:1]}, {'allow_external_supplied_text': False}):
            with self.subTest(change=change):
                runner.dump(self.brief, brief | change)
                self.assertEqual(self.invoke(output, unexpected, decision=unexpected, resume=True), 1)

    def test_pause_and_resume_keeps_finished_chunks(self):
        output = self.directory / 'pausable'
        attempted = []

        def pause_on_second_chunk(prompt):
            value, stats = passage_reply(prompt)
            attempted.append(value['statements'][0]['passage'])
            if len(attempted) > 1:
                raise runner.LunaAccessError('quota or subscription limit reached')
            return value, stats

        self.assertEqual(self.invoke(output, pause_on_second_chunk), 75)
        self.assertEqual(runner.load(output / 'coverage.json')['state'], 'paused')
        self.assertEqual(runner.load(output / 'graph.json')['manifest']['snapshot'], 'early')
        completed = attempted[0]
        replayed = []

        def resumed(prompt):
            value, stats = passage_reply(prompt)
            replayed.append(value['statements'][0]['passage'])
            return value, stats

        self.assertEqual(self.invoke(output, resumed, resume=True), 0)
        self.assertEqual(len(replayed), 5)
        self.assertNotIn(completed, replayed)
        uninterrupted = self.directory / 'reference'
        self.assertEqual(self.invoke(uninterrupted, passage_reply), 0)
        graph = runner.load(output / 'graph.json')
        reference = runner.load(uninterrupted / 'graph.json')
        self.assertEqual(graph['manifest'], reference['manifest'])
        self.assertEqual([(n['id'], n['label']) for n in graph['nodes']],
                         [(n['id'], n['label']) for n in reference['nodes']])
        self.assertEqual(runner.load(output / 'validation.json')['verbatim_failures'], 0)

    def test_partial_completion_raises_an_alert_with_the_unresolved_count(self):
        output = self.directory / 'partial'

        def fail_one_paper(prompt):
            value, stats = passage_reply(prompt)
            if self.ids[0] in value['statements'][0]['passage']:
                raise ValueError('fixture response rejected')
            return value, stats

        with patch.object(runner.RunEvents, 'notify_orca') as notify:
            self.assertEqual(self.invoke(output, fail_one_paper, orca_alerts=True), 0)
            notify.assert_any_call('Graph error [complete] Partial graph available. 1/3 sources unresolved.')
        self.assertEqual(runner.load(output / 'coverage.json')['state'], 'incomplete')
        self.assertTrue((output / 'graph.json').is_file())
        events = (output / 'events.jsonl').read_text(encoding='utf-8').splitlines()
        completion = runner.json.loads(events[-1])
        self.assertEqual(completion['stage'], 'complete')
        self.assertEqual(completion['level'], 'error')
        self.assertEqual(completion['unresolved_sources'], 1)
        self.assertIn('1/3 sources unresolved', completion['message'])

    def test_discovery_uses_all_pages_and_resumes_from_candidate_list(self):
        brief = runner.load(self.brief)
        brief['pmcids'] = self.ids[:1]
        runner.dump(self.brief, brief)
        output = self.directory / 'discovered'
        pages = {
            'search_0': ([self.ids[1], self.ids[0]], 'second'),
            'search_1': (self.ids[1:], 'second'),
        }
        requested = []

        def fetch(fetcher, name, url):
            if name in pages:
                requested.append(name)
                ids, next_cursor = pages[name]
                return {'status': 200, 'url': url,
                        'response': runner.json.dumps({
                            'nextCursorMark': next_cursor,
                            'resultList': {'result': [{'pmcid': pmcid} for pmcid in ids]},
                        })}
            record = runner.load(self.directory / f'{name}.json')
            runner.dump(fetcher.raw_dir / f'{name}.json', record)
            return record

        with patch.object(runner.Fetcher, 'get', fetch):
            self.assertEqual(self.invoke(output, passage_reply, discover=True), 0)
        self.assertEqual(requested, ['search_0', 'search_1'])
        checkpoint = runner.load(output / 'checkpoint' / 'run.json')
        self.assertEqual(checkpoint['sources'], self.ids)
        events = [runner.json.loads(line) for line in (output / 'events.jsonl').read_text().splitlines()]
        self.assertEqual(next(row for row in events if row['stage'] == 'sources')['sources'], 3)
        with patch.object(runner, 'discover', side_effect=AssertionError('Discovery was repeated')):
            self.assertEqual(self.invoke(output, passage_reply, discover=True, resume=True), 0)

    def test_question_discovery_keeps_metadata_only_papers_and_one_hop_origins(self):
        brief = runner.load(self.brief)
        brief['research_questions'] = [{'question': 'Which papers compare fluorescence assays?',
                                        'query': 'TITLE_ABS:"fluorescence assay"',
                                        'citation_terms': ['fluorescence']}]
        runner.dump(self.brief, brief)
        output = self.directory / 'question-search'
        reference = {'id': '10111', 'source': 'MED', 'pmid': '10111', 'doi': '10.0001/fixture',
                     'title': 'An earlier fluorescence comparison', 'isOpenAccess': 'N',
                     'abstractText': 'Public abstract only.'}
        seed = {'id': '10110', 'source': 'MED', 'pmid': '10110', 'pmcid': self.ids[1],
                'title': 'Fluorescence assay paper', 'hasReferences': 'Y', 'isOpenAccess': 'Y'}
        retrieved = []

        def fetch(fetcher, name, url):
            if name == 'references_1':
                data = {'referenceList': {'reference': [
                    {'source': 'MED', 'id': '10111', 'title': reference['title']},
                    {'source': 'MED', 'id': '10199', 'title': 'Unrelated reference'},
                ]}}
            elif name in ('question_1_0', 'references_1_metadata_0', 'search_0'):
                if name == 'search_0':
                    self.assertNotIn('OPEN_ACCESS', url)
                    early = source_catalogue(output / 'graph.json', identity=reference['doi'])
                    self.assertEqual(early['state'], 'running')
                    self.assertEqual(early['items'][0]['status'], 'metadata_only')
                rows = {'question_1_0': [seed], 'references_1_metadata_0': [reference],
                        'search_0': [seed, reference]}[name]
                data = {'resultList': {'result': rows}}
            else:
                retrieved.append(name)
                record = runner.load(self.directory / f'{name}.json')
                runner.dump(fetcher.raw_dir / f'{name}.json', record)
                return record
            return {'status': 200, 'url': url, 'response': runner.json.dumps(data)}

        with patch.object(runner.Fetcher, 'get', fetch):
            self.assertEqual(self.invoke(output, passage_reply, discover=True), 0)
        self.assertEqual(retrieved, self.ids)
        item, = source_catalogue(output / 'graph.json', identity=reference['pmid'])['items']
        self.assertEqual(item['abstract'], reference['abstractText'])
        self.assertEqual(item['status'], 'metadata_only')
        self.assertEqual(item['origins'], [{'kind': 'reference', 'via': self.ids[1]}, {'kind': 'target'}])
        self.assertEqual(runner.load(output / 'coverage.json')['state'], 'complete')

    def test_retrieval_finds_cited_passages_and_labels_method_summaries(self):
        output = self.directory / 'evidence-search'

        def renamed_idea(prompt):
            value, stats = passage_reply(prompt)
            value['statements'][0]['idea_text'] = 'The assay observation'
            value['statements'].append(value['statements'][0] | {'idea_text': 'The measured comparison'})
            value['methods'] = ['A method summary mentioning Hsp42']
            return value, stats

        self.assertEqual(self.invoke(output, renamed_idea), 0)
        graph = runner.Graph(output / 'graph.json')
        self.assertGreater(graph.query('search', text='mentions Hsp42')['result']['total'], 0)
        hits = graph.query('methods', text='Hsp42', id='pmc:' + self.ids[0])['result']['items']
        cited = next(row for row in hits if row['kind'] == 'cited_passage')
        summary = next(row for row in hits if row['kind'] == 'method_summary')
        self.assertEqual(summary['summary'], 'A method summary mentioning Hsp42')
        self.assertNotIn('passage', summary)
        self.assertEqual(len(cited['idea_ids']), 2)
        section = graph.query('section', pmcid=self.ids[0], location=cited['location'])['result']
        self.assertIn(cited['passage'], section['matches'][0]['text'])

    def test_pdf_arriving_during_collection_is_imported_with_page_provenance(self):
        indexed = {'source': 'MED', 'id': '10111', 'pmid': '10111', 'doi': '10.0001/inbox',
                   'title': 'Fluorescence methods paper', 'isOpenAccess': 'N', 'hasSuppl': 'Y'}
        for allowed in (False, True):
            with self.subTest(allowed=allowed):
                output = self.directory / f'inbox-{allowed}'
                brief = runner.load(self.brief)
                brief['allow_external_supplied_text'] = allowed
                runner.dump(self.brief, brief)
                seen = []

                def fetch(fetcher, name, url):
                    path = fetcher.raw_dir / (name + '.json')
                    if path.is_file():
                        return runner.load(path)
                    if name in self.ids:
                        record = runner.load(self.directory / (name + '.json'))
                        runner.dump(path, record)
                        return record
                    self.assertEqual(name, 'search_0')
                    return {'status': 200, 'url': url,
                            'response': runner.json.dumps({'resultList': {'result': [indexed]}})}

                def extract(prompt):
                    value, stats = passage_reply(prompt)
                    seen.append(value['statements'][0]['passage'])
                    if len(seen) == 1:
                        requests = runner.load(output / 'paper-requests.json')['papers']
                        self.assertEqual(len(requests), 1)
                        self.assertTrue(requests[0]['supplement_available'])
                        (output / 'paper-inbox' / 'Publisher original.PDF').write_bytes(b'fixture PDF')
                    return value, stats

                with (
                    patch.object(runner.Fetcher, 'get', fetch),
                    patch.object(runner.RunEvents, 'notify_orca') as notify,
                    patch.object(paper_inbox, 'pdf_pages', return_value=[
                        'Fluorescence methods paper\n\nFixture additional paper mentions Hsp42.']),
                ):
                    self.assertEqual(self.invoke(output, extract, discover=True, orca_alerts=True), 0)
                    notify.assert_any_call('Graph info [paper_requests] Paper requests ready (1). See '
                                           'paper-requests.json. Drop available PDFs into paper-inbox/.')
                match, = source_catalogue(output / 'graph.json', identity='10111')['items']
                self.assertEqual(match['paper_request']['status'], 'parsed')
                self.assertEqual(match['paper_request']['file'], 'Publisher original.PDF')
                self.assertEqual(match['status'], 'extracted' if allowed else 'metadata_only')
                self.assertEqual(any('additional paper' in text for text in seen), allowed)
                if allowed:
                    graph = runner.Graph(output / 'graph.json')
                    source = graph.nodes['pubmed:10111']
                    self.assertIsNone(source['properties']['pmcid'])
                    hit, = graph.query('methods', text='additional paper')['result']['items']
                    section = graph.query('section', id=source['id'], location=hit['location'])['result']
                    self.assertIn('Page 1', hit['location'])
                    self.assertIn(hit['passage'], section['matches'][0]['text'])
                    with patch.object(runner, 'discover', side_effect=AssertionError('Discovery repeated')), \
                            patch.object(paper_inbox, 'pdf_pages', side_effect=AssertionError('PDF parsed again')):
                        self.assertEqual(self.invoke(output, lambda _: self.fail('Extraction repeated'),
                                                     discover=True, resume=True), 0)
                    self.assertEqual(runner.load(output / 'coverage.json')['state'], 'complete')
                    self.assertEqual(source_catalogue(output / 'graph.json', identity='10111')['items'][0]['status'],
                                     'extracted')

    def test_user_paper_after_completion_is_ingested_and_duplicates_are_skipped(self):
        output = self.directory / 'independent-pdfs'
        brief = runner.load(self.brief)
        brief['allow_external_supplied_text'] = True
        runner.dump(self.brief, brief)
        self.assertEqual(self.invoke(output, passage_reply), 0)
        folder = output / 'paper-inbox'
        (folder / 'My independently found article.pdf').write_bytes(b'own PDF')
        (folder / 'Same article again.pdf').write_bytes(b'own PDF')
        (folder / 'Previously extracted article.pdf').write_bytes(b'old PDF')
        received = []

        def parse(data):
            return ([f'Public literature test fixture {self.ids[0]}'] if data == b'old PDF' else [
                'An independently found fluorescence paper\nDOI: 10.0001/user-paper'
                '\n\nFixture independently found paper mentions Hsp42.'])

        def extract(prompt):
            value, stats = passage_reply(prompt)
            received.append(value['statements'][0]['passage'])
            return value, stats

        with patch.object(paper_inbox, 'pdf_pages', side_effect=parse):
            self.assertEqual(self.invoke(output, extract, resume=True), 0)
        self.assertEqual(len(received), 1)
        self.assertIn('independently found paper', received[0])
        items = source_catalogue(output / 'graph.json', identity='10.0001/user-paper')['items']
        self.assertEqual(items[0]['status'], 'extracted')
        self.assertEqual(items[0]['origins'], [{'kind': 'user_supplied'}])
        state = runner.load(output / 'paper-requests.json')
        self.assertEqual(state['files']['Previously extracted article.pdf']['status'], 'duplicate')
        self.assertEqual(state['files']['Same article again.pdf']['status'], 'duplicate')
        graph = runner.Graph(output / 'graph.json')
        self.assertIn('doi:10.0001/user-paper', graph.nodes)

    def test_watch_ingests_a_pdf_after_the_first_completed_pass(self):
        output = self.directory / 'watch'
        brief = runner.load(self.brief)
        brief['allow_external_supplied_text'] = True
        runner.dump(self.brief, brief)
        file = output / 'paper-inbox' / 'New paper.pdf'

        def wait_for_file(_seconds):
            if file.exists():
                raise KeyboardInterrupt
            self.assertEqual(runner.load(output / 'coverage.json')['state'], 'complete')
            file.write_bytes(b'late PDF')

        with patch.object(runner, 'sleep', side_effect=wait_for_file) as wait, patch.object(
                paper_inbox, 'pdf_pages', return_value=[
                    'DOI 10.0001/watched-paper\n\nFixture late paper mentions Hsp42.']):
            self.assertEqual(self.invoke(output, passage_reply, watch=True), 0)
        self.assertEqual(wait.call_count, 2)
        item, = source_catalogue(output / 'graph.json', identity='10.0001/watched-paper')['items']
        self.assertEqual(item['status'], 'extracted')

    def test_watch_accepts_a_requested_pdf_when_no_graph_has_been_published(self):
        output = self.directory / 'watch-empty'
        brief = runner.load(self.brief) | {'pmcids': self.ids[:1]}
        runner.dump(self.brief, brief)
        pmcid = self.ids[0]
        paper = {'source': 'MED', 'pmcid': pmcid, 'pmid': '10111',
                 'title': 'Fluorescence methods article', 'isOpenAccess': 'N'}
        pdf = output / 'paper-inbox' / 'Available article.pdf'

        def fetch(_fetcher, name, url):
            if name == 'search_0':
                return {'status': 200, 'url': url, 'response': runner.json.dumps({
                    'resultList': {'result': [paper]},
                })}
            self.assertEqual(name, pmcid)
            return {'status': 404, 'url': url}

        def wait_for_pdf(_seconds):
            if pdf.exists():
                raise KeyboardInterrupt
            self.assertFalse((output / 'graph.json').exists())
            self.assertEqual(runner.load(output / 'coverage.json')['state'], 'incomplete')
            request, = runner.load(output / 'paper-requests.json')['papers']
            self.assertEqual(request['status'], 'requested')
            pdf.write_bytes(b'fixture PDF')

        with (patch.object(runner.Fetcher, 'get', fetch), patch.object(runner, 'sleep', side_effect=wait_for_pdf) as wait,
              patch.object(paper_inbox, 'pdf_pages', return_value=[
                  paper['title'] + '\n\nFixture new PDF mentions Hsp42.',
              ])):
            self.assertEqual(self.invoke(output, passage_reply, watch=True, discover=True), 0)
        self.assertEqual(wait.call_count, 2)
        item, = source_catalogue(output / 'graph.json', identity='10111')['items']
        self.assertEqual(item['status'], 'extracted')

    def test_screening_continues_while_extraction_waits(self):
        output = self.directory / 'independent'
        later_paper_screened = Event()
        overlap_observed = []

        def decision(name, state, instructions, criteria, **kwargs):
            if name == 'relevance' and self.ids[1] in state:
                later_paper_screened.set()
            return perfect_decision(name, state, instructions, criteria, **kwargs)

        def generate(prompt):
            overlap_observed.append(later_paper_screened.wait(2))
            return passage_reply(prompt)

        with patch.object(runner, 'SNAPSHOT_INTERVAL', 0):
            self.assertEqual(self.invoke(output, generate, decision=decision), 0)
        self.assertTrue(overlap_observed and all(overlap_observed))
        events = [runner.json.loads(line) for line in (output / 'events.jsonl').read_text().splitlines()]
        snapshots = [row['snapshot'] for row in events if row['stage'] == 'snapshot']
        self.assertEqual(snapshots[0], 'early')
        self.assertIn('intermediate', snapshots)
        self.assertEqual(snapshots[-1], 'final')
        progress = [row for row in events if row['stage'] == 'progress']
        self.assertTrue(progress and any(row['estimated_source_seconds'] is not None for row in progress))


class RecoveryTests(unittest.TestCase):
    def test_temporary_failure_honors_retry_after_then_recovers(self):
        events = unittest.mock.Mock()
        policy = ProviderRecovery(events)
        invoke = unittest.mock.Mock(side_effect=[runner.ProviderHTTPError('test', 429, retry_after='2'), 'ok'])
        with patch.object(policy, 'wait_for_route') as wait:
            self.assertEqual(policy.call('Decider', invoke), 'ok')
        self.assertEqual(wait.call_count, 2)
        self.assertFalse(policy.stop.is_set())
        self.assertEqual(events.emit.call_args.kwargs['retry_seconds'], 2)

    def test_three_transient_failures_pause_all_model_routes(self):
        events = unittest.mock.Mock()
        policy = ProviderRecovery(events)
        attempts = Counter()

        def fail():
            attempts['call'] += 1
            raise runner.ProviderHTTPError('test', 503)

        with patch.object(policy.stop, 'wait', side_effect=lambda _: policy.cooldown_until.clear()):
            with self.assertRaises(ProviderPaused):
                policy.call('Decider', fail)
        with self.assertRaises(ProviderPaused):
            policy.call('Luna', fail)
        self.assertEqual(attempts['call'], 3)
        self.assertEqual(sum(call.args[0] == 'error' for call in events.emit.call_args_list), 1)

    def test_excessive_retry_after_pauses_instead_of_retrying_early(self):
        policy = ProviderRecovery(unittest.mock.Mock())
        invoke = unittest.mock.Mock(side_effect=runner.ProviderHTTPError('test', 429, retry_after='120'))
        with self.assertRaises(ProviderPaused):
            policy.call('Decider', invoke)
        self.assertEqual(invoke.call_count, 1)
        self.assertEqual(policy.reason['retry_after_seconds'], 120)


if __name__ == '__main__':
    unittest.main()
