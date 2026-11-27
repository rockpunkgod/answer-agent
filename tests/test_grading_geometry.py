"""Replay historical grading decisions on their original photos without calling a model."""
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from helpdesk.autopilot import grading
from helpdesk.autopilot.config import load


class GradingGeometryReplay(unittest.TestCase):
    def test_bottom_clipped_correction_uses_original_components_and_printed_owner(self):
        from helpdesk.autopilot import bottom_ink
        relative = Path('文档/WXWork/1688856608857651/Cache/Image/2026-10/a52a43f8-dc42-4836-b035-8a08b0958298.jpg')
        image_path = Path.home() / 'OneDrive' / relative
        if not image_path.is_file():
            self.skipTest('Archived advertising question is unavailable')
        image = grading._upright(image_path)
        mask, colour = grading.mark_ink(image)
        self.assertEqual(grading.red_marks(mask), [])
        pair = bottom_ink.find(image, mask, colour)
        self.assertEqual((pair['number'],pair['student'],pair['letter']), ('31','C','A'))
        self.assertEqual(pair['boxes'][-1][3], image.height)
        self.assertTrue(grading.has_marks(image_path))
        # With the crossing stroke removed, the clipped glyph alone cannot certify a correction.
        x,y,r,b = pair['boxes'][0]
        mask[y:b,x:r] = False
        self.assertIsNone(bottom_ink.find(image,mask,colour))

    def test_detached_letter_belongs_to_the_printed_options_on_the_archived_village_paper(self):
        from helpdesk.autopilot import margin_choices
        from helpdesk.autopilot.vision import ocr
        relative = Path('data/private/group-test-27s-light2-20260930/question-bottom.jpg')
        path = next((p / relative for p in Path(__file__).resolve().parents if (p / relative).is_file()), None)
        if path is None:
            self.skipTest('Archived source photo is unavailable')
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(),
                         '1c3f00b70d19b18151002e0e6d7d59669cc84df52cac61c405b7cabaf91fdf5e')
        image = grading._upright(path)
        mask, _ = grading.mark_ink(image)
        boxes = grading.red_marks(mask)
        readings = ocr(image, upright=True)
        stem, = [rect for rect, text, _ in readings if 'What is the aim' in text]
        self.assertEqual(margin_choices._margin_pair(image, mask, boxes, stem, image.height, readings,
                                                     {'student': 'C'}), ([2, 3], 'A'))
        self.assertIsNone(margin_choices._margin_pair(image, mask, boxes, stem, image.height, readings,
                                                      {'student': 'B'}))

    def test_two_faint_letters_and_separate_strike_on_116(self):
        from helpdesk.autopilot import margin_ink as ink
        image = grading._upright(self.photo(1712))
        mask, colour = grading.mark_ink(image)
        boxes = grading.red_marks(mask)
        self.assertEqual(colour, '红')
        regions = ink._margin_regions(image, mask, boxes, {2,3,4}, [32,33,34,35])
        self.assertEqual([(v[0],v[1]) for v in regions], [(32,2),(34,4)])
        self.assertTrue(ink._single_bowl(mask, regions[0][2]))
        self.assertIsNotNone(ink._open_arc(mask, regions[1][2]))
        self.assertIn(3, regions[1][3])

    def test_circled_number_cannot_substantiate_a_black_tick_on_115(self):
        from helpdesk.autopilot import margin_ink as ink
        path = self.photo(1708)
        claim = '第25题选项A处有红色勾号'
        row = dict(number='25', student='C', mark='对', correction='', ids=[])
        record = dict(red_marks=0, materials=[dict(type='其他',items=[row])], looks=[{}, {}, {}, {'note':claim}],
                      note=claim)
        ink.review(record,path,'local',self.settings,allow_model=False)
        self.assertEqual((row['student'],row['mark']), ('C','看不清'))
        self.assertNotIn(claim,record['note'])
        self.assertEqual(record['looks'][-1]['note'],claim)

    @classmethod
    def setUpClass(cls):
        cls.settings = load()
        if not cls.settings.db_path.is_file():
            raise unittest.SkipTest('Recorded photos are unavailable')
        cls.db = sqlite3.connect(cls.settings.db_path.as_uri()+'?mode=ro', uri=True)
        cls.addClassCleanup(cls.db.close)

    def photo(self, mid):
        row = self.db.execute('SELECT image_path FROM messages WHERE id=?', (mid,)).fetchone()
        if not row or not row[0] or not Path(row[0]).is_file():
            self.skipTest('Recorded photo is unavailable')
        return Path(row[0])

    def test_three_printed_63s_on_the_same_photo(self):
        path = self.photo(94)
        photo_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        if photo_hash != 'b72056362cba1a85d11354ea05e73db325622da431300eaf4768d731421c836d':
            self.skipTest('Expected the original multi-passage grammar sheet')
        key = hashlib.sha256(f'grade-v14-blank-map:u2-flash:{photo_hash}'.encode()).hexdigest()
        cache = self.settings.data_dir / 'u2-grade' / (key + '.json')
        if not cache.is_file():
            self.skipTest('Archived independent image reading unavailable')
        source = json.loads(cache.read_text(encoding='utf8'))
        page = dict(id=94, image_number=3, image_path=str(path))
        payload = dict(image_catalog=[page], grading=dict(images=[dict(source, image=3, message_id=94)]))
        cases = (('秦腔 Qinqiang Opera', 'injected', ['62', '63']),
                 ('毛笔 The ink brush', 'self-cultivation', ['57', '63', '64']),
                 ('中式糕点 Chinese pastries', 'Squares symbolize', ['56', '57', '59', '64']))
        for title, fragment, wrong in cases:
            task = dict(type='语法填空', material=title, targets='63', images=[3])
            grade = grading.task_grading(payload, task)
            article, = grade['images'][0]['materials']
            row, = [i for i in article['items'] if i['number'] == '63']
            self.assertIn(fragment, row['before'])
            self.assertEqual(article['verified_wrong'], wrong)
        ambiguous = grading.task_grading(payload, dict(task, material=''))
        self.assertEqual(ambiguous['images'][0]['materials'], [])

    def test_sparse_red_corrections_on_202(self):
        from PIL import Image
        path = self.photo(3286)
        if hashlib.sha256(path.read_bytes()).hexdigest() != '99de26971c8ada7003d91d14b0702725211d04488a70660d241bb862cf8a1173':
            self.skipTest('Expected the original D passage on the Mars rover')
        with Image.open(path) as image:
            mask, colour = grading.mark_ink(image.convert('RGB'))
        self.assertEqual(colour, '红')
        boxes = grading.red_marks(mask)
        for x, y in [(405, 946), (1108, 143)]:  # hand-marked ends of printed questions 32 and 34
            self.assertTrue(any(left <= x < right and top <= y < bottom for left, top, right, bottom in boxes))
        self.assertTrue(grading.has_marks(path))
        stored = self.db.execute('SELECT grading FROM questions WHERE id=202').fetchone()
        prior = next(p for p in json.loads(stored[0])['images'] if p['message_id'] == 3286)
        from helpdesk.autopilot.checked_papers import requested_reading_scope, reviewed_ink, reviewed_ink_notes
        reviewed = reviewed_ink(prior, {'image_path': path})
        items = {i['number']: i for m in reviewed['materials'] if m['type'] == '阅读理解' for i in m['items']}
        self.assertTrue(items['32']['correction_unclear'])
        self.assertEqual((items['33']['mark'], items['33']['correction'], items['33']['ids']), ('看不清', '', []))
        self.assertEqual((items['34']['student'], items['34']['correction']), ('?', 'B'))
        parts = [dict(kind=k, text=t, image_path=p) for k, t, p in self.db.execute(
            'SELECT kind, text, image_path FROM messages WHERE question_id=202 ORDER BY id')]
        self.assertEqual(requested_reading_scope({'parts': parts})['passage_numbers'], [32, 33, 34, 35])
        page = dict(image_number=1, image_path=path)
        for notes in (reviewed_ink_notes([page], '阅读理解', {32}), reviewed_ink_notes([page], '阅读理解', set(), whole_material='D篇')):
            self.assertIn('第32题已确认的本卷答案为 B. They have a common mineral makeup.', notes)
            self.assertIn('红笔订正未能辨清', notes)
        if prior.get('red_marks') == 0:
            self.assertFalse(grading._can_reuse_grade(prior, path, prior['source_key']))
            with TemporaryDirectory() as folder:
                cache = Path(folder) / (prior['source_key'] + '.json')
                cache.write_text(json.dumps(prior), encoding='utf8')
                self.assertIsNone(grading._grade_cached_picture(path, self.settings, cache, cached_only=True))

    def replay(self, mid, marks, materials, checked=False):
        path = self.photo(mid)
        saved = dict(status='GRADED', red_marks=marks, mark_geometry_checked=checked, materials=[
            dict(type=kind, material=name, items=[dict(number=str(n),student=s,mark=m,correction=c,ids=ids)
                                                  for n,s,m,c,ids in rows]) for kind,name,rows in materials])
        with TemporaryDirectory() as folder:
            cache = Path(folder)/'prior.json'
            cache.write_text(json.dumps(saved,ensure_ascii=False),encoding='utf8')
            with patch.object(grading,'chat',side_effect=AssertionError('Network call during a cache migration')):
                result = grading._grade_cached_picture(path,self.settings,cache)
                again = grading._grade_cached_picture(path,self.settings,cache)
            self.assertEqual(result,again)
        return {int(x['number']): x for m in result['materials'] for x in m['items']}, result.get('mark_warnings', [])

    def test_background_colour_is_not_a_cross(self):
        items,warnings = self.replay(1886,1,[('阅读理解','Scientists are advancing brain-computer interface',
                                              [(32,'A','错','',[1]), (33,'C','未批改','',[])])])
        self.assertEqual((items[32]['mark'],items[32]['student']),('看不清','?'))
        self.assertEqual(items[33]['mark'],'未批改')
        self.assertTrue(warnings)

    def test_raw_red_letter_moves_to_its_printed_stem_on_202(self):
        items, _ = self.replay(3286, 4, [('阅读理解', 'D', [
            (33, 'C', '错', 'B', [1]), (34, 'B', '未批改', '', []), (35, 'B', '未批改', '', [])])], checked=2)
        self.assertEqual((items[33]['correction'], items[33]['ids']), ('', []))
        self.assertEqual((items[34]['student'], items[34]['correction'], items[34]['ids']), ('?', 'B', [1]))

    def test_annotations_do_not_supply_a_wrong_number(self):
        items, _ = self.replay(2549, 10, [('阅读理解', 'people-pleasers', [
            (32, '', '未作答', '', [5]), (33, '', '错', '', [6]), (34, 'B', '未批改', '', [7])])], checked=2)
        self.assertEqual((items[33]['mark'], items[33]['ids']), ('看不清', []))
        items, _ = self.replay(2605, 5, [('阅读理解', 'Digital switching', [
            (3, 'D', '未批改', '', []), (4, 'A', '错', '+2', [4, 5])])], checked=2)
        self.assertEqual((items[4]['mark'], items[4]['correction'], items[4]['student']), ('看不清', '', 'A'))

    def test_reviewed_red_letters_follow_only_the_selected_task_on_164(self):
        from helpdesk.autopilot.checked_papers import reviewed_ink, reviewed_ink_notes
        photo = dict(image_path=str(self.photo(2605)), image_number=6)
        record = dict(status='GRADED', materials=[dict(type='阅读理解', items=[
            dict(number='4', student='D', mark='错', correction='+2', correction_unclear=True, original_uncertain=True)])])
        page = reviewed_ink(record, photo)
        row = page['materials'][0]['items'][0]
        self.assertEqual((row['student'], row['correction'], row['ids']), ('A', 'C', []))
        self.assertNotIn('correction_unclear', row)
        self.assertNotIn('original_uncertain', row)
        notes = reviewed_ink_notes([photo], '阅读理解', {'1','4'})
        self.assertIn('第4题：黑笔原选 A，批改 错，红笔订正 C', notes)
        self.assertNotIn('第2题', notes)

    def test_one_printed_reading_passage_has_one_wrong_number_hint_on_80(self):
        from helpdesk.autopilot.checked_papers import reviewed_ink
        page = dict(id=1275, image_number=1, image_path=str(self.photo(1275)))
        record = dict(image=1, message_id=1275, status='GRADED', materials=[dict(type='其他', items=[
            dict(number='3', student='D', mark='错', correction='B'), dict(number='52', mark='错')])])
        reviewed = reviewed_ink(record, page)
        hints = grading.wrong_numbers(dict(images=[reviewed]), [page], targets={'3'})
        self.assertEqual(len(hints.splitlines()), 1)
        self.assertTrue(hints.endswith('：3'))

    def test_crossed_original_and_separate_red_correction_on_186(self):
        items, _ = self.replay(3037, 9, [('阅读理解', 'Cacti', [
            (28,'A','错','D',[1,2,3]), (29,'B','对','',[4]), (30,'D','对','',[6]),
            (31,'?','对','',[7,8,9])])], checked=True)
        self.assertEqual([(i['student'],i['mark'],i['correction']) for i in items.values()],
                         [('A','错','D'),('B','对',''),('D','对',''),('B','错','D')])

    def test_margin_ticks_and_actual_cross_on_the_same_paper(self):
        items,warnings = self.replay(2009,9,[('阅读理解','B',[(24,'B','看不清','',[]),(25,'D','错','',[5]),
                                                          (26,'C','对','',[6]),(27,'A','错','B',[7,8,9])])])
        self.assertEqual([items[n]['mark'] for n in (24,25,26,27)],['对','对','对','错'])
        self.assertEqual(items[27]['correction'],'B')
        self.assertTrue(warnings)

    def test_tick_on_a_different_option_and_cross_at_the_number(self):
        items,warnings = self.replay(2011,8,[('其他','续页',[(33,'A','对','',[1]),(34,'D','对','',[2,6]),
                                                       (35,'C','对','',[7])])])
        self.assertEqual([items[n]['mark'] for n in (33,34,35)],['对','对','错'])
        self.assertEqual((items[35]['student'],items[35]['correction']),('C','A'))
        self.assertTrue(warnings)

    def test_cloze_print_and_unclear_red_letter_remain_independent_on_187(self):
        from helpdesk.autopilot.checked_papers import restore_grading
        from helpdesk.autopilot.cloze_context import cloze_items
        from helpdesk.autopilot.pipeline import PipelineMixin
        page = dict(id=3046, image_number=2, image_path=str(self.photo(3046)))
        task = dict(type='完形填空', material='School Innovation Fair', targets='51-55', images=[2])
        material = dict(type='完形填空', items=[dict(number='55', student='D', mark='错', correction='B')])
        grade = dict(images=[dict(status='GRADED', message_id=3046, image=2, materials=[material])])
        payload = dict(image_catalog=[page], grading=restore_grading(grade, [page]))
        item = payload['grading']['images'][0]['materials'][0]['items'][0]
        self.assertEqual((item['student'],item['mark'],item['correction']), ('A','看不清',''))
        self.assertEqual(PipelineMixin._corrections(payload, task), {})
        items = cloze_items(payload, task, {'51','52','53','54','55'})
        self.assertEqual(len(items), 5)
        self.assertEqual(items['55']['options'], dict(A='revealing', B='assessing', C='explaining', D='continuing'))
        self.assertIn('but ____ the value', items['55']['stem'])
        from helpdesk.autopilot.search import _reviewed_task_pages
        self.assertEqual(_reviewed_task_pages(payload, [task], semantic_print=True), {2})
        self.assertFalse(_reviewed_task_pages(payload, [dict(task, targets='50-55')], semantic_print=True))
        self.assertFalse(_reviewed_task_pages(payload, [task], semantic_print=False))

    def test_blue_correction_and_option_table(self):
        items,warnings = self.replay(1605,1,[('阅读理解','',[(69,'B','错','D',[1]),(70,'D','未批改','',[])])])
        self.assertEqual((items[69]['mark'],items[69]['correction']),('错','D'))
        self.assertEqual(items[70]['mark'],'未批改')
        self.assertFalse(warnings)
        path = self.photo(1716)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        key = hashlib.sha256(f'grade-v27-printed-blank-crops:{self.settings.u2_model}:{digest}'.encode()).hexdigest()
        cache = self.settings.data_dir/'u2-grade'/(key+'.json')
        if cache.is_file():
            record = json.loads(cache.read_text(encoding='utf8'))
            wrong = {int(i['number']):i['correction'] for m in record['materials'] for i in m['items'] if i['mark']=='错'}
            self.assertEqual(wrong,{1:'D',2:'B',7:'D',10:'B'})
