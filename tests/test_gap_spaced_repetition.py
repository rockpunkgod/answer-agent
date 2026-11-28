import unittest

from helpdesk.autopilot import gap_context, gap_transcripts, printed_choices


class SpacedRepetitionPaper(unittest.TestCase):
    def test_two_photographs_agree_on_the_print_and_the_comparison_at_38(self):
        photos = {'4d72d9cf6e251739e2053a9fcb76e2f56163e480e28aa7613b0deb3cc7a83a87',
                  'd4a73d9905f020acc3293b2d3333223c38127b20a2c311a194ba7eda6307c98e'}
        sheets = [s for s in gap_transcripts._sheets() if photos.intersection(s['photos'])]
        self.assertEqual(len(sheets), 2)
        for sheet in sheets:
            items = gap_transcripts.printed_items(sheet, {'38'})
            self.assertEqual(set(items), {'38'})
            self.assertIn("not that important", items['38']['passage'])
            self.assertEqual(sheet['blanks']['38']['after'],
                             'When you encounter the same material again, your brain essentially says, '
                             '“Oh, this keeps coming back. Must be important.” Each time you successfully '
                             'recall something after a gap, you reset the forgetting curve.')
            self.assertEqual(gap_transcripts.checked_reasoning(sheet, items)['38'][0], 'A')

    def test_missing_full_stops_only_when_each_option_has_its_own_row(self):
        sheet = next(s for s in gap_transcripts._sheets()
                     if s['photos'] == ['d4a73d9905f020acc3293b2d3333223c38127b20a2c311a194ba7eda6307c98e'])
        lines = [f"{k}. {v.rstrip('.') if k in 'ABE' else v}" for k, v in sheet['options'].items()]
        text = '\n'.join(lines)
        self.assertEqual(printed_choices.gap_choice_evidence([text]).splitlines(), lines)
        self.assertFalse(printed_choices.gap_choice_evidence([text.replace('\nB.', ' B.')]))
        passage = ("And then two weeks later-gone_36\nThe fix is spaced repetition.\n"
                   "37Your brain chooses what matters. It concludes it's not that important. 38\n"
                   "When you encounter the same material again, that signal changes.\n"
                   "39You're trying to retrieve after forgetting. Start with something simple. 40__It's that you try.")
        self.assertEqual(set(gap_context._sections(passage, local=True)), {'36','37','38','39','40'})
