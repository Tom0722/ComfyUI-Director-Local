import {installMusic} from './music.js';
import { activeJob, stopTarget, DEFAULTS, importPack, materials, mediaURL, safeURL, dimensions, sourceAllowed, validate, payload, fileError, missingLabel, request, singleFlight, redact, taskType } from './model.js';

const $ = id => document.getElementById(id);
let state = null;
let importing = false;
let submitting = false;
let submitted = false;
let dialogAction = null;
let shutdownPlan;
let jobsRequest = 0;
let countdownTimer;
let lastJobs = '';
let currentJobs = [];
let stopping = false;
let stopError = '';
const knownPrompts = [];
const mediaFailures = new Set();
const openReports = new Set();
const JOB_STATUS_LABELS = { queued: '排队中', running: '运行中', stop_requested: '停止中', cancelled: '已停止', completed: '已完成', error: '失败', failed: '失败' };
function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}
function clean(text) {
  return knownPrompts.reduce((value, timeline) => redact(value, timeline), String(text));
}
function settings() {
  return { ...DEFAULTS, aspectRatio: $('ratio').value, megapixels: Number($('mp').value), frameRate: Number($('fps').value), audioMode: $('sound').value, exportMode: $('export').value, continuityEnabled: $('continuity').checked, continuityOverlapFrames: Number($('context').value), continuityMode: $('guide-mode').value };
}
function title(shot, index) { return String(shot.reportTitle || `分镜 ${String(index + 1).padStart(2, '0')}`); }
function duration(shot) {
  const seconds = Number(shot.durationSec);
  return Number.isFinite(seconds) && seconds > 0 ? seconds : null;
}
function totalDuration() {
  const durations = (state?.selection || []).map(i => duration(state.timeline.segments[i]));
  return durations.some(x => x === null) ? '待定' : Number(durations.reduce((a, b) => a + b, 0).toFixed(2));
}
function empty(container, headline, description) {
  const box = node('div', undefined, 'empty');
  box.append(node('span', '—', 'empty-number'), node('strong', headline), node('p', description));
  container.replaceChildren(box);
}
function media(ref, compact = false) {
  const kind = ref.kind || 'video';
  const figure = node('figure', undefined, `media ${compact ? 'compact' : ''}`);
  const src = ref.url ? safeURL(ref.url) : mediaURL(ref, ref.output ? (ref.type || 'output') : 'input');
  const caption = node('figcaption', `${ref.role || (kind==='audio'?'本地成曲':'输出视频')} · ${ref.fileName || ref.filename || ref.imageFile || ref.audioFile || ref.videoFile || '素材'}`);
  if (!src || ref.missing) {
    figure.append(node('p', '素材不可用或地址不安全', 'error'), caption);
    return figure;
  }
  const element = node(kind === 'image' ? 'img' : kind);
  if (kind === 'image') { element.alt = caption.textContent; element.loading = 'lazy'; }
  else { element.controls = true; element.preload = 'metadata'; }
  if (kind === 'video') element.playsInline = true;
  element.src = src;
  element.addEventListener('error', () => {
    caption.textContent = `无法加载素材：${ref.fileName || ref.filename || ref.imageFile || ref.audioFile || ref.videoFile || '未知文件'}`;
    caption.classList.add('error');
    if (!ref.output) { mediaFailures.add(src); sync(); }
  }, { once: true });
  figure.append(element, caption);
  if (ref.output) {
    const link = node('a', kind==='audio'?'下载音频':'下载视频', 'link'); link.href = src; link.download = ref.filename || 'video.mp4';
    figure.append(link);
  }
  return figure;
}
function openDialog(heading, content, action = null, label = '确认提交一次', production = false) {
  dialogAction = action;
  $('dialog-title').textContent = heading;
  $('dialog-body').replaceChildren(...content);
  $('dialog-confirm').hidden = !action;
  $('dialog-confirm').textContent = label;
  $('shutdown-option').hidden = !production;
  $('shutdown-after').checked = false;
  $('shutdown-replace').hidden = !shutdownPlan?.prompt_id;
  $('dialog-error').textContent = '';
  $('dialog-confirm').disabled = false;
  $('dialog').showModal();
}

