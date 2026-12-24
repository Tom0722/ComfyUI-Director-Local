"""Local-only workflow regression tests, no ComfyUI or model weights required."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock

from aiohttp import FormData
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backend
from music_workflows import BUILTIN, Catalog, build_graph, builtin_graph, public_item
from workflow import validate_graph


def schema(fields, outputs=(), save=False):
    return {'input': {'required': fields}, 'output': outputs, 'output_node': save}


def fixtures():
    info = {
        'Music': schema({'tags': ['STRING'], 'lyrics': ['STRING'], 'seed': ['INT'],
                         'duration': ['FLOAT'], 'model_name': ['COMBO', {'options': ['ok.pt']}]}, ['AUDIO']),
        'SaveAudio': schema({'audio': ['AUDIO'], 'filename_prefix': ['STRING']}, save=True),
        'LoadAudio': schema({'audio': ['COMBO', {'options': ['ref.wav']}]}, ['AUDIO']),
        'PrimitiveStringMultiline': schema({'value': ['STRING']}, ['STRING']),
    }
    graph = {
        '1': {'class_type': 'Music', 'inputs': {'tags': 'source', 'lyrics': '', 'seed': 1,
                                                'duration': 20, 'model_name': 'ok.pt'}},
        '2': {'class_type': 'SaveAudio', 'inputs': {'audio': ['1', 0], 'filename_prefix': 'example'}},
    }
    return info, graph


def raw(value):
    return json.dumps(value).encode()


class BuiltinCatalogTests(unittest.TestCase):
    def test_builtin_exports_have_no_test_song_or_audio(self):
        for key, item in BUILTIN.items():
            with self.subTest(key=key):
                graph, bindings = builtin_graph(item['mode'], item['variant'])
                for field in ['style', 'lyrics'] + (['referenceAudio'] if item['mode'] == 'cover' else []):
                    node, attr = bindings[field]
                    self.assertEqual(graph[node]['inputs'][attr], '')

    def test_final_four_builtin_names_and_variants(self):
        self.assertEqual([item['label'] for item in BUILTIN.values()], [
            'YuE2 · 原创 · 官流', 'YuE2 · 原创 · 优化流',
            'YuE2 · 翻唱 · 官流', 'YuE2 · 翻唱 · 优化流'])
        self.assertEqual([item['variant'] for item in BUILTIN.values()],
                         ['official', 'optimized', 'official', 'optimized'])


class SwitchLinkTests(unittest.TestCase):
    def setUp(self):
        match = 'COMFY_MATCHTYPE_V3'
        branch = [match, {'template': {'template_id': 'switch', 'allowed_types': '*'}}]
        switch = schema({'switch': ['BOOLEAN']}, [match])
        switch['input']['optional'] = {'on_false': branch, 'on_true': branch}
        switch['output_matchtypes'] = ['switch']
        self.info = {'ComfySwitchNode': switch, 'PrimitiveString': schema({}, ['STRING']),
                     'YuE2GenerateABC': schema({}, ['STRING']), 'PrimitiveBoolean': schema({}, ['BOOLEAN']),
                     'YuE2GenerateMusic': schema({'abc': ['STRING']})}
        # Consumers can appear before their producers in the API JSON.
        self.graph = {
            '47': {'class_type': 'YuE2GenerateMusic', 'inputs': {'abc': ['45', 0]}},
            '45': {'class_type': 'ComfySwitchNode', 'inputs': {
                'switch': ['48', 0], 'on_false': ['46', 0], 'on_true': ['43', 0]}},
            '46': {'class_type': 'PrimitiveString', 'inputs': {}},
            '43': {'class_type': 'YuE2GenerateABC', 'inputs': {}},
            '48': {'class_type': 'PrimitiveBoolean', 'inputs': {}},
        }

    def test_matching_string_branches(self):
        validate_graph(self.graph, self.info)

    def test_wrong_branch_reports_endpoints(self):
        self.graph['45']['inputs']['on_true'] = ['48', 0]
        with self.assertRaisesRegex(ValueError, r'#48 .*BOOLEAN.*#45 ComfySwitchNode.on_true.*STRING'):
            validate_graph(self.graph, self.info)

    def test_output_type_propagates(self):
        self.info['YuE2GenerateMusic'] = schema({'abc': ['AUDIO']})
        with self.assertRaisesRegex(ValueError, r'#45 .*STRING.*#47 .*abc.*AUDIO'):
            validate_graph(self.graph, self.info)

    def test_restricted_template_and_union(self):
        spec = self.info['ComfySwitchNode']['input']['optional']['on_false']
        spec[1]['template']['allowed_types'] = 'STRING, INT'
        validate_graph(self.graph, self.info)
        spec[1]['template']['allowed_types'] = 'FLOAT, INT'
        with self.assertRaisesRegex(ValueError, 'on_false.*FLOAT,INT'):
            validate_graph(self.graph, self.info)

    def test_control_input_still_requires_boolean(self):
        self.graph['45']['inputs']['switch'] = ['46', 0]
        with self.assertRaisesRegex(ValueError, r'#46 .*STRING.*#45 .*switch.*BOOLEAN'):
            validate_graph(self.graph, self.info)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        base = Path(folder.name)
        self.catalog = Catalog(base / 'data', base / 'workflows')
        self.catalog.ensure_folder()
        self.info, self.graph = fixtures()

    def local(self):
        return [p for p in self.catalog.load(self.info) if not p['builtin']]

    def test_chinese_canvas_primitive_and_reference(self):
        canvas = {'nodes': [
            {'id': 1, 'type': 'Music', 'inputs': [{'name': 'tags', 'link': 7}],
             'widgets_values': ['', 'text', 1, 30, 'ok.pt']},
            {'id': 2, 'type': 'SaveAudio', 'inputs': [{'name': 'audio', 'link': 8}], 'widgets_values': ['old']},
            {'id': 3, 'type': 'PrimitiveStringMultiline', 'widgets_values': ['demo']},
            {'id': 4, 'type': 'LoadAudio', 'widgets_values': ['previous.wav']},
        ], 'links': [[7, 3, 0, 1, 0, 'STRING'], [8, 1, 0, 2, 0, 'AUDIO']]}
        (self.catalog.root / '旧翻唱.json').write_bytes(raw(canvas))
        (self.catalog.root / '视频.json').write_bytes(raw({'nodes': [{'id': 1, 'type': 'Video'}]}))
        item, = self.local()
        self.assertEqual(item['mode'], 'cover')
        self.assertTrue(public_item(item)['ready'])
        graph = build_graph(dict(mode='cover', style='jazz', lyrics='verse', durationSec=90),
                            item, 'a' * 32, self.info, 'ref.wav', 7)
        self.assertEqual(graph['3']['inputs']['value'], 'jazz')
        self.assertEqual(graph['1']['inputs']['tags'], ['3', 0])
        self.assertEqual(graph['4']['inputs']['audio'], 'ref.wav')
        self.assertEqual(graph['1']['inputs']['seed'], 7)
        self.assertEqual(graph['1']['inputs']['duration'], 90)
        self.assertTrue(graph['2']['inputs']['filename_prefix'].startswith('yundao_music/'))
        self.assertNotIn('graph', public_item(item))

    def test_import_boundary_and_duplicate(self):
        for name in ['../outside.json', 'a/b.json', 'C:bad.json', 'a.txt', '.json']:
            with self.assertRaises(ValueError):
                self.catalog.upload(name, raw(self.graph))
        self.catalog.upload('原创.json', raw(self.graph))
        with self.assertRaises(ValueError):
            self.catalog.upload('原创.json', raw(self.graph))
        with self.assertRaises(ValueError):
            self.catalog.upload('大.json', b' ' * (1024 * 1024 + 1))
        self.assertEqual(len(self.local()), 1)

    def test_broken_files_missing_models_and_nodes_are_visible(self):
        (self.catalog.folder / 'bad.json').write_text('[')
        self.graph['1']['inputs']['model_name'] = 'missing.pt'
        self.catalog.upload('missing.json', raw(self.graph))
        self.graph['1']['class_type'] = 'UnknownMusic'
        self.catalog.upload('unknown.json', raw(self.graph))
        failures = {p['file']: p['error'] for p in self.local()}
        self.assertIn('JSON', failures['bad.json'])
        self.assertIn('missing.pt', failures['missing.json'])
        self.assertIn('UnknownMusic', failures['unknown.json'])

    def test_manual_settings_bound_to_exact_file(self):
        self.catalog.upload('example.json', raw({'prompt': self.graph}))
        item, = self.local()
        changes = dict(id=item['id'], revision=item['revision'], mode='song', bindings=item['bindings'].copy())
        changes['bindings']['style'] = ['1', 'lyrics']
        with self.assertRaises(ValueError):
            self.catalog.save(changes, self.info)
        changes['bindings']['lyrics'] = ['1', 'tags']
        self.catalog.save(changes, self.info)
        saved, = self.local()
        self.assertTrue(saved['manual'])
        self.assertNotEqual(item['revision'], saved['revision'])
        self.assertEqual(saved['bindings'], changes['bindings'])
        with self.assertRaises(ValueError):
            self.catalog.save(changes, self.info)
        self.graph['1']['inputs']['seed'] = 19
        (self.catalog.folder / 'example.json').write_bytes(raw(self.graph))
        replaced, = self.local()
        self.assertNotIn('manual', replaced)
        self.assertNotEqual(saved['revision'], replaced['revision'])

    def test_legacy_profile_and_extra_output(self):
        self.catalog.legacy.mkdir(parents=True)
        data = dict(version=1, label='本地', mode='song', graph=self.graph, bindings={
            'style': ['1', 'tags'], 'lyrics': ['1', 'lyrics'], 'outputPrefix': ['2', 'filename_prefix']})
        path = self.catalog.legacy / 'music.json'
        path.write_bytes(raw(data))
        self.assertTrue(public_item(self.local()[0])['ready'])
        self.graph['3'] = self.graph['2']
        path.write_bytes(raw(data))
        self.assertIn('只允许一个', self.local()[0]['error'])


class SubmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_reviewed_revision_and_stale_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = backend.create_app(data_dir=root / 'data', output_root=root / 'out')
            state = app['state']
            state.catalog = Catalog(state.data_dir, root / 'flows')
            state.music_imports['pack'] = dict(title='test', mode='song', style='a', lyrics='b', durationSec=60)
            info, graph = fixtures()
            state.catalog.upload('demo.json', raw(graph))
            listener = Mock()
            state.realtime.prepare = AsyncMock(return_value=listener)
            posted = []

            async def upstream(method, path, **kwargs):
                if method == 'GET':
                    self.assertEqual(path, '/object_info')
                    return info
                self.assertEqual(path, '/prompt')
                posted.append(kwargs['json']['prompt'])
                return {'prompt_id': 'fake-id'}

            state.upstream = upstream
            async with TestClient(TestServer(app)) as client:
                async def submit(args):
                    form = FormData()
                    form.add_field('request', json.dumps(args), content_type='application/json')
                    return await client.post('/api/music/run', data=form)

                catalog = await (await client.get('/api/music/profiles')).json()
                item = catalog['profiles'][-1]
                args = dict(id='pack', profileId=item['id'])
                self.assertEqual((await submit(args)).status, 400)
                args['trustedRevision'] = item['revision']
                graph['1']['inputs']['lyrics'] = 'modified'
                (state.catalog.folder / 'demo.json').write_bytes(raw(graph))
                self.assertEqual((await submit(args)).status, 400)
                self.assertEqual(posted, [])
                args['trustedRevision'] = state.catalog.lookup(item['id'], info)['revision']
                response = await submit(args)
                self.assertEqual(response.status, 200, await response.text())
                self.assertEqual(len(posted), 1)
                self.assertIsNone(state.shutdown.pid)
                self.assertEqual(posted[0]['1']['inputs']['lyrics'], 'b')
                listener.attach.assert_called_once_with('fake-id')
