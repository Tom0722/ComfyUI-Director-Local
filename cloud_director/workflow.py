"""CPU-only canvas conversion and Director contract validation."""
from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any

BASE = Path(__file__).resolve().parent.parent
WORKFLOW = BASE / 'ComfyUI/user/default/workflows/MiniMax_H3_终极篇-导演台整合版.json'
DEFAULT_SETTINGS = {
    'aspectRatio': '16:9', 'megapixels': 1, 'frameRate': 24,
    'audioMode': 'generate', 'exportMode': 'segments',
    'continuityEnabled': True, 'continuityOverlapFrames': 22,
    'continuityMode': 'guide',
}
TASKS = {'t2v', 'i2v', 'fl2v', 'r2v', 'v2v', 'rv2v', 'mixed'}
WIDGET_KEYS = {'task_type', 'global_prompt', 'cfg', 'seed', 'steps', 'sampler',
               'scheduler', 'shift_video', 'shift_audio', 'ref_max_size',
               'clear_vram_between_segments', 'clear_vram_before_refine',
               'clear_vram_before_face_refine', 'cache_frames_codec',
               'export_source_images', 'export_pre_face_refine',
               'frame_rate', 'width', 'height', 'total_frames', 'control_after_generate'}
MEDIA_KEYS = {'imageFile', 'audioFile', 'videoFile', 'image_file', 'audio_file', 'video_file',
              'fileName', 'pairedAudioFile', 'paired_audio_file', 'previewImageFile', 'preview_image_file'}


