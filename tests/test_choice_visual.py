from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from PIL import Image
from helpdesk.autopilot import choice_visual as visual


class PrintedChoiceNotes(unittest.TestCase):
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
