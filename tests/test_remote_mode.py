import hashlib
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mocap.remote import copies, identity, protocol, relay, server, settings
from mocap.remote.files import Stamps
from mocap.remote.protocol import Client, Disconnected, RemoteError

KEY = 'TESTKEYTESTKEY'
PROJECT = '0123456789abcdef'


def wait(condition, seconds=10):
    limit = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > limit:
            raise AssertionError('Timed out')
        time.sleep(.02)


class RemoteModeTests(unittest.TestCase):
    """A real Backend Mode server on this PC, with small scripts instead of ExMR."""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.folder, True)
        self.script = 'print("hello")'
        for target, name, value in (
                (identity, 'storage', lambda: self.folder / 'worker'),
                (server.Backend, 'prepare', lambda backend: None),
                (server.Backend, 'housekeeping', lambda backend: None),
                (server.Backend, 'command', lambda *_: ([sys.executable, '-I', '-u', '-c', self.script], None)),
                (server, 'emit', lambda *_, **__: None), (relay, 'emit', lambda *_, **__: None)):
            item = patch.object(target, name, value)
            item.start()
            self.addCleanup(item.stop)
        self.backend = server.Backend(KEY)
        handler = type('Handler', (server.Handler,), dict(backend=self.backend))
        self.server = server.Server(('127.0.0.1', 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.backend.shutdown)

    def client(self, name='TEAM', key=KEY):
        return Client('127.0.0.1', self.server.server_address[1], key, report=lambda _message: None).open(name)

    def request(self, number, project=PROJECT):
        return dict(job=f'{number:032x}', project=project, stage='exmr', path='.', arguments=[])

    def job(self, number):
        return self.backend.jobs[f'{number:032x}']

    def test_wrong_key_is_refused(self):
        with self.assertRaisesRegex(RemoteError, 'key does not match'):
            self.client(key='WRONGKEYWRONGKEY')

    def test_lost_connection_continues_without_missing_or_repeated_lines(self):
        self.script = 'import time\nfor i in range(40): print(i); time.sleep(.02)'
        client, original, cuts = self.client(), Client.stream, []

        def unreliable(this, path, value):
            for count, item in enumerate(original(this, path, value)):
                yield item
                if count == 12 and len(cuts) < 2:
                    cuts.append(value['after'])
                    raise Disconnected('cut')
        with patch.object(Client, 'stream', unreliable), patch.object(protocol.time, 'sleep'):
            items = list(client.run(self.request(1)))
        self.assertEqual(len(cuts), 2)
        self.assertEqual([item['out'] for item in items if 'out' in item], [str(i) for i in range(40)])
        self.assertEqual(items[-1], dict(exit=0))

    def test_result_finished_while_disconnected_is_collected(self):
        stream = self.client().stream('/run', self.request(1))
        next(stream)
        stream.close()
        wait(lambda: self.job(1).done)
        items = list(self.client().run(self.request(1)))
        self.assertEqual([item['out'] for item in items if 'out' in item], ['hello'])
        self.assertEqual(items[-1], dict(exit=0))

    def test_cancel_stops_the_process_and_frees_the_queue(self):
        self.script = 'import time; print("on"); time.sleep(60)'
        client, stream = self.client(), self.client().stream('/run', self.request(1))
        while 'out' not in next(stream):
            pass
        client.call('/cancel', dict(job=f'{1:032x}'))
        self.assertEqual(self.backend.queue.describe(), [])
        self.assertEqual(self.backend.jobs, {})
        # A request that was still on its way does not start the job again.
        self.assertEqual(next(client.stream('/run', self.request(1))), dict(error=server.GONE))

    def test_disconnected_job_keeps_its_place_but_blocks_nobody(self):
        signal = self.folder / 'continue'
        self.script = f'import os, time; [time.sleep(.05) for _ in iter(lambda: os.path.exists({str(signal)!r}), True)]'
        first = self.client('A').stream('/run', self.request(1, 'a' * 16))
        next(first)
        wait(lambda: self.backend.queue.running is not None)
        second = self.client('B').stream('/run', self.request(2, 'b' * 16))
        self.assertEqual(next(second)['wait'], 1)
        third = self.client('C').stream('/run', self.request(3, 'c' * 16))
        self.assertEqual(next(third)['wait'], 2)
        second.close()
        wait(lambda: not self.job(2).connected())
        signal.touch()
        self.assertEqual(list(first)[-1]['exit'], 0)
        self.assertEqual(list(third)[-1]['exit'], 0)
        self.assertFalse(self.job(2).done)
        self.assertEqual([job['pc'] for job in self.backend.queue.describe()], ['B'])
        self.assertEqual(list(self.client('B').run(self.request(2, 'b' * 16)))[-1], dict(exit=0))

    def test_abandoned_job_is_stopped(self):
        self.script = 'import time; time.sleep(60)'
        with patch.object(server, 'GRACE', .3):
            stream = self.client().stream('/run', self.request(1))
            next(stream)
            stream.close()
            wait(lambda: self.job(1).done)
        self.assertEqual(self.backend.queue.describe(), [])

    def test_job_lost_by_a_restarted_worker_is_reported(self):
        answer = next(self.client().stream('/run', dict(self.request(1), started=True, after=5)))
        self.assertEqual(answer, dict(error=server.GONE))

    def test_turning_backend_mode_off_tells_the_team_pc(self):
        self.script = 'import time; time.sleep(60)'
        stream = self.client().stream('/run', self.request(1))
        next(stream)
        wait(lambda: self.backend.queue.running is not None)
        threading.Thread(target=self.backend.shutdown).start()
        self.assertIn('turned off', list(stream)[-1]['error'])

    # Copies ---------------------------------------------------------------------

    def project(self):
        root = self.folder / 'team'
        (root / 'exmr').mkdir(parents=True)
        (root / 'project.json').write_text(json.dumps(dict(name='walk')), encoding='utf-8')
        (root / 'exmr/motion.npz').write_bytes(os.urandom(300_000))
        project = relay.Project(self.client(), root, Stamps([]))
        project.send()
        return root, project

    def age(self, root, days):
        stamp = time.time() - days * copies.DAY
        for path in (root, root.with_suffix('.used'), root.with_suffix('.json')):
            if path.exists():
                os.utime(path, (stamp, stamp))

    def test_removed_copy_never_deletes_the_owners_files(self):
        root, project = self.project()
        before = {path: path.read_bytes() for path in root.rglob('*') if path.is_file()}
        self.assertTrue(copies.remove(identity.storage() / project.id))
        with self.assertRaisesRegex(RemoteError, 'no longer has its copy'):
            project.fetch()
        self.assertEqual({path: path.read_bytes() for path in root.rglob('*') if path.is_file()}, before)
        project.send()  # The copy is simply sent again.
        project.fetch()

    def test_receipts_are_sent_again_when_worker_file_times_change(self):
        root, project = self.project()
        here, first, second = [5, 1700000000000000001], [5, 1700000000000000002], [5, 1700000000000000003]
        (root / 'exmr/result.json').write_text(json.dumps(dict(model=here)), encoding='utf-8')
        for there in (first, second):
            relay.Project(project.client, root, Stamps([(here, there)])).send()
            copy = identity.storage() / project.id / 'exmr/result.json'
            self.assertEqual(json.loads(copy.read_text(encoding='utf-8')), dict(model=there))

    def test_rejected_upload_reports_the_reason(self):
        _, project = self.project()
        data = os.urandom(5_000_000)
        with patch.object(server.shutil, 'disk_usage', lambda _: type('', (), dict(free=0))), \
                self.assertRaisesRegex(RemoteError, 'low on disk space'), project.client.network():
            project.client.request('/put', dict(project=project.id, name='exmr/a.npz', stamp=[len(data), 10 ** 18]), data,
                                   hashlib.sha256(data).hexdigest()).read()

    def test_cleanup_removes_only_old_copies_without_a_job(self):
        roots = {}
        for name, days in (('a', 8), ('b', 8), ('c', 2), ('d', 0)):
            root = roots[name] = identity.storage() / (name * 16)
            (root / 'exmr').mkdir(parents=True)
            (root / 'project.json').write_text('{}')
            (root / 'exmr/data.npz').write_bytes(b'0' * 1000)
            copies.touch(root)
            self.age(root, days)
        other = identity.storage() / 'notes'
        other.mkdir()
        job = server.Job('j', roots['b'], dict(stage='exmr'), 'PC')
        job.done = True  # Finished, but its team PC has not collected the result.
        self.backend.jobs['j'] = job
        with patch.object(copies, 'free', lambda: copies.ROOM * 2):
            self.assertEqual(self.backend.clean(7), 1)
            self.assertEqual([name for name, root in roots.items() if root.exists()], ['b', 'c', 'd'])
            self.assertEqual(self.backend.copies, dict(projects=3, size=3 * 1002))
        with patch.object(copies, 'free', lambda: 0):  # A full drive also removes newer ones.
            self.backend.clean(7)
        self.assertEqual([name for name, root in roots.items() if root.exists()], ['b', 'd'])
        self.assertTrue(other.exists())

    def test_settings_keep_working_without_the_new_value(self):
        self.assertEqual(settings.normalize(dict(backend=dict(port=47168, key='x')))['backend']['keep_days'], settings.KEEP_DAYS)


if __name__ == '__main__':
    unittest.main()
