"""Local authored images only; never claims a real student source or original tier."""
from hashlib import sha256
from pathlib import Path
import tempfile
import unittest
from PIL import Image,ImageDraw

from helpdesk.wecom_image_cache import WeComImageCache


class ImageCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.cache_root=self.root/'cache';self.month=self.cache_root/'2026-11'
        self.month.mkdir(parents=True)
        self.image=Image.new('RGB',(1200,800),'white')
        draw=ImageDraw.Draw(self.image)
        for y in range(60,740,70):
            for x in range(50,1150,85):draw.rectangle((x,y,x+30+(y//70)%35,y+18),fill='black')
        draw.text((100,100),'AUTHORED QUESTION 21 A B C D',fill='black')
        self.cached=self.month/'authored.png';self.image.save(self.cached)
        self.frame=self.root/'frame.png';self.image.resize((300,200),Image.Resampling.LANCZOS).save(self.frame)
        self.cache=WeComImageCache(self.cache_root,self.root/'state')
        self.cache.refresh(month='2026-11')

    def match(self):
        return self.cache.match(self.frame,[0,0,300,200],frame_sha256=sha256(self.frame.read_bytes()).hexdigest())

    def archive(self,result):
        return self.cache.archive(result,observation_id='authored-only',group_name='authored group',
            student_name='authored student',output_root=self.root/'archive')

    def test_exact_content_is_archived_without_claiming_original_tier_or_source_time(self):
        result=self.match();self.assertEqual(result['status'],'MATCHED_FULL_SIZE_CACHE')
        saved=self.archive(result)
        self.assertEqual(Path(saved['path']).read_bytes(),self.cached.read_bytes())
        self.assertFalse(saved['original_archive_verified'])
        self.assertIsNone(saved['actual_message_id']);self.assertIsNone(saved['original_sent_at'])
        self.assertFalse(saved['automatic_student_send_authorized'])
        self.assertEqual(self.archive(result),saved)

    def test_changed_frame_or_cache_cannot_be_archived(self):
        result=self.match()
        self.cached.write_bytes(self.cached.read_bytes()+b'changed')
        with self.assertRaisesRegex(ValueError,'CACHE_IMAGE_CHANGED'):self.archive(result)
        self.frame.write_bytes(self.frame.read_bytes()+b'changed')
        with self.assertRaisesRegex(ValueError,'SOURCE_FRAME_CHANGED'):self.archive(result)

    def test_similar_but_different_full_size_content_is_not_arbitrarily_selected(self):
        other=self.image.copy();ImageDraw.Draw(other).rectangle((200,200,230,230),fill='black')
        other.save(self.month/'different-content.png');self.cache.refresh(month='2026-11')
        result=self.match()
        self.assertEqual(result['status'],'AMBIGUOUS_CONTENT_VERSIONS')
        self.assertNotIn('selected',result)
        with self.assertRaisesRegex(ValueError,'UNAMBIGUOUS_FULL_SIZE'):self.archive(result)


if __name__=='__main__':unittest.main()
