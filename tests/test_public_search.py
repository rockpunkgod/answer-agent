import tempfile
import time
import unittest
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpdesk.autopilot import keyword_search, search


class PaperFallback(unittest.TestCase):
    def test_form_preview_and_material_boundary(self):
        text = ('Visitors arriving at the mountain station collected their maps and compared the walking routes. '
                'A particular feature of the northern route was its uninterrupted view across the lake.')
        first = 'Mountain station walking routes'
        second = 'Protecting native marine wildlife'
        fragment = (f'<article><form><p class="assets-intro">B<br>{first}<br>{text}<br>'
                    f'解析：{text}<br>Ⅱ.七选五<br>{second}</p></form></article>').encode()
        with patch.object(keyword_search, '_get', return_value=fragment):
            def check(material):
                return keyword_search._web_candidate('https://zy.21cnjy.com/123', text, text, material, time.monotonic()+5)
            hit = check(first)
            self.assertFalse(hit.get('source_only'))
            self.assertNotIn('解析', hit['text'])
            self.assertTrue(check(second)['source_only'])

    def test_supplied_link_is_verified_before_public_catalogues(self):
        url = 'https://zy.21cnjy.com/123'
        hit = dict(source='公开同篇试题', text='verified')
        with patch.object(keyword_search, '_question_catalog') as catalogue, \
                patch.object(keyword_search, '_catalog_pdf') as papers, \
                patch.object(keyword_search, '_web_candidate', return_value=hit):
            out = keyword_search._public('title', 'printed phrase', 'school', [], '', time.monotonic()+5,
                                         source_urls=[url])
        self.assertEqual(out['text'], 'verified')
        catalogue.assert_not_called()
        papers.assert_not_called()

    def test_transport_error_is_cooled_down_and_only_live_proof_restores_health(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            photo = root/'known.jpg'
            photo.write_bytes(b'known')
            digest = sha256(photo.read_bytes()).hexdigest()
            settings = SimpleNamespace(data_dir=root, db_path=root/'history.db')
            config = search.ZybConfig(enabled=True, allow_image_upload=True)
            search.remember_known_good(settings, photo, digest, 'known text')
            with patch.object(search, 'search_originals', return_value=dict(
                    images=[dict(status='UNAVAILABLE', error='ZYB_HTTP_500')])) as request:
                self.assertEqual(search.search_check(settings, config)['reason'], 'ZYB_HTTP_500')
                self.assertTrue(search.search_check(settings, config)['reused'])
                request.assert_called_once()
            search.remember_known_good(settings, photo, digest, 'known text')
            self.assertEqual(search._load_check(root)['verdict'], 'unknown')
            search.remember_known_good(settings, photo, digest, 'known text', live_run=211)
            self.assertEqual(search._load_check(root)['verdict'], 'ok')
