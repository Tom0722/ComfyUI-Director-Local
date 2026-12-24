const $ = id => document.getElementById(id);
const roles = {
  style: '音乐风格', lyrics: '歌词', durationSec: '时长（可选）', seed: '种子（可选）',
  referenceAudio: '参考原曲', outputPrefix: '音频输出'
};
const modes = {song: '原创', cover: '翻唱'};
const sources = {root: '工作流根目录', local: '音乐工作流', profile: 'music_profiles'};
function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function button(text, action) {
  const node = el('button', text, 'btn');
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}

function editor(item, save) {
  const box = el('div', '', 'music-editor');
  const form = el('div', '', 'music-fields');
  const controls = {};
  function field(name, title) {
    const label = el('label', title);
    const select = el('select');
    controls[name] = select;
    label.append(select);
    form.append(label);
    return select;
  }
  const mode = field('mode', '创作类型');
  for (const [key, title] of Object.entries(modes)) mode.add(new Option(title, key));
  mode.value = item.mode;
  for (const [name, title] of Object.entries(roles)) {
    const select = field(name, title);
    select.add(new Option('不绑定', ''));
    for (const [id, input] of item.choices[name]) {
      select.add(new Option('#' + id + ' · ' + item.nodes[id] + ' / ' + input, JSON.stringify([id, input])));
    }
    const binding = item.bindings[name];
    if (binding && item.choices[name].some(option => JSON.stringify(option) === JSON.stringify(binding))) {
      select.value = JSON.stringify(binding);
    }
  }
  function toggle() {
    controls.referenceAudio.parentElement.hidden = mode.value !== 'cover';
  }
  mode.addEventListener('change', toggle);
  toggle();
  const actions = el('div', '', 'music-actions');
  actions.append(button('保存映射', () => {
    const bindings = {};
    for (const name of Object.keys(roles)) {
      const input = controls[name];
      if (!input.parentElement.hidden && input.value) bindings[name] = JSON.parse(input.value);
    }
    save(item, {mode: mode.value, bindings});
  }));
  if (item.manual) actions.append(button('恢复文件默认', () => save(item, {reset: true})));
  box.append(form, actions);
  return box;
}

function row(item, save) {
  const details = el('details', '', 'music-flow');
  details.dataset.key = item.id;
  const summary = el('summary');
  const title = el('div');
  title.append(el('strong', item.label), el('small', [
    modes[item.mode] || '待识别', item.format, sources[item.source],
    item.manual ? '手动映射' : ''
  ].filter(Boolean).join(' · ')));
  const state = el('div', item.error || '依赖检查通过', item.ready ? 'music-ok' : 'music-warn');
  summary.append(title, state, el('span', item.choices ? '参数映射' : '查看节点', 'music-detail-link'));
  details.append(summary);
  if (item.file) details.append(el('small', '来源：' + sources[item.source] + ' / ' + item.file));
  if (item.choices) {
    details.append(editor(item, save));
  } else if (item.builtin) {
    const link = el('a', '导出 API JSON', 'btn');
    link.href = '/api/music/export/' + encodeURIComponent(item.id);
    link.download = item.id + '.json';
    details.append(link, el('small', '内置原版不可修改。导出并编辑副本后，可作为新工作流导入。'));
  } else {
    details.append(el('small', '暂不能编辑映射。请补齐节点后刷新，或改用 API 格式。'));
  }
  const types = Object.entries(item.nodes);
  if (types.length) {
    const nodes = el('div', '', 'music-nodes');
    for (const [id, type] of types) nodes.append(el('code', '#' + id + ' ' + type));
    details.append(nodes);
  }
  return details;
}

