"""Local music workflow discovery and conversion. Never executes imported graphs."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import uuid

from workflow import canvas_to_prompt, schema_fields, validate_graph, WORKFLOW

SAVERS = ('SaveAudio', 'SaveAudioMP3', 'SaveAudioOpus', 'SaveAudioAdvanced')
MUSIC_FOLDER = '音乐工作流'
PROFILE_TEMPLATE_LIMIT = 1024 * 1024
YUE2 = 'yue2_3b_int8_convrot.safetensors'
SHEET = 'sheetsage2_bf16.safetensors'
BUILTIN = {
    'yue2-official-song': {'label': 'YuE2 · 原创 · 官流', 'mode': 'song', 'variant': 'official', 'builtin': True},
    'yue2-optimized-song': {'label': 'YuE2 · 原创 · 优化流', 'mode': 'song', 'variant': 'optimized', 'builtin': True},
    'yue2-official-cover': {'label': 'YuE2 · 翻唱 · 官流', 'mode': 'cover', 'variant': 'official', 'builtin': True},
    'yue2-optimized-cover': {'label': 'YuE2 · 翻唱 · 优化流', 'mode': 'cover', 'variant': 'optimized', 'builtin': True},
}

# The official variants are embedded API graphs from the ComfyUI YuE2 blueprints.
# They are immutable package data; user workflow folders are not required at runtime.
OFFICIAL_GRAPHS = {
    'song': {
        '10': {'inputs': {'filename_prefix': 'audio/YuE2', 'format': 'flac', 'audio': ['53', 0]},
               'class_type': 'SaveAudioAdvanced',
               '_meta': {'title': '保存音频（高级）', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '42': {'inputs': {'ckpt_name': 'yue2_3b_int8_convrot.safetensors'},
               'class_type': 'CheckpointLoaderSimple',
               '_meta': {'title': 'Checkpoint加载器（简易）', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '43': {'inputs': {'style': ['55', 0],
                          'lyrics': ['56', 0],
                          'seed': ['54', 0],
                          'mode': 'full',
                          'max_abc_tokens': 8192,
                          'temperature': 0.7,
                          'top_p': 0.9,
                          'top_k': 30,
                          'repetition_penalty': 1.005,
                          'penalty_window': 100,
                          'clip': ['42', 1]},
               'class_type': 'YuE2GenerateABC',
               '_meta': {'title': 'YuE2 生成 ABC', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '44': {'inputs': {'source': ['45', 0]},
               'class_type': 'PreviewAny',
               '_meta': {'title': '预览任意', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '45': {'inputs': {'switch': ['48', 0], 'on_false': ['46', 0], 'on_true': ['43', 0]},
               'class_type': 'ComfySwitchNode',
               '_meta': {'title': '切换', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '46': {'inputs': {'value': ''},
               'class_type': 'PrimitiveString',
               '_meta': {'title': 'Text (Empty ABC)', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '47': {'inputs': {'style': ['55', 0],
                          'lyrics': ['56', 0],
                          'abc': ['44', 0],
                          'seed': ['54', 0],
                          'mode': 'full',
                          'max_duration': ['57', 0],
                          'temperature': 1,
                          'top_p': 0.95,
                          'top_k': 100,
                          'repetition_penalty': 1.2,
                          'cfg_scale': 1,
                          'clip': ['42', 1]},
               'class_type': 'YuE2GenerateMusic',
               '_meta': {'title': 'YuE2 生成音乐', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '48': {'inputs': {'value': True},
               'class_type': 'PrimitiveBoolean',
               '_meta': {'title': 'Boolean (ABC planning)', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '49': {'inputs': {'conditioning': ['47', 0]},
               'class_type': 'ConditioningZeroOut',
               '_meta': {'title': '条件零化', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '50': {'inputs': {'source': ['47', 1]},
               'class_type': 'PreviewAny',
               '_meta': {'title': '预览任意', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '51': {'inputs': {'seed': ['54', 0],
                          'steps': 32,
                          'cfg': 1,
                          'sampler_name': 'dpm_2',
                          'scheduler': 'sgm_uniform',
                          'denoise': 1,
                          'model': ['42', 0],
                          'positive': ['47', 0],
                          'negative': ['49', 0],
                          'latent_image': ['52', 0]},
               'class_type': 'KSampler',
               '_meta': {'title': 'K采样器', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '52': {'inputs': {'seconds': ['47', 1], 'batch_size': 1},
               'class_type': 'EmptyYuE2LatentAudio',
               '_meta': {'title': '空 YuE2 潜空间音频', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '53': {'inputs': {'samples': ['51', 0], 'vae': ['42', 2]},
               'class_type': 'VAEDecodeAudio',
               '_meta': {'title': 'VAE解码（音频）', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '54': {'inputs': {'seed': 0},
               'class_type': 'SeedNode',
               '_meta': {'title': '种子', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '55': {'inputs': {'value': ''},
               'class_type': 'PrimitiveStringMultiline',
               '_meta': {'title': '风格', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '56': {'inputs': {'value': ''},
               'class_type': 'PrimitiveStringMultiline',
               '_meta': {'title': '歌词', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
        '57': {'inputs': {'value': 120},
               'class_type': 'PrimitiveFloat',
               '_meta': {'title': '时长', 'cnr_id': 'comfy-core', 'ver': '0.45.0'}},
    },
    'cover': {
        '10': {'class_type': 'SaveAudioAdvanced',
               'inputs': {'filename_prefix': 'audio/YuE2_cover', 'format': 'flac', 'audio': ['53', 0]}},
        '45': {'class_type': 'LoadAudio', 'inputs': {'audio': ''}},
        '47': {'class_type': 'CheckpointLoaderSimple',
               'inputs': {'ckpt_name': 'yue2_3b_int8_convrot.safetensors'}},
        '48': {'class_type': 'YuE2GenerateMusic',
               'inputs': {'style': ['58', 0],
                          'lyrics': ['59', 0],
                          'abc': ['57', 0],
                          'seed': ['54', 0],
                          'mode': 'melody',
                          'max_duration': ['61', 0],
                          'temperature': 1,
                          'top_p': 0.95,
                          'top_k': 100,
                          'repetition_penalty': 1.2,
                          'cfg_scale': 1,
                          'clip': ['47', 1]}},
        '49': {'class_type': 'ConditioningZeroOut', 'inputs': {'conditioning': ['48', 0]}},
        '50': {'class_type': 'PreviewAny', 'inputs': {'source': ['48', 1]}},
        '51': {'class_type': 'KSampler',
               'inputs': {'seed': ['54', 0],
                          'steps': 32,
                          'cfg': 1,
                          'sampler_name': 'dpm_2',
                          'scheduler': 'sgm_uniform',
                          'denoise': 1,
                          'model': ['47', 0],
                          'positive': ['48', 0],
                          'negative': ['49', 0],
                          'latent_image': ['52', 0]}},
        '52': {'class_type': 'EmptyYuE2LatentAudio', 'inputs': {'seconds': ['48', 1], 'batch_size': 1}},
        '53': {'class_type': 'VAEDecodeAudio', 'inputs': {'samples': ['51', 0], 'vae': ['47', 2]}},
        '54': {'class_type': 'SeedNode', 'inputs': {'seed': 0}},
        '55': {'class_type': 'SheetSage2AudioToABC',
               'inputs': {'mode': 'melody', 'audio_encoder': ['56', 0], 'audio': ['45', 0]}},
        '56': {'class_type': 'AudioEncoderLoader',
               'inputs': {'audio_encoder_name': 'sheetsage2_bf16.safetensors'}},
        '57': {'class_type': 'PreviewAny', 'inputs': {'source': ['55', 0]}},
        '58': {'class_type': 'PrimitiveStringMultiline', 'inputs': {'value': ''}},
        '59': {'class_type': 'PrimitiveStringMultiline', 'inputs': {'value': ''}},
        '61': {'class_type': 'PrimitiveFloat', 'inputs': {'value': 120}},
    },
}


def builtin_graph(mode, variant, seed=0):
    if variant == 'official':
        graph = deepcopy(OFFICIAL_GRAPHS[mode])
        bindings = {
            'song': {'style': ['55', 'value'], 'lyrics': ['56', 'value'], 'durationSec': ['57', 'value'],
                     'seed': ['54', 'seed'], 'outputPrefix': ['10', 'filename_prefix']},
            'cover': {'style': ['58', 'value'], 'lyrics': ['59', 'value'], 'durationSec': ['61', 'value'],
                      'seed': ['54', 'seed'], 'referenceAudio': ['45', 'audio'],
                      'outputPrefix': ['10', 'filename_prefix']},
        }[mode]
        graph['54']['inputs']['seed'] = seed
        return graph, bindings
    return base_graph(mode, seed)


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


def allowed_options(spec):
    if not spec:
        return ()
    kind = spec[0]
    if isinstance(kind, list):
        return kind
    if kind == 'COMBO' and len(spec) > 1:
        return spec[1].get('options', [])
    return ()


def build_graph(song: dict, profile: dict, run_id: str, info: dict, reference='', seed=None, *, preflight=False) -> dict:
    if song['mode'] != profile['mode']:
        raise ValueError('音乐包与工作流创作类型不匹配')
    if not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('无效任务编号')
    seed = secrets.randbits(48) if seed is None else seed
    if profile.get('builtin'):
        graph, bindings = builtin_graph(song['mode'], profile.get('variant', 'optimized'), seed)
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
        missing = required - bindings.keys()
        if missing:
            labels = {'style': '风格', 'lyrics': '歌词', 'referenceAudio': '原曲', 'outputPrefix': '音频输出'}
            raise ValueError('请手动映射：' + '、'.join(labels[k] for k in sorted(missing)))
        raise ValueError('参数映射与创作类型不符')
    missing = sorted({node['class_type'] for node in graph.values()} - info.keys())
    if missing:
        raise ValueError('当前 ComfyUI 缺少节点：' + '、'.join(missing[:10]))
    targets = set()
    for key, target in bindings.items():
        if not isinstance(target, list) or len(target) != 2 or not all(isinstance(x, str) for x in target):
            raise ValueError('工作流参数映射格式无效')
        node_id, field = target
        if (node_id not in graph or field not in graph[node_id]['inputs'] or (node_id, field) in targets
                or field not in schema_fields(info[graph[node_id]['class_type']])):
            raise ValueError('工作流参数未映射到不同的已知输入')
        if key == 'outputPrefix' and (field != 'filename_prefix' or graph[node_id]['class_type'] not in SAVERS):
            raise ValueError('输出必须映射到支持的 ComfyUI 音频保存节点')
        spec = schema_fields(info[graph[node_id]['class_type']])[field]
        if key == 'referenceAudio' and graph[node_id]['class_type'] == 'LoadAudio':
            if not preflight and reference not in allowed_options(spec):
                raise ValueError('ComfyUI 未识别本地原曲，请核对输入目录和音频格式')
        value = values[key]
        # Preflight checks structure, not the length of an arbitrary sample song.
        if preflight and key in ('durationSec', 'seed') and len(spec) > 1:
            value = min(spec[1].get('max', value), max(spec[1].get('min', 0), value))
        graph[node_id]['inputs'][field] = value
        targets.add((node_id, field))
    # Avoid unexpected output destinations from trusted-but-misconfigured profiles.
    for node_id, node in graph.items():
        if info[node['class_type']].get('output_node') and node['class_type'] not in ('PreviewAudio','PreviewAny'):
            if [node_id,'filename_prefix'] != bindings['outputPrefix']:
                raise ValueError('音乐工作流只允许一个受控的保存节点与预览节点')
    if not preflight:
        check_dependencies(graph, info, bindings)
    elif 'referenceAudio' in bindings:
        # Legacy ComfyUI reports upload choices as a literal list, empty before the first upload.
        node_id, field = bindings['referenceAudio']
        kind = graph[node_id]['class_type']
        schema = info[kind]
        if isinstance(schema_fields(schema)[field][0], list):
            schema = deepcopy(schema)
            schema_fields(schema)[field][0].append(reference)
            info = {**info, kind: schema}
    validate_graph(graph, info)
    return graph


def check_dependencies(graph, info, bindings):
    missing = set()
    for key, node in graph.items():
        fields = schema_fields(info[node['class_type']])
        for name, value in node['inputs'].items():
            if not isinstance(value, str) or not value or [key, name] == bindings.get('referenceAudio'):
                continue
            spec = fields.get(name)
            if not spec or not (isinstance(spec[0], list) or spec[0] == 'COMBO'):
                continue
            if value not in allowed_options(spec):
                if name.endswith('_name') or re.search(r'\.(safetensors|gguf|ckpt|pt|pth|onnx|bin)$', value, re.I):
                    missing.add(value[:150])
                else:
                    raise ValueError(f'节点 {key} 的 {name} 不在本机可选项中')
    if missing:
        raise ValueError('缺少模型：' + '、'.join(sorted(missing)))


# Only offer scalar widget inputs; never silently break a connection to another node.
ROLES = {
    'style': ('style', 'styles', 'tags', 'music_style', 'genre', 'caption', 'music_prompt', '风格'),
    'lyrics': ('lyrics', 'lyric', 'lyrics_text', '歌词'),
    'durationSec': ('max_duration', 'duration', 'duration_sec', 'duration_seconds', 'seconds', '时长'),
    'seed': ('seed', 'noise_seed', '种子'),
    'referenceAudio': ('audio', 'reference_audio', 'audio_file', 'audio_path', 'referenceaudio'),
    'outputPrefix': ('filename_prefix',),
}


def mapping_options(graph, info):
    choices = {role: [] for role in ROLES}
    matches = {role: [] for role in ROLES}
    for key, node in graph.items():
        kind = node['class_type']
        specs = schema_fields(info[kind])
        for field, value in node['inputs'].items():
            if field not in specs or isinstance(value, (dict, list)):
                continue
            dtype = specs[field][0]
            target = [key, field]
            if kind in SAVERS and field == 'filename_prefix':
                choices['outputPrefix'].append(target)
            elif (kind == 'LoadAudio' and field == 'audio') or (
                    field in ROLES['referenceAudio'] and (isinstance(dtype, list) or dtype in ('COMBO', 'STRING'))):
                choices['referenceAudio'].append(target)
            elif dtype == 'STRING':
                choices['style'].append(target)
                choices['lyrics'].append(target)
            elif dtype in ('INT', 'FLOAT'):
                choices['durationSec'].append(target)
                if dtype == 'INT':
                    choices['seed'].append(target)

    for key, node in graph.items():
        for field, value in node['inputs'].items():
            for role, names in ROLES.items():
                if field.lower() not in names:
                    continue
                target = [key, field]
                if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str):
                    source = graph.get(value[0], {})
                    if source.get('class_type', '').startswith('Primitive'):
                        target = [value[0], 'value']
                    elif source.get('class_type') == 'SeedNode':
                        target = [value[0], 'seed']
                if target in choices[role] and target not in matches[role]:
                    matches[role].append(target)
    inferred = {role: hits[0] for role, hits in matches.items() if len(hits) == 1}
    return choices, inferred


def parse_json(raw):
    if len(raw) > PROFILE_TEMPLATE_LIMIT:
        raise ValueError('文件超过 1 MiB')
    try:
        value = json.loads(raw.decode('utf-8-sig'))
        # Reject NaN and invalid surrogate pairs before serving any metadata to the browser.
        json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, RecursionError) as exc:
        raise ValueError('无法读取 UTF-8 JSON') from exc
    if not isinstance(value, dict) or not value:
        raise ValueError('工作流必须为非空 JSON 对象')
    return value


def decode(value):
    if 'graph' in value:
        if (value.get('version') != 1 or value.get('mode') not in ('cover', 'song')
                or not isinstance(value.get('label'), str) or not 1 <= len(value['label'].strip()) <= 80
                or not isinstance(value.get('bindings'), dict)):
            raise ValueError('请检查配置的 version、label、mode 和 bindings')
        return '配置', value['graph']
    if 'nodes' in value:
        return '画布', value
    return 'API', value.get('prompt', value)


def describe(fmt, source):
    canvas = fmt == '画布'
    nodes = source.get('nodes') if canvas else source
    if not isinstance(nodes, list if canvas else dict) or not 1 <= len(nodes) <= 180:
        raise ValueError('需要 1–180 个节点的 ComfyUI 画布或 API 工作流')
    types = {}
    for key, node in (enumerate(nodes) if canvas else nodes.items()):
        if not isinstance(node, dict):
            raise ValueError('无效的工作流节点')
        if canvas:
            if node.get('mode', 0) in (2, 4) or node.get('type') in ('Note', 'MarkdownNote'):
                continue
            key = str(node['id'])
        elif not isinstance(node.get('inputs'), dict):
            raise ValueError('API 节点缺少 inputs')
        kind = node.get('type' if canvas else 'class_type')
        if (not re.fullmatch(r'[\w:-]{1,64}', key) or key in types
                or not isinstance(kind, str) or not 1 <= len(kind) <= 180):
            raise ValueError('节点编号或类型无效，请从 ComfyUI 重新导出')
        types[key] = kind
    return types


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checked_json(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError('仅支持本地普通文件')
    with path.open('rb') as stream:
        return stream.read(PROFILE_TEMPLATE_LIMIT + 1)


def check_folder(folder):
    if folder.is_symlink() or folder.resolve() != folder.absolute():
        raise ValueError('工作流目录不能指向其他位置')


class Catalog:
    def __init__(self, data_dir, root=WORKFLOW.parent):
        self.root = root
        self.folder = root / MUSIC_FOLDER
        self.legacy = data_dir / 'music_profiles'
        self.settings = data_dir / 'music_bindings'

    def ensure_folder(self):
        check_folder(self.folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        return self.folder

    def upload(self, name, raw):
        if (not isinstance(name, str) or not re.fullmatch(r'[^<>:"/\\|?*\x00-\x1f]{1,120}\.json', name, re.I)
                or name.startswith(('.', ' ')) or (hasattr(os.path, 'isreserved') and os.path.isreserved(name))):
            raise ValueError('请使用有效的 JSON 文件名，不要包含路径')
        fmt, graph = decode(parse_json(raw))
        describe(fmt, graph)
        path = self.ensure_folder() / name
        try:
            with path.open('xb') as out:
                out.write(raw)
        except FileExistsError as exc:
            raise ValueError('已有同名文件，请重命名或直接刷新工作流') from exc

    def files(self):
        for prefix, folder in [('local', self.folder), ('profile', self.legacy), ('root', self.root)]:
            check_folder(folder)
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob('*.json')):
                if prefix == 'root' and path.name == WORKFLOW.name:
                    continue
                yield prefix + '-' + digest(path.name.encode()), prefix, path

    def load(self, info, only=None):
        for key, meta in BUILTIN.items():
            if only and only != key:
                continue
            graph, bindings = builtin_graph(meta['mode'], meta.get('variant', 'optimized'), 0)
            item = dict(meta, id=key, format='内置', graph=graph, bindings=bindings,
                        nodes={k: n['class_type'] for k, n in graph.items()})
            self.inspect(item, info)
            yield item
        for key, source, path in self.files():
            if only and key != only:
                continue
            item = dict(id=key, label=path.stem, file=path.name, source=source, format='JSON',
                        mode=None, builtin=False, nodes={}, bindings={})
            # Ignore non-music workflows only in the shared ComfyUI root.
            shared = source == 'root' and not re.search('音乐|翻唱|歌曲|music|yue2|ace.?step', path.stem, re.I)
            try:
                raw = checked_json(path)
                value = parse_json(raw)
                fmt, graph = decode(value)
                item.update(format=fmt, nodes=describe(fmt, graph))
                if shared and not any(kind in SAVERS for kind in item['nodes'].values()):
                    continue
                shared = False
                if fmt == '配置':
                    item.update(label=value['label'], mode=value['mode'], bindings=value['bindings'])
                else:
                    item['mode'] = 'cover' if 'LoadAudio' in item['nodes'].values() else 'song'
                item['hash'] = digest(raw)
                self.prepare(item, info, graph)
                self.inspect(item, info)
            except (ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, RecursionError, OverflowError) as exc:
                if shared:
                    continue
                item['error'] = str(exc)[:500] if isinstance(exc, ValueError) else '无法转换该文件，请检查连线或导出 API 格式'
            yield item

    def prepare(self, item, info, graph):
        missing = sorted(set(item['nodes'].values()) - info.keys())
        if missing:
            raise ValueError('缺少节点：' + '、'.join(missing))
        if item['format'] == '画布':
            if graph.get('definitions', {}).get('subgraphs'):
                raise ValueError('含子图，请使用 ComfyUI 导出 API 格式')
            graph = canvas_to_prompt(graph, info)
        item['graph'] = graph
        choices, inferred = mapping_options(graph, info)
        item['choices'] = choices
        if item['format'] != '配置':
            item['bindings'] = inferred
            if 'referenceAudio' in inferred:
                item['mode'] = 'cover'
        changes = self.settings / (item['id'] + '.json')
        if changes.exists():
            check_folder(self.settings)
            saved = parse_json(checked_json(changes))
            if (saved.get('hash') == item['hash'] and saved.get('mode') in ('song', 'cover')
                    and isinstance(saved.get('bindings'), dict)):
                item.update(mode=saved['mode'], bindings=saved['bindings'], manual=True)
        item['revision'] = digest(json.dumps([item['hash'], item['mode'], item['bindings']],
                                              sort_keys=True).encode())

    @staticmethod
    def inspect(item, info):
        try:
            mode = item['mode']
            if not any(kind in SAVERS for kind in item['nodes'].values()):
                raise ValueError('需要一个 SaveAudio、SaveAudioMP3、SaveAudioOpus 或 SaveAudioAdvanced 保存节点')
            check_dependencies(item['graph'], info, item['bindings'])
            song = dict(mode=mode, style='style', lyrics='lyrics', durationSec=120)
            build_graph(song, item, '0'*32, info, 'reference.wav' if mode == 'cover' else '',
                        seed=1, preflight=True)
        except (ValueError, KeyError) as exc:
            item['error'] = str(exc) if isinstance(exc, ValueError) else f'缺少节点：{exc}'

    def lookup(self, key, info):
        if not isinstance(key, str) or not key:
            raise ValueError('缺少工作流编号')
        item = next(self.load(info, key), None)
        if not item:
            raise ValueError('工作流不存在，请刷新列表')
        return item

    def save(self, body, info):
        item = self.lookup(body['id'], info)
        if item['builtin'] or not item.get('revision') or body.get('revision') != item['revision']:
            raise ValueError('工作流已变更或不可编辑，请刷新')
        check_folder(self.settings)
        self.settings.mkdir(parents=True, exist_ok=True)
        path = self.settings / (item['id'] + '.json')
        if body.get('reset') is True:
            path.unlink(missing_ok=True)
            return
        mode, bindings = body['mode'], body['bindings']
        required = {'style', 'lyrics', 'outputPrefix'}
        if mode == 'cover':
            required.add('referenceAudio')
        if (mode not in ('song', 'cover') or not isinstance(bindings, dict) or not required <= bindings.keys()
                or (mode == 'song' and 'referenceAudio' in bindings)
                or any(target not in item['choices'].get(role, []) for role, target in bindings.items())
                or len({tuple(v) for v in bindings.values()}) != len(bindings)):
            raise ValueError('请为必填参数选择互不重复、类型匹配的节点输入')
        temp = path.with_suffix('.' + uuid.uuid4().hex + '.tmp')
        temp.write_text(json.dumps(dict(hash=item['hash'], mode=mode, bindings=bindings)), encoding='utf8')
        temp.replace(path)


def public_item(item):
    return {**{k: v for k, v in item.items() if k not in ('graph', 'hash')},
            'duration': 'durationSec' in item['bindings'], 'ready': 'error' not in item}
