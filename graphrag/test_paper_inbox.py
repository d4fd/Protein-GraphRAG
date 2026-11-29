import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from graphrag import build as runner
from graphrag import paper_inbox


class PaperInboxTest(unittest.TestCase):
    def setUp(self):
        self.output = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.key = 'MED:10111'
        self.title = 'Fluorescence methods in yeast'
        self.catalogue = {self.key: {
            'title': self.title, 'abstract': '', 'origins': [], 'doi': '10.0001/methods',
            'pmid': '10111', 'pmcid': None, 'url': 'https://example.org/methods',
        }}
        self.events = Mock()
        self.target = {'label': 'fluorescence', 'synonyms': []}
        self.records = {self.key: {'status': 'metadata_only'}}

    def inbox(self):
        return paper_inbox.PaperInbox(self.output, self.catalogue, self.target, 1, self.events)

    def test_recovers_atomic_cache_when_state_write_was_interrupted(self):
        inbox = self.inbox()
        inbox.refresh(self.records)
        (inbox.folder / 'Main.pdf').write_bytes(b'main pdf')
        (inbox.folder / 'Uncatalogued.pdf').write_bytes(b'independent pdf')
        real_dump = paper_inbox.dump

        def interrupt_state_write(path, value):
            if path == inbox.path:
                raise KeyboardInterrupt
            real_dump(path, value)

        with (patch.object(paper_inbox, 'dump', side_effect=interrupt_state_write),
              patch.object(paper_inbox, 'pdf_pages', side_effect=[
                  [self.title + '\nAbstract\nMain body'], ['Another article\nAbstract\nIndependent body']])):
            with self.assertRaises(KeyboardInterrupt):
                inbox.refresh(self.records)

        reopened = self.inbox()
        with patch.object(paper_inbox, 'pdf_pages', side_effect=AssertionError('Re-read PDF')) as read:
            recovered = reopened.refresh(self.records)
            read.assert_not_called()
        self.assertEqual({row['file'] for row in recovered}, {'Main.pdf', 'Uncatalogued.pdf'})
        state = paper_inbox.load(inbox.path)
        self.assertEqual(state['papers'][0]['file'], 'Main.pdf')
        self.assertEqual(state['papers'][0]['status'], 'parsed')
        self.assertEqual(state['files']['Uncatalogued.pdf']['status'], 'parsed')

    def test_first_page_citation_and_later_title_are_independent_of_main_paper(self):
        inbox = self.inbox()
        (inbox.folder / 'Related.pdf').write_bytes(b'fixture')
        with patch.object(paper_inbox, 'pdf_pages', return_value=[
                f'Related study\nSee earlier work at https://doi.org/10.0001/methods\n{self.title}',
                f'References\n{self.title}',
        ]):
            supplied, = inbox.refresh(self.records)
        self.assertTrue(supplied['id'].startswith('local:'))
        self.assertEqual(inbox.requests[0]['status'], 'requested')

    def test_detected_supplement_cannot_claim_main_identity(self):
        inbox = self.inbox()
        (inbox.folder / '01-data.pdf').write_bytes(b'supplement fixture')
        (inbox.folder / '02-main.pdf').write_bytes(b'main fixture')
        header = 'Fluorescence methods\nin yeast\nDOI: 10.0001/methods\n'
        with patch.object(paper_inbox, 'pdf_pages', side_effect=[
                [header + 'Supporting Information\nValues'], [header + 'Abstract\nMain body'],
        ]):
            supplied, = inbox.refresh(self.records)
        self.assertEqual(supplied['id'], self.key)
        self.assertEqual(supplied['file'], '02-main.pdf')
        self.assertEqual(inbox.files['01-data.pdf']['status'], 'needs_attention')

    def test_matching_title_with_conflicting_doi_needs_attention(self):
        inbox = self.inbox()
        (inbox.folder / 'Other version.pdf').write_bytes(b'fixture')
        with patch.object(paper_inbox, 'pdf_pages', return_value=[
                self.title + '\nDOI: 10.0001/other\nAbstract\nBody',
        ]):
            self.assertEqual(inbox.refresh(self.records), [])
        self.assertIn('different papers', inbox.files['Other version.pdf']['detail'])

    def test_watch_returns_after_an_aborted_pass(self):
        inbox = self.inbox()
        inbox.refresh(self.records)
        (inbox.folder / 'Unprocessed.pdf').write_bytes(b'fixture')
        with patch.object(runner, 'run_selected', side_effect=[1, AssertionError('Repeated failed pass')]) as run:
            self.assertEqual(runner.watch_inbox(SimpleNamespace(output=self.output), {}, {}), 1)
        run.assert_called_once()
