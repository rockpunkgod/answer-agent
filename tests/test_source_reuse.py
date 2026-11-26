import tempfile
import unittest
import time
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpdesk.autopilot import keyword_search, paper_bank, search


ARTICLE = ('Mountain station walking routes. Visitors arriving at the mountain station collected their maps '
           'and compared the walking routes. A particular feature of the northern route was its '
           'uninterrupted view across the lake. Travelers from several countries praised the helpful guides '
           'for explaining the landscape and the history of settlements beside the lake.')
PHOTO = ARTICLE[39:]
MATERIAL = 'Mountain station walking routes'
URL = 'https://zy.21cnjy.com/123'


class LocalSourceReuse(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.settings = SimpleNamespace(data_dir=Path(self.folder.name), paper_bank_mode='supplement')

    def test_reuse_photo_is_independent_and_no_network(self):
        source = dict(printed_body=ARTICLE, url=URL, text=ARTICLE[:60])
        with patch.object(keyword_search, '_get', side_effect=AssertionError('network disabled')):
            hit = keyword_search.lookup(self.settings, PHOTO, PHOTO, 'a'*64, material=MATERIAL,
                                        sources=[source], local_only=True)
            self.assertEqual(hit['status'], 'MATCHED')
            self.assertFalse(hit['source_only'])
            self.assertTrue(hit['reused'])
            self.assertEqual(keyword_search.lookup(self.settings, PHOTO, PHOTO, 'b'*64,
                             material='Native marine wildlife', sources=[source], local_only=True)['source_only'], True)
            self.assertEqual(keyword_search.lookup(self.settings, 'unrelated image', '', 'c'*64,
                             material=MATERIAL, sources=[source], local_only=True)['status'], 'UNCONFIRMED')

    def test_disjoint_runs_need_both_independent_transcriptions(self):
        paragraphs = [
            'Visitors arriving at the mountain station collected their maps and compared walking routes.',
            'Uninterrupted views of the northern landscape made the expedition particularly memorable.',
            'Travelers from several countries praised the helpful guides for explaining local history.',
        ]
        body = ' SOURCEBRIDGE '.join(paragraphs)
        raw = ' OCRBREAK '.join(paragraphs)
        second = ' ANOTHERBREAK '.join(paragraphs)
        self.assertFalse(keyword_search._excerpt(body, raw, second))
        self.assertTrue(keyword_search._excerpt(body, raw, second, corroborated=True))
        self.assertFalse(keyword_search._excerpt(body, raw, '', corroborated=True))
        self.assertFalse(keyword_search._excerpt(body, raw, raw, corroborated=True))

    def test_public_bank_contains_print_not_answers_and_is_scoped(self):
        source = dict(printed_body=ARTICLE, url=URL, text=ARTICLE[:60], question_id=12)
        pid = paper_bank.remember_public(self.settings, source, raw=PHOTO, second=PHOTO, photo_sha='d'*64)
        self.assertTrue(pid)
        with patch.object(keyword_search, '_get', side_effect=AssertionError('network disabled')):
            hit = keyword_search.lookup(self.settings, PHOTO, PHOTO, 'e'*64, material=MATERIAL, local_only=True)
            self.assertEqual(hit['source'], '本地原卷库')
            self.assertFalse(hit['source_only'])
            self.assertFalse(paper_bank.find(self.settings, PHOTO, 'd'*64)['matches'])
        with paper_bank._open(self.settings) as db:
            self.assertEqual(paper_bank.best_answers(db, pid), {})
        for contaminated in [ARTICLE+'\n解析：A', ARTICLE+'\n参考答案 A', ARTICLE+'\n验证码']:
            self.assertIsNone(paper_bank.remember_public(self.settings, dict(source, printed_body=contaminated),
                                                        raw=PHOTO, second=PHOTO))

    def test_enrich_reuses_later_confirmed_source_before_public_lookup(self):
        from helpdesk.autopilot.config import Settings
        settings = Settings(data_dir=Path(self.folder.name))
        settings.zyb_enabled = True
        settings.paper_bank_mode = 'off'
        settings.keyword_search_enabled = True
        first, later = [settings.data_dir / f'{i}.jpg' for i in (1, 2)]
        first.write_bytes(b'first')
        later.write_bytes(b'later')
        candidate = dict(hint_id='confirmed:later', text=ARTICLE, passage=ARTICLE, questions=[])
        def original(payload, **kwargs):
            returned = [candidate] if payload['attachments'][0]['path'] == str(later) else []
            return dict(status='MATCHED' if returned else 'NO_MATCH',
                        images=[dict(question_candidates=returned)])
        question = dict(parts=[dict(kind='image', image_path=str(first), text=PHOTO, image_number=1),
                               dict(kind='image', image_path=str(later), text=ARTICLE, image_number=2)])
        tasks = [dict(images=[1], type='阅读理解', material=MATERIAL),
                 dict(images=[2], type='阅读理解', material=MATERIAL)]
        with patch.object(search, 'health', return_value=dict(ok=True)), \
                patch.object(search, 'search_originals', side_effect=original), \
                patch.object(search, 'clean_print', return_value=dict(status='CLEANED', text=PHOTO)), \
                patch.object(keyword_search, '_public', side_effect=AssertionError('external lookup')):
            enriched, result = search.enrich(question, settings, None, tasks=tasks)
        self.assertEqual(result['images'][0]['keyword_search']['source'], '同单已核来源')
        self.assertTrue(any(r['image'] == 1 and r.get('keyword_verified') for r in enriched['references']))
        self.assertFalse(enriched['answer_keys'])

    def test_pdf_page_with_two_explicit_boundaries_is_storable(self):
        details = {}
        page = SimpleNamespace(extract_text=lambda: 'A\n'+ARTICLE+'\nB\nAnother passage')
        with patch('pypdf.PdfReader', return_value=SimpleNamespace(pages=[page])):
            result = keyword_search._pdf_match(b'%PDF- fixture', PHOTO, time.monotonic()+5,
                                               PHOTO, details=details)
        self.assertEqual(result[0], 1)
        self.assertEqual(details['printed_body'], ARTICLE)

        details = {}
        page = SimpleNamespace(extract_text=lambda: ARTICLE+'\nB\nAnother passage')
        with patch('pypdf.PdfReader', return_value=SimpleNamespace(pages=[page])):
            result = keyword_search._pdf_match(b'%PDF- fixture', PHOTO, time.monotonic()+5,
                                               PHOTO, details=details)
        self.assertEqual(result[0], 1)
        self.assertNotIn('printed_body', details)

    def test_reviewed_photo_can_skip_new_erasure_only_for_a_fully_covered_request(self):
        from helpdesk.autopilot import gap_review
        question = dict(image_catalog=[dict(image_number=1), dict(image_number=2)])
        gap = dict(type='七选五', images=[1, 2], targets='39')
        evidence = {'39': {'options': dict.fromkeys('ABCDEFG', 'word')}}
        with patch.object(gap_review, 'prepare', return_value=(evidence, {'39': '原卷已核'})):
            self.assertEqual(search._reviewed_task_pages(question, [gap]), {1, 2})
            for target in ('38,39', '全部', '39-99', '错题'):
                self.assertFalse(search._reviewed_task_pages(question, [dict(gap, targets=target)]))
            self.assertEqual(search._reviewed_task_pages(question, [gap, dict(type='其他', images=[2])]), {1})
            self.assertFalse(search._reviewed_task_pages(question, [gap, dict(gap)]))
            self.assertFalse(search._reviewed_task_pages(question, [gap, dict(type='其他', images=[])]))
            self.assertFalse(search._reviewed_task_pages(dict(question, reading=dict(find_wrong=True)), [gap]))
            self.assertFalse(search._reviewed_task_pages(dict(question, context_plan=dict(scope='remaining_batch')), [gap]))

    def test_pdf_material_short_gap_is_identity_only_not_new_print(self):
        prefix = ('For the new school year that began in September, Chinese education authorities '
                  'conducted extensive investigations across several different regions before developing ambitious ')
        suffix = ('literacy programs in primary and secondary schools nationwide. Every student will receive '
                  'hands-on training and practical lessons in the classroom with support from trained teachers.')
        body = prefix + 'AI ' + suffix + '\n\nNative marine wildlife is a different exercise.'
        photo = prefix + 'OCRUNKNOWN ' + suffix
        page = SimpleNamespace(extract_text=lambda: body)
        details = {}
        with patch('pypdf.PdfReader', return_value=SimpleNamespace(pages=[page])):
            result = keyword_search._pdf_match(b'%PDF- fixture', photo, time.monotonic()+5, photo,
                                               material='AI literacy programs', details=details)
            self.assertTrue(result)
            self.assertTrue(details['material_verified'])
            self.assertNotIn('AI literacy programs', result[1])
            details = {}
            result = keyword_search._pdf_match(b'%PDF- fixture', photo, time.monotonic()+5, photo,
                                               material='Native marine wildlife', details=details,
                                               require_material=False)
            self.assertTrue(result)
            self.assertFalse(details['material_verified'])
            self.assertIsNone(keyword_search._pdf_match(b'%PDF- fixture', photo, time.monotonic()+5, photo,
                              material='Native marine wildlife'))

    def test_pdf_material_gap_cannot_bridge_exercise_boundary(self):
        prefix = ('For the new school year that began in September, Chinese education authorities '
                  'conducted extensive investigations across several different regions before developing ambitious.')
        suffix = ('Every student will receive hands-on training and practical lessons in the classroom '
                  'with support from trained teachers across primary and secondary schools nationwide.')
        body = prefix + '\n\nAI literacy programs\n\n' + suffix
        photo = prefix + ' OCRUNKNOWN ' + suffix
        page = SimpleNamespace(extract_text=lambda: body)
        details = {}
        with patch('pypdf.PdfReader', return_value=SimpleNamespace(pages=[page])):
            result = keyword_search._pdf_match(b'%PDF- fixture', photo, time.monotonic()+5, photo,
                                               material='AI literacy programs', details=details,
                                               require_material=False)
        self.assertTrue(result)
        self.assertFalse(details['material_verified'])

    def test_preview_does_not_persist_removed_analysis(self):
        html = ('<article><p class="assets-intro">B<br>'+ARTICLE+
                '<br>解析：Answer explanation<br>wrong continuation<br>C<br>Another passage</p></article>').encode()
        with patch.object(keyword_search, '_get', return_value=html):
            hit = keyword_search._web_candidate(URL, PHOTO, PHOTO, MATERIAL, time.monotonic()+5)
            self.assertTrue(hit['text'])
            self.assertNotIn('printed_body', hit)


if __name__ == '__main__':
    unittest.main()
