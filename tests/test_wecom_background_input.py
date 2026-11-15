"""Input queue and pixel identity contracts; not real-client acceptance."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import json
from datetime import date
from unittest.mock import Mock,patch

from helpdesk.wecom_background import DirectedWindow,identity_matches


class BackgroundInputTests(unittest.TestCase):
    def test_saved_cursor_date_is_only_a_navigation_hint_for_its_account_group_and_year(self):
        from PIL import Image
        from helpdesk.mcp_test_delivery import pixel_hash
        from helpdesk.storage import encode
        from helpdesk.wecom_native_history import saved_cursor_locator
        with TemporaryDirectory() as directory:
            root=Path(directory);private=root/'data/private/wecom-background';private.mkdir(parents=True)
            frame=private/'old.png';image=Image.new('RGB',(40,20),'white');image.save(frame)
            recipe=dict(account_binding_key='account',group_key='room',ui_timezone='Asia/Tokyo',
                account_box=[0,0,10,10],header_box=[10,0,20,10],
                account_hash=pixel_hash(image,[0,0,10,10]),header_hash=pixel_hash(image,[10,0,20,10]))
            position='wecom-page:'+sha256(encode(['account','room','teacher','2026-11-07T20:36:00+09:00']).encode()).hexdigest()
            record=dict(before=dict(path=str(frame),sha256=sha256(frame.read_bytes()).hexdigest()),
                prior_cursor_headers=[dict(position=position,native_header=dict(text='teacher 11/7 20:36:00'))])
            (private/'old.history-scroll.json').write_text(json.dumps(record),encoding='utf8')
            found=saved_cursor_locator(root,recipe,position,date(2026,11,14))
            self.assertEqual(found['sent_at'],'2026-11-07T20:36:00+09:00')
            self.assertTrue(found['used_only_for_navigation'])
            self.assertIsNone(saved_cursor_locator(root,dict(recipe,group_key='other-room'),position,date(2026,11,14)))
            self.assertIsNone(saved_cursor_locator(root,recipe,position,date(2027,11,14)))

    def control(self):
        control=DirectedWindow.__new__(DirectedWindow)
        control.user=Mock();control.target={'handle':42};control.check=Mock()
        return control

    def test_unicode_units_are_queued_without_shortcuts_or_synchronous_input(self):
        control=self.control()
        with patch('helpdesk.wecom_background.time.sleep'):
            control.type_text('中😀。')
        actual=[call.args for call in control.user.PostMessageW.call_args_list]
        self.assertEqual(actual,[(42,0x102,unit,1) for unit in (0x4e2d,0xd83d,0xde00,0x3002)])
        control.user.SendMessageTimeoutW.assert_not_called()
        for forbidden in ('SetForegroundWindow','SendInput','keybd_event','OpenClipboard'):
            getattr(control.user,forbidden).assert_not_called()

    def test_partial_queue_failure_stops_without_replaying_the_prefix(self):
        control=self.control();control.user.PostMessageW.side_effect=[True,False]
        with self.assertRaisesRegex(ValueError,'BACKGROUND_TEXT_MESSAGE_NOT_QUEUED'):
            control.type_text('三字题')
        self.assertEqual(control.user.PostMessageW.call_count,2)

    def test_header_repaint_preserves_every_dark_glyph_pixel(self):
        from PIL import Image
        from helpdesk.mcp_test_delivery import pixel_hash
        with TemporaryDirectory() as directory:
            path=Path(directory)/'reference.png'
            original=Image.new('RGB',(40,20),(245,247,250))
            original.putpixel((4,4),(30,30,30));original.putpixel((5,4),(180,180,180));original.save(path)
            recipe={'header_box':[0,0,40,20],'header_hash':pixel_hash(original,[0,0,40,20]),
                'identity_reference':{'path':str(path),'sha256':sha256(path.read_bytes()).hexdigest()}}
            painted=original.copy();painted.putpixel((5,4),(215,215,215))
            self.assertTrue(identity_matches(painted,recipe,'header'))
            # Even a single changed stroke is a different identity.
            painted.putpixel((4,4),(65,65,65));painted.putpixel((6,4),(110,110,110))
            self.assertFalse(identity_matches(painted,recipe,'header'))
            painted=original.copy();painted.putpixel((5,4),(125,125,125))
            self.assertFalse(identity_matches(painted,recipe,'header'))


if __name__=='__main__':unittest.main()
