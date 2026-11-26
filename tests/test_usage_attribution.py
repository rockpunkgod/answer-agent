import io
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from helpdesk.autopilot import usage
from helpdesk.autopilot.brain import DeepSeek
from helpdesk.autopilot.config import Settings


class UsageAttributionTests(unittest.TestCase):
    def test_parallel_jobs_nested_workers_and_legacy_records(self):
        with TemporaryDirectory() as folder:
            settings = SimpleNamespace(data_dir=Path(folder))
            usage._path(settings).write_text('{"at":9999999999,"provider":"youdao","purpose":"erase"}\n')

            def job(qid):
                with usage.question(qid), usage.QuestionThreadPool(2) as pool:
                    pool.submit(usage.record, settings, 'u2', 'grade').result()
                    usage.record(settings, 'youdao', 'erase')
                usage.record(settings, 'deepseek', 'ping')

            with ThreadPoolExecutor(2) as workers:
                list(workers.map(job, [71,72]))
            lines = usage.lines(settings, 0)
            self.assertEqual(sorted((r['question_id'], r['provider']) for r in lines if r.get('question_id')),
                             [(71,'u2'), (71,'youdao'), (72,'u2'), (72,'youdao')])
            self.assertEqual([r['question_id'] for r in lines if r['purpose'] == 'ping'], [None, None])
            self.assertEqual(usage.summary(settings)['youdao']['erase']['calls'], 3)

    def test_classification_and_coverage_have_distinct_purposes(self):
        with TemporaryDirectory() as folder:
            settings = Settings(data_dir=Path(folder))
            model = DeepSeek(settings)
            payload = dict(id=81, parts=[dict(id=1, kind='text', text='整批看看', role='student')],
                           image_catalog=[])
            replies = [{'type':'阅读理解', 'scope':'all_batch', 'tasks':[]}, {'tasks':[]}]
            def response(*args, **kwargs):
                reply = json.dumps(replies.pop(0))
                data = {'choices':[{'message':{'content':reply}}], 'usage':{'prompt_tokens':7}}
                return io.BytesIO(json.dumps(data).encode())
            with usage.question(81), patch.object(Settings, 'deepseek_key', return_value='test'), \
                    patch('helpdesk.autopilot.brain.open_completion', side_effect=response):
                model.classify(payload)
            self.assertEqual([(r['question_id'],r['purpose'],r['prompt']) for r in usage.lines(settings, 0)],
                             [(81,'classify',7),(81,'batch_plan_review',7)])