export function installMusic({request, confirmProduction}) {
  const status = $('music-local-status'), pack = $('music-pack'), profile = $('music-profile');
  const reference = $('music-reference'), upload = $('music-json');
  const library = $('music-library-status'), list = $('music-list');
  let loaded, catalog = [], busy = false, submitted = false;
  const selected = () => catalog.find(p => p.id === profile.value);
  const post = (url, body) => request('/api/music/' + url, {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body
  });

  function sync() {
    const cover = loaded?.song.mode === 'cover', choice = selected();
    $('music-reference-zone').hidden = !cover;
    $('music-preview').hidden = !loaded;
    pack.disabled = reference.disabled = busy;
    profile.disabled = busy || !loaded || !catalog.some(p => p.ready && p.mode === loaded.song.mode);
    list.inert = busy;
    for (const id of ['music-add', 'music-folder', 'music-refresh']) $(id).disabled = busy;
    $('music-run').disabled = busy || !loaded || !choice?.ready || submitted ||
      (cover && !reference.files.length);
    $('music-duration').textContent = loaded ?
      '目标 ' + loaded.song.durationSec + ' 秒' + (choice && !choice.duration ? ' · 此工作流不采用时长参数' : '') : '';
  }
  function populate() {
    const previous = profile.value;
    const matches = catalog.filter(p => p.mode === loaded?.song.mode);
    const ready = matches.filter(p => p.ready);
    const first = previous ? ready.find(p => p.id === previous) : ready[0];
    profile.replaceChildren();
    if (!first) {
      const hint = ready.length ? '原工作流不可用，请重新选择' : '暂无可用工作流，请查看下方依赖';
      profile.add(new Option(loaded ? hint : '请先导入音乐包', ''));
    }
    for (const item of matches) {
      const option = new Option(item.label + (item.ready ? '' : ' · 不可用'), item.id);
      option.disabled = !item.ready;
      profile.add(option);
    }
    profile.value = first?.id || '';
  }
  async function scan() {
    const data = await request('/api/music/profiles', {timeout: 30000});
    if (!data.folder) throw Error('请关闭旧启动窗口，重新运行启动云导台.bat 后再管理工作流。');
    const expanded = new Set(Array.from(list.querySelectorAll('details[open]'), node => node.dataset.key));
    catalog = data.profiles;
    list.replaceChildren(...catalog.map(item => {
      const node = row(item, save);
      node.open = expanded.has(item.id);
      return node;
    }));
    $('music-count').textContent = catalog.filter(p => p.ready).length + ' / ' + catalog.length +
      ' 个通过检查 · 展开查看节点和映射';
    $('music-path').textContent = '导入目录：' + data.folder + '　·　仅读取本机 JSON，不自动运行或下载模型。';
    populate();
  }
  async function manage(task, message) {
    if (busy) return;
    busy = true;
    sync();
    library.textContent = '正在处理本地工作流…';
    try {
      await task();
      library.textContent = message;
    } catch (error) {
      library.textContent = error.message;
    } finally {
      busy = false;
      sync();
    }
  }
  function save(item, changes) {
    return manage(async () => {
      await post('bindings', JSON.stringify({id: item.id, revision: item.revision, ...changes}));
      await scan();
    }, changes.reset ? '已恢复文件默认设置。' : '已保存到本机，原 JSON 未改动。');
  }
  $('music-refresh').addEventListener('click', () => manage(scan, '已重新检查节点和模型。'));
  $('music-folder').addEventListener('click', () => manage(() => post('open-folder', '{}'), '已打开音乐工作流目录。'));
  $('music-add').addEventListener('click', () => upload.click());
  upload.addEventListener('change', () => {
    const file = upload.files[0];
    upload.value = '';
    if (!file) return;
    void manage(async () => {
      if (file.size > 1048576) throw Error('工作流不能超过 1 MiB。');
      await post('upload?name=' + encodeURIComponent(file.name), file);
      await scan();
    }, '已导入 ' + file.name + '，未执行工作流。');
  });
  pack.addEventListener('change', async () => {
    if (!pack.files.length || busy) return;
    const file = pack.files[0];
    busy = true;
    loaded = null;
    submitted = false;
    reference.value = '';
    profile.replaceChildren();
    sync();
    status.textContent = '正在读取音乐包…';
    try {
      if (file.size > 1048576) throw Error('音乐包不能超过 1 MiB。');
      loaded = await request('/api/music/import', {method: 'POST', body: file});
      await scan();
      $('music-song-title').textContent = loaded.song.title;
      $('music-song-mode').textContent = modes[loaded.song.mode];
      $('music-style').textContent = loaded.song.style;
      $('music-lyrics').textContent = loaded.song.lyrics;
      status.textContent = '已导入，确认参数后再运行。';
    } catch (error) {
      loaded = null;
      status.textContent = error.message;
    } finally {
      pack.value = '';
      busy = false;
      sync();
    }
  });
  profile.addEventListener('change', () => { submitted = false; sync(); });
  reference.addEventListener('change', () => { submitted = false; sync(); });
  $('music-run').addEventListener('click', () => {
    if ($('music-run').disabled) return;
    const choice = selected();
    const {song, id} = loaded;
    const file = song.mode === 'cover' ? reference.files[0] : null;
    if (file && file.size > 96 * 1024 * 1024) {
      status.textContent = '请选择不超过 96 MiB 的本地原曲。';
      return;
    }
    const rows = [
      ['歌曲名称', song.title], ['创作类型', modes[song.mode]],
      ['工作流', choice.label], ['目标时长', choice.duration ? song.durationSec + ' 秒' : '使用工作流设置']
    ];
    if (choice.file) rows.push(['工作流文件', choice.file]);
    if (file) rows.push(['参考原曲', file.name]);
    confirmProduction('确认音乐制作', rows, async (shutdownAfter, headers) => {
      busy = true;
      sync();
      try {
        const form = new FormData();
        const args = {id, profileId: choice.id};
        if (shutdownAfter) args.shutdownAfter = true;
        // Pin the file reviewed in the dialog; a changed graph requires a fresh confirmation.
        if (!choice.builtin) args.trustedRevision = choice.revision;
        form.append('request', JSON.stringify(args));
        if (file) form.append('original', file);
        const data = await request('/api/music/run', {method: 'POST', headers, body: form, timeout: 0});
        if (data.prompt_id) {
          status.textContent = '已提交。请在生成结果中查看真实状态；重新选择音乐包可以再生成一次。';
          submitted = true;
        }
        return data;
      } finally {
        busy = false;
        sync();
      }
    });
  });
  populate();
  sync();
  return () => catalog.length ? undefined : manage(scan, '');
}
