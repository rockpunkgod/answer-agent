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

    def test_verified_section_link_is_distinct_from_reviewed_whole_page(self):
        data = json.loads((bundle_dir() / 'verified_papers.json').read_text(encoding='utf8'))
        self.assertFalse(any(m.get('verified_print') for m in paper_bank.find(self.settings, 'illegible', RECOMMEND)['matches']))
        source = data['sections']['Reggie']
        whole, partial = 'a' * 64, 'b' * 64
        source.update(pages=[whole, partial], full_print_pages=[whole])
        data['sections'] = {'Reggie': source}
        _, _, candidate, _, _ = paper_bank.verified_candidates(data)[0]
        with paper_bank._open(self.settings) as db:
            pid = paper_bank._upsert(db, 'verified:Reggie', candidate, title='Reggie', source='verified_papers.json')
            db.commit()
        for digest in (whole, partial):
            paper_bank.link_photo(self.settings, digest, pid, 'verified_papers.json')
            match, = paper_bank.find(self.settings, 'illegible', digest)['matches']
            self.assertTrue(match['exact_photo'])
            self.assertEqual(bool(match.get('verified_print')), digest == whole)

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

    def test_shifted_raw_anchor_keeps_clean_source_position(self):
        from hashlib import sha256
        path = Path(self.dir.name) / 'page.jpg'
        path.write_bytes(b'shifted-paper')
        passage = ('The company uses locally grown rice ___ (make) fresh pet food for customers. '
                   'Local businesses reported steady ___ (grow) throughout the autumn season.')
        candidate = dict(hint_id='zyb:test', text=passage, passage=passage, questions=[])
        raw = passage.replace('___ (make)', '61 (make)').replace('___ (grow)', '63 (grow)')
        printed = passage.replace('___ (make)', '62 (make)').replace('___ (grow)', 'xx')
        key = '1.to make；2.growth'
        paper_bank.remember(self.settings, candidate, raw_key=key, photo_sha=sha256(path.read_bytes()).hexdigest())
        self.settings.paper_bank_mode = 'supplement'
        self.settings.zyb_enabled = True
        response = dict(status='SEARCHED', images=[dict(question_candidates=[candidate], answer_keys={'zyb:test': key})])
        match = dict(candidate_id='zyb:test', reason='printed passage')
        with patch.object(search, 'health', return_value=dict(ok=True)), patch.object(search, 'search_originals', return_value=response), \
                patch.object(search, 'confirm', side_effect=lambda t, cs: ([match.copy()], 150) if t == printed else ([], 41)), \
                patch.object(search, 'clean_print', return_value=dict(status='CLEANED', text=printed)):
            enriched, result = search.enrich(dict(parts=[dict(kind='image', image_path=str(path), text=raw)]), self.settings, None)
        item = enriched['answer_keys'][0]
        self.assertEqual(item['source_numbers'], {1: 62, 2: 63})
        self.assertEqual(item['student_key'], {62: 'to make', 63: 'growth'})
        issues = result['images'][0]['mapping_conflicts']
        self.assertEqual([(x['original'], x['retained'], x['proposed']) for x in issues], [(1, 62, 61)])

    def test_cached_clean_locates_bank_answer_without_local_transcript(self):
        from hashlib import sha256
        path = Path(self.dir.name) / 'thin-page.jpg'
        path.write_bytes(b'thin-page')
        key = '41.B'
        paper_bank.remember(self.settings, ZYB, raw_key=key, photo_sha=sha256(path.read_bytes()).hexdigest())
        self.settings.zyb_enabled = True
        self.settings.paper_bank_mode = 'supplement'
        printed = OTHER + ' 31. Why did the letters draw crowds? A. x B. y'
        def alignment(candidate, observed):
            anchors = {'41': dict(number=31, labels={'B': 'A'})} if observed == printed else {}
            return dict(text=candidate['text'], note='clean' if anchors else 'original', reordered=False, anchors=anchors)
        with (patch.object(search, 'health', return_value=dict(ok=True)),
              patch.object(search, 'search_originals', return_value=dict(status='NO_MATCH', images=[])),
              patch.object(search, 'clean_print', return_value=dict(status='CLEANED', text=printed)) as reader,
              patch('helpdesk.autopilot.align.align', side_effect=alignment)):
            payload, _ = search.enrich(dict(parts=[dict(kind='image', image_path=str(path), text='')]), self.settings, None)
        reader.assert_called_once_with(path, self.settings)
        self.assertEqual(payload['cleaned_images'][0]['text'], printed)
        self.assertEqual(payload['answer_keys'][0]['student_key'], {31: 'A'})
        self.assertEqual(payload['answer_keys'][0]['source_numbers'], {41: 31})

    def test_second_exact_photo_link_can_recover_a_section_covered_by_handwriting(self):
        from hashlib import sha256
        path = Path(self.dir.name) / 'two-articles.jpg'
        path.write_bytes(b'two-exact')
        digest = sha256(path.read_bytes()).hexdigest()
        other = ('Carbon removal by restoring forests takes decades. These experiments measure how long '
                 'captured carbon stays in roots and soils after the trees die and decay.')
        for candidate in [ZYB, dict(ZYB, passage=other, text=other, text_sha256='second')]:
            paper_bank.remember(self.settings, candidate, photo_sha=digest)
        self.settings.zyb_enabled = True
        self.settings.paper_bank_mode = 'supplement'
        self.settings.print_reader = 'assisted'
        with (patch.object(search, 'health', return_value=dict(ok=True)),
              patch.object(search, 'search_originals', return_value=dict(status='NO_MATCH', images=[])),
              patch.object(search, 'read_print', return_value=dict(status='CLEANED', text=OTHER + ' ' + other)) as reader,
              patch.object(search, 'clean_print', return_value=dict(status='NOT_CACHED'))):
            payload, _ = search.enrich(dict(parts=[dict(kind='image', image_path=str(path), text=OTHER)]), self.settings, None)
        reader.assert_called_once_with(path, self.settings)
        self.assertTrue(any('Carbon removal' in r['text'] for r in payload['references']))

    def test_one_destination_and_repeated_answer_text(self):
        item = dict(student_key={}, source_numbers={})
        record = {}
        search._merge_positions(item, {1: (62, 'the'), 2: (63, 'the')}, record, 'paper')
        for _ in range(2):
            search._merge_positions(item, {3: (63, 'and')}, record, 'paper')
        self.assertEqual(item['source_numbers'], {1: 62, 2: 63})
        self.assertEqual(len(record['mapping_conflicts']), 1)

    def test_two_bank_articles_are_scoped_in_either_order_and_recover_provider_error(self):
        from copy import deepcopy
        self.settings.zyb_enabled = True
        self.settings.paper_bank_mode = 'supplement'
        path = Path(self.dir.name) / 'photo.jpg'
        path.write_bytes(b'original')
        articles = [dict(hint_id='bank:7', text=OTHER, passage=OTHER),
                    dict(hint_id='bank:8', text='Carbon removal stabilizes the climate.', passage='Carbon removal stabilizes the climate.')]
        tasks = [dict(type='阅读理解', images=[1], material=m) for m in ('museum volunteers', 'Carbon removal', '第二篇 阅读')]
        for order in (articles, articles[::-1]):
            matches = [dict(candidate_id=c['hint_id'], reason='printed', exact_photo=True) for c in order]
            bank = dict(candidates=order, matches=matches, keys={c['hint_id']: '1.C；2.D' for c in order}, analyses={})
            upstream = dict(status='UNAVAILABLE', images=[dict(error='provider unavailable', question_candidates=[])])
            response = deepcopy(upstream)
            with patch.object(search, '_bank', return_value=bank), patch.object(search, 'health', return_value=dict(ok=True)), \
                    patch.object(search, 'search_originals', return_value=response), patch('time.sleep'), \
                    patch.object(search, 'clean_print', return_value=dict(status='CLEANED', text=OTHER)) as reader:
                payload, result = search.enrich(dict(parts=[dict(kind='image', image_path=str(path), text=OTHER)]), self.settings, None)
            reader.assert_called_once_with(path, self.settings)
            self.assertEqual(payload['cleaned_images'][0]['text'], OTHER)
            row = result['images'][0]
            self.assertEqual(response, upstream)
            self.assertEqual((row['status'], row['provider_error'], row.get('error')), ('MATCHED', 'provider unavailable', None))
            self.assertEqual(row['candidates'], [])
            self.assertEqual(len(row['bank_candidates']), 2)
            self.assertIn('搜到 0 个候选', result['note'])
            for field in ('references', 'answer_keys'):
                refs = payload[field]
                self.assertTrue(all(r['mixed_page'] for r in refs))
                selected = [[r.get('passage', r.get('text')) for r in refs if search.for_task(r, t)] for t in tasks]
                self.assertEqual(selected, [[articles[0]['text']], [articles[1]['text']], []])

    def test_local_recovery_after_provider_error_does_not_upload_to_youdao(self):
        self.settings.zyb_enabled = True
        self.settings.print_reader = 'assisted'
        self.settings.paper_bank_mode = 'off'
        path = Path(self.dir.name) / 'obscured.jpg'
        path.write_bytes(b'local recovered page')
        upstream = dict(status='UNAVAILABLE', images=[dict(question_candidates=[ZYB], error='partial response')])
        with (patch.object(search, 'health', return_value=dict(ok=True)), patch('time.sleep'),
              patch.object(search, 'search_originals', return_value=upstream),
              patch.object(search, 'clean_print', return_value=dict(status='NOT_CACHED')) as clean,
              patch.object(search, 'read_print', return_value=dict(status='CLEANED', text=OTHER))):
            enriched, result = search.enrich(dict(parts=[dict(kind='image', image_path=str(path), text='illegible')]), self.settings, None)
        clean.assert_called_once_with(path, self.settings, cached_only=True)
        self.assertTrue(enriched['references'])
        row = result['images'][0]
        self.assertEqual((row['status'], row['matched_on'], row['provider_error']), ('MATCHED', '本机文字补查', 'partial response'))
        self.assertNotIn('error', row)

    def test_key_without_excerpt_is_a_confirmed_photo(self):
        from hashlib import sha256
        path = Path(self.dir.name) / 'page.jpg'
        path.write_bytes(b'key without excerpt')
        paper_bank.remember(self.settings, ZYB, raw_key='41.B', photo_sha=sha256(path.read_bytes()).hexdigest())
        self.settings.zyb_enabled = True
        self.settings.paper_bank_mode = 'supplement'
        provider = dict(status='SEARCHED', images=[dict(question_candidates=[dict(hint_id='other', text='unrelated')])])
        with patch.object(search, 'health', return_value=dict(ok=True)), patch.object(search, 'search_originals', return_value=provider), \
                patch.object(search, 'printed_excerpt', return_value=''), patch.object(search, 'clean_print', return_value=dict(status='DISABLED')), \
                patch('helpdesk.autopilot.align.align', return_value=dict(anchors={'41': dict(number=24, labels={'B': 'D'})},
                                                                        note='', text='', reordered=False)):
            payload, result = search.enrich(dict(parts=[dict(kind='image', text='24 Why', image_path=str(path))]), self.settings, None)
        self.assertEqual(payload['references'], [])
        self.assertEqual(payload['answer_keys'][0]['student_key'], {24: 'D'})
        self.assertEqual(result['status'], 'MATCHED')
        self.assertNotIn('没有可确认', result['note'])
        self.assertEqual(len(provider['images'][0]['question_candidates']), 1)
        self.assertIn('搜到 1 个候选', result['note'])

    def test_adjacent_printed_spans_have_no_omission(self):
        parts = ['The museum volunteers collected letters from sailors.', 'Curators restored maps and models from shipwrecks.']
        self.assertEqual(search.printed_excerpt(dict(text=' '.join(parts)), parts), ' '.join(parts).rstrip('.'))

    def test_verified_abbreviated_or_chinese_title(self):
        key = dict(supplemental=True, verified_title='Body Gestures and Learning', paper_kind='阅读理解', mixed_page=True)
        self.assertTrue(search.for_task(key, dict(type='阅读理解', images=[1], material='Body Gestures（B篇）')))
        for name in ('Body', '第二篇 阅读', 'Understanding Body Language'):
            self.assertFalse(search.for_task(key, dict(type='阅读理解', images=[1], material=name)))
        self.assertTrue(search.for_task(dict(key, mixed_page=False), dict(type='阅读理解', images=[1], material='肢体动作与学习')))

    def test_only_a_distinct_printed_article_needs_another_local_read(self):
        self.settings.zyb_enabled = True
        self.settings.print_reader = 'assisted'
        self.settings.paper_bank_mode = 'off'
        photo = Path(self.dir.name) / 'page.jpg'
        photo.write_bytes(b'page-two')
        extra = 'Carbon removal techniques allow forests and oceans to draw greenhouse gases out of the atmosphere. '
        papers = [ZYB, dict(hint_id='carbon', text=extra * 4, passage=extra * 4)]
        provider = dict(status='SEARCHED', images=[dict(question_candidates=papers)])
        for raw, cached in ((OTHER, True), (OTHER + ' ' + extra[:60], False)):
            with patch.object(search, 'health', return_value=dict(ok=True)), patch.object(search, 'search_originals', return_value=provider), \
                    patch.object(search, 'read_print', return_value=dict(status='CLEANED', text=extra * 4)) as local:
                search.enrich(dict(parts=[dict(kind='image', text=raw, image_path=str(photo))]), self.settings, None)
            self.assertEqual(local.call_args.kwargs.get('cached_only', False), cached)

    def test_late_overlap_in_two_editions_is_one_article(self):
        from hashlib import sha256
        self.settings.zyb_enabled = True
        self.settings.print_reader = 'assisted'
        self.settings.paper_bank_mode = 'supplement'
        photo = Path(self.dir.name) / 'two-editions.jpg'
        photo.write_bytes(b'two editions')
        intro = ('Visitors brought their families to the gallery for a private viewing. ' * 22)
        other_intro = ('The collections have been catalogued since the museum first opened. ' * 22)
        original = dict(ZYB, passage=intro + OTHER, text=intro + ZYB['text'])
        edition = dict(ZYB, text_sha256='second', passage=other_intro + OTHER, text=other_intro + ZYB['text'])
        paper_bank.remember(self.settings, edition, photo_sha=sha256(photo.read_bytes()).hexdigest())
        raw = intro[:240] + ' ' + OTHER[100:178]
        with (patch.object(search, 'health', return_value={'ok': True}),
              patch.object(search, 'search_originals', return_value=dict(status='SEARCHED', images=[dict(question_candidates=[original])])),
              patch.object(search, 'read_print', return_value={'status': 'NOT_CACHED'}) as local):
            payload, result = search.enrich(dict(parts=[dict(kind='image', image_path=str(photo), text=raw)]), self.settings, None)
        local.assert_called_once_with(photo, self.settings, cached_only=True)
        self.assertEqual(len(payload['references']), 2)
        self.assertFalse(any(r.get('mixed_page') for r in payload['references']))
        self.assertEqual(result['status'], 'MATCHED')
        self.assertTrue(search._second_passage(edition, [], [OTHER[100:178]]))

    def test_only_a_complete_verified_photo_can_skip_uncached_cleaning(self):
        self.settings.zyb_enabled = True
        self.settings.paper_bank_mode = 'supplement'
        path = Path(self.dir.name) / 'page.jpg'
        path.write_bytes(b'bank fallback')
        candidate = dict(ZYB, hint_id='bank:1', bank_source='verified_papers.json')
        clean_text = 'Clean print on this page supplies the missing second text layer.'
        for verified, has_excerpt in ((True, True), (True, False), (False, True), (False, False)):
            match = dict(candidate_id='bank:1', reason='photo', exact_photo=True, verified_print=verified)
            bank = dict(matches=[match], candidates=[candidate], keys={'bank:1': '41.B'}, analyses={})
            aligned = dict(text=candidate['text'] if has_excerpt else '', note='', reordered=False,
                           anchors={'41': dict(number=24, labels={'B': 'D'})})
            def clean(path, settings, *, cached_only=False):
                return dict(status='NOT_CACHED') if cached_only else dict(status='CLEANED', text=clean_text)
            with (patch.object(search, '_bank', return_value=bank), patch.object(search, 'health', return_value={'ok': True}),
                  patch.object(search, 'search_originals', return_value=dict(status='NO_MATCH', images=[])),
                  patch('helpdesk.autopilot.align.align', return_value=aligned), patch.object(search, 'clean_print', side_effect=clean) as reader):
                enriched, result = search.enrich(dict(parts=[dict(kind='image', image_path=str(path), text='24.')]), self.settings, None)
            self.assertEqual(result['status'], 'MATCHED')
            self.assertEqual(enriched['answer_keys'][0]['student_key'], {24: 'D'})
            if verified and has_excerpt:
                reader.assert_called_once_with(path, self.settings, cached_only=True)
            else:
                self.assertEqual(reader.call_count, 2 if verified else 1)
                reader.assert_called_with(path, self.settings)
                self.assertEqual(enriched['cleaned_images'][0]['text'], clean_text)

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

    def test_single_provider_original_on_a_shared_photo_follows_its_printed_question(self):
        tasks = [dict(type='阅读理解', material=m, images=[1]) for m in ('Nostalgia for 2016（D篇）', "Red squirrels' downhill movement（C篇）")]
        ref = dict(image=1, candidate_id='zyb:page', text='What do people miss about social media? Nostalgia for 2016: A False Memory.')
        key = dict(image=1, candidate_id='zyb:page', key='1.C；2.D', student_key={33: 'D'})
        match = dict(candidate_id='zyb:page')
        payload = dict(references=[ref], answer_keys=[key], search_result=dict(images=[dict(image=1, matches=[match])]))
        search.bind_task_evidence(payload, tasks)
        for evidence in (ref, key, match):
            self.assertTrue(search.for_task(evidence, tasks[0]))
            self.assertFalse(search.for_task(evidence, tasks[1]))

    def test_quoted_phrase_still_scopes_an_edition_with_a_damaged_question_stem(self):
        tasks = [dict(type='阅读理解', images=[12], material=m) for m in
                 ('What effect does "Lines Written in Early Spring" have on readers?',
                  'What do the underlined words “a band-aid solution" in the last paragraph mean?')]
        ref = dict(image=12, text='My calendar is just a band-aid solution to the constant stress. '
                   'What do the underlined words "a band-aid solution" in paragraph mean?')
        search.bind_task_evidence(dict(references=[ref]), tasks)
        self.assertFalse(search.for_task(ref, tasks[0]))
        self.assertTrue(search.for_task(ref, tasks[1]))

    def test_review_consumers_ignore_supplements_from_other_tasks(self):
        from helpdesk.autopilot import excerpt_claims, gap_context, reading_claims, segments, writing_units
        paper = dict(image=1, text='Many scientists are unsure whether their methods are reliable. '
                     'Mark Bowden is an expert on body language. 请你写一封邀请信。',
                     supplemental=True, mixed_page=True, verified_title='Carbon removal', paper_kind='阅读理解')
        task = dict(type='阅读理解', images=[1], material='Museum volunteers')
        payload = dict(references=[paper], image_catalog=[dict(image_number=1, text='A. swim')])
        with patch.object(reading_claims, '_paragraph_notes', return_value=[]) as notes:
            reading_claims.claim_notes(payload, task, '第一段介绍了展品。')
            self.assertEqual(notes.call_args.args[2], [])
        self.assertEqual(excerpt_claims._expert_evidence(payload, task, []), {})
        self.assertTrue(segments.cloze_thumbnail_gap(payload, dict(task, type='完形填空')))
        self.assertIsNone(writing_units.prompt_task(payload, dict(task, type='应用文')))
        with patch.object(gap_context, '_bank', return_value=None) as bank:
            gap_context.gap_items(payload, dict(task, type='七选五'), ['36'])
            self.assertNotIn(paper['text'], [call.args[0] for call in bank.call_args_list])
        row = dict(matches=[dict(paper, candidate_id='bank:1')], bank_candidates=[dict(hint_id='bank:1', text=paper['text'])])
        self.assertEqual(list(search.candidates_for(row, task)), [])
        self.assertEqual(len(list(search.candidates_for(row, dict(task, material='Carbon removal')))), 1)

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

    def test_failed_read_expires_and_is_scoped_to_photo_model_and_prompt(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'page.jpg'
            path.write_bytes(b'first')
            settings = Settings(data_dir=Path(folder))
            with patch.object(print_text, '_ask', side_effect=TimeoutError('model timeout')) as ask, \
                    patch.object(print_text.time, 'time', return_value=1000) as clock:
                self.assertEqual(print_text.read_print(path, settings)['status'], 'FAILED')
                clock.return_value = 2799
                self.assertTrue(print_text.read_print(path, settings)['reused'])
                clock.return_value = 2800
                self.assertFalse(print_text.read_print(path, settings)['reused'])
                settings.local_model += '-test'
                self.assertFalse(print_text.read_print(path, settings)['reused'])
                with patch.object(print_text, 'VERSION', 'next-prompt'):
                    self.assertFalse(print_text.read_print(path, settings)['reused'])
                path.write_bytes(b'other')
                self.assertEqual(print_text.read_print(path, settings, cached_only=True)['status'], 'NOT_CACHED')
                self.assertFalse(print_text.read_print(path, settings)['reused'])
                self.assertEqual(ask.call_count, 5)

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