function confirmProduction(heading, rows, action, warnings = []) {
  const summary = node('dl', undefined, 'confirm-summary');
  for (const [title, value] of rows) summary.append(node('dt', title), node('dd', value));
  openDialog(heading, [summary, ...warnings.map(text => node('p', text, 'warning'))], async () => {
    const shutdownAfter = $('shutdown-after').checked;
    if (shutdownAfter && !shutdownPlan) throw Error('请重启整合包以启用自动关机，然后再提交。');
    const headers = shutdownAfter ? {'X-Director-Shutdown': 'confirm'} : {};
    const result = await action(shutdownAfter, headers);
    if (!result?.prompt_id) throw Error('未收到任务编号，请在生成结果中检查后再决定是否重试。');
    tab('results');
    void refreshJobs();
  }, '确认提交一次', true);
}
function details(index) {
  const shot = state.timeline.segments[index];
  const content = [node('p', `${duration(shot) ?? '未提供'} 秒 · ${taskType(state.timeline, index)}`, 'hint')];
  if (state.timeline.global?.commonEnabled && state.timeline.global.prompt) content.push(node('h4', '公共提示词'), node('pre', state.timeline.global.prompt, 'prompt'));
  content.push(node('h4', '完整分镜提示词'), node('pre', shot.prompt || '（空）', 'prompt'));
  if (shot.negativePrompt) content.push(node('h4', '负面提示词'), node('pre', shot.negativePrompt, 'prompt'));
  const assets = materials(state.timeline, index);
  const gallery = node('div', undefined, 'gallery');
  assets.forEach(ref => gallery.append(media(ref)));
  content.push(node('h4', `参考素材 / 首尾帧 · ${assets.length}`), assets.length ? gallery : node('p', '此分镜未引用素材。', 'hint'));
  openDialog(title(shot, index), content);
}
function renderShots() {
  $('shots').replaceChildren();
  state.timeline.segments.forEach((shot, index) => {
    const article = node('article', undefined, 'shot');
    const check = node('input'); check.type = 'checkbox'; check.checked = state.selection.includes(index);
    check.setAttribute('aria-label', `选择 ${title(shot, index)}`); check.dataset.index = index;
    check.addEventListener('change', () => {
      state = { ...state, selection: check.checked ? [...state.selection, index].sort((a, b) => a - b) : state.selection.filter(i => i !== index) }; sync();
    });
    const assets = materials(state.timeline, index);
    const preview = assets.find(ref => ref.kind === 'image') || assets[0];
    const visual = preview ? media(preview, true) : node('div', '无参考素材', 'shot-empty');
    const copy = node('div', undefined, 'shot-copy');
    const prompt = node('p', shot.prompt || '未提供分镜提示词', 'prompt-excerpt');
    const button = node('button', `查看完整分镜 · ${assets.length} 个素材`, 'link');
    button.addEventListener('click', () => details(index));
    copy.append(node('h4', title(shot, index)), prompt, button);
    const length = node('div', `${duration(shot) ?? '—'} 秒`, 'duration');
    article.append(check, visual, copy, length); $('shots').append(article);
  });
  const first = materials(state.timeline, 0).find(ref => ref.kind === 'image');
  $('monitor').replaceChildren(first ? media(first, true) : node('span', '未提供图片参考'));
}
function validation() {
  const result = validate(state, settings());
  if (state?.selection.some(i => materials(state.timeline, i).some(ref => mediaFailures.has(mediaURL(ref))))) result.errors.push('选中分镜有素材加载失败，请检查文件或重新导入后再提交。');
  return result;
}
function sync() {
  const config = settings(); const n = state?.selection.length || 0; const count = state?.timeline.segments.length || 0;
  $('selected-count').textContent = `已选 ${n} / ${count}`;
  $('sum-shots').textContent = `${n} / ${count}`;
  $('all').disabled = !count || submitting; $('all').checked = count > 0 && n === count; $('all').indeterminate = n > 0 && n < count;
  $('source-option').disabled = !sourceAllowed(state?.timeline, state?.selection || []);
  $('context').disabled = !config.continuityEnabled; $('guide-mode').disabled = !config.continuityEnabled;
  let size = '尺寸参数无效';
  try { const { width, height } = dimensions(config.aspectRatio, config.megapixels); size = `${width} × ${height} px`; } catch { /* Validation below explains invalid values. */ }
  $('dimensions').textContent = `实际输出：${size}`;
  $('sum-spec').textContent = `${size} / ${config.frameRate} fps`;
  $('sum-sound').textContent = $('sound').selectedOptions[0].textContent;
  $('sum-export').textContent = $('export').selectedOptions[0].textContent;
  $('sum-guide').textContent = config.continuityEnabled ? `${config.continuityMode} · ${config.continuityOverlapFrames} 帧` : '关闭';
  $('sum-duration').textContent = totalDuration();
  $('run-summary').textContent = state ? `${n} 个分镜 · ${totalDuration()} 秒 · ${$('export').selectedOptions[0].textContent}` : '等待导入导演包';
  const result = validation();
  $('validation').replaceChildren(...[...result.errors.map(text => node('p', text, 'error')), ...result.warnings.map(text => node('p', text, 'warning'))]);
  $('run').disabled = importing || submitting || submitted || result.errors.length > 0;
  $('run').textContent = submitted ? '本批次已提交 · 请查看结果' : '确认运行 ↗';
}
function tab(name) {
  if (name === 'music') void loadMusic();
  for (const key of ['make', 'music', 'results']) {
    $(key).hidden = key !== name; $(`${key}-tab`).setAttribute('aria-selected', String(key === name));
    $(`${key}-tab`).tabIndex = key === name ? 0 : -1;
  }
}
async function importFile() {
  const file = $('pack').files[0]; if (!file || importing) return;
  const error = fileError(file); $('import-error').textContent = error;
  if (error) { $('pack').value = ''; return; }
  importing = true; $('pack').disabled = true; $('pack-state').textContent = '正在导入…'; sync();
  try {
    const form = new FormData(); form.append('pack', file);
    const data = await request('/api/import', { method: 'POST', body: form, timeout: 0 });
    state = importPack(data); knownPrompts.push(state.timeline); mediaFailures.clear(); submitted = false;
    $('pack-info').textContent = `${file.name} · ${state.timeline.segments.length} 个分镜 · 导演包 ${state.packId || '已导入'}`;
    $('missing').replaceChildren(...state.missing.map(item => node('li', missingLabel(item))));
    $('pack-state').textContent = state.missing.length ? '素材缺失' : '已导入';
    $('run-error').textContent = ''; renderShots();
  } catch (failure) {
    $('import-error').textContent = clean(failure.message); $('pack-state').textContent = state ? '导入失败 · 保留原包' : '导入失败';
  } finally { importing = false; $('pack').disabled = false; $('pack').value = ''; sync(); }
}
function confirmRun() {
  if (importing || submitting || submitted) return;
  const result = validation(); if (result.errors.length) { sync(); return; }
  const batch = payload(state, settings());
  confirmProduction('确认视频制作', [
    ['分镜', $('run-summary').textContent],
    ['输出规格', $('sum-spec').textContent],
    ['声音', $('sum-sound').textContent],
    ['段间引导', $('sum-guide').textContent]
  ], async (shutdownAfter, headers) => {
    const data = await request('/api/run', {
      method: 'POST', headers: {'Content-Type': 'application/json', ...headers},
      body: JSON.stringify({...batch, shutdownAfter}), timeout: 30000
    });
    submitted = Boolean(data.prompt_id);
    $('run-error').textContent = '';
    return data;
  }, result.warnings);
}

