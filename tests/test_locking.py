from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from helpdesk.locking import resource_lock


class ResourceLockTests(unittest.TestCase):
    def test_nested_owner_keeps_other_threads_out_and_releases_after_exception(self):
        with TemporaryDirectory() as directory:
            path=Path(directory)/'desktop.lock'
            outcomes=[]
            def other():
                try:
                    with resource_lock(path,timeout=.03):outcomes.append('acquired')
                except TimeoutError:outcomes.append('blocked')
            with self.assertRaisesRegex(ValueError,'stop'):
                with resource_lock(path):
                    with resource_lock(path,timeout=.01,reentrant=True):
                        thread=Thread(target=other);thread.start();thread.join(1)
                        self.assertFalse(thread.is_alive())
                    thread=Thread(target=other);thread.start();thread.join(1)
                    raise ValueError('stop')
            other()
            self.assertEqual(outcomes,['blocked','blocked','acquired'])
