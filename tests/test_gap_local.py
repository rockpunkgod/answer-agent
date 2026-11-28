import unittest
from unittest.mock import patch

from helpdesk.autopilot import gap_local


class LocalGapEvidence(unittest.TestCase):
    def test_repeated_number_cannot_join_edges_at_different_sites(self):
        layout = {'contexts': {'38': {'left': "your brain reasonably concludes it’s not that important.",
                                      'right': 'When you encounter the same material again'}}}
        raw = "your brain reasonably concludes it's not that important. 38 Another paragraph starts here.\n38 When you encounter the same material again"
        with patch.object(gap_local, 'locate', return_value=layout):
            self.assertEqual(gap_local.witnesses({}, [dict(image_number=1, text=raw)], [38]), [])

    def test_adjacent_blank_wrongly_numbered_by_local_model_has_no_witness(self):
        raw = "it's not that important. 38 When you encounter the same material again\n39 You're not trying to prevent forgetting"
        row = dict(left='subsequent reviews every few months.', right="You're not trying to prevent forgetting.")
        with patch.object(gap_local, 'locate', return_value={'contexts': {'38': row}}):
            self.assertEqual(gap_local.witnesses({}, [dict(image_number=2, text=raw)], [38]), [])

    def test_source_fragment_stops_before_adjacent_column(self):
        row = dict(left='prices of selected competitors.', right='Tools such as Price Tracker can help you purchase things')
        raw = 'D. To explore environmental impacts. ·39 Tools such as Price Tracker can\n35 What can we infer'
        with patch.object(gap_local, 'locate', return_value={'contexts': {'39': row}}):
            self.assertEqual(gap_local.witnesses({}, [dict(image_number=1, text=raw)], [39]),
                             ['图1 第39空空后片段：Tools such as Price Tracker can'])

