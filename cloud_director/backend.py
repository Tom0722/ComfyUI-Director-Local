"""Standalone local Director HTTP bridge. Does not import or modify ComfyUI."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import io
import tempfile
import json
import logging
import os
from pathlib import Path
import re
import sys
import time
import uuid
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent))
from realtime import Realtime
from power import ShutdownPlan, shutdown_option
from music import AUDIO_EXTS, import_music, list_music_profiles, run_music, manage_music, export_builtin
from music_workflows import Catalog
from workflow import BASE, build_prompt, prepare_run, relative_path, validate_media_tree

ROOT = Path(__file__).resolve().parent
VERSION = '1.2.0'
UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024
UPLOAD_TIMEOUT = 180
MAX_JSON = 8 * 1024 * 1024
VIDEO_EXTS = {'.mp4', '.webm', '.mov', '.mkv', '.m4v'}
MEDIA_EXTS = VIDEO_EXTS | {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp',
                           '.wav', '.mp3', '.flac', '.ogg', '.m4a', '.aac'}
LOG = logging.getLogger('cloud_director')


class PromptRejected(web.HTTPBadGateway):
    def __init__(self, status: int, payload: object) -> None:
        labels = {
            'required_input_missing': '缺少必填输入',
            'value_not_in_list': '选项不受当前节点支持',
            'invalid_input_type': '输入类型无效',
            'return_type_mismatch': '连线类型不匹配',
            'value_smaller_than_min': '输入低于允许下限',
            'value_bigger_than_max': '输入超过允许上限',
            'bad_linked_input': '输入连线格式无效',
            'custom_validation_failed': '节点自定义校验失败',
            'invalid_dynamic_input': '动态输入无效',
            'dependency_cycle': '存在循环依赖',
            'exception_during_validation': '节点校验异常',
            'exception_during_inner_validation': '上游节点校验异常',
        }
        def identifier(value: object) -> str:
            return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', value) else 'unknown'
        raw = payload.get('node_errors', {}) if isinstance(payload, dict) else {}
        self.node_errors = {}
        lines = []
        for node_id, node in list(raw.items())[:20] if isinstance(raw, dict) else []:
            if not isinstance(node, dict):
                continue
            nid, kind = identifier(node_id), identifier(node.get('class_type'))
            safe_errors = []
            errors = node.get('errors', [])
            for error in errors[:20] if isinstance(errors, list) else []:
                if not isinstance(error, dict):
                    continue
                code = error.get('type')
                code = code if code in labels else 'validation_failed'
                extra = error.get('extra_info', {})
                name = identifier(extra.get('input_name')) if isinstance(extra, dict) else 'unknown'
                safe_errors.append({'type': code, 'input_name': name})
                lines.append(f'节点 {nid} ({kind}) 输入 {name}：{labels.get(code, "校验失败")}')
            self.node_errors[nid] = {'class_type': kind, 'errors': safe_errors}
        text = f'ComfyUI 拒绝请求（HTTP {status}）'
        super().__init__(text=text + ('；' + '；'.join(lines) if lines else '：未提供可安全展示的节点详情，请检查服务日志'))


def media_descriptor(filename: str, subfolder: str = '', type_name: str = 'output') -> dict:
    filename = relative_path(filename)
    subfolder = relative_path(subfolder, empty=True)
    if '/' in filename or Path(filename).suffix.lower() not in MEDIA_EXTS:
        raise ValueError('媒体文件名称或扩展名无效')
    if type_name not in ('input', 'output'):
        raise ValueError('媒体 type 仅支持 input/output')
    values = {'filename': filename, 'subfolder': subfolder, 'type': type_name}
    return {**values, 'url': '/api/media?' + urlencode(values)}


def timeline_media(value: object) -> list[dict]:
    result = []
    if isinstance(value, dict):
        primary = ('imageFile', 'audioFile', 'videoFile', 'image_file', 'audio_file', 'video_file')
        keys = (*primary, 'pairedAudioFile', 'paired_audio_file')
        if not any(value.get(k) for k in primary) and value.get('fileName'):
            keys = (*keys, 'fileName')
        for key in keys:
            if value.get(key):
                rel = relative_path(value[key])
                path = Path(rel)
                sub = value.get('subfolder', '')
                folder = str(path.parent).replace('\\', '/')
                if folder != '.':
                    # Plugin pack paths are already relative to input and also
                    # include redundant subfolder metadata. Do not append twice.
                    sub = folder
                result.append(media_descriptor(path.name, sub, value.get('type') or 'input'))
        for key, child in value.items():
            if key in ('startImage', 'endImage') and isinstance(child, str) and child:
                result.extend(timeline_media({'imageFile': child}))
            else:
                result.extend(timeline_media(child))
    elif isinstance(value, list):
        for child in value:
            result.extend(timeline_media(child))
    return result


def report_text(history: dict) -> str:
    # Only PreviewAny 408 is wired to this Director's report. Never search prompt.
    output = history.get('outputs', {}).get('408', {})
    texts = output.get('text', [])
    if isinstance(texts, str):
        texts = [texts]
    return '\n'.join(t for t in texts if isinstance(t, str))


def job_output(job: dict, output_root: Path) -> dict:
    """Resolve only task-specific, server-owned relative paths; never newest run."""
    root = output_root.resolve()
    local = job.get('local_id', '')
    if not re.fullmatch(r'[a-f0-9]{32}', local):
        return {'output_dir': None, 'output_available': False, 'videos': []}
    sub = job.get('output_subfolder')
    if not sub:
        sub = (f'minimax_seg_export/cloud_{local}_406' if job.get('exportMode') == 'segments'
               else f'cloud_director/{local}')
    sub = relative_path(sub)
    parts = sub.split('/')
    if job.get('kind') == 'music':
        if parts != ['yundao_music', local]:
            raise ValueError('音乐任务目录身份无效')
        target = root / sub
        if target.resolve() != target or not target.is_relative_to(root):
            raise ValueError('音乐输出不能越过受控目录')
        audios = [media_descriptor(p.name, sub) for p in sorted(target.iterdir())
                  if p.is_file() and not p.is_symlink() and p.suffix.lower() in AUDIO_EXTS] if target.is_dir() else []
        return {'output_dir': str(target) if audios else None, 'output_available': bool(audios),
                'output_subfolder': sub, 'audios': audios, 'videos': []}
    valid = (len(parts) == 2 and (
        parts == ['cloud_director', local] or
        (parts[0] == 'minimax_seg_export' and (
            parts[1] == f'cloud_{local}_406' or
            re.fullmatch(r'\d{8}_\d{6}(?:_\d{3})?', parts[1])))))
    if not valid:
        raise ValueError('任务输出目录身份无效')
    target = root / sub
    if target.resolve() != target or not target.is_relative_to(root):
        raise ValueError('任务输出目录越过受控目录或包含链接')
    if not target.is_dir():
        return {'output_dir': None, 'output_available': False, 'videos': []}
    videos = []
    for path in sorted(target.iterdir()):
        if path.suffix.lower() in VIDEO_EXTS and path.is_file():
            if path.resolve().parent != target or path.is_symlink():
                raise ValueError('任务视频越过受控目录')
            videos.append(media_descriptor(path.name, sub))
    return {'output_dir': str(target), 'output_available': True, 'videos': videos,
            'output_subfolder': sub}


def segment_videos(report: str, output_root: Path) -> list[dict]:
    paths = re.findall(r'^Segment mp4 export dir: (.+)$', report, re.MULTILINE)
    if not paths:
        return []
    if len(set(paths)) != 1:
        raise ValueError('本任务报告包含多个导出目录，拒绝混合结果')
    root = output_root.resolve()
    target = Path(paths[0].strip()).resolve()
    base = root / 'minimax_seg_export'
    if (target.parent != base.resolve()
            or not re.fullmatch(r'(?:\d{8}_\d{6}(?:_\d{3})?|cloud_[a-f0-9]{32}_406)', target.name)
            or target.is_symlink() or target.parent.resolve() != root / 'minimax_seg_export'):
        raise ValueError('任务报告的分段导出目录不安全')
    if not target.is_dir():
        return []
    result = []
    # Scan exactly the verified directory from this history, never newest/all runs.
    for path in sorted(target.iterdir()):
        if path.suffix.lower() != '.mp4' or not path.is_file():
            continue
        if path.is_symlink() or path.resolve().parent != target:
            raise ValueError('导出媒体越过受控目录')
        result.append(media_descriptor(path.name, target.relative_to(root).as_posix()))
    return result


def history_result(job: dict, history: dict, output_root: Path) -> dict:
    status = history.get('status', {})
    state = 'completed' if status.get('completed') else 'running'
    error = None
    if status.get('status_str') == 'error':
        state = 'error'
        error = 'ComfyUI 执行失败，请查看现有 ComfyUI 服务控制台'
    if any(isinstance(message, (list, tuple)) and message and message[0] == 'execution_interrupted'
           for message in status.get('messages', [])):
        state, error = 'cancelled', None
    if state == 'running' and job.get('status') == 'stop_requested':
        state = 'stop_requested'
    report = report_text(history)
    videos = []
    if job.get('exportMode') == 'segments':
        videos = segment_videos(report, output_root)
    else:
        output = history.get('outputs', {}).get('411', {})
        for item in output.get('gifs', []) + output.get('videos', []):
            if isinstance(item, dict) and Path(item.get('filename', '')).suffix.lower() in VIDEO_EXTS:
                videos.append(media_descriptor(item['filename'], item.get('subfolder', ''), item.get('type', 'output')))
    logs = list(job.get('logs', []))
    event = {'completed': '历史记录：执行完成', 'error': '历史记录：执行失败',
             'cancelled': '历史记录：执行已停止'}.get(state, '历史记录：执行中')
    if event not in logs:
        logs.append(event)
    # The user-requested report is separate from service logs and error diagnostics.
    result = {**job, 'status': state, 'videos': videos, 'logs': logs[-100:],
              'report': report or job.get('report', '')}
    if job.get('output_subfolder'):
        result.update(job_output(result, output_root))
    if videos and not result.get('output_subfolder'):
        folders = {v['subfolder'] for v in videos if v['type'] == 'output'}
        if len(folders) == 1:
            result.update(job_output({**result, 'output_subfolder': next(iter(folders))}, output_root))
    if state == 'completed' and job.get('kind') == 'music' and not result.get('audios'):
        result.update(status='error', error='工作流已结束但未产生音频，请检查保存节点和 ComfyUI 日志')
    if error:
        result['error'] = error
    return result


def atomic_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding='utf-8')
    temp.replace(path)


class State:
    def __init__(self, data_dir: Path, comfy_url: str, output_root: Path) -> None:
        self.data_dir = data_dir
        self.comfy_url = comfy_url
        self.output_root = output_root
        self.jobs = {}
        self.imports = {}
        self.music_imports = {}
        self.catalog = Catalog(data_dir)
        self.shutdown = ShutdownPlan()
        self.session = None
        self.lock = asyncio.Lock()
        self.refresh_lock = asyncio.Lock()
        self.monitor = None
        self.request_times = {}
        # Jobs belong to this service session. Never restore prior executions.
        self.load()
        self.recover_outputs()
        self.realtime = Realtime(self)

    def recover_outputs(self) -> None:
        """Refresh files for this session's jobs without scanning historical logs."""
        for pid, job in list(self.jobs.items()):
            updated = job
            try:
                output = job_output(updated, self.output_root)
                sub = output.get('output_subfolder')
                if sub and any(other['prompt_id'] != pid and other.get('output_subfolder') == sub
                               for other in self.jobs.values()):
                    continue
                updated = {**updated, **output}
                if updated != job:
                    self.save_job(updated)
            except (OSError, ValueError):
                LOG.warning('任务输出目录尚未通过身份与边界校验（不记录提示词）')

    def limit_request(self, path: str, method: str) -> None:
        if not path.startswith('/api/') or path in ('/api/media', '/api/shutdown/cancel'):
            return
        key = 'write' if method == 'POST' else 'read'
        limit = 12 if key == 'write' else 240
        now = time.monotonic()
        recent = [t for t in self.request_times.get(key, []) if now - t < 60]
        if len(recent) >= limit:
            raise web.HTTPTooManyRequests(text='请求过于频繁，请稍后重试')
        self.request_times[key] = [*recent, now]

    def load(self) -> None:
        for folder, target in (('imports', self.imports),):
            directory = self.data_dir / folder
            if not directory.exists():
                continue
            for path in directory.glob('*.json'):
                if not re.fullmatch(r'[a-f0-9-]+', path.stem):
                    continue
                try:
                    data = json.loads(path.read_text(encoding='utf-8'))
                    target[path.stem] = data
                except (OSError, ValueError, KeyError):
                    LOG.warning('忽略无法读取的本地任务文档 %s', path.name)

    def save_job(self, job: dict) -> None:
        # Local ID is generated before submission; upstream ID is never a filename.
        local_id = job.get('local_id') or uuid.uuid4().hex
        saved = {**job, 'local_id': local_id}
        atomic_json(self.data_dir / 'jobs' / f'{local_id}.json', saved)
        self.jobs[saved['prompt_id']] = saved
        if self.shutdown.pid == saved['prompt_id'] and saved['status'] in ('error', 'cancelled', 'stop_requested', 'unknown'):
            self.shutdown.reset(message='任务失败、已停止或状态不明，已取消自动关机。')

    def checked_output(self, job):
        return job_output(job, self.output_root)

    def register_job(self, job, shutdown_after):
        self.save_job(job)
        # The latest confirmed submission replaces any previous power choice.
        self.shutdown.reset(job['prompt_id'] if shutdown_after else None)

    async def upstream(self, method: str, path: str, *, allow_empty: bool = False, **kwargs) -> dict:
        async with self.session.request(method, self.comfy_url + path, **kwargs) as response:
            if response.status >= 400:
                if method == 'POST' and path == '/prompt':
                    # Never forward details/message/received_value: they can contain prompts.
                    raw = await response.content.read(MAX_JSON + 1)
                    try:
                        payload = json.loads(raw) if len(raw) <= MAX_JSON else {}
                    except ValueError:
                        payload = {}
                    raise PromptRejected(response.status, payload)
                raise web.HTTPBadGateway(text=f'ComfyUI 拒绝请求（HTTP {response.status}），请检查服务日志')
            if allow_empty and response.content_length == 0:
                return {}
            try:
                result = await response.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError) as exc:
                raise web.HTTPBadGateway(text='ComfyUI 返回了无效 JSON') from exc
            if not isinstance(result, dict):
                raise web.HTTPBadGateway(text='ComfyUI 返回格式不正确')
            return result

    async def refresh(self) -> None:
        async with self.refresh_lock:
            self.recover_outputs()
            await self.realtime.sync()
            active = [j for j in self.jobs.values() if j['status'] not in ('completed', 'error', 'cancelled')]
            if not active:
                return
            queue = await self.upstream('GET', '/queue')
            running = {str(v[1]) for v in queue.get('queue_running', [])}
            pending = {str(v[1]) for v in queue.get('queue_pending', [])}
            for job in active:
                pid = job['prompt_id']
                history = await self.upstream('GET', '/history/' + pid)
                # WS can persist a newer report while the HTTP request is in flight.
                job = self.jobs[pid]
                if pid in history:
                    updated = history_result(job, history[pid], self.output_root)
                else:
                    state = 'running' if pid in running else ('queued' if pid in pending else 'unknown')
                    if job['status'] == 'stop_requested':
                        # Only queued deletion is confirmed by absence. Running interruption
                        # needs execution_interrupted history; absence alone is ambiguous.
                        state = ('cancelled' if job.get('stop_kind') == 'queued'
                                 and pid not in running and pid not in pending else 'stop_requested')
                    log = {'running': '队列确认：正在执行', 'queued': '队列确认：等待执行',
                           'stop_requested': '已请求停止，等待队列/历史确认',
                           'cancelled': '队列确认：等待任务已移除',
                           'unknown': '队列与历史暂未找到任务，可能已被移除'}[state]
                    logs = job['logs'] if log in job['logs'] else [*job['logs'], log]
                    updated = {**job, 'status': state, 'logs': logs[-100:]}
                # A reported export directory can belong to only one local job.
                folders = {v['subfolder'] for v in updated['videos'] if v['subfolder'].startswith('minimax_seg_export/')}
                for other in self.jobs.values():
                    if other['prompt_id'] != pid and folders.intersection(v['subfolder'] for v in other.get('videos', [])):
                        raise ValueError('分段目录已属于另一个任务，拒绝串任务')
                self.save_job(updated)
                reference = job.get('music_reference', '')
                if updated['status'] in ('error', 'completed', 'cancelled') and re.fullmatch(r'yundao_music_[a-f0-9]{32}\.(?:mp3|wav|flac|ogg|m4a|aac)', reference):
                    try:
                        (BASE / 'ComfyUI/input' / reference).unlink(missing_ok=True)
                    except OSError:
                        LOG.warning('生成完成后未能清除临时原曲')

    def allowed_media(self) -> set[tuple]:
        videos = [v for job in self.jobs.values() for v in job.get('videos', []) + job.get('audios', [])]
        refs = [v for doc in self.imports.values() for v in timeline_media(doc['timeline'])]
        refs += [v for job in self.jobs.values() for v in job.get('media', [])]
        return {(v['filename'], v['subfolder'], v['type']) for v in videos + refs}


