from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
from PIL import Image
from helpdesk.autopilot import choice_visual as visual


class PrintedChoiceNotes(unittest.TestCase):
    def test_route_with_no_picture_keyword_uses_the_visible_grid(self):
        photo = dict(
            id=1,
            image_number=1,
            image_path='source',
            text='38. Which of the following shows the correct route?\n(A) (B)\nEast West\n(C) (D)\nNorth South',
        )
        with patch.object(visual, '_figures', return_value=dict.fromkeys('ABCD', '箭头')) as read:
            result = visual.notes(
                dict(image_catalog=[photo]), dict(type='阅读理解', targets='38', images=[1]), None, Mock()
            )
            self.assertIn('图1第38题', result)
            read.assert_called_once_with(
                photo, 38, None, route='Which of the following shows the correct route?'
            )

    def test_verified_reader_gets_the_requested_original_once_for_two_questions(self):
        photo = dict(image_number=2, image_path='page', text=(
            '43. Which picture matches?\n(A) (B)\n(C) (D)\n'
            '46. Which city is shown on the map? (A) X (B) Y (C) Z (D) W'))
        task = dict(type='阅读理解', targets='43,46', images=[2])
        pages = {}
        with patch.object(visual, '_figures') as read:
            self.assertEqual(visual.notes(dict(image_catalog=[photo]), task, None, Mock(), original_pages=pages), '')
            read.assert_not_called()
        self.assertEqual(pages, {2: [43, 46]})
        with patch.object(visual, '_load', return_value=Image.new('RGB', (100, 120))), \
                patch.object(visual, 'upright', side_effect=lambda im: im), \
                patch.object(visual, 'ocr', return_value=[]), \
                patch.object(visual, '_quadrants', side_effect=[[Image.new('RGB', (8, 8)) for _ in 'ABCD'], []]):
            content = visual.page_content(dict(image_catalog=[photo]), pages, '原文')
        self.assertIn('43、46', content[1]['text'])
        self.assertEqual(content[0]['text'], '原文')
        self.assertEqual([part['text'] for part in content[3::2]],
                         [f'原图2第43题，印刷选项 {letter} 的局部。' for letter in 'ABCD'])
        self.assertEqual(len([p for p in content if p['type'] == 'image_url']), 5)

    def test_capability_must_match_actual_answer_endpoint_and_model(self):
        from types import SimpleNamespace
        s = SimpleNamespace(writing_vision=True, answer_model='test', deepseek_base_url='https://api.deepseek.com')
        valid = dict(available=True, model=s.answer_model, base_url=s.deepseek_base_url)
        self.assertTrue(visual.original_pages_available(s, valid))
        for probe in (None, dict(valid, available=False), dict(valid, model='other'), dict(valid, base_url='elsewhere')):
            self.assertFalse(visual.original_pages_available(s, probe))

    def test_image_rejection_rebuilds_text_request_and_keeps_all_questions(self):
        from helpdesk.autopilot.brain import DeepSeek, ModelError
        brain = DeepSeek(Mock(answer_model='test'))
        task = dict(type='阅读理解', targets='3,4', _choice_pages={1: [3]})
        with patch.object(brain, 'conversation', side_effect=[[dict(content='原题')], [dict(content='两题及图注')]]), \
                patch.object(visual, 'page_content', return_value=[dict(type='image_url')]), \
                patch.object(visual, 'notes', return_value='图注'), \
                patch.object(brain, '_chat', side_effect=[ModelError('HTTP_400'), '正文']) as chat:
            self.assertEqual(brain.answer({}, '阅读理解', '3,4', task), '正文')
        self.assertEqual(chat.call_count, 2)
        self.assertEqual(chat.call_args.args[1][-1]['content'], '两题及图注')
        self.assertEqual(task['_choice_visual'], '图注')
        self.assertTrue(task['_choice_image_fallback'])

    def test_cycle_depends_on_an_ink_connection_away_from_start(self):
        gray = np.full((100, 100), 255, np.uint8)
        corners = np.array([(50, 15), (80, 30), (80, 75), (20, 75), (20, 30)])
        cv2.polylines(gray, [corners], True, 0, 2)
        stations = [('West Stop', (20, 53)), ('Other Stop', (10, 10))]
        result = visual._route_trace(gray, (50, 15), stations, 8)
        self.assertEqual(result, ('闭合', '', (('West Stop', True), ('Other Stop', False))))
        gray[60:65, 15:25] = 255
        self.assertIsNone(visual._route_trace(gray, (50, 15), stations, 8))

    def test_foreign_range_must_explain_the_whole_adjacent_page(self):
        def page(i, start):
            text = f'第{start}至{start+1}題為題組\n' + '\n'.join(
                f'{n}. Test? (A) first (B) second' for n in (start, start + 1))
            return dict(image_number=i, text=text)
        selected, other = page(1, 5), page(2, 7)
        task = dict(type='阅读理解', targets='5-6', images=[1, 2])
        visual.scope_reading_pages([selected, other], task)
        self.assertEqual(task['images'], [1])
        task['images'] = [1, 2]
        visual.scope_reading_pages([selected, dict(other, text='The previous passage concludes here.\n' + other['text'])], task)
        self.assertEqual(task['images'], [1, 2])

    def test_a_single_caption_preserves_objects_without_assigning_anatomical_sides(self):
        self.assertEqual(visual._visible_hands('左上角有字；左手持盾，右手握杆。'),
                         '左上角有字；一只手持盾，另一只手握杆。')

    def test_counts_on_dense_drawings_are_qualified(self):
        text = '上层挂着五个钟，中层十四个钟；一只手持杆'
        self.assertEqual(visual._figure_caption(text, 'Which instrument?'), '上层挂着多个钟，中层多个钟；一只手持杆')
        self.assertIn('据单次读图约十四个钟', visual._figure_caption(text, 'How many bells?'))

    def test_a_spurious_letter_needs_a_separate_rule_erasure(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'page.png'
            path.touch()
            photo = dict(image_path=str(path), image_number=3, text='7. Have n today.\n(A) lunch (B) set')
            for cleared, expected in [('Have today.', True), ('Have n today.', False)]:
                with patch.object(visual, '_marked_stems', side_effect=[{7: 'Have GAP today.'}, {7: cleared}]):
                    self.assertEqual(bool(visual._blank_rows(photo, {7})), expected)

    def test_only_the_missing_blank_may_change(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'page.png'
            path.touch()
            photo = dict(
                image_path=str(path),
                image_number=3,
                text='1. They ate the food.\n(A) one (B) two (C) three (D) four',
            )
            with patch.object(visual, '_marked_stems', return_value={1: 'They GAP ate the food.'}):
                self.assertIn('____', visual._blank_rows(photo, {1})[0])
            with patch.object(visual, '_marked_stems', return_value={1: 'They GAP made the food.'}):
                self.assertEqual(visual._blank_rows(photo, {1}), [])

    def test_printed_blank_inside_a_question(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'page.png'
            path.touch()
            photo = dict(
                image_path=str(path),
                image_number=1,
                text='3. When is the bus? It is late.\n(A) due (B) high (C) low (D) red',
            )
            with patch.object(visual, '_marked_stems', return_value={3: 'When is the bus GAP? It is late.'}):
                self.assertIn('____', visual._blank_rows(photo, {3})[0])

    def test_text_answers_about_a_map_do_not_trigger_a_visual_read(self):
        photo = dict(
            id=1,
            image_number=1,
            image_path='unused',
            text='1. Which map is described in the text?\n(A) England (B) France (C) Italy (D) Spain',
        )
        with patch.object(visual, '_figures') as read:
            self.assertEqual(
                visual.notes(
                    dict(image_catalog=[photo]), dict(type='阅读理解', targets='1', images=[1]), None, Mock()
                ),
                '',
            )
            read.assert_not_called()

    def test_labels_inside_the_image_do_not_replace_the_four_grid_labels(self):
        boxes = [
            ([1, 10, 85, 16], '3. Which picture shows the scene?', 1),
            ([5, 20, 10, 26], '(A)', 1),
            ([50, 20, 55, 26], '(B)', 1),
            ([5, 60, 10, 66], '(C)', 1),
            ([50, 60, 55, 66], '(D)', 1),
            ([20, 65, 25, 71], 'C.', 1),
            ([1, 100, 80, 106], '4. Next question?', 1),
        ]
        with patch.object(visual, 'ocr', return_value=boxes):
            self.assertEqual(len(visual._quadrants(Image.new('RGB', (100, 120)), 3)), 4)
        with patch.object(visual, 'ocr', return_value=boxes + [([8, 65, 13, 71], '(C)', 1)]):
            self.assertEqual(visual._quadrants(Image.new('RGB', (100, 120)), 3), [])
