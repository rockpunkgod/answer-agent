"""#170 had four photo observations but the third had an empty author.

The anonymized fingerprint below is from that stored third image. There is no
archived 21:54 screenshot, so the geometries exercise the identified merge bug,
not claim to reproduce the exact screen on that date.
"""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image

from helpdesk.autopilot import vision
from helpdesk.autopilot.reader import ReaderMixin
from helpdesk.autopilot.store import Store


PHOTO = '1000000000000000100100000000000000001100000001100000000000001010001010001001111000110000100010100001011010000110001101101000011000001100001001100001000100000110000000010011011000011000011000000010000110001010001000010111111000100000010000100000001001000000'


def photo(sender='', y=0, *, cut_name=False):
    return vision.Message('left', sender, 'image', box=(16,y,226,y+300),
                          thumb=Image.new('RGB', (210,300), 'white'), fingerprint=PHOTO, sender_cut=cut_name)


class SenderRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.reader = ReaderMixin()

    def test_overlapping_photo_keeps_clean_name_if_older_screen_lost_it(self):
        older, newer = photo(y=400), photo('学生甲', y=60)
        joined = self.reader._join([older], [newer], shift=340)
        self.assertEqual(len(joined), 1)
        self.assertEqual(joined[0].sender, '学生甲')
        self.assertTrue(joined[0].extra['sender_verified_overlap'])

    def test_overlapping_photo_updates_either_screen_not_different_author(self):
        older, newer = photo('学生甲', y=400), photo(y=60)
        self.reader._join([older], [newer], shift=340)
        self.assertEqual(newer.sender, '学生甲')
        older, newer = photo('学生乙', y=400), photo('学生甲', y=60)
        joined = self.reader._join([older], [newer], shift=340)
        self.assertEqual([m.sender for m in joined], ['学生乙','学生甲'])

    def test_identical_photo_alone_or_wrong_position_does_not_prove_author(self):
        for shift in (None, -1, 20):
            with self.subTest(shift=shift):
                older, newer = photo(y=400), photo('学生乙', y=60)
                self.reader._join([older], [newer], shift=shift)
                self.assertEqual(older.sender, '')

    def test_photo_that_loaded_at_new_quality_retains_author_from_exact_scroll_position(self):
        older, newer = photo(y=400), photo('学生甲', y=60)
        newer.fingerprint = ''.join('1' if bit == '0' else '0' for bit in PHOTO[:47]) + PHOTO[47:]
        # Two captures can have the same picture at different compression levels.
        with patch('helpdesk.autopilot.images.same_picture', return_value=True):
            self.assertEqual(len(self.reader._join([older], [newer], shift=340)), 1)
            self.assertEqual(older.sender, '学生甲')
            older.sender = ''
            self.assertEqual(len(self.reader._join([older], [newer], shift=20)), 2)
            self.assertEqual(older.sender, '')

    def test_distinct_overlap_landmark_can_identify_same_photo(self):
        older, newer = photo(y=400), photo('学生甲', y=60)
        def text():
            return vision.Message('left', '学生乙', 'text', text='另一个人的不同问题', fingerprint='另一个人的不同问题')
        self.reader._join([older,text()],[newer,text()])
        self.assertEqual(older.sender, '学生甲')

    def test_missing_sender_keeps_photo_and_evidence_not_staff_or_other_student(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.reader.store = Store(':memory:')
            self.reader.settings = SimpleNamespace(thumbs_dir=root, staff_names=['老师'], wecom_cache_root=root,
                                                   image_lookback_hours=72, local_intent_enabled=False)
            messages = [photo('学生甲'), photo(), photo('学生乙')]
            with patch.object(self.reader, 'our_bodies', return_value=[]), \
                    patch('helpdesk.autopilot.reader.read_picture', return_value=('printed', str(root/'a.jpg'))):
                self.reader.ingest('测试', messages, False)
            rows = self.reader.store.all('SELECT id,sender,role,image_path,question_id FROM messages ORDER BY id')
            self.assertEqual([r['role'] for r in rows], ['student','unattributed','student'])
            self.assertIsNone(rows[1]['question_id'])
            self.assertTrue(rows[1]['image_path'])
            self.assertTrue((root/f'{rows[1]["id"]}.png').is_file())
            self.assertTrue(self.reader.store.one("SELECT id FROM events WHERE level='WARN' AND text LIKE '%发送者未识别%'"))
            self.reader.store.db.close()

    def test_later_view_recovers_only_proven_existing_photo_and_active_question(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.reader.store = Store(':memory:')
            self.reader.settings = SimpleNamespace(thumbs_dir=root, staff_names=['老师'], wecom_cache_root=root,
                                                   image_lookback_hours=72, local_intent_enabled=False)
            def context_message(body, name='学生甲'):
                return vision.Message('left', name, 'text', text=body, fingerprint=vision.text_key(body))
            original = [context_message('老师请批改这两篇作文'), photo(), context_message('麻烦顺便打分')]
            with patch.object(self.reader, 'our_bodies', return_value=[]), \
                    patch('helpdesk.autopilot.reader.read_picture', return_value=('printed', str(root/'a.jpg'))):
                self.reader.ingest('测试', original, False)
            self.assertFalse(self.reader._recover_unattributed_images('测试', [original[0], photo('陌生作者'), original[2]]))
            self.assertFalse(self.reader._recover_unattributed_images('测试', [photo('学生甲'), original[2]]))
            current = photo('学生甲')
            self.assertEqual(self.reader._recover_unattributed_images('测试', [original[0],current,original[2]]), {id(current)})
            rows = self.reader.store.all('SELECT id, sender, role, question_id FROM messages ORDER BY id')
            self.assertEqual(len(rows), 3)
            self.assertEqual([r['role'] for r in rows], ['student','student','student'])
            self.assertEqual(len({r['question_id'] for r in rows}), 1)
            self.assertFalse(self.reader._recover_unattributed_images('测试', [original[0],current,original[2]]))
            self.reader.store.db.close()

    def test_recrop_reads_only_name_strip(self):
        canvas = Image.new('RGB', (300,200), 'white')
        with patch.object(vision, 'ocr', return_value=[([0,0,100,20], '学生甲@微信', .95)]) as read:
            self.assertEqual(vision._read_name_strip(canvas, 16, 20, 96, 32), '学生甲')
        args, kwargs = read.call_args
        self.assertEqual(args[0].size, (267,57))
        self.assertTrue(kwargs['upright'])
