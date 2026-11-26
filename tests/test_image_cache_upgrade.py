import os
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image

from helpdesk.autopilot import images


class OriginalText(unittest.TestCase):
    def test_simultaneous_receipts_share_one_read_without_serializing_other_pictures(self):
        gate = Barrier(2, timeout=5)
        entered = Event()
        def recognize(im):
            entered.set()
            gate.wait()
            return str(im.size)
        with tempfile.TemporaryDirectory() as folder, patch.object(images, 'photo_text', side_effect=recognize) as ocr:
            first, duplicate, different = [Path(folder)/name for name in ('a.png','b.png','c.png')]
            Image.new('RGB', (53, 61), 'green').save(first)
            duplicate.write_bytes(first.read_bytes())
            Image.new('RGB', (61, 53), 'green').save(different)
            with ThreadPoolExecutor(3) as pool:
                a = pool.submit(images.original_text, first)
                self.assertTrue(entered.wait(5))
                b = pool.submit(images.original_text, duplicate)
                c = pool.submit(images.original_text, different)
                self.assertEqual([a.result(), b.result(), c.result()], ['(53, 61)', '(53, 61)', '(61, 53)'])
            self.assertEqual(ocr.call_count, 2)

    def test_reupload_and_sharper_replacement_at_the_same_path(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(images, 'photo_text', side_effect=['page A', 'page B']) as ocr:
            first, second = (Path(folder) / name for name in ('first.png', 'second.png'))
            Image.new('RGB', (37, 29), 'red').save(first)
            second.write_bytes(first.read_bytes())
            self.assertEqual(images.original_text(first), 'page A')
            self.assertEqual(images.original_text(second), 'page A')
            Image.new('RGB', (74, 58), 'red').save(second)
            self.assertEqual(images.original_text(second), 'page B')
            self.assertEqual(ocr.call_count, 2)

    def test_empty_or_interrupted_ocr_can_recover(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(images, 'photo_text', side_effect=[OSError(), '', 'page']):
            path = Path(folder) / 'page.png'
            Image.new('RGB', (31, 27), 'blue').save(path)
            with self.assertRaises(OSError):
                images.original_text(path)
            self.assertEqual(images.original_text(path), '')
            self.assertEqual(images.original_text(path), 'page')


class CompressedUpgrade(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        rng = np.random.default_rng(1234)
        # Distinct ink layouts with stable exact fine-scale signatures.
        base = Image.fromarray(rng.integers(0, 256, (320, 210), dtype=np.uint8)).convert('RGB')
        self.thumb = base
        self.preview = self.save('small.jpg', base)
        self.good = self.save('different-family.jpg', base.resize((1260, 1920)))
        self.wrong = self.save('unrelated.jpg',
                              Image.fromarray(rng.integers(0, 256, (1920, 1260), dtype=np.uint8)).convert('RGB'))

    def save(self, name, im):
        path = self.root / name
        im.save(path, quality=95)
        return path

    @staticmethod
    def row(path, error):
        return (error, str(path), images.quality(path)[0], path.stat().st_size)

    def test_finer_unique_evidence_recovers_a_preview_near_miss(self):
        preview = self.row(self.preview, 0.04)
        good = self.row(self.good, 0.22)
        self.assertEqual(images._compressed_upgrade(self.thumb, preview, [preview, good], 0.04), good)

    def test_fine_layout_excludes_other_document_despite_coarse_similarity(self):
        preview = self.row(self.preview, 0.04)
        incorrect = self.row(self.wrong, 0.22)
        self.assertEqual(images._compressed_upgrade(self.thumb, preview, [preview, incorrect], 0.04), preview)

    def test_rejects_ambiguous_different_cache_families(self):
        preview = self.row(self.preview, 0.04)
        good = self.row(self.good, 0.22)
        other = self.save('second-family.jpg', self.thumb.resize((1260, 1920)))
        self.assertEqual(images._compressed_upgrade(self.thumb, preview, [preview, good, self.row(other, .21)], 0.04),
                         preview)

    def test_does_not_upgrade_to_an_old_similar_file_or_replace_clear_input(self):
        preview = self.row(self.preview, 0.04)
        good = self.row(self.good, 0.22)
        old = time.time()-600
        os.utime(self.good, (old, old))
        self.assertEqual(images._compressed_upgrade(self.thumb, preview, [preview, good], 0.04), preview)
        self.assertEqual(images._compressed_upgrade(self.thumb, good, [preview, good], 0.04), good)


    def test_download_waits_for_the_original_after_receiving_its_preview(self):
        from helpdesk.autopilot.reader import ReaderMixin
        reader = ReaderMixin()
        reader.window = Mock()
        reader.settings = SimpleNamespace(wecom_cache_root=self.root, image_lookback_hours=1)
        with (patch('helpdesk.autopilot.wecom.preview_windows', return_value=[]),
              patch('helpdesk.autopilot.reader.time.sleep'),
              patch.object(images, 'find_original', side_effect=[str(self.preview), str(self.good)])):
            found = reader._download_photo(None, SimpleNamespace(box=(0, 0, 12, 12)), self.thumb)
        self.assertEqual(found, str(self.good))


if __name__ == '__main__':
    unittest.main()
