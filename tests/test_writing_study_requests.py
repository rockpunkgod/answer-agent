import unittest

from helpdesk.autopilot.course_review import repair_writing_advice
from helpdesk.autopilot.writing_units import material_study_request


def request(text):
    return dict(parts=[dict(kind='text', id=1, text=text)])


class WritingStudyRequests(unittest.TestCase):
    def test_study_of_materials_and_actual_grading_are_distinct(self):
        question = '每一篇最重要的部分怎么找，感觉全都是好素材。老师这些素材怎么积累'
        self.assertTrue(material_study_request(request(question)))
        for followup in ('，再帮我批改这两篇。', '，这封信也帮我看看。', '，帮我看下这段作文。'):
            self.assertFalse(material_study_request(request(question + followup)))

    def test_genre_open_training_keeps_shared_steps_and_labels_genre_specific_methods(self):
        task = dict(type='作文其他', focus='作文怎么练')
        body = ('所以练作文的流程，我建议就按应用文写作六步训练法走：精准审题、模板套用。'
                '这周找一篇应用文范文，从中挑三句仿写。')
        generic = request('老师作文怎么练，我觉得语法错误比较多。')
        updated, note = repair_writing_advice(generic, task, body)
        self.assertTrue(note)
        self.assertIn('如果这次练的是应用文，可以按应用文写作六步训练法', updated)
        self.assertIn('和这次练习同体裁的范文', updated)
        self.assertEqual((updated, ''), repair_writing_advice(generic, task, updated))
        self.assertEqual((body, ''), repair_writing_advice(request('应用文作文怎么练？'), task, body))
        sample = '如果写的是应用文，可以按应用文写作六步训练法练。比如可以找一篇应用文范文。'
        self.assertEqual((sample, ''), repair_writing_advice(generic, task, sample))
