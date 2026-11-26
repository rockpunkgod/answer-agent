import unittest
from unittest.mock import patch

from helpdesk.autopilot import blank_evidence, checked_papers, legacy_plan
from helpdesk.autopilot import search


class NumberedGrammar(unittest.TestCase):
    def test_other_editions_must_have_the_same_blank_and_hint_between_two_unique_anchors(self):
        anchor = dict(verified=True, before='system which harmonizes', after='practices and nature’s wisdom', hint='engineer')
        passage = "system which harmonizes 3. ____ (engineer) practices and nature's wisdom"
        compare = blank_evidence.reference_blank
        self.assertEqual(compare(anchor, passage), 'same')
        self.assertEqual(compare(anchor, passage.replace('engineer','engineering')), 'different')
        self.assertEqual(compare(anchor, passage.replace('3. ____ (engineer)','engineering')), 'filled')
        for invalid in (passage + ' ' + passage, passage.replace('nature', 'national'), passage.replace('3. ____ (engineer)', '3.')):
            self.assertFalse(compare(anchor, invalid))
        self.assertFalse(compare(dict(anchor,verified=False), passage))
        page = dict(image_number=3)
        task = dict(type='语法填空', targets='38', images=[3]); bank = dict(matches=[{'candidate_id':'p'}], candidates=[dict(hint_id='p',passage=passage)])
        with patch.object(blank_evidence,'grammar_blank_evidence',return_value={'38':anchor}):
            covered = search._bank_covers_grammar_blank
            self.assertTrue(covered({},[task],page,bank))
            self.assertFalse(covered({},[task,task],page,bank))
            self.assertFalse(covered({},[dict(task, images=[])],page,bank))
            self.assertFalse(covered(dict(context_plan=dict(scope='all_batch')),[task],page,bank))
            self.assertFalse(covered({},[dict(task,targets='38、41')],page,bank))
            self.assertFalse(covered({},[task],page,dict(bank,matches=[{'candidate_id':'p'},{'candidate_id':'q'}])))

    def test_one_visible_blank_requires_a_verified_owner_and_an_explicit_request(self):
        pages = [dict(question_id=7, image_number=1, digest='first'), dict(question_id=7, image_number=2, digest='next')]
        records = {'first': dict(identifiers=['River'], visible_numbers=[37, 38, 41], blanks={'37': ['before', 'after', '']}),
                   'next': dict(identifiers=['River'], visible_numbers=[45, 56], blanks={})}
        part = dict(role='student', kind='text', text='老师，第37空为什么不填 in？')
        payload = dict(id=8, history=[dict(id=7, status='SENT')], image_catalog=pages, parts=[part])
        task = dict(type='语法填空', targets='37', images=[])
        with patch.object(checked_papers, 'fingerprint', side_effect=lambda p: p['digest']), patch.object(blank_evidence, '_transcripts', return_value=records):
            self.assertEqual(legacy_plan.restore_tasks(payload,[task]), [dict(task, images=[1], material='River')])
            checks = [dict(history=[]), dict(parts=[dict(part, quoted={'question_id':3})]),
                      dict(parts=[dict(part, text='另一张卷子第37空')]), dict(parts=[dict(part, text='第38空怎么填')]),
                      dict(image_catalog=[pages[0],dict(pages[1], question_id=9)]),
                      dict(image_catalog=[pages[0],dict(pages[1], digest='unreviewed')])]
            for changed in checks:
                self.assertIsNone(legacy_plan.restore_tasks(dict(payload, **changed), [task]))
            self.assertIsNone(legacy_plan.restore_tasks(payload, [dict(task, images=[2])]))
            records['next']['visible_numbers'].append(37)
            self.assertIsNone(legacy_plan.restore_tasks(payload, [task]))
            records['next']['visible_numbers'].remove(37)
            records['first']['visible_numbers'].append(37)
            self.assertIsNone(legacy_plan.restore_tasks(payload, [task]))
