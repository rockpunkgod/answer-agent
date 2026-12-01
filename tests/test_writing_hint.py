import unittest

from helpdesk.autopilot.writing_units import WRITING_HINT, writing_intent


def question(text, photo):
    image = dict(kind='image', id=1, text=photo)
    return dict(parts=[image, dict(kind='text', id=2, text=text)], image_catalog=[image])


class WritingHint(unittest.TestCase):
    def test_continuation_openers_are_writing(self):
        for photo in ('读后续写(满分25分)\nParagraph 1:\nThe moment I stood up',
                      'airs?"\nParagraph 2: Watching Peter',
                      'by us. but nothing\nPara 2: Luckily, we',
                      'Paragraph 1： 2\nWhile the'):
            self.assertTrue(WRITING_HINT.search(photo), photo)

    def test_reading_stems_naming_a_paragraph_are_not_writing(self):
        # OCR of real stems (11-20 to 11-26), including "1?" read as "17".
        for photo in ("4. What's the main idea of paragraph 1? 2\nA. Freedom is the last thing",
                      '5. Why does the author use the example of himself in paragraph 2? C',
                      'the underlined word "game" in Paragraph2\nSome chose',
                      'the action "nif" and "hammer" in Paragraph 17\nA To demonstrate',
                      '32. According to paragraph 2, what was'):
            self.assertFalse(WRITING_HINT.search(photo), photo)

    def test_reading_question_with_paragraph_stem_needs_no_essay_inventory(self):
        # 11-26 #183: "第5、6题" is not an objective-question phrase, so the photo decided.
        photo = ("What's the main idea of paragraph 1?\n"
                 '5. Why does the author use the example of himself in paragraph 2?')
        self.assertFalse(writing_intent(question('老师第5、6题不会，原题在这里 https://zy.21cnjy.com/23002797', photo)))
        continuation = '读后续写\nParagraph 1: The moment I stood up\nParagraph 2: Noticing this'
        self.assertTrue(writing_intent(question('老师帮我看看', continuation)))


if __name__ == '__main__':
    unittest.main()
