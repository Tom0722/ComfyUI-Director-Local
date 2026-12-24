"""One-shot, in-memory Windows shutdown plan. No OS timer survives the launcher."""
import asyncio
import math
import os
from pathlib import Path
import subprocess
import time

from aiohttp import web


def shutdown_option(request, data):
    enabled = data.pop('shutdownAfter', False)
    if type(enabled) is not bool:
        raise ValueError('自动关机选项必须为布尔值')
    # A plain cross-site form or imported pack cannot opt into powering off.
    if enabled and request.headers.get('X-Director-Shutdown') != 'confirm':
        raise web.HTTPForbidden(text='请在本地提交弹窗确认自动关机')
    return enabled


def shutdown_windows():
    if os.name != 'nt':
        raise OSError('需要 Windows')
    # The cancellable countdown is in our process. /t > 0 implies /f on Windows.
    exe = Path(os.environ['SystemRoot']) / 'System32' / 'shutdown.exe'
    subprocess.run([str(exe), '/s', '/t', '0'], check=True, timeout=10,
                   creationflags=subprocess.CREATE_NO_WINDOW)


class ShutdownPlan:
    def __init__(self):
        self.pid = None
        self.deadline = None
        self.message = ''

    def reset(self, pid=None, message=''):
        self.pid = pid
        self.deadline = None
        self.message = message

    def public(self):
        remaining = None if self.deadline is None else max(0, math.ceil(self.deadline - time.monotonic()))
        return {'prompt_id': self.pid, 'seconds': remaining, 'message': self.message}

    async def check(self, state):
        """Only the backend monitor can advance the plan, never a browser poll."""
        pid = self.pid
        if not pid:
            return
        job = state.jobs.get(pid)
        if not job or job['status'] not in ('queued', 'running', 'completed'):
            self.reset(message='任务未成功完成或状态不明，已取消自动关机。')
            return
        if (state.lock.locked() or state.refresh_lock.locked() or
                any(j['status'] not in ('completed', 'error', 'cancelled') for j in state.jobs.values())):
            self.deadline = None
            return
        # Do not hold a lock during the network call: cancellation must always work.
        queue = await asyncio.wait_for(state.upstream('GET', '/queue'), timeout=5)
        if self.pid != pid:
            return
        if state.lock.locked() or state.refresh_lock.locked() or any(
                queue.get(key) != [] for key in ('queue_running', 'queue_pending')):
            self.deadline = None
            return
        output = state.checked_output(job)
        if not output.get('audios' if job.get('kind') == 'music' else 'videos'):
            self.reset(message='未找到本次任务的输出文件，已取消自动关机。')
            return
        now = time.monotonic()
        if self.deadline is None:
            self.deadline = now + 60
        elif now >= self.deadline:
            self.reset(message='已向 Windows 请求关机。')
            try:
                await asyncio.to_thread(shutdown_windows)
            except (OSError, subprocess.SubprocessError, KeyError):
                if not self.pid:
                    self.message = 'Windows 关机请求失败，请手动关机。'
