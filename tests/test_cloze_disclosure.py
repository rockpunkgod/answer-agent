import unittest
from unittest.mock import patch

from helpdesk.autopilot.cloze_reference import source_disclosure, source_disclosure_parts


class ClozeDisclosure(unittest.TestCase):
    # The two consecutive paragraphs in #142 discuss one numbered blank.
    parts = [
        '44空，a young man in a black leather jacket。',
        '46空，She immediately sought help from a station employee, but the chaos made _ difficult。'
        '这里的竞争其实集中在 communication 和 response 上。',
        '接上这段看后半句，卡住她的正是沟通这一环，所以46选D communication。',
        '49空这个空先别急着定。',
    ]

    @patch('helpdesk.autopilot.cloze_reference.reference_page', return_value=2)
    def test_only_last_paragraph_of_the_verified_item_changes(self, _):
        parts, note = source_disclosure_parts({}, {}, self.parts)
        self.assertTrue(note)
        self.assertEqual([2], [i for i, text in enumerate(parts) if text != self.parts[i]])
        self.assertTrue(parts[2].startswith(self.parts[2]))
        self.assertIn('红笔标的是 A', parts[2])
        self.assertIn('完整同文资料给的是 D', parts[2])
        self.assertEqual((parts, ''), source_disclosure_parts({}, {}, parts))
        self.assertEqual(('\r\n\r\n'.join(parts), note),
                         source_disclosure({}, {}, '\r\n\r\n'.join(self.parts)))

    @patch('helpdesk.autopilot.cloze_reference.reference_page', return_value=2)
    def test_partial_disclosure_and_ambiguous_items(self, _):
        original = self.parts.copy()
        original[1] += '本卷红笔写的是 A。'
        updated, _ = source_disclosure_parts({}, {}, original)
        self.assertEqual('完整同文资料给的是 D（communication）。', updated[2][len(original[2]):])
        repeated = self.parts * 2
        self.assertEqual((repeated, ''), source_disclosure_parts({}, {}, repeated))
        other = ['46空讲的是另一个故事。', '49空，两道题都出现了 response 和 communication。']
        self.assertEqual((other, ''), source_disclosure_parts({}, {}, other))

    def test_unverified_photos_leave_frozen_messages_intact(self):
        parts, note = source_disclosure_parts({}, {}, self.parts)
        self.assertIsNot(parts, self.parts)
        self.assertEqual((self.parts, ''), (parts, note))
