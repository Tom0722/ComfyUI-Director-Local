"""Music packs hold data, not executable graphs. Only local profiles choose a workflow."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import secrets
import uuid
from zipfile import BadZipFile, ZIP_STORED, ZIP_DEFLATED, ZipFile

import aiohttp
from aiohttp import web

from workflow import BASE, validate_graph, schema_fields

PACK_LIMIT = 1024 * 1024
AUDIO_LIMIT = 96 * 1024 * 1024
AUDIO_EXTS = {'.mp3', '.wav', '.flac', '.ogg', '.m4a', '.aac'}
PROFILE_TEMPLATE_LIMIT = 1024 * 1024
YUE2 = 'yue2_3b_int8_convrot.safetensors'
SHEET = 'sheetsage2_bf16.safetensors'
FIELDS = {
    'title': 300, 'style': 800, 'lyrics': 30000, 'language': 80, 'genre': 100,
    'vocal': 100, 'tempo': 100, 'mood': 100,
}
BUILTIN = {
    'yue2-song': {'label': 'YuE2 · 原创', 'mode': 'song', 'builtin': True},
    'yue2-cover': {'label': 'YuE2 · 翻唱', 'mode': 'cover', 'builtin': True},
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


def base_graph(mode, seed):
    def node(kind, **inputs):
        return {'class_type': kind, 'inputs': inputs}
    graph = {
        '1': node('CheckpointLoaderSimple', ckpt_name=YUE2),
        '2': node('YuE2GenerateMusic', clip=['1', 1], style='', lyrics='', abc='',
                  seed=seed, mode='melody' if mode == 'cover' else 'full', max_duration=120,
                  temperature=1.0, top_p=.95, top_k=100, repetition_penalty=1.2),
        '3': node('ConditioningZeroOut', conditioning=['2', 0]),
        '4': node('EmptyYuE2LatentAudio', seconds=['2', 1], batch_size=1),
        '5': node('KSampler', model=['1', 0], positive=['2', 0], negative=['3', 0], latent_image=['4', 0],
                  seed=seed, steps=32, cfg=1.0, sampler_name='dpm_2', scheduler='sgm_uniform', denoise=1.0),
        '6': node('VAEDecodeAudio', samples=['5', 0], vae=['1', 2]),
        '7': node('SaveAudioMP3', audio=['6', 0], filename_prefix='', quality='320k'),
    }
    bindings = {'style': ['2', 'style'], 'lyrics': ['2', 'lyrics'], 'durationSec': ['2', 'max_duration'],
                'outputPrefix': ['7', 'filename_prefix']}
    if mode == 'cover':
        graph.update({'8': node('LoadAudio', audio=''), '9': node('AudioEncoderLoader', audio_encoder_name=SHEET),
                      '10': node('SheetSage2AudioToABC', audio_encoder=['9', 0], audio=['8', 0], mode='melody')})
        graph['2']['inputs']['abc'] = ['10', 0]
        bindings['referenceAudio'] = ['8', 'audio']
    return graph, bindings


def profiles(directory: Path) -> dict:
    found = dict(BUILTIN)
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob('*.json'))[:32]:
        if (not re.fullmatch(r'[A-Za-z0-9_-]{1,50}', path.stem) or path.stem in found
                or path.is_symlink() or not path.is_file() or path.stat().st_size > PROFILE_TEMPLATE_LIMIT):
            continue
        try:
            value = json.loads(path.read_text(encoding='utf-8-sig'))
            if (not isinstance(value, dict) or value.get('version') != 1 or value.get('mode') not in ('song', 'cover')
                    or not isinstance(value.get('label'), str) or not value['label'].strip() or len(value['label']) > 80
                    or not isinstance(value.get('graph'), dict) or not isinstance(value.get('bindings'), dict)):
                continue
            found[path.stem] = {'label': value['label'], 'mode': value['mode'], 'graph': value['graph'], 'bindings': value['bindings']}
        except (ValueError, OSError, UnicodeError):
            continue
    return found


def allowed_options(spec):
    if not spec:
        return ()
    kind = spec[0]
    if isinstance(kind, list):
        return kind
    if kind == 'COMBO' and len(spec) > 1:
        return spec[1].get('options', [])
    return ()


def build_graph(song: dict, profile: dict, run_id: str, info: dict, reference='', seed=None) -> dict:
    if song['mode'] != profile['mode']:
        raise ValueError('音乐包与工作流创作类型不匹配')
    if not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('无效任务编号')
    seed = secrets.randbits(48) if seed is None else seed
    if profile.get('builtin'):
        graph, bindings = base_graph(song['mode'], seed)
    else:
        graph, bindings = deepcopy(profile['graph']), profile['bindings']
    if not 1 <= len(graph) <= 180 or any(not re.fullmatch(r'[\w:-]{1,64}', k) or not isinstance(n, dict)
                                         or not isinstance(n.get('inputs'), dict) or not isinstance(n.get('class_type'), str)
                                         for k, n in graph.items()):
        raise ValueError('本地工作流必须为 ComfyUI API 格式')
    required = {'style', 'lyrics', 'outputPrefix'}
    if song['mode'] == 'cover':
        if not reference:
            raise ValueError('翻唱需要选择本地原曲')
        required.add('referenceAudio')
    values = {'style': song['style'], 'lyrics': song['lyrics'], 'durationSec': song['durationSec'],
              'referenceAudio': reference, 'seed': seed, 'outputPrefix': 'yundao_music/' + run_id + '/song'}
    if not required <= bindings.keys() or set(bindings) - values.keys() or ('referenceAudio' in bindings and not reference):
        raise ValueError('本地工作流缺少参数映射或包含未知映射')
    missing = sorted({node['class_type'] for node in graph.values()} - info.keys())
    if missing:
        raise ValueError('当前 ComfyUI 缺少节点：' + '、'.join(missing[:10]))
    if profile.get('builtin'):
        dependencies = [('CheckpointLoaderSimple', 'ckpt_name', YUE2)]
        if song['mode'] == 'cover':
            dependencies.append(('AudioEncoderLoader', 'audio_encoder_name', SHEET))
        models = [model for kind, key, model in dependencies
                  if model not in allowed_options(schema_fields(info[kind]).get(key, []))]
        if models:
            raise ValueError('本地未安装音乐模型：' + '、'.join(models))
    targets = set()
    for key, target in bindings.items():
        if not isinstance(target, list) or len(target) != 2 or not all(isinstance(x, str) for x in target):
            raise ValueError('工作流参数映射格式无效')
        node_id, field = target
        if (node_id not in graph or field not in graph[node_id]['inputs'] or (node_id, field) in targets
                or field not in schema_fields(info[graph[node_id]['class_type']])):
            raise ValueError('工作流参数未映射到不同的已知输入')
        if key == 'outputPrefix' and (field != 'filename_prefix' or graph[node_id]['class_type'] not in
                                      ('SaveAudio', 'SaveAudioMP3', 'SaveAudioOpus', 'SaveAudioAdvanced')):
            raise ValueError('输出必须映射到支持的 ComfyUI 音频保存节点')
        if key == 'referenceAudio' and graph[node_id]['class_type'] == 'LoadAudio':
            if reference not in allowed_options(schema_fields(info['LoadAudio'])[field]):
                raise ValueError('ComfyUI 未识别本地原曲，请核对输入目录和音频格式')
        graph[node_id]['inputs'][field] = values[key]
        targets.add((node_id, field))
    # Avoid unexpected output destinations from trusted-but-misconfigured profiles.
    for node_id, node in graph.items():
        if info[node['class_type']].get('output_node') and node['class_type'] not in ('PreviewAudio','PreviewAny'):
            if [node_id,'filename_prefix'] != bindings['outputPrefix']:
                raise ValueError('音乐工作流只允许一个受控的保存节点与预览节点')
    validate_graph(graph, info)
    return graph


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
    found = profiles(state.data_dir / 'music_profiles')
    return web.json_response({'profiles': [{'id': key, 'label': p['label'], 'mode': p['mode'],
                    'duration': bool(p.get('builtin') or 'durationSec' in p.get('bindings', {}))}
                   for key, p in found.items()]})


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
        if not isinstance(data, dict) or set(data) != {'id', 'profileId'} or not all(isinstance(x, str) for x in data.values()):
            raise ValueError('仅接受已导入音乐包和本地工作流标识')
        song = state.music_imports.get(data['id'])
        profile = profiles(state.data_dir / 'music_profiles').get(data['profileId'])
        if not song or not profile or profile['mode'] != song['mode']:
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
        state.save_job(job)
        listener.attach(pid)
    return web.json_response({'prompt_id': pid, 'status': 'queued'})