const submit = singleFlight(async () => {
  if (!dialogAction || !$('dialog').open) return;
  submitting = true;
  $('dialog-confirm').disabled = $('dialog-close').disabled = $('shutdown-after').disabled = true;
  $('dialog-error').textContent = '';
  sync();
  try {
    await dialogAction();
    $('dialog').close();
  } catch (failure) {
    $('dialog-error').textContent = clean(failure.message);
  } finally {
    submitting = false;
    $('dialog-confirm').disabled = $('dialog-close').disabled = $('shutdown-after').disabled = false;
    sync();
  }
});

function showShutdown(plan) {
  shutdownPlan = plan;
  clearInterval(countdownTimer);
  const pid = plan?.prompt_id;
  $('shutdown-banner').hidden = !pid && !plan?.message;
  $('shutdown-cancel').hidden = !pid;
  $('shutdown-replace').hidden = !pid;
  const status = $('shutdown-status');
  if (!pid) {
    status.textContent = plan?.message || '';
    return;
  }
  const job = currentJobs.find(item => item.prompt_id === pid);
  const title = job?.title || '视频任务 ' + pid.slice(0, 8);
  if (plan.seconds == null) {
    status.textContent = '已开启自动关机 · ' + title + ' 成功且队列空闲后开始倒计时。';
    return;
  }
  const deadline = Date.now() + plan.seconds * 1000;
  function tick() {
    const left = Math.ceil((deadline - Date.now()) / 1000);
    status.textContent = left > 0 ? '任务已完成，电脑将在 ' + left + ' 秒后关机。请保存其他工作。' : '正在核对关机条件…';
  }
  tick();
  countdownTimer = setInterval(tick, 1000);
}

