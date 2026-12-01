import unittest

from helpdesk.autopilot.reading_print import anchored_options
from helpdesk.autopilot.stacked_margin import keep_unlocated


class ReadingMarginRows(unittest.TestCase):
    def test_joined_letters_are_available_for_retry_without_becoming_a_single_answer(self):
        rows = [dict(number='2', student='', mark='错', correction='BA'), dict(number='3', student='', mark='错', correction='A')]
        raw = dict(materials=[dict(type='阅读理解', items=rows)])
        result = keep_unlocated(raw)
        revised, other = result['materials'][0]['items']
        self.assertEqual((revised['joined_margin_letters'], revised['correction'], revised['mark']), ('BA', '', '看不清'))
        self.assertEqual((rows[0]['correction'], other['correction']), ('BA', 'A'))
        self.assertEqual(keep_unlocated(result), result)

    def test_option_hidden_on_one_photo_needs_earlier_print_to_agree(self):
        passage = 'We have the tools to measure this correctly we just need to use them.'
        stem = 'What is the purpose of the passage?'
        base = 'A. To illustrate a concept. B. To make a comparison.\n'
        last = 'D. To present a phenomenon.'
        text = '\n'.join((passage, stem, base+last))
        photo = dict(id=3746, image_number=6, question_id=230, text=text)
        prior = dict(image_number=5, question_id=228, image_path='earlier.jpg',
                     text=text.replace(last, 'C. To propose a practice. '+last))
        rows = [dict(number='4', before='What is the purpose', after='of the passage')]
        record = dict(images=[dict(message_id=3746, materials=[dict(type='阅读理解', items=rows)])])
        def read(older):
            return anchored_options(photo,older,record,{'4'})
        self.assertEqual(read([prior])['4']['options']['C'], 'To propose a practice.')
        self.assertFalse(read([dict(prior,text=prior['text'].replace('comparison','prediction'))]))
        self.assertFalse(read([dict(prior,text=prior['text'].replace(passage,'Another paper.'))]))
        self.assertFalse(read([prior,dict(prior,text=prior['text'].replace('practice','solution'))]))

