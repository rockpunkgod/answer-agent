import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from helpdesk.autopilot import paper_bank, print_text, search
from helpdesk.autopilot.checked_papers import GESTURES, PRINTED, RECOMMEND
from helpdesk.autopilot.config import Settings, bundle_dir

OTHER = ('The museum opened a new wing last spring, and volunteers have since guided more than ten thousand '
         'visitors through rooms of restored maps, ship models and letters written by sailors who crossed the '
         'Atlantic in winter storms. Curators say the letters drew the largest crowds because they describe '
         'ordinary fears, hopes and jokes in the sailors own handwriting.')
ZYB = dict(hint_id='zyb-text:abc', text_sha256='abc', text=OTHER + '\n41. Why did the letters draw crowds?\nA. x\nB. y',
           passage=OTHER, questions=[dict(number='41', stem='Why did the letters draw crowds?', options={'A': 'x', 'B': 'y'})])


class PaperBank(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.settings = Settings(data_dir=Path(self.dir.name))
        self.addCleanup(self.dir.cleanup)

    def test_seed_holds_the_verified_papers_as_data(self):
        data = json.loads((bundle_dir() / 'verified_papers.json').read_text(encoding='utf-8'))
        stats = paper_bank.stats(self.settings)
        self.assertEqual(stats['papers'], {'verified_papers.json': len(data['sections'])})
        self.assertEqual(stats['items'], {'verified': sum(len(s['items']) for s in data['sections'].values())})
        # One photo can show two papers: each page link is kept.
        self.assertEqual(stats['photos'], sum(len(s['pages']) for s in data['sections'].values()))

    def test_printed_passage_finds_the_verified_paper_and_its_standing(self):
        found = paper_bank.find(self.settings, '\n'.join(PRINTED['Reggie']))
        hits = [c for c in found['candidates'] if c['hint_id'] in {m['candidate_id'] for m in found['matches']}]
        self.assertEqual([c['passage'][:30] for c in hits], [PRINTED['Reggie'][0][:30]])
        hint = hits[0]['hint_id']
        self.assertEqual(search.parse_key(found['keys'][hint]), {1: 'C', 4: 'A'})
        self.assertEqual(found['levels'][hint], ['verified'])

    def test_unrelated_text_matches_nothing(self):
        found = paper_bank.find(self.settings, OTHER)
        self.assertEqual(found['matches'], [])

    def test_same_photo_is_that_paper_even_when_ink_hides_the_print(self):
        found = paper_bank.find(self.settings, 'illegible', RECOMMEND)
        titles = {c['text'].split('\n')[0] for c in found['candidates']
                  if c['hint_id'] in {m['candidate_id'] for m in found['matches']}}
        self.assertEqual(titles, {'Reggie', 'Body Gestures and Learning'})
        self.assertTrue(paper_bank.find(self.settings, 'illegible', GESTURES)['matches'])

    def test_zyb_original_is_kept_and_a_verified_answer_outranks_its_key(self):
        paper_id = paper_bank.remember(self.settings, ZYB, raw_key='41.B', photo_sha='f' * 64)
        found = paper_bank.find(self.settings, OTHER + ' 41. Why did the letters draw crowds?')
        self.assertEqual([m['candidate_id'] for m in found['matches']], [f'bank:{paper_id}'])
        self.assertEqual(found['levels'][f'bank:{paper_id}'], ['original_key'])
        with paper_bank._open(self.settings) as db:
            paper_bank._items(db, paper_id, {'41': ('A', 'checked against the photo')}, 'verified', 'test')
            db.commit()
            self.assertEqual(paper_bank.best_answers(db, paper_id), {'41': ('A', 'verified')})

    def _enrich(self, mode, text, searched):
        photo = Path(self.dir.name) / 'p.jpg'
        photo.write_bytes(b'photo')
        self.settings.zyb_enabled = True
        self.settings.paper_bank_mode = mode
        question = dict(parts=[dict(kind='image', image_path=str(photo), text=text, image_number=1)])

        def zyb(*args, **kwargs):
            searched.append(1)
            return dict(status='NO_MATCH', images=[])
        with patch.object(search, 'health', return_value=dict(ok=True)), \
                patch.object(search, 'search_originals', side_effect=zyb), \
                patch.object(search, 'clean_print', return_value=dict(status='DISABLED')):
            return search.enrich(question, self.settings, None)

    def test_on_mode_supplements_an_unsuccessful_search(self):
        searched = []
        enriched, result = self._enrich('on', '\n'.join(PRINTED['Reggie']), searched)
        self.assertEqual(searched, [1])
        self.assertEqual(result['status'], 'MATCHED')
        self.assertEqual(result['images'][0]['matched_on'], '本地原卷库')
        self.assertEqual(len(enriched['references']), 1)
        self.assertEqual(search.parse_key(enriched['answer_keys'][0]['key']), {1: 'C', 4: 'A'})

    def test_bank_hit_preserves_clean_and_raw_blank_anchors(self):
        from hashlib import sha256
        path = Path(self.dir.name) / 'page.jpg'
        path.write_bytes(b'original test page')
        passage = ('The company uses locally grown rice ___ (make) fresh pet food for customers. '
                   'Local businesses reported steady ___ (grow) throughout the autumn season.')
        candidate = dict(hint_id='zyb:text', text=passage, passage=passage, questions=[])
        raw = passage.replace('___ (make)', 'xx').replace('___ (grow)', '63 (grow)')
        printed = passage.replace('___ (make)', '62 (make)').replace('___ (grow)', 'xx')
        key = '1.to make；2.growth'
        paper_bank.remember(self.settings, candidate, raw_key=key, photo_sha=sha256(path.read_bytes()).hexdigest())
        self.settings.paper_bank_mode = 'on'
        self.settings.zyb_enabled = True
        response = dict(status='SEARCHED', images=[dict(question_candidates=[candidate], answer_keys={'zyb:text': key})])
        match = dict(candidate_id='zyb:text', reason='printed passage')
        with patch.object(search, 'health', return_value=dict(ok=True)), patch.object(search, 'search_originals', return_value=response), \
                patch.object(search, 'confirm', side_effect=lambda t, cs: ([match.copy()], 150) if t == printed else ([], 41)), \
                patch.object(search, 'clean_print', return_value=dict(status='CLEANED', text=printed)):
            enriched, result = search.enrich(dict(parts=[dict(kind='image', image_path=str(path), text=raw)]), self.settings, None)
        self.assertEqual(len(enriched['references']), 1)
        self.assertEqual(enriched['answer_keys'][0]['student_key'], {62: 'to make', 63: 'growth'})
        self.assertEqual(result['images'][0]['matches'][0]['student_key'], {62: 'to make', 63: 'growth'})

    def test_shadow_mode_only_records_the_bank_match(self):
        searched = []
        enriched, result = self._enrich('shadow', '\n'.join(PRINTED['Reggie']), searched)
        self.assertEqual(searched, [1])
        self.assertEqual(enriched['references'], [])
        self.assertEqual(len(result['images'][0]['bank']['matched']), 1)
        self.assertEqual(list(result['images'][0]['bank']['levels'].values()), [['verified']])

    def test_assisted_search_keeps_the_answer_layer_and_quotes_only_shared_text(self):
        path = Path(self.dir.name) / 'p.jpg'
        path.write_bytes(b'photo')
        self.settings.zyb_enabled = True
        self.settings.print_reader = 'assisted'
        self.settings.paper_bank_mode = 'off'
        response = dict(status='SEARCHED', images=[dict(question_candidates=[ZYB])])
        printed = dict(status='CLEANED', text='The museum 36 (open) a new wing last spring.')
        with patch.object(search, 'health', return_value=dict(ok=True)), patch.object(search, 'search_originals', return_value=response), \
                patch.object(search, 'clean_print', return_value=printed), \
                patch.object(search, 'read_print', return_value=dict(status='CLEANED', text=OTHER)):
            enriched, result = search.enrich(dict(parts=[dict(kind='image', image_path=str(path), text='')]), self.settings, None)
        self.assertEqual(enriched['cleaned_images'][0]['text'], printed['text'])
        self.assertEqual(result['images'][0]['matched_on'], '本机文字补查')
        self.assertIn('The museum opened', enriched['references'][0]['text'])
        self.assertNotIn('41. Why', enriched['references'][0]['text'])

    def test_supplemental_key_checks_only_printed_positions(self):
        found = search.key_conflicts('第24题D，第25题C', {'key': '1.A；2.B', 'student_key': {24: 'D'}, 'located_only': True})
        self.assertEqual(found['pairs'], [(24, 'D', 'D')])
        self.assertEqual(found['absent'], [])

    def test_extra_article_on_a_shared_page_stays_with_its_own_task(self):
        source = dict(text='Carbon removal is crucial for fighting climate change.', supplemental=True, mixed_page=True)
        self.assertFalse(search.for_task(source, dict(material='Human beings have always loved reviews...（C篇）')))
        self.assertTrue(search.for_task(source, dict(material='Carbon removal and climate change（D篇）')))

    def test_printed_section_and_verified_title_separate_mixed_exercises(self):
        gap = dict(supplemental=True, paper_kind='七选五', text='Mastering social situations and body language')
        self.assertFalse(search.for_task(gap, dict(type='阅读理解', material='Body language experts'), multipart=True))
        self.assertTrue(search.for_task(gap, dict(type='七选五', images=[1], targets='全部可见题（5空）',
                                                  material='It is easy to spot the lip movements'), multipart=True))
        dog = dict(supplemental=True, paper_kind='阅读理解', verified_title='Reggie', text='body language and gestures')
        self.assertFalse(search.for_task(dog, dict(type='阅读理解', material='Body Gestures and Learning'), multipart=True))

    def test_complementary_transcripts_retain_both_source_spans_in_paper_order(self):
        first = 'The local museum opened a new wing last spring'
        last = 'Volunteers have guided visitors through rooms of restored maps'
        candidate = dict(text=first + '. Other printed words belong here. ' + last + '.')
        self.assertEqual(search.printed_excerpt(candidate, [last, first, first]), first + '\n[…]\n' + last)


class PrintReader(unittest.TestCase):
    def test_markdown_is_stripped(self):
        self.assertEqual(print_text._plain('```\n# Title\n**Bold** words\n```'), 'Title\nBold words')

    def test_printed_blanks_survive_plain_text_conversion(self):
        printed = 'Lu Yu ___36___ (credit) as … achieving ___39___ (universe) fame.'
        self.assertEqual(print_text._plain(printed), printed)

    def test_rendered_page_is_a_png(self):
        with tempfile.TemporaryDirectory() as folder:
            out = Path(folder) / 'page.png'
            print_text.render(OTHER + '\n\n41. Why did the letters draw crowds?', out)
            self.assertEqual(out.read_bytes()[:8], b'\x89PNG\r\n\x1a\n')

    def test_local_reader_falls_back_to_youdao(self):
        settings = Settings(data_dir=Path(tempfile.gettempdir()))
        settings.print_reader = 'local'
        with patch.object(print_text, 'read_print', return_value=dict(status='FAILED', error='timeout')), \
                patch('helpdesk.autopilot.youdao.erase', return_value=dict(status='CLEANED', text='print')):
            result = print_text.clean_print('photo.jpg', settings)
        self.assertEqual((result['status'], result['local_error']), ('CLEANED', 'timeout'))

    def test_youdao_stays_the_default(self):
        settings = Settings(data_dir=Path(tempfile.gettempdir()))
        with patch.object(print_text, 'read_print') as local, \
                patch('helpdesk.autopilot.youdao.erase', return_value=dict(status='DISABLED')):
            print_text.clean_print('photo.jpg', settings)
        local.assert_not_called()


if __name__ == '__main__':
    unittest.main()
