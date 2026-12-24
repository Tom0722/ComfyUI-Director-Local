"""Music packs hold data, not executable graphs. Only local profiles choose a workflow."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import uuid
from zipfile import BadZipFile, ZIP_STORED, ZIP_DEFLATED, ZipFile

import aiohttp
from aiohttp import web

from workflow import BASE
from power import shutdown_option
from music_workflows import BUILTIN, PROFILE_TEMPLATE_LIMIT, build_graph, builtin_graph, public_item

PACK_LIMIT = 1024 * 1024
AUDIO_LIMIT = 96 * 1024 * 1024
AUDIO_EXTS = {'.mp3', '.wav', '.flac', '.ogg', '.m4a', '.aac'}
FIELDS = {
    'title': 300, 'style': 800, 'lyrics': 30000, 'language': 80, 'genre': 100,
    'vocal': 100, 'tempo': 100, 'mood': 100,
}

def read_pack(raw: bytes) -> dict:
    if len(raw) > PACK_LIMIT:
        raise ValueError('音乐包超过 1 MiB')
    try:
        with ZipFile(io.BytesIO(raw)) as archive:
            expected = {'pack.json', 'music/style.txt', 'music/lyrics.txt'}
            infos = archive.infolist()
            if (not 1 <= len(infos) <= len(expected)
                    or len({m.filename for m in infos}) != len(infos)
                    or any(m.filename not in expected or m.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                           or m.flag_bits & 1 for m in infos)
                    or sum(m.file_size for m in infos) > PACK_LIMIT):
                raise ValueError('音乐包包含额外文件、重复文件或无法读取的压缩内容')
            content = json.loads(archive.read('pack.json').decode('utf-8'))
    except (BadZipFile, UnicodeError, RuntimeError, KeyError, OSError, RecursionError) as exc:
        raise ValueError('无法读取音乐包，请从云导台重新下载') from exc
    if not isinstance(content, dict) or set(content) - {'format','formatVersion','id','createdAt','projectVersion','song'} or content.get('format') != 'yundao-music-pack' or type(content.get('formatVersion')) is not int or content['formatVersion'] != 1:
        raise ValueError('不支持的音乐包格式，请选择云导台导出的 .musicpack.zip')
    song = content.get('song')
    if not isinstance(song, dict) or song.get('mode') not in ('song', 'cover'):
        raise ValueError('音乐包缺少有效的创作类型')
    allowed = {'mode', 'durationSec', 'reference', 'instruments', *FIELDS}
    if set(song) - allowed:
        raise ValueError('音乐包含未定义字段')
    for name, limit in FIELDS.items():
        value = song.get(name, '')
        if not isinstance(value, str) or len(value) > limit or '\0' in value:
            raise ValueError('音乐包文本数据无效')
    seconds = song.get('durationSec')
    instruments = song.get('instruments', [])
    if (not all(song.get(k, '').strip() for k in ('title', 'style', 'lyrics'))
            or type(seconds) is not int or not 30 <= seconds <= 900
            or song.get('reference') != ('local-audio' if song['mode'] == 'cover' else 'none')
            or not isinstance(instruments, list) or len(instruments) > 6
            or not all(isinstance(x, str) and x.strip() and len(x) <= 80 for x in instruments)):
        raise ValueError('音乐包缺少歌名、风格、歌词或有效参数')
    return song


async def import_music(request):
    state = request.app['state']
    size=request.content_length
    if size is None or not 0 < size <= PACK_LIMIT:
        raise ValueError('请选择小于 1 MiB 的 .musicpack.zip 文件')
    raw=await request.content.readexactly(size)
    if not raw:
        raise ValueError('请选择小于 1 MiB 的 .musicpack.zip 文件')
    song = read_pack(raw)
    key = hashlib.sha256(raw).hexdigest()
    if len(state.music_imports) >= 24 and key not in state.music_imports:
        state.music_imports.pop(next(iter(state.music_imports)))
    state.music_imports[key] = song
    return web.json_response({'id': key, 'song': song})


async def list_music_profiles(request):
    state = request.app['state']
    info = await state.upstream('GET', '/object_info')
    items = await asyncio.to_thread(lambda: [public_item(p) for p in state.catalog.load(info)])
    return web.json_response({'profiles': items, 'folder': str(state.catalog.folder)})


async def manage_music(request):
    state = request.app['state']
    action = request.match_info['action']
    if request.content_type != 'application/json' or request.headers.get('Content-Encoding'):
        raise ValueError('仅接受本地 JSON 请求')
    size = request.content_length
    if size is None or not 0 < size <= PROFILE_TEMPLATE_LIMIT:
        raise ValueError('请选择不超过 1 MiB 的工作流文件')
    raw = await request.content.readexactly(size)
    if action == 'open-folder':
        os.startfile(str(state.catalog.ensure_folder()))
    elif action == 'upload':
        state.catalog.upload(request.query.get('name'), raw)
    elif action == 'bindings':
        info = await state.upstream('GET', '/object_info')
        state.catalog.save(json.loads(raw), info)
    return web.json_response({'ok': True})


async def export_builtin(request):
    key = request.match_info['key']
    if key not in BUILTIN:
        raise ValueError('只能导出内置工作流')
    graph, _ = builtin_graph(BUILTIN[key]['mode'], BUILTIN[key].get('variant', 'optimized'), 0)
    return web.json_response(graph, headers={'Content-Disposition': f'attachment; filename="{key}.json"'})


async def spool_ref(part, path):
    ext = Path(part.filename or '').suffix.lower()
    if ext not in AUDIO_EXTS:
        raise ValueError('原曲格式不支持，请使用 MP3、WAV、FLAC、OGG、M4A 或 AAC')
    name = path.name + ext
    final = path.with_name(name)
    size, head = 0, b''
    try:
        with final.open('xb') as out:
            while chunk := await part.read_chunk(128 * 1024):
                size += len(chunk)
                if size > AUDIO_LIMIT:
                    raise ValueError('本地原曲超过 96 MiB')
                if not head:
                    head = chunk[:24]
                out.write(chunk)
        if not (head.startswith((b'ID3', b'fLaC', b'OggS')) or head[:4] == b'RIFF' and head[8:12] == b'WAVE'
                or head[4:8] == b'ftyp' or len(head) >= 2 and head[0] == 255 and head[1] & 224 == 224):
            raise ValueError('原曲文件无有效音频文件头')
        return final
    except BaseException:
        final.unlink(missing_ok=True)
        raise


async def run_music(request):
    state = request.app['state']
    async with state.lock:
        if sum(j['status'] not in ('completed', 'error', 'cancelled') for j in state.jobs.values()) >= 20:
            raise web.HTTPTooManyRequests(text='本地未完成任务已达 20 个，请等待完成')
        if request.content_type != 'multipart/form-data':
            raise ValueError('请从音乐制作工作区提交')
        if request.content_length and request.content_length > AUDIO_LIMIT + 128 * 1024:
            raise ValueError('请求超过本地音频大小限制')
        run_id = uuid.uuid4().hex
        form = await request.multipart()
        args = await form.next()
        if args is None or args.name != 'request' or args.filename:
            raise ValueError('缺少音乐生成参数')
        raw = await args.read_chunk(4096)
        if not args.at_eof():
            raise ValueError('音乐生成参数过长')
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('无效音乐请求')
        shutdown_after = shutdown_option(request, data)
        if (set(data) - {'trustedRevision'} != {'id', 'profileId'}
                or not all(isinstance(x, str) for x in data.values())):
            raise ValueError('仅接受已导入音乐包和本地工作流标识')
        song = state.music_imports.get(data['id'])
        if not song:
            raise ValueError('请重新导入音乐包并选择匹配的本地工作流')
        part = await form.next()
        ref = None
        submitted = False
        try:
            if song['mode'] == 'cover':
                if part is None or part.name != 'original' or not part.filename:
                    raise ValueError('翻唱需要选择本地原曲')
                root = (BASE / 'ComfyUI/input').resolve()
                root.mkdir(parents=True, exist_ok=True)
                ref = await spool_ref(part, root / ('yundao_music_' + run_id))
                if await form.next() is not None:
                    raise ValueError('包含额外输入文件')
            elif part is not None:
                raise ValueError('原创工作流不接收原曲')
            info = await state.upstream('GET', '/object_info')
            profile = state.catalog.lookup(data['profileId'], info)
            if profile.get('error'):
                raise ValueError(profile['error'])
            if not profile['builtin'] and data.get('trustedRevision') != profile['revision']:
                raise ValueError('工作流或参数映射已变化，请刷新工作流后重新提交')
            graph = build_graph(song, profile, run_id, info, ref.name if ref else '')
            listener = await state.realtime.prepare(run_id)
            try:
                submitted = True
                response = await state.upstream('POST', '/prompt', json={'prompt': graph, 'client_id': 'cloud_' + run_id})
                pid = response.get('prompt_id')
                if not isinstance(pid, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', pid):
                    raise web.HTTPBadGateway(text='提交结果待确认：请先检查 ComfyUI 队列，不要重复运行')
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                await state.realtime.remove(run_id)
                raise web.HTTPBadGateway(text='提交结果待确认：请先检查 ComfyUI 队列，不要重复运行') from exc
            except BaseException:
                await state.realtime.remove(run_id)
                raise
        except BaseException:
            if ref and not submitted:
                ref.unlink(missing_ok=True)
            raise
        job = {'prompt_id': pid, 'local_id': run_id, 'kind': 'music', 'title': song['title'],
               'status': 'queued', 'created_at': datetime.now(timezone.utc).isoformat(),
               'output_subfolder': 'yundao_music/' + run_id, 'videos': [], 'audios': [],
               'music_reference': ref.name if ref else '', 'report': '', 'logs': ['音乐任务已提交，等待本地 ComfyUI']}
        state.register_job(job, shutdown_after)
        listener.attach(pid)
    return web.json_response({'prompt_id': pid, 'status': 'queued'})
