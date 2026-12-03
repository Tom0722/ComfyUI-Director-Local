"""One targeted ComfyUI socket per persisted local job; never broadcast capture."""
from __future__ import annotations

import asyncio
import json
import logging

import aiohttp
from aiohttp import web

LOG = logging.getLogger('cloud_director')
TERMINAL = ('completed', 'error', 'cancelled')
RETRY_MIN = 0.25
RETRY_MAX = 15.0
READY_TIMEOUT = 10


class Listener:
    def __init__(self, owner: Realtime, local_id: str, prompt_id: str | None,
                 node_id: str = '406') -> None:
        self.owner = owner
        self.local_id = local_id
        self.prompt_id = prompt_id
        self.node_id = node_id
        self.bound = None
        self.pending = None
        self.ready = asyncio.Event()
        self.task = asyncio.create_task(self.run())

    @property
    def client_id(self) -> str:
        return 'cloud_' + self.local_id

    def attach(self, prompt_id: str) -> None:
        self.prompt_id = prompt_id
        if self.pending and self.pending[0] == prompt_id:
            self.store(self.pending[1])
        self.pending = None

    def store(self, text: str) -> None:
        state = self.owner.state
        job = state.jobs.get(self.prompt_id)
        if job and job.get('local_id') == self.local_id:
            state.save_job({**job, 'report': text, 'report_source': 'websocket'})

    def event(self, event: dict) -> None:
        kind, data = event.get('type'), event.get('data')
        if not isinstance(data, dict):
            return
        if kind == 'status' and data.get('sid') == self.client_id:
            self.ready.set()
        if kind in ('execution_start', 'executing') and 'prompt_id' in data:
            # A foreign execution explicitly revokes the previous binding.
            self.bound = data['prompt_id'] if isinstance(data['prompt_id'], str) else None
        if kind != 'minimax_director_completion':
            return
        if str(data.get('node_id')) != self.node_id or not isinstance(data.get('text'), str):
            return
        pid = data.get('prompt_id', self.bound)
        if not pid or pid != self.bound:
            return
        if self.prompt_id is None:
            # POST may not have returned yet. Retain only the latest cumulative report.
            self.pending = (pid, data['text'])
        elif pid == self.prompt_id:
            self.store(data['text'])

    async def confirm_queue(self) -> None:
        if not self.prompt_id:
            return
        queue = await self.owner.state.upstream('GET', '/queue')
        for row in queue.get('queue_running', []):
            if (isinstance(row, (list, tuple)) and len(row) > 3
                    and row[1] == self.prompt_id and isinstance(row[3], dict)
                    and row[3].get('client_id') == self.client_id
                    and isinstance(row[2], dict) and self.node_id in row[2]):
                self.bound = self.prompt_id
                return

    async def run(self) -> None:
        delay = RETRY_MIN
        while True:
            self.bound = None
            self.pending = None
            self.ready.clear()
            try:
                state = self.owner.state
                async with state.session.ws_connect(
                        state.comfy_url + '/ws', params={'clientId': self.client_id},
                        heartbeat=30, max_msg_size=16 * 1024 * 1024) as ws:
                    # Reconnect's bare executing/node is not evidence of ownership.
                    await self.confirm_queue()
                    async for message in ws:
                        if message.type == aiohttp.WSMsgType.TEXT:
                            try:
                                value = json.loads(message.data)
                            except ValueError:
                                continue
                            if isinstance(value, dict):
                                self.event(value)
                        elif message.type == aiohttp.WSMsgType.ERROR:
                            break
                        # Binary frames are previews: never decode or parse them.
            except (aiohttp.ClientError, asyncio.TimeoutError, web.HTTPException, ValueError):
                LOG.warning('导演台实时连接暂时不可用；将退避重连（不记录事件正文）')
            self.ready.clear()
            await asyncio.sleep(delay)
            delay = min(delay * 2, RETRY_MAX)


class Realtime:
    def __init__(self, state) -> None:
        self.state = state
        self.listeners = {}

    async def prepare(self, local_id: str) -> Listener:
        listener = self.listeners.get(local_id)
        if listener is None:
            listener = Listener(self, local_id, None)
            self.listeners[local_id] = listener
        try:
            await asyncio.wait_for(listener.ready.wait(), READY_TIMEOUT)
        except BaseException:
            await self.remove(local_id)
            raise
        return listener

    async def remove(self, local_id: str) -> None:
        listener = self.listeners.pop(local_id, None)
        if listener:
            listener.task.cancel()
            await asyncio.gather(listener.task, return_exceptions=True)

    async def sync(self) -> None:
        active = {j['local_id']: j for j in self.state.jobs.values()
                  if j.get('local_id') and j['status'] not in TERMINAL}
        for local_id in list(self.listeners):
            listener = self.listeners[local_id]
            if listener.prompt_id and local_id not in active:
                await self.remove(local_id)
        for local_id, job in active.items():
            if local_id not in self.listeners:
                self.listeners[local_id] = Listener(
                    self, local_id, job['prompt_id'], job.get('director_node_id', '406'))

    async def close(self) -> None:
        await asyncio.gather(*(self.remove(key) for key in list(self.listeners)))