@web.middleware
async def errors_and_origin(request: web.Request, handler) -> web.StreamResponse:
    try:
        # Exact same origin. Also reject DNS-rebinding Host and cross-site fetches.
        host = request.host.split(':', 1)[0]
        if host not in ('127.0.0.1', 'localhost'):
            raise web.HTTPForbidden(text='仅允许本地同源访问')
        origin = request.headers.get('Origin')
        if origin and origin != f'{request.scheme}://{request.host}':
            raise web.HTTPForbidden(text='拒绝外来 Origin，请从本应用页面操作')
        if request.headers.get('Sec-Fetch-Site') == 'cross-site':
            raise web.HTTPForbidden(text='拒绝跨站请求')
        request.app['state'].limit_request(request.path, request.method)
        response = await handler(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Referrer-Policy'] = 'same-origin'
        return response
    except PromptRejected as exc:
        return web.json_response({'error': exc.text, 'node_errors': exc.node_errors}, status=exc.status)
    except web.HTTPException as exc:
        text = exc.text if exc.text and not exc.text.startswith(str(exc.status)) else '请求失败或接口不存在'
        return web.json_response({'error': text}, status=exc.status)
    except (ValueError, TypeError, KeyError, OverflowError) as exc:
        return web.json_response({'error': '请求参数无效：' + str(exc)[:300]}, status=400)
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return web.json_response({'error': '无法连接随包 ComfyUI，请查看启动窗口和日志'}, status=502)
    except Exception:
        LOG.exception('后端请求失败（不记录请求内容）')
        return web.json_response({'error': '后端处理失败，请检查 cloud_director 日志'}, status=500)


async def status_api(request: web.Request) -> web.Response:
    state = request.app['state']
    try:
        await state.upstream('GET', '/system_stats')
        return web.json_response({'app': 'cloud-director', 'version': VERSION, 'package_root': str(BASE.resolve()), 'connected': True, 'comfyUrl': state.comfy_url,
                                  'output_root': str(state.output_root.resolve()),
                                  'inferenceTested': False, 'defaultFrameRate': 24})
    except (aiohttp.ClientError, asyncio.TimeoutError, web.HTTPException):
        return web.json_response({'app': 'cloud-director', 'version': VERSION, 'defaultFrameRate': 24, 'package_root': str(BASE.resolve()), 'connected': False,
                                  'output_root': str(state.output_root.resolve()), 'error': 'ComfyUI 尚未连接'})


async def pack_upstream(state: State, path: str, **kwargs) -> dict:
    """Expose bounded importer diagnostics without changing task error handling."""
    try:
        async with state.session.post(state.comfy_url + path,
                                      # No whole-transfer deadline; retain network idle bounds.
                                      timeout=aiohttp.ClientTimeout(total=None, sock_connect=UPLOAD_TIMEOUT,
                                                                    sock_read=UPLOAD_TIMEOUT),
                                      **kwargs) as response:
            if response.status >= 400:
                detail = (await response.content.read(1024)).decode('utf-8', 'replace').strip()
                raise web.HTTPBadGateway(
                    text=f'ComfyUI 导演包 {path.rsplit("/", 1)[-1]} 失败'
                         f'（HTTP {response.status}）：{detail or "上游拒绝请求"}')
            try:
                result = await response.json(content_type=None)
            except ValueError as exc:
                raise web.HTTPBadGateway(text='ComfyUI 导演包接口返回无效 JSON') from exc
            if not isinstance(result, dict):
                raise web.HTTPBadGateway(text='ComfyUI 导演包接口返回格式不正确')
            return result
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise web.HTTPBadGateway(text=f'ComfyUI 导演包 {path.rsplit("/", 1)[-1]} 连接失败或超时，请重试导入') from exc


async def upload_pack_chunks(state: State, source, size: int) -> dict:
    upload_id = uuid.uuid4().hex
    filename = f'cloud_{upload_id}.zip'
    total = (size + UPLOAD_CHUNK_SIZE - 1) // UPLOAD_CHUNK_SIZE
    source.seek(0)
    for index in range(total):
        form = aiohttp.FormData()
        for key, value in (('upload_id', upload_id), ('filename', filename),
                           ('chunk_index', str(index)), ('total_chunks', str(total))):
            form.add_field(key, value)
        form.add_field('chunk', io.BytesIO(source.read(UPLOAD_CHUNK_SIZE)),
                       filename=filename + '.part', content_type='application/octet-stream')
        uploaded = await pack_upstream(state, '/minimax/director/upload_chunk', data=form)
        if index == total - 1:
            name = uploaded.get('name') or uploaded.get('filename')
            if not isinstance(name, str) or not name:
                raise web.HTTPBadGateway(text='ComfyUI 分块上传未返回完整文件，请重试导入')
            name = relative_path(name)
            subfolder = relative_path(uploaded.get('subfolder') or '', empty=True)
            if '/' in name or not name.lower().endswith('.zip') or uploaded.get('type', 'input') != 'input':
                raise web.HTTPBadGateway(text='ComfyUI 分块上传返回的文件路径无效')
            return {'filename': name, 'subfolder': subfolder, 'type': 'input'}
        if uploaded.get('name') or uploaded.get('filename'):
            raise web.HTTPBadGateway(text='ComfyUI 分块上传提前结束，请重试导入')
    raise ValueError('导演包文件不能为空')


async def spool_pack(reader, source) -> int:
    field = await reader.next()
    if field is None or field.name != 'pack' or not field.filename:
        raise ValueError('缺少 pack 文件字段')
    size = 0
    while chunk := await field.read_chunk(1024 * 1024):
        size += len(chunk)
        source.write(chunk)
    if await reader.next() is not None:
        raise ValueError('只接受一个 pack 文件')
    return size


async def import_api(request: web.Request) -> web.Response:
    state = request.app['state']
    if not request.content_type.startswith('multipart/'):
        raise ValueError('请使用 multipart 字段 pack 上传压缩包')
    # Serialize receiving/spooling too, avoiding multiple concurrent spool files.
    async with state.lock:
        with tempfile.TemporaryFile(mode='w+b', prefix='cloud_pack_') as source:
            size = await spool_pack(await request.multipart(), source)
            uploaded = await upload_pack_chunks(state, source, size)
            result = await pack_upstream(state, '/minimax/director/import_pack', json=uploaded)
        timeline = result.get('timeline')
        if not isinstance(timeline, dict):
            raise web.HTTPBadGateway(text='导入器未返回有效 timeline')
        validate_media_tree(timeline)
        pack_id = uuid.uuid4().hex
        doc = {'timeline': timeline, 'widgets': result.get('widgets', {}),
               'packId': pack_id, 'missing': result.get('missing', [])}
        atomic_json(state.data_dir / 'imports' / f'{pack_id}.json', doc)
        state.imports[pack_id] = doc
    return web.json_response(doc)


def validate_local_media(timeline: dict) -> list[dict]:
    media = timeline_media(timeline)
    for item in media:
        root = (BASE / 'ComfyUI' / item['type']).resolve()
        path = root / item['subfolder'] / item['filename']
        if not path.resolve().is_relative_to(root):
            raise ValueError('素材路径越过 input/output 受控目录')
        if not path.is_file():
            raise ValueError('引用素材不存在，请重新导入完整素材包')
    return media


async def run_api(request: web.Request) -> web.Response:
    if request.content_length and request.content_length > MAX_JSON:
        raise ValueError('运行 JSON 超过 8MB')
    raw = await request.read()
    if len(raw) > MAX_JSON:
        raise ValueError('运行 JSON 超过 8MB')
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise ValueError('运行请求必须为有效 JSON') from exc
    timeline, _, _ = prepare_run(body)
    shutdown_after = shutdown_option(request, body)
    material = validate_local_media(timeline)
    state = request.app['state']
    async with state.lock:
        if sum(j['status'] not in ('completed', 'error', 'cancelled') for j in state.jobs.values()) >= 20:
            raise web.HTTPTooManyRequests(text='本地未完成任务已达 20 个，请等待完成后再提交')
        info = await state.upstream('GET', '/object_info')
        run_id = uuid.uuid4().hex
        graph, settings = build_prompt(body, info, run_id)
        listener = await state.realtime.prepare(run_id)
        try:
            response = await state.upstream('POST', '/prompt', json={'prompt': graph, 'client_id': 'cloud_' + run_id})
            pid = response.get('prompt_id')
            if not isinstance(pid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', pid):
                raise web.HTTPBadGateway(text='ComfyUI 未返回有效任务 ID')
        except BaseException:
            await state.realtime.remove(run_id)
            raise
        job = {'prompt_id': pid, 'local_id': run_id, 'status': 'queued',
               'created_at': datetime.now(timezone.utc).isoformat(),
               'videos': [], 'report': '', 'logs': ['已提交到 ComfyUI，等待真实队列/历史记录'],
               'exportMode': settings['exportMode'], 'media': material}
        state.register_job(job, shutdown_after)
        listener.attach(pid)
    return web.json_response({'prompt_id': pid, 'status': 'queued', 'settings': settings})


async def stop_api(request: web.Request) -> web.Response:
    body = await request.json()
    pid = body.get('prompt_id') if isinstance(body, dict) else None
    if not isinstance(pid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', pid):
        raise ValueError('停止请求必须提供有效 prompt_id')
    state = request.app['state']
    async with state.lock, state.refresh_lock:
        job = state.jobs.get(pid)
        if not job or not job.get('local_id'):
            raise web.HTTPForbidden(text='仅可停止本应用已持久化的任务')
        if state.shutdown.pid == pid:
            state.shutdown.reset(message='已请求停止任务，自动关机已取消。')
        if job['status'] in ('completed', 'error', 'cancelled', 'stop_requested'):
            return web.json_response({'prompt_id': pid, 'status': job['status']})
        queue = await state.upstream('GET', '/queue')
        history = await state.upstream('GET', '/history/' + pid)
        job = state.jobs[pid]
        if pid in history:
            updated = history_result(job, history[pid], state.output_root)
            state.save_job(updated)
            return web.json_response({'prompt_id': pid, 'status': updated['status']})
        running = {str(v[1]) for v in queue.get('queue_running', [])}
        pending = {str(v[1]) for v in queue.get('queue_pending', [])}
        if pid in running:
            # Installed server.py supports prompt_id; never send global interrupt.
            await state.upstream('POST', '/interrupt', json={'prompt_id': pid}, allow_empty=True)
            kind = 'running'
        elif pid in pending:
            await state.upstream('POST', '/queue', json={'delete': [pid]}, allow_empty=True)
            kind = 'queued'
        else:
            raise web.HTTPConflict(text='队列与历史未确认此任务；未停止任何任务，请等待自动更新')
        state.save_job({**job, 'status': 'stop_requested', 'stop_kind': kind})
        return web.json_response({'prompt_id': pid, 'status': 'stop_requested'})


async def open_output_api(request: web.Request) -> web.Response:
    if request.query:
        raise ValueError('仅接受 prompt_id，不接受路径参数')
    raw = await request.content.read(1025)
    if len(raw) > 1024:
        raise ValueError('打开目录请求过长')
    body = json.loads(raw)
    if not isinstance(body, dict) or set(body) != {'prompt_id'}:
        raise ValueError('仅接受 prompt_id，不接受客户端路径')
    pid = body['prompt_id']
    if not isinstance(pid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', pid):
        raise ValueError('无效 prompt_id')
    state = request.app['state']
    async with state.lock:
        job = state.jobs.get(pid)
        if not job or not job.get('local_id'):
            raise web.HTTPForbidden(text='仅可查看本应用已持久化的任务目录')
        output = state.checked_output(job)
        if not output['output_available']:
            raise web.HTTPConflict(text='尚未确认此任务的真实输出目录，未打开任何目录')
        if any(other['prompt_id'] != pid and other.get('output_subfolder') == output['output_subfolder']
               for other in state.jobs.values()):
            raise web.HTTPConflict(text='输出目录归属冲突，未打开任何目录')
        try:
            os.startfile(output['output_dir'])
        except OSError as exc:
            raise web.HTTPServiceUnavailable(text='Windows 无法打开目录，请检查目录是否仍存在') from exc
    return web.json_response({'prompt_id': pid, 'output_dir': output['output_dir'], 'opened': True})


async def job_action_id(request: web.Request) -> str:
    if (request.content_type != 'application/json' or request.query
            or not request.content_length or request.content_length > 1024):
        raise ValueError('仅接受任务编号')
    body = await request.json()
    if (not isinstance(body, dict) or set(body) != {'prompt_id'}
            or not isinstance(body['prompt_id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', body['prompt_id'])):
        raise ValueError('无效任务编号')
    return body['prompt_id']


async def cancel_shutdown(request: web.Request) -> web.Response:
    pid = await job_action_id(request)
    state = request.app['state']
    if state.shutdown.pid != pid:
        raise web.HTTPConflict(text='关机计划已变化，请刷新任务列表')
    state.shutdown.reset()
    return web.json_response({'prompt_id': pid, 'shutdown': state.shutdown.public()})


async def delete_record(request: web.Request) -> web.Response:
    pid = await job_action_id(request)
    state = request.app['state']
    async with state.lock, state.refresh_lock:
        job = state.jobs.get(pid)
        if not job or not re.fullmatch(r'[0-9a-f]{32}', job.get('local_id', '')):
            raise web.HTTPNotFound(text='找不到本次启动的任务记录')
        if job['status'] not in ('completed', 'error', 'cancelled'):
            raise web.HTTPConflict(text='只能删除已结束的任务记录')
        if state.shutdown.pid == pid:
            state.shutdown.reset()
        await state.realtime.remove(job['local_id'])
        # Only remove our own metadata, never media, user files or ComfyUI history.
        path = state.data_dir / 'jobs' / (job['local_id'] + '.json')
        if path.resolve() != path.absolute():
            raise ValueError('任务记录路径不安全')
        path.unlink(missing_ok=True)
        del state.jobs[pid]
    return web.json_response({'prompt_id': pid, 'shutdown': state.shutdown.public()})


async def jobs_api(request: web.Request) -> web.Response:
    state = request.app['state']
    try:
        await state.refresh()
    except (aiohttp.ClientError, asyncio.TimeoutError, web.HTTPException):
        # Retain actual last-known status; never fabricate completion/progress.
        return web.json_response({'jobs': public_jobs(state), 'shutdown': state.shutdown.public(),
                                  'error': 'ComfyUI 暂时不可用，显示最近真实状态'})
    return web.json_response({'jobs': public_jobs(state), 'shutdown': state.shutdown.public()})


def public_jobs(state: State) -> list[dict]:
    keys = ('prompt_id', 'status', 'created_at', 'videos', 'audios', 'title', 'kind', 'logs', 'error', 'output_dir', 'output_available')
    return [{**{k: job[k] for k in keys if k in job}, 'report': job.get('report', '')}
            for job in sorted(state.jobs.values(), key=lambda j: j['created_at'], reverse=True)]


async def media_api(request: web.Request) -> web.StreamResponse:
    state = request.app['state']
    item = media_descriptor(request.query.get('filename', ''), request.query.get('subfolder', ''),
                            request.query.get('type', 'output'))
    if (item['filename'], item['subfolder'], item['type']) not in state.allowed_media():
        raise web.HTTPForbidden(text='媒体不属于本应用已导入素材或本任务结果')
    # Enforce real filesystem containment too; ComfyUI /view can resolve links.
    root = BASE / 'ComfyUI' / item['type']
    path = root / item['subfolder'] / item['filename']
    if not path.resolve().is_relative_to(root.resolve()):
        raise web.HTTPForbidden(text='媒体路径越过受控目录')
    headers = {k: request.headers[k] for k in ('Range', 'If-Range') if k in request.headers}
    params = {k: item[k] for k in ('filename', 'subfolder', 'type')}
    async with state.session.get(state.comfy_url + '/view', params=params, headers=headers) as upstream:
        if upstream.status not in (200, 206, 416):
            raise web.HTTPBadGateway(text='ComfyUI 媒体不可用')
        forwarded = {k: upstream.headers[k] for k in ('Content-Type', 'Content-Length', 'Content-Range',
                      'Accept-Ranges', 'ETag', 'Last-Modified') if k in upstream.headers}
        response = web.StreamResponse(status=upstream.status, headers=forwarded)
        await response.prepare(request)
        async for chunk in upstream.content.iter_chunked(256 * 1024):
            await response.write(chunk)
        await response.write_eof()
        return response


async def static_api(request: web.Request) -> web.Response:
    name = request.match_info.get('name') or 'index.html'
    if name not in ('index.html', 'app.js', 'model.js', 'style.css', 'music.js', 'music.css'):
        raise web.HTTPNotFound(text='页面不存在')
    path = ROOT / 'web' / name
    if not path.is_file():
        raise web.HTTPNotFound(text='前端文件尚未就绪')
    response = web.FileResponse(path)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'")
    return response


async def monitor_jobs(state: State) -> None:
    while True:
        try:
            await state.refresh()
            await state.shutdown.check(state)
        except (aiohttp.ClientError, asyncio.TimeoutError, web.HTTPException, ValueError, OSError):
            if state.shutdown.pid:
                state.shutdown.reset(message='无法确认队列或输出，已取消自动关机。')
            LOG.warning('任务状态暂时无法更新；保留最近真实状态')
        await asyncio.sleep(3)


async def lifecycle(app: web.Application):
    state = app['state']
    state.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180),
                                          auto_decompress=False, trust_env=False)
    state.monitor = asyncio.create_task(monitor_jobs(state))
    try:
        yield
    finally:
        state.shutdown.reset()
        state.monitor.cancel()
        await asyncio.gather(state.monitor, return_exceptions=True)
        await state.realtime.close()
        await state.session.close()


def create_app(*, data_dir: Path | None = None, comfy_url: str = os.environ.get('COMFY_URL', 'http://127.0.0.1:8190'),
               output_root: Path | None = None) -> web.Application:
    # Zero disables aiohttp's body limit; run_api still explicitly bounds JSON.
    app = web.Application(client_max_size=0, middlewares=[errors_and_origin])
    app['state'] = State(data_dir or ROOT / 'data', comfy_url,
                         output_root or BASE / 'ComfyUI/output')
    app.cleanup_ctx.append(lifecycle)
    app.add_routes([web.get('/api/status', status_api), web.post('/api/import', import_api),
                    web.post('/api/open-output', open_output_api),
                    web.post('/api/jobs/delete', delete_record), web.post('/api/shutdown/cancel', cancel_shutdown),
                    web.post('/api/run', run_api), web.post('/api/stop', stop_api), web.get('/api/jobs', jobs_api),
                    web.post('/api/music/import', import_music), web.get('/api/music/profiles', list_music_profiles),
                    web.post('/api/music/{action:upload|bindings|open-folder}', manage_music),
                    web.get('/api/music/export/{key}', export_builtin),
                    web.post('/api/music/run', run_music), web.get('/api/media', media_api), web.get('/', static_api),
                    web.get('/{name:index.html|app.js|model.js|style.css|music.js|music.css}', static_api)])
    return app


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    web.run_app(create_app(), host='127.0.0.1', port=int(os.environ.get('PORT', '8891')), access_log=None)
