import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from helpdesk.autopilot.agent import Agent
from helpdesk.autopilot.pipeline import settled_by_two
from helpdesk.autopilot.search import answer_same
from helpdesk.autopilot.store import Store


class VerdictVotes(unittest.TestCase):
    def test_two_agreeing_votes_settle_every_item(self):
        ours = {41: 'B', 46: 'A'}
        first = {41: ('B', 'r1'), 46: ('D', 'r1')}
        self.assertTrue(settled_by_two(first, {41: ('B', 'r2'), 46: ('D', 'r2')}, ours, answer_same))
        # #142 46: A/D/D needed the third vote.
        self.assertFalse(settled_by_two(first, {41: ('B', 'r2'), 46: ('A', 'r2')}, ours, answer_same))
        # An item one vote left out, or a failed vote, also needs the third.
        self.assertFalse(settled_by_two(first, {41: ('B', 'r2')}, ours, answer_same))
        self.assertFalse(settled_by_two(first, RuntimeError('timeout'), ours, answer_same))
        self.assertTrue(settled_by_two({59: ('that/which', '')}, {59: ('that/which', '')}, {59: 'and'}, answer_same))


def agent(store):
    worker = Agent.__new__(Agent)
    worker.store = store
    worker.settings = SimpleNamespace(writing_vision=True, writing_vision_model='deepseek-reasoner', answer_model='deepseek-flash',
                                      deepseek_base_url='https://api.deepseek.com', deepseek_key=lambda: 'k')
    worker._writing_probe_lock = threading.Lock()
    worker._writing_probe_key = None
    return worker


class VisionProbe(unittest.TestCase):
    def test_a_passed_probe_is_reused_after_a_restart(self):
        store = Store(':memory:')
        with patch('helpdesk.autopilot.writing_units.probe_vision', return_value=True) as probe, \
                patch('helpdesk.autopilot.agent.DeepSeek'):
            self.assertTrue(agent(store).writing_capable())
            self.assertTrue(agent(store).writing_capable())     # a new worker process, same data
            self.assertEqual(probe.call_count, 1)
            status = store.get('writing_vision_status')
            store.put('writing_vision_status', dict(status, checked_at=time.time() - 25 * 3600))
            self.assertTrue(agent(store).writing_capable())     # a day later it is asked again
            self.assertEqual(probe.call_count, 2)
            store.put('writing_vision_status', dict(status, model='deepseek-v4-pro'))
            self.assertTrue(agent(store).writing_capable())     # another model is asked
            self.assertEqual(probe.call_count, 3)

    def test_a_failed_probe_is_asked_again_on_the_next_start(self):
        store = Store(':memory:')
        with patch('helpdesk.autopilot.writing_units.probe_vision', side_effect=[False, True]) as probe, \
                patch('helpdesk.autopilot.agent.DeepSeek'):
            self.assertFalse(agent(store).writing_capable())
            self.assertTrue(agent(store).writing_capable())
            self.assertEqual(probe.call_count, 2)


class MarkedPhotos(unittest.TestCase):
    def test_named_items_still_read_the_marking_pen_on_this_questions_photos(self):
        # 11-26 #186: of its four photos, the two with red corrections are read; older ones are not.
        from helpdesk.autopilot.pipeline import PipelineMixin
        photos = [dict(id=1, question_id=186, image_path='a.jpg'), dict(id=2, question_id=186, image_path='b.jpg'),
                  dict(id=3, question_id=150, image_path='c.jpg'), dict(id=4, question_id=186, image_path=None)]
        with patch('helpdesk.autopilot.grading.has_marks', side_effect=lambda path: path in ('b.jpg', 'c.jpg')):
            self.assertEqual([p['id'] for p in PipelineMixin._marked_photos(186, photos)], [2])
        with patch('helpdesk.autopilot.grading.has_marks', side_effect=OSError('gone')):
            self.assertEqual(PipelineMixin._marked_photos(186, photos), [])


if __name__ == '__main__':
    unittest.main()
