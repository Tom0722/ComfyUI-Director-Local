"""Isolated integration checks. No real ComfyUI submissions or system shutdown."""
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend
import power


class JobControls(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.real_shutdown = power.shutdown_windows
        self.off = self.enterContext(patch.object(power, 'shutdown_windows'))
        app = backend.create_app(data_dir=root / 'data', output_root=root / 'out')
        self.state = state = app['state']
        self.plan = state.shutdown
        self.queue = {'queue_running': [], 'queue_pending': []}
        state.upstream = AsyncMock(return_value=self.queue)
        state.realtime.prepare = AsyncMock(return_value=Mock())
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        state.monitor.cancel()
        self.job = {'prompt_id': 'unit1', 'local_id': 'a' * 32, 'status': 'queued',
                    'created_at': 'test', 'kind': 'music', 'logs': [], 'videos': [],
                    'output_subfolder': 'yundao_music/' + 'a' * 32}
        self.file = state.output_root / self.job['output_subfolder'] / 'test.mp3'
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b'test fixture')
        self.state.register_job(self.job, True)

    def complete(self):
        self.state.save_job({**self.job, 'status': 'completed'})

    async def test_countdown_requires_success_and_idle_then_runs_once(self):
        await self.plan.check(self.state)
        self.assertIsNone(self.plan.deadline)
        self.complete()
        for queue in ({}, {'queue_running': [], 'queue_pending': [[1, 'other']]},
                      {'queue_running': [[1, 'external']], 'queue_pending': []}):
            self.state.upstream.return_value = queue
            await self.plan.check(self.state)
            self.assertIsNone(self.plan.deadline)
        self.state.upstream.return_value = self.queue
        await self.plan.check(self.state)
        self.assertEqual(self.plan.public()['seconds'], 60)
        self.off.assert_not_called()
        self.plan.deadline = 0
        self.queue['queue_running'].append([1, 'new'])
        await self.plan.check(self.state)
        self.assertIsNone(self.plan.deadline)
        self.off.assert_not_called()
        self.queue['queue_running'].clear()
        await self.plan.check(self.state)
        self.plan.deadline = 0
        await self.plan.check(self.state)
        await self.plan.check(self.state)
        self.off.assert_called_once_with()
        self.assertIsNone(self.plan.pid)

    async def test_failure_stop_unknown_or_no_output(self):
        for status in ('error', 'cancelled', 'stop_requested', 'unknown', 'completed'):
            self.state.register_job(self.job, True)
            self.file.unlink(missing_ok=True)
            self.state.save_job({**self.job, 'status': status})
            await self.plan.check(self.state)
            self.assertIsNone(self.plan.pid)
            self.off.assert_not_called()

    async def test_cancel_during_final_queue_check(self):
        self.complete()
        self.plan.deadline = 0

        async def in_flight(*args):
            resp = await self.client.post('/api/shutdown/cancel', json={'prompt_id': 'unit1'})
            self.assertEqual(resp.status, 200)
            return self.queue

        self.state.upstream.side_effect = in_flight
        await self.plan.check(self.state)
        self.assertIsNone(self.plan.pid)
        self.off.assert_not_called()

    async def test_delete_only_ended_record_and_keep_media(self):
        path = self.state.data_dir / 'jobs' / ('a' * 32 + '.json')
        url = '/api/jobs/delete'
        data = {'prompt_id': 'unit1'}
        for status in ('running', 'queued', 'unknown', 'stop_requested'):
            self.state.save_job({**self.job, 'status': status})
            self.assertEqual((await self.client.post(url, json=data)).status, 409)
        self.assertEqual((await self.client.post(url, json={'prompt_id': 'other'})).status, 404)
        self.assertEqual((await self.client.post(url, json={**data, 'path': 'foo'})).status, 400)
        self.assertTrue(path.exists())
        self.state.register_job(self.job, True)
        self.complete()
        self.assertEqual((await self.client.post(url, json=data)).status, 200)
        self.assertFalse(path.exists())
        self.assertTrue(self.file.exists())
        self.assertIsNone(self.plan.pid)
        listing = await (await self.client.get('/api/jobs')).json()
        self.assertEqual(listing['jobs'], [])

    async def test_video_opt_in_requires_boolean_and_explicit_header(self):
        run = {'timeline': {'global': {'taskType': 't2v'}, 'segments': [{'durationSec': 3, 'prompt': 'test'}]},
               'selection': [0]}
        self.state.upstream.return_value = {'prompt_id': 'video'}
        with patch.object(backend, 'build_prompt', return_value=({}, {'exportMode': 'all'})):
            for value, code in [('true', 400), (1, 400), (True, 403)]:
                resp = await self.client.post('/api/run', json={**run, 'shutdownAfter': value})
                self.assertEqual(resp.status, code)
            self.state.upstream.assert_not_called()
            resp = await self.client.post('/api/run', json=run)
            self.assertEqual(resp.status, 200)
            self.assertIsNone(self.plan.pid)
            resp = await self.client.post('/api/run', json={**run, 'shutdownAfter': True},
                                          headers={'X-Director-Shutdown': 'confirm'})
            self.assertEqual(resp.status, 200)
            self.assertEqual(self.plan.pid, 'video')
            self.off.assert_not_called()

    async def test_windows_request_never_forces_programs_closed(self):
        # Even this adapter test calls only a mock, never shutdown.exe.
        if sys.platform != 'win32':
            self.skipTest('Windows only')
        with patch('power.subprocess.run') as run:
            self.real_shutdown()
            self.assertEqual(run.call_args.args[0][1:], ['/s', '/t', '0'])
