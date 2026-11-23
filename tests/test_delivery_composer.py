import json
import sqlite3
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

from helpdesk.autopilot import vision
from helpdesk.autopilot.common import NavigationError
from helpdesk.autopilot.config import load
from helpdesk.autopilot.delivery import DeliveryMixin, _draft_span, draft_match


class ComposerTests(unittest.TestCase):
    layout = vision.Layout((0,100,712,720), (0,0,0,0), (0,0,0,0), (0,0,712,126), (255,255,255))
    button = ([646,93,703,115], '发送(S)', .99)

    def panel(self, rows, *, unreadable=False, enabled=False):
        image = Image.new('RGB', (712,126), 'white')
        draw = ImageDraw.Draw(image)
        draw.rectangle((650,96,695,110), fill=(24,110,210) if enabled else (201,203,204))
        if unreadable:
            draw.text((24,54), 'old', fill='black')
        with patch.object(vision, 'ocr', return_value=rows):
            return vision.inspect_composer(image,self.layout)

    def test_real_button_geometry_and_unreadable_or_foreign_ink(self):
        empty = self.panel([self.button])
        self.assertTrue(empty.blank)
        self.assertEqual(empty.send, (674,104))
        self.assertFalse(self.panel([self.button],unreadable=True).blank)
        self.assertFalse(self.panel([self.button],enabled=True).blank)
        candidate = ([425,90,603,112], 'symbolism，说明主体', .99)
        self.assertEqual(self.panel([self.button,candidate]).send, empty.send)
        self.assertEqual(self.panel([candidate,self.button]).text, candidate[1])
        self.assertIsNone(self.panel([candidate]).send)
        self.assertIsNone(self.panel([([425,90,470,112], '发送(S)', .99)]).send)
        self.assertIsNone(self.panel([self.button,self.button]).send)

    def test_real_142_draft_with_ocr_soft_wrap_and_close_but_distinct_answer(self):
        path = load().db_path
        if not Path(path).is_file():
            self.skipTest('Local archive unavailable')
        db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        row = db.execute('SELECT answer_messages FROM questions WHERE id=142').fetchone()
        receipt = db.execute('SELECT text FROM messages WHERE id=2179 AND side="right"').fetchone()
        if not row or not receipt:
            self.skipTest('Local #142 archive unavailable')
        body = json.loads(row[0])[22]
        self.assertEqual(len(body), 348)
        self.assertGreater(receipt[0].count('\n'), 1)
        self.assertEqual(draft_match(body, receipt[0])[0], 'full')
        self.assertEqual(draft_match(body, body[-75:], scrolled=True)[0], 'suffix')
        self.assertEqual(draft_match(body, body[-25:], scrolled=True)[0], 'suffix')
        for other in [body[:85], body[-8:], body.replace('C说','D说'), body.replace('C说','说'),
                      body.replace('自然诗','非自然诗'), '老师写的其他留言', body + body]:
            self.assertFalse(draft_match(body,other,scrolled=True)[0])
        self.assertFalse(draft_match('第40空选G','第40空选C')[0])
        self.assertFalse(draft_match('收到','收')[0])
        self.assertEqual(draft_match('收到','收到')[0],'full')

    def service(self):
        service = DeliveryMixin()
        service.window = Mock()
        frame = SimpleNamespace(image=None)
        service.open_group = Mock(return_value=(frame,self.layout))
        service.capture = Mock(return_value=(frame,self.layout))
        service._check_delivery_group = Mock()
        return service, frame

    def test_foreign_or_unreadable_draft_survives_first_attempt_and_retry(self):
        for existing, posted in [('人工新消息',False), ('人工新消息',True), ('收到',False), ('',False)]:
            service,_ = self.service()
            state = vision.Composer(existing,(674,104),[],False,True)
            submit = Mock()
            with patch.object(vision,'inspect_composer',return_value=state), self.assertRaises(NavigationError) as err:
                service.send_text('测试','收到',submit,{},posted=posted)
            self.assertNotIn('人工新消息', str(err.exception))
            service.window.click.assert_not_called()
            service.window.type_text.assert_not_called()
            service.window.key.assert_not_called()
            submit.assert_not_called()

    def test_fresh_input_checks_again_after_focus_and_never_clicks_foreign_text(self):
        service, frame = self.service()
        blank = self.panel([self.button])
        foreign = vision.Composer('老师自己的草稿',(674,104),[],False,True)
        submit = Mock()
        with patch.object(vision,'inspect_composer',side_effect=[blank,foreign]), self.assertRaises(NavigationError):
            service.send_text('测试','第35题选C',submit,{})
        service.window.type_text.assert_not_called()
        service.window.key.assert_not_called()
        service.window.click.assert_called_once_with(frame,vision.editor_point(self.layout))
        with patch.object(vision,'inspect_composer',side_effect=[blank,blank]), \
             patch.object(service,'_wait_composer',return_value=(frame,self.layout,foreign)), self.assertRaises(NavigationError):
            service.send_text('测试','第35题选C',submit,{})
        self.assertNotIn(unittest.mock.call(frame,blank.send),service.window.click.call_args_list)
        service.window.key.assert_not_called()
        submit.assert_not_called()

    def test_resume_checks_order_top_stop_and_restores_tail(self):
        # Small editor showing just one wrapped line at a time. Sample three
        # separated spans, as observed on the actual 364-character test draft.
        body = ''.join(chr(0x4e00+i) for i in range(321))
        def state(text):
            return vision.Composer(text,(674,104),[],False,True)
        tail, middle, start = [state(body[a:b]) for a,b in [(296,321),(118,180),(0,45)]]
        blank = self.panel([self.button])
        self.assertEqual(_draft_span(body,tail.text), (296,321))
        for upstream, ok in [([middle,start,start],True), ([middle,start,tail],False),
                             ([state('与本段无关'+middle.text[6:])],False),
                             ([middle,state('前面多了一句'+start.text)],False), ([middle,middle],False)]:
            service,frame = self.service()
            submit = Mock()
            with patch.object(vision,'inspect_composer',side_effect=[tail,*upstream,tail]), \
                 patch.object(service,'_wait_composer',return_value=(frame,self.layout,blank)):
                if ok:
                    service.send_text('测试',body,submit,{},posted=True)
                    submit.assert_called_once()
                    service.window.click.assert_called_once_with(frame,tail.send)
                else:
                    with self.assertRaises(NavigationError):
                        service.send_text('测试',body,submit,{},posted=True)
                    service.window.click.assert_not_called()
                    submit.assert_not_called()
            self.assertEqual(service.window.scroll.call_args_list[-1].args[-1], -len(upstream))
            service.window.type_text.assert_not_called()
            service.window.key.assert_not_called()

    def test_withdrawal_preserves_text_changed_since_last_capture(self):
        service,_ = self.service()
        foreign = vision.Composer('教师正在打字',(674,104),[],False,True)
        with patch.object(vision,'inspect_composer',return_value=foreign):
            service._clear_owned_composer('测试','原本准备发的内容')
        service.window.key.assert_not_called()
        service.window.click.assert_not_called()


if __name__ == '__main__':
    unittest.main()