async function jobAction(path, pid) {
  const result = await request(path, {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({prompt_id: pid})});
  if (result.prompt_id !== pid) throw Error('任务编号不匹配，请刷新列表。');
  ++jobsRequest;
  showShutdown(result.shutdown);
}

$('shutdown-cancel').addEventListener('click', singleFlight(async () => {
  if (!shutdownPlan?.prompt_id) return;
  try {
    await jobAction('/api/shutdown/cancel', shutdownPlan.prompt_id);
  } catch (error) {
    clearInterval(countdownTimer);
    $('shutdown-status').textContent = '未确认取消：' + clean(error.message);
  }
}));

function confirmDelete(job) {
  const pid = job.prompt_id;
  const summary = job.title ? job.title + ' · ' + pid.slice(0, 8) : '任务 ' + pid;
  const content = [node('p', summary, 'confirm-copy')];
  if (job.created_at) content.push(node('p', '创建时间：' + new Date(job.created_at).toLocaleString('zh-CN'), 'hint'));
  content.push(node('p', '只删除列表记录，保留电脑上的视频、音频和原始素材。'));
  if (!shutdownPlan) {
    openDialog('请先重启整合包', [node('p', '当前后端尚未更新。重启会清空本次启动的任务列表，不会删除本地媒体。')]);
    return;
  }
  if (shutdownPlan.prompt_id === pid) content.push(node('p', '此操作也会取消本次自动关机。', 'warning'));
  openDialog('删除这条生成记录？', content, async () => {
    await jobAction('/api/jobs/delete', pid);
    openReports.delete(pid);
    currentJobs = currentJobs.filter(item => item.prompt_id !== pid);
    lastJobs = JSON.stringify(currentJobs);
    renderJobs(currentJobs);
    syncStop();
  }, '删除记录');
}
function syncStop() {
  const target = stopTarget(currentJobs);
  $('stop').disabled = stopping || !target || target.status === 'stop_requested';
  $('stop').textContent = stopping || target?.status === 'stop_requested' ? '停止中…' : '停止任务';
  $('stop').title = target ? `仅停止任务 ${target.prompt_id}；运行中优先，其次最近排队任务` : '没有活动任务';
}
const stop = singleFlight(async () => {
  const target = stopTarget(currentJobs);
  if (stopping || !target || target.status === 'stop_requested') return;
  if (!globalThis.confirm(`停止任务 ${target.prompt_id}？仅停止此任务，不删除已生成文件。多个任务时优先当前运行任务，其次最近排队任务；不会清空队列。`)) return;
  stopping = true; stopError = ''; syncStop();
  try {
    const data = await request('/api/stop', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ prompt_id: target.prompt_id }) });
    if (data.prompt_id !== target.prompt_id || !Object.hasOwn(JOB_STATUS_LABELS, data.status)) throw Error('停止响应无效；请等待自动更新确认真实状态。');
    currentJobs = currentJobs.map(job => job.prompt_id === target.prompt_id ? { ...job, status: data.status } : job);
    lastJobs = ''; renderJobs(currentJobs);
    $('jobs-error').textContent = '';
  } catch (failure) {
    stopError = `停止失败：${clean(failure.message)} 任务记录已保留；请等待自动更新确认。`;
    $('jobs-error').textContent = stopError;
  } finally { stopping = false; syncStop(); }
});
function renderJobs(jobs) {
  $('result-count').textContent = String(jobs.length);
  if (!jobs.length) { empty($('jobs'), '暂无生成记录。', '视频和音乐任务提交后会显示在这里。'); return; }
  $('jobs').replaceChildren();
  for (const job of jobs) {
    const article = node('article', undefined, 'job');
    const heading = node('div', undefined, 'job-heading');
    const status = Object.hasOwn(JOB_STATUS_LABELS, job.status) ? job.status : 'unknown';
    heading.append(node('h3', job.kind==='music'?'♫ '+(job.title||'本地音乐'):`任务 ${job.prompt_id}`), node('span', JOB_STATUS_LABELS[status] || '状态待确认', `badge job-status ${status}`));
    article.append(heading, node('p', `创建时间：${job.created_at || '未提供'}`, 'hint'));
    if (job.error) article.append(node('p', clean(typeof job.error === 'string' ? job.error : JSON.stringify(job.error)), 'error'));
    const gallery = node('div', undefined, 'result-gallery');
    (Array.isArray(job.videos) ? job.videos : []).forEach(ref => gallery.append(media({ ...ref, kind: 'video', output: true })));
    (Array.isArray(job.audios)?job.audios:[]).forEach(ref=>gallery.append(media({...ref,kind:'audio',output:true})));
    if (!gallery.childElementCount && !activeJob(job)) gallery.append(node('p', job.kind==='music'?'此任务暂无可用音频。请确认工作流的保存节点及本地日志。':'此任务暂无可用视频。请查看实际状态与错误信息。', 'hint'));
    article.append(gallery);
    const reportHeading = node('div', undefined, 'report-heading');
    const reportToggle = node('button', '导演台运行报告', 'link');
    const view = node('button', job.kind==='music'?'打开音频目录':'查看视频', 'btn');
    view.disabled = !job.output_available;
    view.title = job.output_dir || '尚未确认此任务真实保存目录，不能打开';
    const folderStatus = node('p', job.output_dir || '尚未确认此任务的真实输出目录；不会打开其他任务目录。', 'hint output-path');
    folderStatus.setAttribute('role', 'status');
    view.addEventListener('click', singleFlight(async () => {
      if (!job.output_available) return;
      view.disabled = true;
      try {
        await request('/api/open-output', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ prompt_id: job.prompt_id }) });
        folderStatus.textContent = `已在 Windows 资源管理器打开：${job.output_dir}`;
      } catch (failure) { folderStatus.textContent = `打开目录失败：${clean(failure.message)}`; }
      finally { view.disabled = !job.output_available; }
    }));
    const actions = node('div', undefined, 'job-actions');
    actions.append(view);
    if (['completed', 'error', 'cancelled'].includes(status)) {
      const remove = node('button', '删除记录', 'btn delete-job');
      remove.addEventListener('click', () => confirmDelete(job));
      actions.append(remove);
    }
    reportHeading.append(reportToggle, actions);
    article.append(reportHeading, folderStatus);
    const logs = node('details'); logs.append(node('summary', '导演台运行报告'));
    reportToggle.addEventListener('click', () => { logs.open = !logs.open; });
    logs.open = openReports.has(job.prompt_id);
    logs.addEventListener('toggle', () => {
      if (logs.open) openReports.add(job.prompt_id);
      else openReports.delete(job.prompt_id);
    });
    const report = typeof job.report === 'string' && job.report ? job.report : '导演台运行报告将在节点输出后显示。';
    logs.append(node('pre', report, 'log'));
    article.append(logs); $('jobs').append(article);
  }
}
const refresh = singleFlight(async () => {
  if (document.visibilityState !== 'visible') return;
  await Promise.all([refreshStatus(), refreshJobs()]);
});
async function refreshStatus() {
  try {
    const data = await request('/api/status');
    $('output-root').textContent = data.output_root || '尚未检测到输出根目录';
    $('status').textContent = data.connected === true ? '本地推理服务在线' : '本地推理服务离线';
    $('status').classList.toggle('online', data.connected === true);
    $('status').title = data.connected === true ? '后端已连接推理服务' : '后端可访问，但推理服务尚未连接';
  } catch (failure) {
    $('status').textContent = '服务离线 · 无法连接'; $('status').classList.remove('online'); $('status').title = clean(failure.message);
  }
}
async function refreshJobs() {
  const seq = ++jobsRequest;
  try {
    const data = await request('/api/jobs');
    if (seq !== jobsRequest) return;
    if (!Array.isArray(data.jobs)) throw Error('任务列表响应格式错误。');
    currentJobs = data.jobs;
    showShutdown(data.shutdown);
    const signature = JSON.stringify(data.jobs);
    if (signature !== lastJobs) { renderJobs(data.jobs); lastJobs = signature; }
    syncStop();
    $('jobs-error').textContent = [stopError, data.error || ''].filter(Boolean).join('\n'); $('jobs-updated').textContent = `最近刷新 ${new Date().toLocaleTimeString('zh-CN')}`;
  } catch (failure) {
    if (seq !== jobsRequest) return;
    $('jobs-error').textContent = `${clean(failure.message)} 已有记录会保留；连接恢复后自动刷新。`;
    if (!lastJobs) empty($('jobs'), '暂时无法读取本次任务。', '请启动本地导演服务后重试。这里不会出现模拟任务。');
  }
}
const loadMusic = installMusic({request, confirmProduction});
$('pack').addEventListener('change', importFile);
$('settings').addEventListener('submit', event => event.preventDefault());
$('settings').addEventListener('input', () => { submitted = false; sync(); });
$('settings').addEventListener('change', () => { submitted = false; sync(); });
$('all').addEventListener('change', () => {
  if (!state) return;
  state = { ...state, selection: $('all').checked ? state.timeline.segments.map((_, i) => i) : [] };
  submitted = false; renderShots(); sync();
});
$('run').addEventListener('click', confirmRun);
$('dialog-confirm').addEventListener('click', submit);
$('dialog').addEventListener('close', () => {
  if ($('dialog').open) return;
  dialogAction = null;
  $('shutdown-after').checked = false;
});
$('dialog-close').addEventListener('click', () => { if (!submitting) $('dialog').close(); });
$('dialog').addEventListener('cancel', event => { if (submitting) event.preventDefault(); });
$('stop').addEventListener('click', stop);
for (const name of ['make', 'music', 'results']) {
  $(`${name}-tab`).addEventListener('click', () => tab(name));
  $(`${name}-tab`).addEventListener('keydown', event => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const tabs=['make','music','results'],index=tabs.indexOf(name);
    const next=event.key==='Home'?'make':event.key==='End'?'results':tabs[(index+(event.key==='ArrowRight'?1:2))%3];
    tab(next); $(`${next}-tab`).focus();
  });
}
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') refresh(); });
sync(); syncStop(); refresh();
setInterval(refresh, 5000);
