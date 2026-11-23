import json
import unittest
from unittest.mock import patch

from helpdesk.autopilot.segments import check_summary, followup_summary


class FollowupSummaryTests(unittest.TestCase):
    def setUp(self):
        prior = {'id': 17, 'delivered': True, 'partial': True,
                 'plan': json.dumps([{'images': [1]}]), 'context_plan': json.dumps({'catalog_ids': [155]}),
                 'answer': '第28题问第一段，所以C人们走路少开车多。第29题应选A。第30题选B。第31题选B。'}
        self.payload = {'image_catalog': [dict(id=155, image_number=2)], 'history': [prior], 'context_plan': {'scope':'specific'}}
        self.task = dict(type='阅读理解', images=[2], quoted_reading=17, targets='31')
        self.summary = '28 C People walk less and drive more，29 A Keep their cities livable，30 B They turned out largely ineffective，31 A Why the Rush?'
        self.body = '第31题应该选A。'
        questions = {'28': {'options': {'C': 'People walk less and drive more.'}}, '29': {'options': {'A': 'Keep their cities livable.'}},
                     '30': {'options': {'B': 'They turned out largely ineffective.'}}}
        self.enterContext(patch('helpdesk.autopilot.semantic_review.reading_transcript', return_value={'questions': questions}))

    def clean(self, task=None, body=None, summary=None):
        return followup_summary(self.payload, task or self.task, body or self.body, summary or self.summary)

    def test_removes_only_same_sent_choice_from_unrequested_and_undiscussed_items(self):
        self.assertEqual(self.clean(), '31 A Why the Rush?')
        self.assertIn('29 A', self.clean(body=self.body+'再比较第29题的证据。'))
        self.assertEqual(self.clean(body=self.body+'第28到30题放在一起来看。'), self.summary)
        changed = self.summary.replace('drive more','drive less').replace('29 A','29 B')
        self.assertIn('drive less', self.clean(summary=changed))
        self.assertIn('29 B', self.clean(summary=changed))

    def test_required_omissions_still_warn_and_pending_entries_remain(self):
        result = self.clean(task=dict(self.task, targets='28–31'))
        self.assertEqual(result,self.summary)
        self.assertIn('第28题',check_summary(self.body,result))
        pending = self.summary.replace('29 A Keep their cities livable', '29 待定')
        self.assertEqual(self.clean(summary=pending),pending)
        self.assertEqual(self.clean(task=dict(self.task,targets='全部')),self.summary)

    def test_original_photo_and_delivered_explanation_required(self):
        self.payload['history'][0]['delivered'] = False
        self.assertEqual(self.clean(),self.summary)
        self.payload['history'][0]['delivered'] = True
        self.payload['history'][0]['answer'] = '第29题选A。'
        self.assertIn('28 C',self.clean())
        self.assertNotIn('29 A',self.clean())
        self.payload['image_catalog'][0]['id'] = 156
        self.assertEqual(self.clean(),self.summary)

    def test_duplicate_numbers_cannot_cross_materials(self):
        self.payload['history'][0]['plan'] = json.dumps([{'images':[1]},{'images':[2]}])
        self.assertEqual(self.clean(),self.summary)


if __name__ == '__main__':
    unittest.main()
