from pathlib import Path
from hashlib import sha256
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from PIL import Image
from helpdesk.mcp_test_delivery import pixel_hash,matches_identity_region


class NativeIdentityRedrawTests(TestCase):
    def test_one_level_redraw_requires_intact_reference_and_larger_change_stops(self):
        with TemporaryDirectory() as directory:
            root=Path(directory);folder=root/'data/private/wecom-native';folder.mkdir(parents=True)
            path=folder/'reviewed.png';original=Image.new('RGB',(40,20),(200,220,240));original.save(path)
            box=[2,2,12,12]
            pin={'header_box':box,'header_hash':pixel_hash(original,box),
                 'identity_reference':{'path':str(path),'sha256':sha256(path.read_bytes()).hexdigest(),
                                       'boxes':{'header':box}}}
            with patch('helpdesk.runtime_paths.workspace_root',return_value=root):
                one=original.copy();one.putpixel((4,4),(201,219,240))
                self.assertTrue(matches_identity_region(one,pin,'header'))
                one.putpixel((4,4),(202,220,240))
                self.assertFalse(matches_identity_region(one,pin,'header'))
                moved=Image.new('RGB',(60,30),'white');moved.paste(original.crop(box),(20,5))
                pin['header_box']=[20,5,30,15]
                self.assertTrue(matches_identity_region(moved,pin,'header'))
                moved.putpixel((22,7),(201,220,240))
                path.write_bytes(b'changed reference')
                self.assertFalse(matches_identity_region(moved,pin,'header'))