def relative_path(value: str, *, empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError('素材路径必须为字符串')
    value = value.replace('\\', '/')
    if not value and empty:
        return ''
    if (not value or value.startswith('/') or any(c in value for c in ':[]<>|?*')
            or any(ord(c) < 32 for c in value)
            or any(p in ('', '.', '..') or p.endswith((' ', '.')) for p in value.split('/'))):
        raise ValueError('素材路径必须是受限的相对路径')
    return value


def validate_media_tree(value: Any, depth: int = 0) -> None:
    if depth > 30:
        raise ValueError('时间轴嵌套过深')
    if isinstance(value, dict):
        for key, item in value.items():
            if key in MEDIA_KEYS and item:
                relative_path(item)
            if key in ('imageB64', 'image_b64') and item:
                raise ValueError('请使用导入包的本地素材，不接受内嵌图片')
            if key in ('startImage', 'endImage') and isinstance(item, str) and item:
                relative_path(item)
            if key == 'subfolder' and item:
                relative_path(item)
            if key == 'type' and item not in ('input', 'output', '', None):
                raise ValueError('素材 type 仅支持 input/output')
            validate_media_tree(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            validate_media_tree(item, depth + 1)


def number(value: Any, low: float, high: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{name} 必须是数字')
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f'{name} 超出允许范围 {low}—{high}')
    return value


def task_key(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError('任务类型无效')
    key = value.split(' ', 1)[0].strip()
    if key not in TASKS:
        raise ValueError('不支持的任务类型')
    return key


def prepare_run(body: dict) -> tuple[dict, dict, dict]:
    if not isinstance(body, dict) or not isinstance(body.get('timeline'), dict):
        raise ValueError('缺少有效时间轴 timeline')
    timeline = copy.deepcopy(body['timeline'])
    segments = timeline.get('segments')
    if not isinstance(segments, list) or not 1 <= len(segments) <= 1000:
        raise ValueError('时间轴需要 1—1000 个分镜')
    selection = body.get('selection')
    if (not isinstance(selection, list) or not selection
            or any(type(i) is not int or not 0 <= i < len(segments) for i in selection)
            or len(set(selection)) != len(selection)):
        raise ValueError('selection 必须是非空、无重复的原零基分镜索引')
    supplied = body.get('settings', {})
    if not isinstance(supplied, dict) or set(supplied) - DEFAULT_SETTINGS.keys():
        raise ValueError('settings 包含未知字段')
    settings = {**DEFAULT_SETTINGS, **supplied}
    if settings['exportMode'] == 'merged':
        settings['exportMode'] = 'all'
    validate_settings(settings)
    widgets = body.get('widgets', {})
    if not isinstance(widgets, dict) or set(widgets) - WIDGET_KEYS:
        raise ValueError('widgets 包含未知或不允许覆盖的字段')
    widgets = copy.deepcopy(widgets)
    global_data = timeline.get('global', {})
    if not isinstance(global_data, dict):
        raise ValueError('global 必须是对象')
    task = task_key(widgets.get('task_type') or global_data.get('taskType') or 'r2v')
    start = 0
    fps = settings['frameRate']
    for seg in segments:
        if not isinstance(seg, dict):
            raise ValueError('分镜必须是对象')
        duration = seg.get('durationSec')
        if duration is None:
            old_fps = widgets.get('frame_rate', 24)
            number(old_fps, 1, 240, '原帧率')
            duration = seg.get('frameCount', seg.get('length', 0)) / old_fps
        number(duration, 0.1, 600, '分镜秒数')
        segment_task = task_key(seg.get('taskType') or seg.get('task_type') or task)
        if settings['audioMode'] == 'source' and segment_task not in ('v2v', 'rv2v'):
            raise ValueError('源声音频仅支持 v2v/rv2v，不能用于生成类分镜')
        if not isinstance(seg.get('prompt', ''), str) or len(seg.get('prompt', '')) > 100000:
            raise ValueError('分镜提示词无效或过长')
        # Generation uses the plugin's 17k+5 rule; source-video editing must
        # preserve source positions rather than ripple into a generated batch.
        if task in ('v2v', 'rv2v'):
            old_fps = widgets.get('frame_rate', 24)
            number(old_fps, 1, 240, '原帧率')
            raw_start = seg.get('start', 0)
            number(raw_start, 0, 100000, '原片起始帧')
            position = round(raw_start / old_fps * fps)
            frames = max(5, round(duration * fps))
            seg.update(durationSec=duration, frameCount=frames, length=frames,
                       start=position, end=position + frames)
            start = max(start, position + frames)
        else:
            n = max(5, round(duration * fps))
            frames = max(22, n + (5 - n % 17) % 17)
            seg.update(durationSec=duration, frameCount=frames, length=frames,
                       start=start, end=start + frames)
            start += frames
    if start > 100000:
        raise ValueError('时间轴总帧数超过 100000')
    validate_media_tree(timeline)
    a, b = map(float, settings['aspectRatio'].split(':'))
    scale = math.sqrt(settings['megapixels'] * 1024 * 1024 / (a * b))
    width, height = (math.floor(r * scale / 32 + 0.5) * 32 for r in (a, b))
    output = timeline.get('output', {})
    if not isinstance(output, dict):
        raise ValueError('output 必须是对象')
    # No arbitrary export/cache paths from imported JSON.
    timeline['output'] = {**output, **settings, 'mode': 'fixed', 'multiple': 32,
                          'width': width, 'height': height, 'longEdge': max(width, height),
                          'maxExportFrames': 0}
    timeline.update(runSelectEnabled=True, runSelection=list(selection), totalFrames=start)
    widgets.update(frame_rate=fps, width=width, height=height,
                   total_frames=start, ref_max_size=max(width, height))
    if 'task_type' not in widgets:
        widgets['task_type'] = task
    return timeline, widgets, settings


def validate_settings(settings: dict) -> None:
    if settings['aspectRatio'] not in ('16:9', '9:16', '1:1', '4:3', '3:4', '21:9'):
        raise ValueError('不支持的画幅比例')
    number(settings['megapixels'], 0.1, 4, '百万像素')
    number(settings['frameRate'], 1, 120, '帧率')
    if settings['audioMode'] not in ('generate', 'source', 'mute'):
        raise ValueError('audioMode 必须是 generate/source/mute')
    if settings['exportMode'] not in ('all', 'segments'):
        raise ValueError('exportMode 必须是 all/segments')
    if settings['continuityMode'] not in ('guide', 'continue'):
        raise ValueError('continuityMode 必须是 guide/continue')
    if type(settings['continuityEnabled']) is not bool:
        raise ValueError('continuityEnabled 必须为布尔值')
    overlap = settings['continuityOverlapFrames']
    if type(overlap) is not int or not 0 <= overlap <= 240:
        raise ValueError('连续性重叠帧数必须为 0—240 的整数')


def schema_fields(schema: dict) -> dict:
    inputs = schema.get('input', {})
    return {**inputs.get('required', {}), **inputs.get('optional', {})}


def widget_values(node: dict, schema: dict) -> dict:
    """Preserve required group defaults; consume UI-only control widgets."""
    values = node.get('widgets_values', [])
    named = node.get('widgets_values_named') or (values if isinstance(values, dict) else {})
    fields = schema_fields(schema)
    result = {}
    cursor = 0
    for name, spec in fields.items():
        kind = spec[0]
        opts = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
        widget = (isinstance(kind, list) or kind in ('STRING', 'INT', 'FLOAT', 'BOOLEAN',
                  'COMBO', 'BDGROUP', 'COMFY_DYNAMICCOMBO_V3')) and not opts.get('forceInput')
        if not widget:
            continue
        if name in named:
            value = named[name]
        elif isinstance(values, list) and cursor < len(values):
            value = values[cursor]
        elif 'default' in opts:
            value = opts['default']
        else:
            continue
        cursor += 1
        # BDGROUP is visually decorative, but required in the live API schema.
        result[name] = opts.get('default', '') if kind == 'BDGROUP' else value
        if opts.get('control_after_generate'):
            cursor += 1
        if kind == 'COMFY_DYNAMICCOMBO_V3':
            option = next((o for o in opts['options'] if o['key'] == value), None)
            if option is None:
                raise ValueError('动态选项无效')
            for child, child_spec in option['inputs'].get('required', {}).items():
                key = f'{name}.{child}'
                result[key] = named[key] if key in named else values[cursor]
                cursor += 1
    if node['type'] == 'VHS_VideoCombine':
        for key in ('pix_fmt', 'crf', 'save_metadata', 'trim_to_audio', 'bitrate', 'megabit'):
            if key in named:
                result[key] = named[key]
    return result


def canvas_to_prompt(canvas: dict, object_info: dict) -> dict:
    nodes = {str(n['id']): n for n in canvas['nodes']}
    links = {l[0]: l for l in canvas['links']}

    def resolve(link_id: int, seen: frozenset = frozenset()) -> list:
        if link_id in seen or link_id not in links:
            raise ValueError('工作流连线循环或丢失')
        link = links[link_id]
        source, slot = nodes[str(link[1])], link[2]
        if source.get('mode', 0) == 4:
            outputs = source.get('outputs', [])
            output_type = outputs[slot].get('type') if slot < len(outputs) else link[5]
            candidates = [i for i in source.get('inputs', [])
                          if i.get('link') is not None and i.get('type') == output_type]
            if not candidates:
                raise ValueError('旁路节点无法按类型重连')
            return resolve(candidates[0]['link'], seen | {link_id})
        if source.get('mode', 0) == 2 or source['type'] in ('Note', 'MarkdownNote'):
            raise ValueError('连线来源不是可执行节点')
        return [str(source['id']), slot]

    graph = {}
    for node_id, node in nodes.items():
        if node.get('mode', 0) in (2, 4) or node['type'] in ('Note', 'MarkdownNote'):
            continue
        schema = object_info.get(node['type'])
        if schema is None:
            raise ValueError(f'ComfyUI 缺少节点类型 {node["type"]}')
        inputs = widget_values(node, schema)
        for inp in node.get('inputs', []):
            if inp.get('link') is not None:
                inputs[inp['name']] = resolve(inp['link'])
        graph[node_id] = {'class_type': node['type'], 'inputs': inputs}
    return graph


def check_value(value: Any, spec: list, name: str) -> None:
    kind = spec[0]
    options = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
    if kind == 'BDGROUP':
        if value != options.get('default', ''):
            raise ValueError(f'{name} 必须使用节点分组默认值')
        return
    if isinstance(kind, list) and value not in kind:
        raise ValueError(f'{name} 的选项不在当前节点支持列表中')
    if kind in ('FLOAT', 'INT'):
        number(value, options.get('min', -1e30), options.get('max', 1e30), name)
        if kind == 'INT' and type(value) is not int:
            raise ValueError(f'{name} 必须为整数')
    if kind == 'STRING' and not isinstance(value, str):
        raise ValueError(f'{name} 必须为字符串')
    if kind == 'BOOLEAN' and type(value) is not bool:
        raise ValueError(f'{name} 必须为布尔值')


MATCH_TYPE = 'COMFY_MATCHTYPE_V3'


def _link_types(kind: Any) -> set[str] | None:
    """ComfyUI unions are comma-separated. None means an unconstrained socket."""
    if isinstance(kind, list):
        return {'COMBO'}
    if not isinstance(kind, str) or kind == MATCH_TYPE:
        return None
    types = {part.strip() for part in kind.split(',')}
    return None if '*' in types else types


def _common_types(left: set[str] | None, right: set[str] | None) -> set[str] | None:
    if left is None:
        return right
    return left if right is None else left & right


def validate_graph(graph: dict, object_info: dict) -> None:
    ordered = []

    def visit(node_id: str, visiting: frozenset, done: set) -> None:
        if node_id in visiting:
            raise ValueError('工作流存在循环依赖')
        if node_id in done:
            return
        if node_id not in graph:
            raise ValueError('图含无效连线')
        for value in graph[node_id]['inputs'].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and type(value[1]) is int:
                visit(value[0], visiting | {node_id}, done)
        done.add(node_id)
        ordered.append(node_id)

    done = set()
    for node_id in graph:
        visit(node_id, frozenset(), done)
    # MatchType templates are local to one node, not a literal wire type.
    # Visit producers first so downstream inputs see the inferred output type.
    resolved = {}
    for node_id in ordered:
        node = graph[node_id]
        templates = {}
        fields = schema_fields(object_info[node['class_type']])
        required = object_info[node['class_type']].get('input', {}).get('required', {})
        for name, spec in required.items():
            if name not in node['inputs']:
                raise ValueError(f'节点 {node_id} 缺少输入 {name}')
        for name, value in node['inputs'].items():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and type(value[1]) is int:
                if value[0] not in graph:
                    raise ValueError('图含无效连线')
                source_type = graph[value[0]]['class_type']
                source = object_info[source_type]
                output = source.get('output', [])
                if not 0 <= value[1] < len(output):
                    raise ValueError('输出插槽无效')
                actual = _link_types(output[value[1]])
                matches = source.get('output_matchtypes') or []
                if output[value[1]] == MATCH_TYPE and value[1] < len(matches):
                    actual = resolved[value[0]].get(matches[value[1]])
                spec = fields.get(name, ['*'])
                expected = _link_types(spec[0])
                template_id = None
                if spec[0] == MATCH_TYPE and len(spec) > 1:
                    template = spec[1].get('template', {})
                    template_id = template.get('template_id')
                    expected = _link_types(template.get('allowed_types', '*'))
                    expected = _common_types(expected, templates.get(template_id))
                compatible = _common_types(actual, expected)
                if compatible is not None and not compatible:
                    provided = ','.join(sorted(actual)) if actual else '*'
                    required_type = ','.join(sorted(expected)) if expected else '匹配的分支类型'
                    raise ValueError(
                        f'工作流连线类型不一致：#{value[0]} {source_type}[{value[1]}] '
                        f'({provided}) → #{node_id} {node["class_type"]}.{name} （需要 {required_type}）')
                if template_id:
                    templates[template_id] = compatible
            elif name in fields:
                check_value(value, fields[name], name)
        resolved[node_id] = templates


def build_prompt(body: dict, object_info: dict, run_id: str) -> tuple[dict, dict]:
    timeline, overrides, settings = prepare_run(body)
    if settings['continuityEnabled']:
        selected = set(timeline['runSelection'])
        for index in selected:
            if (index > 0 and index - 1 not in selected
                    and timeline['segments'][index].get('continuityFromPrev', True)):
                raise ValueError('段间引导需要同时选中前置分镜；请补选连续的前置分镜，或关闭段间引导')
    graph = canvas_to_prompt(json.loads(WORKFLOW.read_text(encoding='utf-8')), object_info)
    director = graph['406']['inputs']
    task = task_key(overrides['task_type'])
    spec = schema_fields(object_info[graph['406']['class_type']])['task_type'][0]
    overrides['task_type'] = next((v for v in spec if task_key(v) == task), None)
    if overrides['task_type'] is None:
        raise ValueError('当前导演台不支持该任务类型')
    overrides.pop('control_after_generate', None)
    fields = schema_fields(object_info[graph['406']['class_type']])
    for name, value in overrides.items():
        if name not in fields:
            raise ValueError('当前节点不支持该控件')
        check_value(value, fields[name], name)
    director.update(overrides)
    director['timeline_data'] = json.dumps(timeline, ensure_ascii=False, allow_nan=False)
    director['cache_name'] = f'cloud_{run_id}'
    # Unique output prefix prevents unrelated VHS outputs from sharing a run folder.
    graph['411']['inputs'].update(frame_rate=settings['frameRate'],
        filename_prefix=f'cloud_director/{run_id}/video', save_output=True,
        save_metadata=False)
    validate_graph(graph, object_info)
    return graph, settings
