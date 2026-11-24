import json
import sqlite3
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from helpdesk.autopilot import vision
from helpdesk.autopilot.common import NavigationError
from helpdesk.autopilot.config import load
from helpdesk.autopilot.delivery import DeliveryMixin, Withdrawn
from helpdesk.autopilot.store import Store


class ComposerTests(unittest.TestCase):
    layout = vision.Layout((0,100,712,720), (0,0,0,0), (0,0,0,0), (0,0,712,126), (255,255,255))
    active = vision.Composer((674,104), True, False)
    blank = vision.Composer((674,104), False, True)
    unknown = vision.Composer(None, False, False)

    def test_only_right_corner_button_pixels_are_read(self):
        image = Image.new('RGB', (712,126), 'white')
        pen = ImageDraw.Draw(image)
        pen.rectangle((650,96,695,110), fill=(201,203,204))
        label = ([50,15,107,37], '发送(S)', .99)
        def button_only(crop):
            self.assertEqual(crop.size, (116,48))
            return [label]
        with patch.object(vision, 'ocr', side_effect=button_only):
            self.assertEqual(vision.inspect_composer(image,self.layout), self.blank)
            pen.text((24,54), 'Existing draft', fill='black')
            self.assertFalse(vision.inspect_composer(image,self.layout).blank)
            pen.rectangle((650,96,695,110), fill=(109,113,118))
            self.assertEqual(vision.inspect_composer(image,self.layout), self.active)
        for wrong in [[([40,15,107,37], 'symbolism', .99)], [label, label], []]:
            with patch.object(vision, 'ocr', return_value=wrong):
                self.assertEqual(vision.inspect_composer(image,self.layout), self.unknown)

    def service(self):
        s = DeliveryMixin()
        s.window = Mock()
        frame = SimpleNamespace(image=None)
        s.open_group = Mock(return_value=(frame,self.layout))
        s.capture = Mock(return_value=(frame,self.layout))
        s._check_delivery_group = Mock()
        return s, frame

    def test_new_and_interrupted_drafts_click_only_once_without_reading_text(self):
        for posted, views in [(False,[self.blank,self.blank,self.active]), (True,[self.active])]:
            with self.subTest(posted=posted):
                s, frame = self.service()
                typed, submit = Mock(), Mock()
                with patch.object(vision,'inspect_composer',side_effect=views):
                    s.send_text('测试','老师发来的完整段落',submit,{},posted=posted,typed=typed)
                self.assertEqual(s.window.type_text.call_count, int(not posted))
                self.assertEqual(typed.call_count, int(not posted))
                submit.assert_called_once()
                self.assertEqual(s.window.click.call_args_list[-1].args, (frame,self.active.send))
                s.window.key.assert_not_called()
                s.window.scroll.assert_not_called()

    def test_unknown_human_draft_or_changed_focus_preserved(self):
        for views in [[self.active], [self.unknown], [self.blank,self.active], [self.blank,self.unknown]]:
            s,_ = self.service()
            submit = Mock()
            with patch.object(vision,'inspect_composer',side_effect=views), self.assertRaises(NavigationError):
                s.send_text('测试','第35题选C',submit,{})
            s.window.type_text.assert_not_called()
            s.window.key.assert_not_called()
            submit.assert_not_called()

    def test_wrong_group_or_withdrawn_question_never_clicks_send(self):
        s,_ = self.service()
        s._check_delivery_group.side_effect = NavigationError('group changed')
        with self.assertRaises(NavigationError):
            s.send_text('测试','待发段',Mock(),{},posted=True)
        s.window.click.assert_not_called()
        s,_ = self.service()
        with patch.object(vision,'inspect_composer',return_value=self.active), self.assertRaises(Withdrawn):
            s.send_text('测试','待发段',Mock(side_effect=Withdrawn('HUMAN')),{},posted=True)
        s.window.click.assert_not_called()
        s.window.key.assert_not_called()

    def test_archived_142_receipt_still_requires_the_target_bubble(self):
        path = load().db_path
        if not path.is_file():
            self.skipTest('Local archive unavailable')
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        row = db.execute('SELECT answer_messages FROM questions WHERE id=142').fetchone()
        receipt = db.execute("SELECT text FROM messages WHERE id=2179 AND side='right'").fetchone()
        if not row or not receipt:
            self.skipTest('Archived receipt unavailable')
        body = json.loads(row[0])[22]
        msg = SimpleNamespace(text=receipt[0],side='right',cut=False,kind='text')
        self.assertTrue(DeliveryMixin._receipt_match(msg, body))
        self.assertFalse(DeliveryMixin._receipt_match(msg, json.loads(row[0])[23]))

    def test_missing_prepared_draft_recovers_before_retyping(self):
        for prior in (True,False,None):
            with self.subTest(receipt=prior):
                s,_ = self.service()
                s.store = Store(':memory:')
                self.addCleanup(s.store.db.close)
                s.settings = SimpleNamespace(max_message_chars=1200, segment_interval_seconds=5)
                s.stop = Mock()
                s.stop.is_set.return_value = False
                s.paused = lambda: False
                parts = ['这是第一段', '这是第二段']
                s.store.run("INSERT INTO questions(id,group_name,student,status,sent_segments,answer,answer_messages,updated_at) "
                            "VALUES(1,'测试','学生','SENDING',0,?,?,12)", ('\n\n'.join(parts), json.dumps(parts)))
                before = dict(version=4,tail=[])
                s.store.put('delivery_pending:1', dict(index=0,kind='answer',text=parts[0],before=before,
                                                       phase='prepared',composer_posted=True,at=10))
                s._recover_delivery = Mock(side_effect=[prior,True])
                s._delivery_receipts = Mock(return_value=before)
                s._settle_unknown = Mock(side_effect=NavigationError('waiting for receipt'))
                with patch.object(vision,'inspect_composer',side_effect=[self.blank,self.blank,self.blank,self.active]):
                    if prior is None:
                        with self.assertRaises(NavigationError):
                            s.send_due('测试')
                    else:
                        s.send_due('测试')
                self.assertEqual(s.window.type_text.call_count, int(prior is False))
                self.assertEqual(s._settle_unknown.call_count, int(prior is None))
                self.assertEqual(s.store.one('SELECT sent_segments FROM questions WHERE id=1')['sent_segments'],
                                 int(prior is not None))


if __name__ == '__main__':
    unittest.main()

