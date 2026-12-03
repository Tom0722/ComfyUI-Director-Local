export function activeJob(job) {
  return ['queued', 'running', 'stop_requested'].includes(job?.status);
}
export function stopTarget(jobs) {
  const recent = [...jobs].sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')));
  return recent.find(job => job.status === 'running') || recent.find(job => job.status === 'stop_requested') || recent.find(job => job.status === 'queued');
}
export const DEFAULTS = Object.freeze({
  aspectRatio: '16:9', megapixels: 1, frameRate: 24, audioMode: 'generate',
  exportMode: 'segments', continuityEnabled: true, continuityOverlapFrames: 22, continuityMode: 'guide',
});
export function fileError(file) {
  if (!file || !/\.zip$/i.test(file.name)) return '请选择 .mmxpack.zip 或 .zip 导演包。';
  return '';
}
export function importPack(data) {
  if (!data?.timeline || !Array.isArray(data.timeline.segments) || !data.timeline.segments.length) throw Error('导演包响应中没有有效分镜。');
  return { timeline: data.timeline, widgets: data.widgets ?? {}, packId: data.packId, missing: Array.isArray(data.missing) ? data.missing : [], selection: data.timeline.segments.map((_, i) => i) };
}
export function missingLabel(item) {
  if (typeof item === 'string') return item;
  return String(item?.path || item?.filename || item?.fileName || item?.file || JSON.stringify(item));
}
export function materials(timeline, index) {
  const global = timeline?.global || {};
  const shot = timeline?.segments?.[index] || {};
  const blocks = global.commonEnabled ? [global, shot] : [shot];
  return blocks.flatMap(block => {
    const list = [['refs', 'image'], ['refAudios', 'audio'], ['refVideos', 'video']].flatMap(([key, kind]) =>
      (Array.isArray(block[key]) ? block[key] : []).filter(Boolean).map(ref => ({ ...ref, kind, role: block === global ? '公共素材' : '分镜素材' })));
    return [...list, ...[['startImage', '首帧'], ['endImage', '尾帧'], ['genImage', '输入图'], ['referenceVideo', '源视频']].flatMap(([key, role]) => {
      const ref = block[key];
      return ref && (ref.imageFile || ref.videoFile || ref.fileName) ? [{ ...ref, kind: key === 'referenceVideo' ? 'video' : 'image', role }] : [];
    }), ...(block.imageFile && !block.genImage?.imageFile ? [{ imageFile: block.imageFile, kind: 'image', role: '输入图' }] : [])];
  });
}
export function mediaURL(ref, type = 'input') {
  const raw = String(ref.imageFile || ref.audioFile || ref.videoFile || ref.filename || ref.fileName || '').replaceAll('\\', '/');
  const slash = raw.lastIndexOf('/');
  const filename = raw.slice(slash + 1);
  const subfolder = slash >= 0 ? raw.slice(0, slash) : String(ref.subfolder || '');
  return '/api/media?' + new URLSearchParams({ filename, subfolder, type });
}
export function safeURL(value, origin = globalThis.location?.origin) {
  try {
    const url = new URL(value, origin);
    return /^https?:$/.test(url.protocol) && url.origin === origin ? url.href : '';
  } catch { return ''; }
}
export function dimensions(aspect, mp) {
  if (!['16:9', '9:16', '1:1', '4:3'].includes(aspect) || !Number.isFinite(mp) || mp < 0.1 || mp > 8) throw Error('输出比例或百万像素无效。');
  const [w, h] = aspect.split(':').map(Number);
  const scale = Math.sqrt(mp * 1024 * 1024 / (w * h));
  return { width: Math.max(32, Math.round(w * scale / 32) * 32), height: Math.max(32, Math.round(h * scale / 32) * 32) };
}
export function taskType(timeline, index) {
  const raw = timeline?.segments?.[index]?.taskType || timeline?.global?.taskType || 't2v';
  return String(raw).toLowerCase().match(/\b(rv2v|v2v|fl2v|r2v|i2v|t2v)\b/)?.[1] || String(raw).toLowerCase();
}
export function sourceAllowed(timeline, selection) {
  return selection.length > 0 && selection.every(i => ['v2v', 'rv2v'].includes(taskType(timeline, i)));
}
export function validate(state, settings) {
  const errors = []; const warnings = [];
  if (!state?.timeline) errors.push('请先导入导演包。');
  const selection = state?.selection || [];
  if (!selection.length) errors.push('请至少选择一个分镜。');
  for (const i of selection) {
    const shot = state?.timeline?.segments?.[i];
    if (!shot) { errors.push('分镜选择无效。'); continue; }
    const common = state.timeline.global;
    const prompt = [common?.commonEnabled ? common.prompt : '', shot.prompt].filter(Boolean).join('\n');
    if (!prompt.trim()) errors.push(`分镜 ${i + 1} 缺少提示词。`);
    const assets = materials(state.timeline, i);
    if (assets.some(ref => ref.missing || !(ref.imageFile || ref.audioFile || ref.videoFile || ref.fileName))) errors.push(`分镜 ${i + 1} 有无效或缺失素材。`);
    const task = taskType(state.timeline, i);
    if (['i2v', 'fl2v'].includes(task) && !assets.some(x => x.kind === 'image')) errors.push(`分镜 ${i + 1} 需要输入图片或首帧。`);
    if (['v2v', 'rv2v'].includes(task) && !assets.some(x => x.kind === 'video')) errors.push(`分镜 ${i + 1} 需要源视频。`);
    if (task === 'r2v' && !assets.some(x => x.kind === 'image')) errors.push(`分镜 ${i + 1} 需要参考图片。`);
    if (settings.continuityEnabled && i > 0 && !selection.includes(i - 1) && (shot.continuityFromPrev ?? true)) errors.push(`分镜 ${i + 1} 需要同时选中前置分镜 ${i}；请补选连续的前置分镜，或关闭段间引导。本次不会复用旧缓存。`);
  }
  if (state?.missing?.length) errors.push('缺失素材：' + state.missing.map(missingLabel).join('、'));
  try { dimensions(settings.aspectRatio, settings.megapixels); } catch (error) { errors.push(error.message); }
  if (!Number.isInteger(settings.frameRate) || settings.frameRate < 1 || settings.frameRate > 120) errors.push('帧率必须为 1–120 的整数。');
  if (!['generate', 'source', 'mute'].includes(settings.audioMode)) errors.push('声音模式无效。');
  if (settings.audioMode === 'source' && !sourceAllowed(state?.timeline, selection)) errors.push('原声仅适用于 v2v / rv2v 分镜。');
  if (!['segments', 'all'].includes(settings.exportMode)) errors.push('导出方式无效。');
  if (!['guide', 'continue'].includes(settings.continuityMode)) errors.push('引导方式无效。');
  if (![5, 22, 39, 56].includes(settings.continuityOverlapFrames)) errors.push('上下文帧数无效。');
  return { errors, warnings };
}
export function payload(state, settings) {
  const result = validate(state, settings);
  if (result.errors.length) throw Error(result.errors.join('\n'));
  return { timeline: state.timeline, widgets: state.widgets, selection: [...state.selection], settings: { ...settings } };
}
export function redact(text, timeline) {
  const blocks = [timeline?.global, timeline?.global?.t2vCommon, ...(timeline?.segments || [])];
  const prompts = blocks.flatMap(x => [x?.prompt, x?.negativePrompt]).filter(x => typeof x === 'string' && x.trim());
  return prompts.sort((a, b) => b.length - a.length).reduce((value, prompt) => value.replaceAll(prompt, '[提示词已隐藏]'), String(text));
}
export async function request(url, options = {}, fetcher = globalThis.fetch) {
  const { timeout = 15000, ...init } = options;
  const controller = new AbortController();
  const timer = timeout > 0 ? setTimeout(() => controller.abort(), timeout) : null;
  try {
    const response = await fetcher(url, { ...init, signal: controller.signal, cache: 'no-store' });
    let data;
    try { data = await response.json(); } catch { throw Error(`服务响应不是有效 JSON（HTTP ${response.status || '未知'}）。请确认后端已启动。`); }
    if (!response.ok) throw Error(typeof data.error === 'string' ? data.error : `请求失败（HTTP ${response.status}）。`);
    return data;
  } catch (error) {
    if (controller.signal.aborted) throw Error('请求超时。若为运行提交，请先检查生成结果，避免重复提交。');
    if (error instanceof TypeError) throw Error('无法连接后端，请检查本地服务是否启动。');
    throw error;
  } finally { clearTimeout(timer); }
}
export function singleFlight(action) {
  let pending;
  return (...args) => {
    if (pending) return pending;
    pending = Promise.resolve(action(...args)).finally(() => { pending = undefined; });
    return pending;
  };
}
