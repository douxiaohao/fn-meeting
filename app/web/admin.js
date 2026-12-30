/* AI 会议助手 · 管理后台 */
'use strict';

const BASE = location.pathname.indexOf('/app/fn-meeting') === 0
  ? '/app/fn-meeting/'
  : (location.pathname.replace(/[^/]*$/, '') || '/');

const $ = (id) => document.getElementById(id);

const STATUS = {
  pending: '排队中', transcribing: '识别中', summarizing: '生成纪要',
  done: '已完成', failed: '失败', recording: '录音中',
};

const st = { page: 1, size: 20, pages: 1, total: 0, overview: null, loaded: {}, admin: false, canEdit: false };

/* ---------- 工具 ---------- */

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

let CSRF_TOKEN = '';
let EXT_MODE = false;

async function api(path, opt) {
  const o = Object.assign({ credentials: 'same-origin' }, opt || {});
  const method = (o.method || 'GET').toUpperCase();
  if (method !== 'GET' && method !== 'HEAD') {
    o.headers = Object.assign({}, o.headers || {});
    if (CSRF_TOKEN && !o.headers['X-CSRF-Token']) o.headers['X-CSRF-Token'] = CSRF_TOKEN;
  }
  const r = await fetch(BASE + path, o);
  const ct = r.headers.get('content-type') || '';
  const data = ct.indexOf('json') >= 0 ? await r.json() : await r.text();
  if (!r.ok) {
    if (EXT_MODE && r.status === 401 && path !== 'api/auth/login') {
      location.replace(BASE + 'login.html');
    }
    if (r.status === 403 && data && data.code === 'must_change_password') {
      location.replace(BASE + 'login.html?change=1');
    }
    const msg = (data && data.detail) || (typeof data === 'string' ? data : '') || ('HTTP ' + r.status);
    const err = new Error(msg);
    err.status = r.status;
    err.data = data;
    throw err;
  }
  return data;
}

async function fnLogout() {
  try { await api('api/auth/logout', { method: 'POST' }); } catch (e) { /* ignore */ }
  location.replace(BASE + 'login.html');
}

/* ---------- 纪要渲染 ---------- */
/* mdRender / mdInline 由 report-md.js 提供，首页与后台共用一份实现。 */

function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function fmtDay(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

function fmtDur(sec) {
  sec = Math.max(0, Math.round(Number(sec) || 0));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return `${m}:${String(s).padStart(2, '0')}`;
}

function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n + ' B';
  const u = ['KB', 'MB', 'GB', 'TB'];
  let v = n / 1024;
  let i = 0;
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i += 1; }
  return v.toFixed(v >= 100 ? 0 : 1) + ' ' + u[i];
}

let toastTimer = null;
function toast(msg) {
  const el = $('toast');
  el.textContent = msg;
  el.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.remove('show'), 2200);
}

function downloadText(name, text) {
  const blob = new Blob([text || ''], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

function safeName(s) {
  return String(s || '会议').replace(/[\\/:*?"<>|]+/g, '_').slice(0, 60);
}

/* ---------- 概览 ---------- */

function bars(target, items, labelKey, valueKey, total) {
  const max = Math.max(1, ...items.map((x) => Number(x[valueKey]) || 0));
  target.innerHTML = items.length
    ? items.map((x) => {
      const v = Number(x[valueKey]) || 0;
      const pct = Math.round((v / (total || max)) * 100);
      return `<div class="bar-row">
        <span class="lab" title="${esc(x[labelKey])}">${esc(x[labelKey] || '未分类')}</span>
        <span class="track"><span class="fill" style="width:${Math.max(2, pct)}%"></span></span>
        <span class="num">${v}</span>
      </div>`;
    }).join('')
    : '<div style="color:#8a9099">暂无数据</div>';
}

async function loadOverview() {
  let d;
  try {
    d = await api('api/admin/overview');
  } catch (e) {
    toast('概览加载失败：' + e.message);
    return;
  }
  st.overview = d;

  $('stTotal').textContent = d.total;
  const doneN = (d.by_status && d.by_status.done) || 0;
  const failN = (d.by_status && d.by_status.failed) || 0;
  $('stTotalSub').textContent = `已完成 ${doneN} · 失败 ${failN}`;

  $('stDur').textContent = fmtDur(d.duration);
  $('stDurSub').textContent = d.total ? `平均 ${fmtDur(d.duration / d.total)}` : '暂无录音';

  $('stStore').textContent = fmtBytes(d.media_bytes);
  $('stStoreSub').textContent = `${d.files} 个文件`
    + (d.db_bytes ? ` · 库 ${fmtBytes(d.db_bytes)}` : '');

  $('stVp').textContent = d.voiceprints;
  $('stVpSub').textContent = `共 ${d.speaker_names} 个人`;

  // 项目 datalist
  const dl = $('projList');
  dl.innerHTML = (d.projects || []).map((p) => `<option value="${esc(p.project)}"></option>`).join('');
}

/* ---------- 历史记录 ---------- */

function levelBadge(level) {
  if (!level) return '<span style="color:#8a9099">—</span>';
  const color = level === '重要' ? '#e34d59' : level === '参考' ? '#8a9099' : '#1a73e8';
  return `<span class="badge" style="color:${color};background:#f5f7fa">${esc(level)}</span>`;
}

const SRC_DEFAULT = { record: '本系统', tmeet: '腾讯会议', audio: '语音导入', text: '文本导入', 'Apple Watch': 'Apple Watch', iPhone: 'iPhone' };
let SRC = Object.assign({}, SRC_DEFAULT);

const TM_LOGO = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAYAAABXAvmHAAAAAXNSR0IArs4c6QAAAERlWElmTU0AKgAAAAgAAYdpAAQAAAABAAAAGgAAAAAAA6ABAAMAAAABAAEAAKACAAQAAAABAAAAMKADAAQAAAABAAAAMAAAAADbN2wMAAAHw0lEQVRoBcVZTahVVRRe52n+vdT8AcVqZpOKCrJRBGF/Rg0yDIzMxDSIoECiUVODhjVoUpn90WtQDbJBRA4aPRpEk9KMgn4GGoqGmpX2Tt+3zl77rLPOPu9eMW3DvXuvtb/1rW/tn3Pvu6+a2DVTSyUiVY0Xeja1XR990S7FETORKD3fuLE+xvjJNwcEZmM4t8666YXB5oaDNicSfBAzAwi4XD6FjsXvuRmFBa7m9MnmKiPAxFdk5k4wa0edoka/mVJL7uyGX5OMR+0lUPxlKTaomEudukqWVAEwPAF90TYf+05sH9vn72MG+Sl+HpIzf6FpAfTroqOvbEBVUbSRRMEF4ujSEOrwsaP4iZ9HUZGttXMB6gK5rpYajt0N41S2ORgl7nzuBFd+ARJPzKIeKfMdiEKo5X+7ExPIvhAC8NQZ1ZodCCvcP7MgDJiezUy2WH4nzO98ff4USwzFLwLViJUnLVv3CDU+fbercEnvBFd8Evs+xsqb1LaAuMJEYDEu2Z3gykN83kVTOKJvCyAwHgFnc3cv2p3go2lREs9ETTIqGtm6l9jgFE6S1PpnFpMB07MZ6xbAuLT3sTwuXjzm8rcDi+8Ed43uDnTnOtZFuRMQX/FpYwVZD1fehBFFNAW4wKy65APrf3YnongmdrtupuqfpYgJDbJA9v5FFjbzNZba3GZWs3h+JbvvrGTZAocz/EC/ZrHIu5tEllqM4825GDtG6x4hqzQGh92wO7EYAt7bUssqFDHvbCUvTNdy/K+UNcSoFz6K37+tkmtWVLJ2eS33fFjL738HpU4HpahpvgBtnrgDK9VZjYBZPJ/iRW5aUwn+opAV+Nh/7hbsBPw5zpKlWBW/vRHPqXWrK/n0wUqW8vtO4Pd2s9tG1u2bI0SfJ4g255xvCcU/SvHJjfmz50SWYyd23VzJFb6IFKviH2/FN5GFIlyerMnAhb69A76AINgT6cpvhfgrWzbuwLl/mtdyfPV95kYU4VZVxe/oizeGvBOFwhUD/qFdaAsgslSE81P81LaueMbM4FvmWRRgr2XYiaduaI7GmiU48zshfuXAISY/mhax0R0nOof0cC61tgCCrcVA2EXxCc/VsR2wfhl24lkcp/1PjBZvaXtFBB2lXRjrDvBpM7UdK3+Vper2cQd4H+bjT8An8XgdtfJdpsKdYBHWMI5FjHwK6crPIp7cegcgmsJ5jBbg/G++TWTZ5Zb5/Pp1q/B0suPE0LATaifK9ghFIGxd+R1Y+asTeqBjARTO47MQK//I7Xgi4Xl/Ia1ThC8ApDStiLYA9aYJjCexilNjiFcu4FU8Yh5bj8+ECxRPTjYt4gF82vMXiaDPjtKEDRRAUAI+f19aeQsk40DjHViIJ9T2uyAeT53/srGIF28Fo2lzPbXnO5ALYXZM3Hu9k2FBzuWHc/GlfOfdIivPQ/yMJvQsw+ONa9Mj2HRYjxA9QrT15w6bQH8mfj8hP+dDO/SbyLYPRA4cLUwGrJnTv9Zy7Su1HBwz5vRZRDptxkNfvgNcEJWQgO9/mWGDA4p/aK/IT8dF7n9N5IsflWEQz4npX2rZ8HYt3x8TuQP9OEW8+U0Sl7T5YnIBmpW/2yTQS5+JfPRVQUvSeOiIyKY9IkdPAwPfaXwL1SJ+SIBCqIp/q5aT/MYK2OGTIutHFDF1sJbd0w3eC7dxvgPqsKQg58V8+p1yEYcOQ/zrIseSeMay8FMsAv7STqj4va14E3AERQztxNSBWrZ+UquWqM/imx2gcAiwF4e8E6UivuPKB/EMZ2NMU0TdKWL6ZxybN/riTdThU/0ipr6F+H1BvNNosZU8jI8h+57F3l5UhP2hOYH+5S0i1+Eb6KZXsfJ/OJwCWrtK9uT8Wvbh6/M8PKE27IF4PhSM23ruv43Rr8bnx+dbKvkad2vrxxCP6UZAF+d9lWxOBZCIzRGaTVET+MfCEjwmT5wJmCCC8frDFPrJBbUWXxTPPIXYlZOif9Vl8SWci5v9T0oGpzaD8QmeeefTMbfVms3BR/fpP+HgD1a6LQ7ocBaqPfxHsbuE65+tJRx9jgob3HWoHUDCf+uwWeAIYsIUknksME04k7R5UZJf43OsIpq3gq+7Aw5rQ/2fFA2f1I85VyBWEYpzk27IsNwKfHyqEZ5bKRa+9nchIj0RA3DW6NJPac6zlYh8nGHQd0UgkI7YZuHT3MSXMPQDMLwDvChsPmeJKPqiTQ67A55L/QV++j2uyEcQWq8AgtmC+PxrnCcmLpJHGxDGMpH+MMyYxtBRR2iaaibSO2K7uwh/yNG/xBQfhcKmi7G5BSL1xziHaeIToIQjQfQ7uOZ2fKajvQMEFwDms6kikTqHBTBZE4994IUaEEqctjH4DNregVJQk1WxOafz5WR50mjRB5xC1Mc3thQUcDFOocAoGm8Wbf52BxynTVoOtfGmHzCeJCbPQAySPnWlrLb4lU7CaY6hOPpdDhvqM4FzyNG/AyGIpjZE24WiNpJ1RNJWZ8GfislxBEbxjE84DrWRz/lyvPO1RyjFaOcAkUhJhoTyC4w9wQb4crw9nogb4os6ANUnovOnAlKpJaI05fVwVVRIx5mEOPKisMTXxJtRSFJwKV/it/ypAJgjArJW4HofqIxlS+Q6noXPw5q8HU9fS+AnWl14+xdK15GJKkAVjAAAAABJRU5ErkJggg==';
const SVG_ATTR = 'viewBox="0 0 16 16" width="12" height="12" fill="none" stroke="currentColor" '
  + 'stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" '
  + 'style="vertical-align:-2px;margin-right:4px"';
const SVG24_ATTR = 'viewBox="0 0 24 24" width="12" height="12" fill="none" stroke="currentColor" '
  + 'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" '
  + 'style="vertical-align:-2px;margin-right:4px"';

const ICON_SVGS = {
  mic: `<svg ${SVG_ATTR}><rect x="6.2" y="2.6" width="3.6" height="5.8" rx="1.8"/>`
    + '<path d="M4.4 7.6a3.6 3.6 0 0 0 7.2 0M8 11.2v2"/></svg>',
  tmeet: `<img src="${TM_LOGO}" width="12" height="12" alt="" style="vertical-align:-2px;margin-right:4px">`,
  wave: `<svg ${SVG_ATTR}><path d="M3.4 8h.02M5.4 5.4v5.2M8 3.2v9.6M10.6 5.4v5.2M12.6 8h.02"/></svg>`,
  doc: `<svg ${SVG_ATTR}><rect x="3.2" y="2.4" width="9.6" height="11.2" rx="1.4"/>`
    + '<path d="M5.6 5.8h4.8M5.6 8h4.8M5.6 10.2h2.8"/></svg>',
  watch: `<svg ${SVG_ATTR}><rect x="4.4" y="4.4" width="7.2" height="7.2" rx="2"/>`
    + '<path d="M6.2 4.4 6 2.2h4l-.2 2.2M6.2 11.6 6 13.8h4l-.2-2.2"/></svg>',
  phone: `<svg ${SVG_ATTR}><rect x="4.6" y="1.8" width="6.8" height="12.4" rx="1.6"/>`
    + '<path d="M7 12.6h2"/></svg>',
  shortcut: `<svg ${SVG_ATTR}><rect x="2.4" y="2.4" width="4.8" height="4.8" rx="1.2"/>`
    + '<rect x="8.8" y="8.8" width="4.8" height="4.8" rx="1.2"/>'
    + '<path d="M7.2 4.8h3.4a1.8 1.8 0 0 1 1.8 1.8v2.2"/></svg>',
  desktop: `<svg ${SVG_ATTR}><rect x="2.2" y="2.8" width="11.6" height="7.6" rx="1.4"/>`
    + '<path d="M5.8 13.2h4.4M8 10.4v2.8"/></svg>',
  robot: `<svg ${SVG_ATTR}><rect x="3.2" y="5" width="9.6" height="7.4" rx="1.8"/>`
    + '<path d="M8 2.6V5M5.6 8.4h.02M10.4 8.4h.02M6 11h4"/></svg>',
  cloud: `<svg ${SVG_ATTR}><path d="M4.6 12.2a2.8 2.8 0 0 1-.3-5.6 4 4 0 0 1 7.7-1'
    + 'a2.9 2.9 0 0 1 .4 5.7z"/></svg>`,
  note: `<svg ${SVG_ATTR}><path d="M4 2.6h5.6l2.4 2.4v8.4H4z"/><path d="M9.6 2.6V5H12M6 8h4M6 10.2h3"/></svg>`,
  link: `<svg ${SVG_ATTR}><path d="M6.8 9.2a2.6 2.6 0 0 0 3.7 0l2-2a2.6 2.6 0 0 0-3.7-3.7l-.9.9"/>`
    + '<path d="M9.2 6.8a2.6 2.6 0 0 0-3.7 0l-2 2a2.6 2.6 0 0 0 3.7 3.7l.9-.9"/></svg>',
  star: `<svg ${SVG_ATTR}><path d="M8 2.2l1.8 3.6 4 .6-2.9 2.8.7 4L8 11.3 4.4 13.2l.7-4L2.2 6.4l4-.6z"/></svg>`,
  user: `<svg ${SVG_ATTR}><circle cx="8" cy="5.6" r="2.6"/><path d="M3.4 13.4a4.6 4.6 0 0 1 9.2 0"/></svg>`,
  laptop: `<svg ${SVG24_ATTR}><path d="M20 16V7a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v9m16 0H4m16 0 1.28 2.55a1 1 0 0 1-.9 1.45H3.62a1 1 0 0 1-.9-1.45L4 16" /></svg>`,
  tablet: `<svg ${SVG24_ATTR}><rect width="16" height="20" x="4" y="2" rx="2" ry="2" /><line x1="12" x2="12.01" y1="18" y2="18" /></svg>`,
  headset: `<svg ${SVG24_ATTR}><path d="M3 11h3a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-5Zm0 0a9 9 0 1 1 18 0m0 0v5a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3Z" /><path d="M21 16v2a4 4 0 0 1-4 4h-5" /></svg>`,
  headphones: `<svg ${SVG24_ATTR}><path d="M3 14h3a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-7a9 9 0 0 1 18 0v7a2 2 0 0 1-2 2h-1a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2h3" /></svg>`,
  mic_vocal: `<svg ${SVG24_ATTR}><path d="m11 7.601-5.994 8.19a1 1 0 0 0 .1 1.298l.817.818a1 1 0 0 0 1.314.087L15.09 12" /><path d="M16.5 21.174C15.5 20.5 14.372 20 13 20c-2.058 0-3.928 2.356-6 2-2.072-.356-2.775-3.369-1.5-4.5" /><circle cx="16" cy="7" r="5" /></svg>`,
  audio_waveform: `<svg ${SVG24_ATTR}><path d="M2 13a2 2 0 0 0 2-2V7a2 2 0 0 1 4 0v13a2 2 0 0 0 4 0V4a2 2 0 0 1 4 0v13a2 2 0 0 0 4 0v-4a2 2 0 0 1 2-2" /></svg>`,
  cassette: `<svg ${SVG24_ATTR}><rect width="20" height="16" x="2" y="4" rx="2" /><circle cx="8" cy="10" r="2" /><path d="M8 12h8" /><circle cx="16" cy="10" r="2" /><path d="m6 20 .7-2.9A1.4 1.4 0 0 1 8.1 16h7.8a1.4 1.4 0 0 1 1.4 1l.7 3" /></svg>`,
  voicemail: `<svg ${SVG24_ATTR}><circle cx="6" cy="12" r="4" /><circle cx="18" cy="12" r="4" /><line x1="6" x2="18" y1="16" y2="16" /></svg>`,
  video: `<svg ${SVG24_ATTR}><path d="m16 13 5.223 3.482a.5.5 0 0 0 .777-.416V7.87a.5.5 0 0 0-.752-.432L16 10.5" /><rect x="2" y="6" width="14" height="12" rx="2" /></svg>`,
  camera: `<svg ${SVG24_ATTR}><path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z" /><circle cx="12" cy="13" r="3" /></svg>`,
  webcam: `<svg ${SVG24_ATTR}><circle cx="12" cy="10" r="8" /><circle cx="12" cy="10" r="3" /><path d="M7 22h10" /><path d="M12 22v-4" /></svg>`,
  speaker: `<svg ${SVG24_ATTR}><rect width="16" height="20" x="4" y="2" rx="2" /><path d="M12 6h.01" /><circle cx="12" cy="14" r="4" /><path d="M12 14h.01" /></svg>`,
  tv: `<svg ${SVG24_ATTR}><rect width="20" height="15" x="2" y="7" rx="2" ry="2" /><polyline points="17 2 12 7 7 2" /></svg>`,
  radio: `<svg ${SVG24_ATTR}><path d="M4.9 19.1C1 15.2 1 8.8 4.9 4.9" /><path d="M7.8 16.2c-2.3-2.3-2.3-6.1 0-8.5" /><circle cx="12" cy="12" r="2" /><path d="M16.2 7.8c2.3 2.3 2.3 6.1 0 8.5" /><path d="M19.1 4.9C23 8.8 23 15.1 19.1 19" /></svg>`,
  radio_tower: `<svg ${SVG24_ATTR}><path d="M4.9 16.1C1 12.2 1 5.8 4.9 1.9" /><path d="M7.8 4.7a6.14 6.14 0 0 0-.8 7.5" /><circle cx="12" cy="9" r="2" /><path d="M16.2 4.8c2 2 2.26 5.11.8 7.47" /><path d="M19.1 1.9a9.96 9.96 0 0 1 0 14.1" /><path d="M9.5 18h5" /><path d="m8 22 4-11 4 11" /></svg>`,
  podcast: `<svg ${SVG24_ATTR}><path d="M16.85 18.58a9 9 0 1 0-9.7 0" /><path d="M8 14a5 5 0 1 1 8 0" /><circle cx="12" cy="11" r="1" /><path d="M13 17a1 1 0 1 0-2 0l.5 4.5a.5.5 0 1 0 1 0Z" /></svg>`,
  disc: `<svg ${SVG24_ATTR}><circle cx="12" cy="12" r="10" /><path d="M6 12c0-1.7.7-3.2 1.8-4.2" /><circle cx="12" cy="12" r="2" /><path d="M18 12c0 1.7-.7 3.2-1.8 4.2" /></svg>`,
  smartphone: `<svg ${SVG24_ATTR}><rect width="14" height="20" x="5" y="2" rx="2" ry="2" /><path d="M12 18h.01" /></svg>`,
  dual_phone: `<svg ${SVG24_ATTR}><rect width="10" height="14" x="3" y="8" rx="2" /><path d="M5 4a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v16a2 2 0 0 1-2 2h-2.4" /><path d="M8 18h.01" /></svg>`,
  monitor: `<svg ${SVG24_ATTR}><rect width="20" height="14" x="2" y="3" rx="2" /><line x1="8" x2="16" y1="21" y2="21" /><line x1="12" x2="12" y1="17" y2="21" /></svg>`,
  printer: `<svg ${SVG24_ATTR}><path d="M6 18H4a2 2 0 0 1-2-2v-5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v5a2 2 0 0 1-2 2h-2" /><path d="M6 9V3a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v6" /><rect x="6" y="14" width="12" height="8" rx="1" /></svg>`,
  projector: `<svg ${SVG24_ATTR}><path d="M5 7 3 5" /><path d="M9 6V3" /><path d="m13 7 2-2" /><circle cx="9" cy="13" r="3" /><path d="M11.83 12H20a2 2 0 0 1 2 2v4a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2v-4a2 2 0 0 1 2-2h2.17" /><path d="M16 16h2" /></svg>`,
  presentation: `<svg ${SVG24_ATTR}><path d="M2 3h20" /><path d="M21 3v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V3" /><path d="m7 21 5-5 5 5" /></svg>`,
  server: `<svg ${SVG24_ATTR}><rect width="20" height="8" x="2" y="2" rx="2" ry="2" /><rect width="20" height="8" x="2" y="14" rx="2" ry="2" /><line x1="6" x2="6.01" y1="6" y2="6" /><line x1="6" x2="6.01" y1="18" y2="18" /></svg>`,
  hard_drive: `<svg ${SVG24_ATTR}><line x1="22" x2="2" y1="12" y2="12" /><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z" /><line x1="6" x2="6.01" y1="16" y2="16" /><line x1="10" x2="10.01" y1="16" y2="16" /></svg>`,
  usb: `<svg ${SVG24_ATTR}><circle cx="10" cy="7" r="1" /><circle cx="4" cy="20" r="1" /><path d="M4.7 19.3 19 5" /><path d="m21 3-3 1 2 2Z" /><path d="M9.26 7.68 5 12l2 5" /><path d="m10 14 5 2 3.5-3.5" /><path d="m18 12 1-1 1 1-1 1Z" /></svg>`,
  bluetooth: `<svg ${SVG24_ATTR}><path d="m7 7 10 10-5 5V2l5 5L7 17" /></svg>`,
  wifi: `<svg ${SVG24_ATTR}><path d="M12 20h.01" /><path d="M2 8.82a15 15 0 0 1 20 0" /><path d="M5 12.859a10 10 0 0 1 14 0" /><path d="M8.5 16.429a5 5 0 0 1 7 0" /></svg>`,
  router: `<svg ${SVG24_ATTR}><rect width="20" height="8" x="2" y="14" rx="2" /><path d="M6.01 18H6" /><path d="M10.01 18H10" /><path d="M15 10v4" /><path d="M17.84 7.17a4 4 0 0 0-5.66 0" /><path d="M20.66 4.34a8 8 0 0 0-11.31 0" /></svg>`,
  antenna: `<svg ${SVG24_ATTR}><path d="M2 12 7 2" /><path d="m7 12 5-10" /><path d="m12 12 5-10" /><path d="m17 12 5-10" /><path d="M4.5 7h15" /><path d="M12 16v6" /></svg>`,
  cast: `<svg ${SVG24_ATTR}><path d="M2 8V6a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-6" /><path d="M2 12a9 9 0 0 1 8 8" /><path d="M2 16a5 5 0 0 1 4 4" /><line x1="2" x2="2.01" y1="20" y2="20" /></svg>`,
  airplay: `<svg ${SVG24_ATTR}><path d="M5 17H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h16a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2h-1" /><path d="m12 15 5 6H7Z" /></svg>`,
  screenshare: `<svg ${SVG24_ATTR}><path d="M13 3H4a2 2 0 0 0-2 2v10a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-3" /><path d="M8 21h8" /><path d="M12 17v4" /><path d="m17 8 5-5" /><path d="M17 3h5v5" /></svg>`,
  gamepad: `<svg ${SVG24_ATTR}><line x1="6" x2="10" y1="11" y2="11" /><line x1="8" x2="8" y1="9" y2="13" /><line x1="15" x2="15.01" y1="12" y2="12" /><line x1="18" x2="18.01" y1="10" y2="10" /><path d="M17.32 5H6.68a4 4 0 0 0-3.978 3.59c-.006.052-.01.101-.017.152C2.604 9.416 2 14.456 2 16a3 3 0 0 0 3 3c1 0 1.5-.5 2-1l1.414-1.414A2 2 0 0 1 9.828 16h4.344a2 2 0 0 1 1.414.586L17 18c.5.5 1 1 2 1a3 3 0 0 0 3-3c0-1.545-.604-6.584-.685-7.258-.007-.05-.011-.1-.017-.151A4 4 0 0 0 17.32 5z" /></svg>`,
  keyboard: `<svg ${SVG24_ATTR}><path d="M10 8h.01" /><path d="M12 12h.01" /><path d="M14 8h.01" /><path d="M16 12h.01" /><path d="M18 8h.01" /><path d="M6 8h.01" /><path d="M7 16h10" /><path d="M8 12h.01" /><rect width="20" height="16" x="2" y="4" rx="2" /></svg>`,
  mouse: `<svg ${SVG24_ATTR}><rect x="5" y="2" width="14" height="20" rx="7" /><path d="M12 6v4" /></svg>`,
};

let SRC_ICON = {
  record: ICON_SVGS.mic, tmeet: ICON_SVGS.tmeet, audio: ICON_SVGS.wave,
  text: ICON_SVGS.doc, 'Apple Watch': ICON_SVGS.watch, iPhone: ICON_SVGS.phone,
  watch: ICON_SVGS.watch, iphone: ICON_SVGS.phone,
};
let SOURCE_ITEMS = [];
let SOURCE_ICONS = [];

function iconSvg(key) {
  return ICON_SVGS[key] || ICON_SVGS.link;
}

function populateSourceFilter() {
  const sel = $('fSource');
  if (!sel) return;
  const cur = sel.value;
  const list = SOURCE_ITEMS.length
    ? SOURCE_ITEMS
    : Object.keys(SRC_DEFAULT).map((v) => ({ value: v, label: SRC_DEFAULT[v] }));
  let html = '<option value="">全部来源</option>';
  list.forEach((it) => {
    if (!it || !it.value) return;
    html += `<option value="${esc(it.value)}">${esc(it.label || it.value)}</option>`;
  });
  sel.innerHTML = html;
  if (cur && Array.from(sel.options).some((o) => o.value === cur)) sel.value = cur;
}

function applySourceDict(items, icons) {
  if (Array.isArray(icons) && icons.length) SOURCE_ICONS = icons;
  if (!Array.isArray(items) || !items.length) { populateSourceFilter(); return; }
  SOURCE_ITEMS = items;
  const labels = {};
  const ics = {};
  items.forEach((it) => {
    if (!it || !it.value) return;
    labels[it.value] = it.label || it.value;
    ics[it.value] = iconSvg(it.icon);
  });
  SRC = labels;
  SRC_ICON = ics;
  if (SRC['Apple Watch']) { SRC.watch = SRC['Apple Watch']; SRC_ICON.watch = SRC_ICON['Apple Watch']; }
  if (SRC.iPhone) { SRC.iphone = SRC.iPhone; SRC_ICON.iphone = SRC_ICON.iPhone; }
  populateSourceFilter();
  if ($('rows')) loadList();
}

async function loadSourceDict() {
  try {
    const d = await api('api/sources');
    applySourceDict(d && d.items, d && d.icons);
  } catch (e) {
    populateSourceFilter();
  }
}

function srcBadge(m) {
  const s = (m && (m.source || 'record')) || 'record';
  const label = (m && m.source_label) || SRC[s] || s;
  const tip = m && m.source_ref ? ` title="来源：${esc(m.source_ref)}"` : '';
  return `<span class="badge src" style="background:#eef2f8;color:#41546e"${tip}>${SRC_ICON[s] || ICON_SVGS.link}${esc(label)}</span>`;
}

function currentQuery() {
  const q = new URLSearchParams();
  const pairs = [
    ['q', $('fq').value.trim()],
    ['project', $('fProject').value.trim()],
    ['level', $('fLevel').value],
    ['status', $('fStatus').value],
    ['source', $('fSource').value],
    ['from', $('fFrom').value],
    ['to', $('fTo').value],
  ];
  pairs.forEach(([k, v]) => { if (v) q.set(k, v); });
  q.set('page', String(st.page));
  q.set('size', String(st.size));
  return q;
}

async function loadList() {
  const tbody = $('rows');
  tbody.innerHTML = '<tr><td colspan="9" style="color:#8a9099">加载中…</td></tr>';
  let d;
  try {
    d = await api('api/admin/meetings?' + currentQuery().toString());
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="9" style="color:#e34d59">加载失败：${esc(e.message)}</td></tr>`;
    return;
  }
  st.total = d.total;
  st.pages = d.pages;

  if (!d.items.length) {
    tbody.innerHTML = '<tr><td colspan="9" style="color:#8a9099">没有匹配的会议</td></tr>';
  } else {
    tbody.innerHTML = d.items.map((m) => `
      <tr>
        <td>${fmtTime(m.created_at)}</td>
        <td class="title" title="${esc(m.title)}">${esc(m.title)}</td>
        <td>${esc(m.project || '—')}</td>
        <td>${levelBadge(m.level)}</td>
        <td>${srcBadge(m)}</td>
        <td><span class="badge ${esc(m.status)}">${esc(STATUS[m.status] || m.status)}</span></td>
        <td>${m.duration ? fmtDur(m.duration) : '—'}</td>
        <td>${fmtBytes(m.bytes)}</td>
        <td>
          <button class="btn-xs" data-act="view" data-id="${esc(m.id)}">查看</button>
          ${m.audio_file ? `<a class="btn-xs" href="${BASE}media/${encodeURIComponent(m.audio_file)}?download=1">录音</a>` : ''}
          ${m.tlen ? `<button class="btn-xs" data-act="resum" data-id="${esc(m.id)}">重纪要</button>` : ''}
          <button class="btn-xs danger" data-act="del" data-id="${esc(m.id)}"
            data-title="${esc(m.title)}">删除</button>
        </td>
      </tr>`).join('');
  }

  $('pagerInfo').textContent = `共 ${d.total} 条 · 第 ${d.page}/${d.pages} 页`;
  $('prevPage').disabled = d.page <= 1;
  $('nextPage').disabled = d.page >= d.pages;
}

$('rows').addEventListener('click', async (ev) => {
  const btn = ev.target.closest('button[data-act]');
  if (!btn) return;
  const act = btn.dataset.act;
  const id = btn.dataset.id;
  if (act === 'view') return openDetail(id);
  if (act === 'del') return deleteMeeting(id, btn.dataset.title || '');
  if (act === 'resum') {
    if (!confirm('按当前逐字稿重新生成纪要？会覆盖现有纪要。')) return;
    btn.disabled = true;
    try {
      await api('api/meetings/' + id + '/resummarize', { method: 'POST' });
      toast('已提交，稍后刷新查看');
      setTimeout(loadList, 4000);
    } catch (e) {
      toast('提交失败：' + e.message);
    } finally {
      btn.disabled = false;
    }
  }
});

async function deleteMeeting(id, title) {
  if (!confirm(`删除会议「${title}」？录音和纪要会一并删除，不可恢复。`)) return;
  try {
    await api('api/meetings/' + id, { method: 'DELETE' });
    toast('已删除');
    loadList();
    loadOverview();
  } catch (e) {
    toast('删除失败：' + e.message);
  }
}

/* ---------- 详情 ---------- */

function fmtSegments(m) {
  // 文本导入的 transcript 是别处来的整篇文章，按行拆开会变成几百条「说话人1 0:00」
  if (m.source === 'text') {
    return `<div class="report">${esc(m.transcript || '（无原文）')}</div>`;
  }
  const map = {};
  try { Object.assign(map, JSON.parse(m.speaker_map || '{}')); } catch (e) { /* ignore */ }
  const segs = m.segments || [];
  if (segs.length) {
    return '<div class="seg-list">' + segs.map((s) => {
      // spk 为空的行（分段标记、无法归属的句子）只是普通文本，不该冠上说话人和时间
      if (s.spk === null || s.spk === undefined) {
        return `<div class="seg"><div class="who"></div>
          <div class="txt" style="color:#8a9099">${esc(s.text)}</div></div>`;
      }
      const who = map[String(s.spk)] || `说话人${Number(s.spk) + 1}`;
      return `<div class="seg">
        <div class="who">${esc(who)}<div class="tm">${fmtDur(s.start)}</div></div>
        <div class="txt">${esc(s.text)}</div>
      </div>`;
    }).join('') + '</div>';
  }
  return `<div class="report">${esc(m.transcript || '（无逐字稿）')}</div>`;
}

async function openDetail(id) {
  $('mTitle').textContent = '加载中…';
  $('mBody').innerHTML = '';
  $('modal').classList.remove('hidden');
  let m;
  try {
    m = await api('api/meetings/' + id);
  } catch (e) {
    $('mTitle').textContent = '加载失败';
    $('mBody').innerHTML = `<div style="color:#e34d59">${esc(e.message)}</div>`;
    return;
  }
  $('mTitle').textContent = m.title || '会议详情';

  const audioUrl = m.audio_file
    ? BASE + 'media/' + encodeURIComponent(m.audio_file)
    : '';
  const baseName = safeName(m.title);

  $('mBody').innerHTML = `
    <div class="kv">
      <span>时间：${fmtTime(m.created_at)}</span>
      <span>用户：${esc(m.owner_name || m.owner_uid || '—')}</span>
      <span>项目：${esc(m.project || '—')}</span>
      <span>级别：${esc(m.level || '未分类')}</span>
      <span>来源：${esc(SRC[m.source || 'record'] || m.source || '本系统')}${
        m.source_ref ? '（' + esc(m.source_ref) + '）' : ''}</span>
      <span>状态：${esc(STATUS[m.status] || m.status)}</span>
      <span>时长：${m.duration ? fmtDur(m.duration) : '—'}</span>
    </div>
    ${m.error ? `<div style="color:#e34d59;font-size:12px;margin-bottom:12px">错误：${esc(m.error)}</div>` : ''}
    ${audioUrl ? `<audio controls preload="none" src="${audioUrl}"></audio>` : '<div style="color:#8a9099;font-size:12px;margin-bottom:12px">没有录音文件</div>'}
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px">
      ${audioUrl ? `<a class="btn-xs" href="${audioUrl}?download=1">下载录音</a>` : ''}
      ${m.report ? '<button class="btn-xs" id="dlReport">下载纪要</button>' : ''}
      ${m.transcript ? `<button class="btn-xs" id="dlTranscript">下载${m.source === 'text' ? '原文' : '逐字稿'}</button>` : ''}
      ${m.transcript ? '<button class="btn-xs" id="regen">重新生成纪要</button>' : ''}
    </div>
    <h3 style="font-size:13px;color:#8a9099;margin:0 0 8px">会议纪要</h3>
    <div class="report" style="margin-bottom:18px">${m.report ? mdRender(m.report) : '（尚未生成）'}</div>
    <h3 style="font-size:13px;color:#8a9099;margin:0 0 8px">${m.source === 'text' ? '导入原文' : '逐字稿'}</h3>
    ${fmtSegments(m)}`;

  const dlReport = $('dlReport');
  if (dlReport) dlReport.onclick = () => downloadText(`${baseName}-纪要.md`, mdNormalize(m.report || ''));
  const dlT = $('dlTranscript');
  if (dlT) dlT.onclick = () => downloadText(
    `${baseName}-${m.source === 'text' ? '原文' : '逐字稿'}.txt`, m.transcript || '');
  const regen = $('regen');
  if (regen) regen.onclick = async () => {
    if (!confirm('按当前逐字稿重新生成纪要？会覆盖现有纪要。')) return;
    regen.disabled = true;
    try {
      await api('api/meetings/' + id + '/resummarize', { method: 'POST' });
      toast('已提交，几秒后重开查看');
      setTimeout(() => openDetail(id), 5000);
    } catch (e) {
      toast('提交失败：' + e.message);
      regen.disabled = false;
    }
  };
}

$('mClose').onclick = () => $('modal').classList.add('hidden');
$('modal').addEventListener('click', (ev) => {
  if (ev.target === $('modal')) $('modal').classList.add('hidden');
});
document.addEventListener('keydown', (ev) => {
  if (ev.key !== 'Escape') return;
  // 独立浮层（积分记录 / 积分任务记录 / 追溯）先关，再关主弹窗
  const rw = $('rewardsModal');
  if (rw && !rw.classList.contains('hidden')) {
    rw.classList.add('hidden');
    return;
  }
  const cr = $('creditsModal');
  if (cr && !cr.classList.contains('hidden')) {
    cr.classList.add('hidden');
    return;
  }
  // 追溯弹窗盖在详情上面，Esc 先关它
  const tr = $('traceModal');
  if (tr && !tr.classList.contains('hidden')) {
    tr.classList.add('hidden');
    return;
  }
  const im = $('iconModal');
  if (im && !im.classList.contains('hidden')) { closeIconPicker(); return; }
  const sm = $('srcModal');
  if (sm && !sm.classList.contains('hidden')) { closeSourceModal(); return; }
  $('modal').classList.add('hidden');
});

/* ---------- 积分查询记录弹窗 ---------- */

function renderCreditsHistory(list) {
  const fmt = (n) => Number(n || 0).toLocaleString('zh-CN', { maximumFractionDigits: 2 });
  const items = Array.isArray(list) ? list : [];
  if (!items.length) {
    $('crBody').innerHTML = '<div class="cr-empty">还没有查询记录</div>';
    return;
  }
  $('crBody').innerHTML = items.map((r) => {
    const at = esc(r.at || '—');
    if (!r.ok) {
      return `<div class="cr-item">
        <div class="cr-top"><span class="cr-time">${at}</span><span class="cr-tag bad">失败</span></div>
        <div class="cr-err">${esc(r.error || '积分查询失败')}</div>
      </div>`;
    }
    const groups = (r.groups || []).filter(g => Number(g.remain) > 0)
      .map(g => `${esc(g.name)} ${fmt(g.remain)}`).join(' / ');
    return `<div class="cr-item">
      <div class="cr-top"><span class="cr-time">${at}</span><span class="cr-tag ok">成功</span></div>
      <div class="cr-total">${fmt(r.total)}<span class="cr-unit">积分</span>${
        r.subscription ? `<span class="cr-sub">${esc(r.subscription)}${r.is_paid_user ? ' · 付费' : ''}</span>` : ''}</div>
      <div class="cr-meta">${esc(r.nickname || 'WorkBuddy')}${r.uid_tail ? ' · ' + esc(r.uid_tail) : ''}${
        groups ? ' ｜ ' + groups : ''}</div>
    </div>`;
  }).join('');
}

$('crClose').onclick = () => $('creditsModal').classList.add('hidden');
$('creditsModal').addEventListener('click', (ev) => {
  if (ev.target === $('creditsModal')) $('creditsModal').classList.add('hidden');
});

/* ---------- 参数配置 ---------- */

function setHint(id, text, cls) {
  const el = $(id);
  el.textContent = text;
  el.className = 'hint' + (cls ? ' ' + cls : '');
}

/* ---------- 参数配置（B 方案）：左侧常驻导航 + 右侧单分区编辑 ---------- */

let CFG_SAVED = null;   // 服务端已保存的配置快照（「当前生效链路」只读它，保存后才刷新）
let cfgDirty = false;   // 表单有未保存改动（只提示，不影响生效链路显示）
let cfgSec = 'rt';      // 当前配置分区

const CFG_PROV = {
  tencent: { name: '腾讯云', en: 'TRTC 录音识别', icon: 'prov-tencent.png', feat: '最稳 · 按量付费' },
  local: { name: '本地模型', en: 'sherpa-onnx · 飞牛 NAS', icon: 'fnos-icon.png', feat: '自有算力 · 不计费' },
  builtin: { name: '内置模型', en: 'wespeaker · 随应用打包', icon: 'fnos-icon.png', feat: 'wespeaker · 免安装 · 数据存本地' },
  qwen: { name: 'Qwen', en: '阿里云百炼', icon: 'prov-qwen.png', feat: '高准确率 · 按 token' },
  workbuddy: { name: 'WorkBuddy', en: '内置 CLI', icon: 'workbuddy-icon.png', feat: '内置 CLI · 免密钥' },
  api: { name: '云端 API', en: 'OpenAI 兼容', icon: 'prov-deepseek.png', feat: 'DeepSeek / 百炼 / 任意兼容端点' },
};

/* 「当前生效链路」只按已保存的配置渲染，保存/重新读取后才会变化 */
function cfgChainHTML(c) {
  const asr = (v) => (v === 'local' ? 'local'
    : (v === 'qwen' ? 'qwen' : (v === 'workbuddy' ? 'workbuddy' : 'tencent')));
  const rtOn = c.rt_enabled !== false;
  const rt = asr(c.rt_provider);
  const off = asr(c.off_provider);
  const vp = c.vp_provider === 'builtin' ? 'builtin'
    : (c.vp_provider === 'local' ? 'local' : 'tencent');
  const llm = c.llm_provider === 'workbuddy' ? 'workbuddy' : 'api';
  const wbInt = (c.wb_mode || 'internal') === 'internal';   // 内置 CLI：整段带说话人分离
  const wbSep = wbInt;
  const rtModel = rt === 'local' ? '本地 paraformer'
    : (rt === 'qwen' ? ('Qwen ' + (c.qwen_model_rt || 'qwen-audio-3.1-asr-flash-streaming'))
      : (rt === 'workbuddy' ? ('WorkBuddy cloud-asr-3' + (wbInt ? '（内置 CLI）' : '')) : '腾讯云 bigmodel'));
  const offModel = off === 'local' ? '本地 paraformer'
    : (off === 'qwen' ? ('Qwen ' + (c.qwen_model_off || 'qwen-audio-3.1-asr-flash-filetrans'))
      : (off === 'workbuddy' ? ('WorkBuddy ' + (wbInt ? 'wb-asr（内置 CLI · 带分人）' : 'cloud-asr-3'))
        : '腾讯云 bigmodel'));
  const prov = (key) => CFG_PROV[key] || { name: key, icon: '' };
  const vpTip = vp === 'builtin' ? '内置声纹 wespeaker'
    : (vp === 'local' ? ('本地声纹 ' + (c.vp_local_model || 'wespeaker')) : '腾讯云声纹');
  const rows = [
    rtOn
      ? { k: '实时', icon: prov(rt).icon, name: prov(rt).name, tip: rtModel }
      : { k: '实时', off: true, name: '已关闭', tip: '实时上屏已关闭，录音结束后只做整段识别' },
    { k: '整段', icon: prov(off).icon, name: prov(off).name, tip: offModel },
    off === 'workbuddy' && !wbSep
      ? { k: '声纹', warn: true, name: '已停用', tip: '外部中继的 WorkBuddy 整段为纯文本，声纹自动认人不可用' }
      : { k: '声纹', icon: prov(vp).icon, name: prov(vp).name, tip: vpTip },
    llm === 'workbuddy'
      ? { k: '纪要', icon: prov('workbuddy').icon, name: 'WorkBuddy',
        tip: (c.wb_llm_model || 'deepseek-v4.1-flash') + (wbInt ? ' · 内置 CLI' : '') }
      : { k: '纪要', icon: prov('api').icon, name: '云端 API', tip: c.llm_model || '未配置' },
  ];
  return rows.map((r) => `<div class="cfg-chain-row${r.off ? ' off' : ''}" title="${esc(r.tip || '')}">`
    + `<span class="k">${r.k}</span>`
    + (r.icon ? `<img src="${r.icon}" alt="">` : '')
    + (r.warn ? `<b class="warn">${esc(r.name)}</b>` : `<b>${esc(r.name)}</b>`)
    + '</div>').join('');
}

function cfgRenderChain() {
  const box = $('cfgChips');
  if (!box) return;
  box.innerHTML = CFG_SAVED ? cfgChainHTML(CFG_SAVED)
    : '<div class="cfg-chain-row off"><span class="k">—</span><b>读取中…</b></div>';
}

function cfgParamsHTML(cap, prov) {
  const p = CFG_PROV[prov] || { name: prov, en: '', icon: '' };
  return `<img class="ico" src="${p.icon}" alt=""><b>${esc(p.name)}</b>`
    + `<span class="sub">${esc(p.en || '')}</span>`
    + '<span class="right badge done">当前选用</span>';
}

/* 共用参数块（腾讯云凭证 / 本地服务 / Qwen / WorkBuddy 中继）按当前分区与来源搬进对应面板 */
function cfgPlaceShared() {
  const panel = document.querySelector('.cfg-panel:not(.hidden)')
    || document.querySelector('.cfg-panel[data-sec="' + cfgSec + '"]');
  const slots = {};
  if (panel) {
    panel.querySelectorAll('.cfg-prov-params:not(.hidden) [data-slot]').forEach((s) => {
      slots[s.dataset.slot] = s;
    });
  }
  const home = $('cfgBoxHome');
  ['boxTc', 'boxLocal', 'boxQwen', 'boxWb', 'boxWbChecks'].forEach((id) => {
    const box = $(id);
    if (!box) return;
    const slot = slots[id];
    if (slot) {
      if (box.parentNode !== slot) slot.appendChild(box);
    } else if (home && box.parentNode !== home) {
      home.appendChild(box);
    }
  });
}

/* ---------- 参数配置：提供方联动 ---------- */

function cfgProviders() {
  const rtOn = $('cRtEnabled').checked;
  const asr = (v) => (v === 'local' ? 'local'
    : (v === 'qwen' ? 'qwen' : (v === 'workbuddy' ? 'workbuddy' : 'tencent')));
  const rt = asr($('cRtProvider').value);
  const off = asr($('cOffProvider').value);
  const vpRaw = $('cVpProvider').value;
  const vp = vpRaw === 'builtin' ? 'builtin' : (vpRaw === 'local' ? 'local' : 'tencent');
  const qwRt = rtOn && rt === 'qwen';
  const qwOff = off === 'qwen';
  const wbRt = rtOn && rt === 'workbuddy';
  const wbOff = off === 'workbuddy';
  const llm = $('cLlmProvider').value === 'workbuddy' ? 'workbuddy' : 'api';
  // WorkBuddy 取用方式：internal=内置 CLI（整段带说话人分离），external=外部中继（整段纯文本）
  const wbMode = $('cWbMode').value === 'external' ? 'external' : 'internal';
  const wbInt = wbMode === 'internal';
  return { rtOn, rt, off, tcRt: rtOn && rt === 'tencent', tcOff: off === 'tencent',
    loRt: rtOn && rt === 'local', loOff: off === 'local',
    qwRt, qwOff, qw: qwRt || qwOff, wbRt, wbOff, wbMode, wbInt, wbExt: !wbInt, wbSep: wbInt,
    vp, vpTc: vp === 'tencent', vpLo: vp === 'local', vpBi: vp === 'builtin',
    llm, llmApi: llm === 'api', llmWb: llm === 'workbuddy',
    wb: llm === 'workbuddy' || wbRt || wbOff };
}

/* 只读提示文案：普通用户 / 管理员经外部入口访问（配置与账号管理只读） */
const CFG_RO_NOTE_USER = '当前为只读视图：可以查看识别/纪要模型、声纹来源与费用单价，但不能切换模型或修改配置，如需调整请联系管理员。';
const CFG_RO_NOTE_NAS = '当前通过外部入口访问：参数配置仅可查看，不能修改或保存；如需调整，请通过飞牛 NAS 访问本应用的「管理后台 → 参数配置」。';
const ACC_RO_NOTE_NAS = '当前通过外部入口访问：账号管理仅可查看，不能新增/编辑/停用/删除账号、重置密码、切换外部登录入口或管理设备令牌；如需修改，请通过飞牛 NAS 访问本应用的「管理后台 → 账号管理」。';

/* 参数配置只读：普通用户，或管理员经外部入口访问（修改只允许在飞牛 NAS 入口进行） */
function cfgLockReadonly() {
  if (st.admin && st.canEdit) return;
  const tab = $('tab-config');
  if (!tab) return;
  tab.querySelectorAll('.cfg-panel input, .cfg-panel select, .cfg-panel textarea').forEach((el) => {
    el.disabled = true;
  });
  tab.querySelectorAll('.cfg-panel .prov-grid .prov, .cfg-panel .wb-mode-seg button').forEach((b) => {
    b.disabled = true;
  });
  ['checkVpLocal', 'checkVpBuiltin', 'checkLocal', 'checkQwen', 'checkWbLlm', 'checkWbCredits',
    'wbIntLogin', 'wbIntLogout', 'wbIntCopy', 'wbRewardsRunPrimary', 'wbRewardsRunClaim',
    'reloadCfg', 'saveCfg'].forEach((id) => {
    const el = $(id);
    if (el) el.classList.add('hidden');
  });
}

/* WorkBuddy 方式切换后同步各处文案：模型名、卡片副标题、纪要提示、令牌提示 */
function wbModeTexts(p) {
  const intl = p.wbInt;
  const setTxt = (id, t) => { const el = $(id); if (el) el.textContent = t; };
  const setVal = (id, t) => { const el = $(id); if (el) el.value = t; };
  setVal('cWbRtModel', 'cloud-asr-3（固定）');
  setTxt('hWbRtModel', intl ? '内置 CLI 经网关直连云端（cloud-asr-3 流式）' : '容器内直连云端，不另配密钥');
  setVal('cWbOffModel', intl ? 'wb-asr（固定）' : 'cloud-asr-3（固定）');
  setTxt('hWbOffModel', intl ? '内置 CLI 整段识别：输出带时间戳与说话人（spk），可自动认人'
    : '输入 16k WAV 每段 ≤ 80 秒（自动切片）');
  setTxt('hWbLlmHint', intl
    ? '内置 CLI 用网关的纪要模型生成；实时上屏 cloud-asr-3、整段识别 wb-asr 都带说话人分离'
    : '实时上屏与整段识别用同一中继的 cloud-asr-3（容器内直连云端，不另配密钥）；整段识别无说话人分离');
  const feat = (cap, txt) => {
    const el = document.querySelector('#tab-config .prov-grid[data-cap="' + cap + '"] .prov[data-p="workbuddy"] .feat');
    if (el) el.textContent = txt;
  };
  feat('rt', intl ? '内置 CLI · 带说话人分离' : '免密钥 · 无说话人分离');
  feat('off', intl ? '内置 CLI · 带说话人分离' : '免密钥 · 无说话人分离');
  feat('llm', intl ? '内置 CLI · 免密钥' : 'NAS 客户端中继 · 免密钥');
  // 分段按钮选中态
  document.querySelectorAll('#tab-config .wb-mode-seg button').forEach((b) => {
    b.classList.toggle('on', b.dataset.wbm === p.wbMode);
  });
  // 外部中继字段（地址/令牌）与内置 CLI 登录块互斥显示
  document.querySelectorAll('#tab-config .cfg-field[data-need="wb_ext"]').forEach((f) => {
    f.classList.toggle('hidden', intl);
  });
  const intBox = $('boxWbInt');
  if (intBox) intBox.classList.toggle('hidden', !intl);
  if (!intl) {
    const auth = $('wbIntAuth');
    if (auth) auth.classList.add('hidden');
    wbIntStopPolling();
  }
  // 中继令牌提示：内部模式不用令牌
  const tail = (CFG_SAVED && CFG_SAVED.wb_llm_token_tail) || '';
  if (intl) {
    setHint('hWbLlmToken', '内置 CLI 不需要中继地址与令牌', '');
  } else {
    setHint('hWbLlmToken', tail ? `已配置（尾号 ${tail}），留空不修改` : '未配置：WorkBuddy 通道不可用',
      tail ? 'ok' : 'warn');
  }
}

function cfgRefresh() {
  const p = cfgProviders();
  const tc = p.tcRt || p.tcOff;
  const lo = p.loRt || p.loOff;
  // WorkBuddy 中继同时服务「纪要 / 实时识别 / 整段识别」，任一在用都可编辑
  const need = { tc: tc, rt: p.tcRt, off: p.tcOff, lo: lo, lo_off: p.loOff,
    qw: p.qw, qw_rt: p.qwRt, qw_off: p.qwOff, vp_tc: p.vpTc, vp_lo: p.vpLo, vp_bi: p.vpBi,
    llm_api: p.llmApi, llm_wb: p.wb, wb_ext: p.wb && p.wbExt, wb_int: p.wb && p.wbInt };

  // 字段级：data-need 声明这一项归谁用（tc 凭证/语言、rt 实时引擎、off 整段引擎、lo 本地、lo_off 本地说话人分离、qw Qwen）
  const tab = $('tab-config');
  if (tab) {
    tab.querySelectorAll('.cfg-field[data-need]').forEach((f) => {
      const on = !!need[f.dataset.need];
      f.classList.toggle('off', !on);
      f.querySelectorAll('input,select,button').forEach((el) => {
        el.disabled = el.dataset.ro !== undefined ? true : !on;
      });
    });
  }

  // 整段识别走外部中继 WorkBuddy：无说话人分离 → 声纹认人分区整体置灰（配置保留，切回自动恢复）；
  // 内置 CLI 的整段 wb-asr 带说话人分离，不置灰
  const vpBlocked = p.off === 'workbuddy' && !p.wbSep;
  const vpCard = $('cardVp');
  if (vpCard) {
    vpCard.classList.toggle('cfg-blocked', vpBlocked);
    vpCard.querySelectorAll('.cfg-field[data-need]').forEach((f) => {
      const on = !f.classList.contains('off');
      f.querySelectorAll('input,select,button').forEach((el) => {
        el.disabled = vpBlocked ? true : (el.dataset.ro !== undefined ? true : !on);
      });
    });
  }
  if ($('cfgVpWbOff')) $('cfgVpWbOff').style.display = vpBlocked ? 'block' : 'none';

  // 模型选择卡：选中态与禁用态
  const valOf = { rt: p.rtOn ? p.rt : null, off: p.off, vp: vpBlocked ? null : p.vp, llm: p.llm };
  document.querySelectorAll('#tab-config .prov-grid[data-cap]').forEach((grid) => {
    const cap = grid.dataset.cap;
    const v = valOf[cap];
    grid.querySelectorAll('.prov').forEach((b) => {
      const staticOff = cap === 'llm' && b.dataset.p === 'local';   // 本地大模型未部署
      b.classList.toggle('on', !!v && b.dataset.p === v);
      if (cap === 'rt') b.disabled = !p.rtOn;
      else if (cap === 'vp') b.disabled = vpBlocked;
      else b.disabled = staticOff;
    });
  });

  // 分区参数面板：只显示当前选中来源的参数，并更新「当前选用」头部
  [['rt', p.rt], ['off', p.off], ['vp', p.vp], ['llm', p.llm]].forEach((pair) => {
    const cap = pair[0];
    const prov = pair[1];
    const panel = document.querySelector('.cfg-panel[data-sec="' + cap + '"]');
    if (!panel) return;
    panel.querySelectorAll('.cfg-prov-params').forEach((blk) => {
      blk.classList.toggle('hidden', blk.dataset.prov !== prov);
    });
    const head = panel.querySelector('.cfg-params-head[data-head="' + cap + '"]');
    if (head) {
      // WorkBuddy 已固定内置 CLI（无外部中继可选），不再显示「WorkBuddy · 内置 CLI · 当前选用」这一行
      if (prov === 'workbuddy') {
        head.innerHTML = '';
        head.style.display = 'none';
      } else {
        head.style.display = '';
        head.innerHTML = cfgParamsHTML(cap, prov);
      }
    }
  });

  // 实时开关状态徽标
  if ($('rtBadge')) {
    $('rtBadge').textContent = p.rtOn ? '已开启' : '已关闭';
    $('rtBadge').className = 'badge' + (p.rtOn ? ' done' : '');
  }

  // 把共用参数块搬进当前分区的当前来源面板
  cfgPlaceShared();
  // WorkBuddy「外部中继 / 内置 CLI」切换后的模型名、提示与卡片副标题
  wbModeTexts(p);

  // 左侧「配置分区」每项后面的当前选择（图标 + 名称，跟随本页表单里的选择）
  const navSet = (id, provKey, text) => {
    const el = $(id);
    if (!el) return;
    if (text) { el.textContent = text; return; }
    const info = CFG_PROV[provKey] || { name: provKey, icon: '' };
    el.innerHTML = (info.icon ? `<img src="${info.icon}" alt="">` : '') + `<span>${esc(info.name)}</span>`;
  };
  navSet('cfgNavStRt', p.rt, p.rtOn ? null : '已关闭');
  navSet('cfgNavStOff', p.off);
  navSet('cfgNavStVp', p.vp, vpBlocked ? '已停用' : null);
  navSet('cfgNavStLlm', p.llm);
  const navVp = document.querySelector('.cfg-nav-item[data-sec="vp"]');
  if (navVp) navVp.classList.toggle('blocked', vpBlocked);

  // 整段识别分区内的警示条
  const show = (id, on) => { const el = $(id); if (el) el.style.display = on ? 'flex' : 'none'; };
  show('cfgAlertSep', p.off === 'local');
  show('cfgAlertSepQwen', p.off === 'qwen');
  show('cfgAlertWbOff', p.off === 'workbuddy' && !p.wbSep);

  // 费用按 1 小时会议粗算，只做「这么改值不值」的参考
  const perHour = parseFloat($('cPriceAsr').value) || 1.5;
  const qwenCost = (p.qwOff ? 0.1 : 0) + (p.qwRt ? 1.0 : 0);   // 按 token 粗估
  const cost = (p.tcOff ? perHour : 0) + (p.tcRt ? perHour : 0) + qwenCost;
  if ($('cfgCost')) {
    $('cfgCost').textContent = '按 1 小时会议估算 ¥' + cost.toFixed(2)
      + (p.qw ? '（Qwen 按 token 粗估）' : '')
      + (cost ? '' : '（全本地）');
  }
  cfgLockReadonly();
}

function cfgSwitchSec(sec) {
  cfgSec = sec;
  document.querySelectorAll('.cfg-nav-item').forEach((b) => b.classList.toggle('on', b.dataset.sec === sec));
  document.querySelectorAll('.cfg-panel').forEach((pn) => pn.classList.toggle('hidden', pn.dataset.sec !== sec));
  cfgRefresh();
}

function cfgMarkDirty() {
  cfgDirty = true;
  const msg = $('cfgMsg');
  if (msg) {
    msg.textContent = '有未保存的更改，保存后才会生效（左侧「当前生效链路」仍是已保存的配置）';
    msg.classList.add('dirty');
  }
}

(function bindCfgUI() {
  const tab = $('tab-config');
  if (!tab) return;
  tab.addEventListener('click', (e) => {
    const nav = e.target.closest('.cfg-nav-item');
    if (nav && nav.dataset.sec) { cfgSwitchSec(nav.dataset.sec); return; }
    const wbBtn = e.target.closest('.wb-mode-seg button');
    if (wbBtn && !wbBtn.disabled) {
      const mode = wbBtn.dataset.wbm === 'internal' ? 'internal' : 'external';
      if ($('cWbMode').value !== mode) {
        $('cWbMode').value = mode;
        cfgMarkDirty();
        cfgRefresh();
      }
      // 每次点「内置 CLI」都重新确认登录状态（已登录显示昵称与「切换登录」，未登录提示扫码）
      if (mode === 'internal') wbIntRefreshStatus(false);
      return;
    }
    const b = e.target.closest('.prov-grid .prov');
    if (b && !b.disabled && b.dataset.p) {
      const grid = b.closest('.prov-grid');
      const cap = grid && grid.dataset.cap;
      const sel = cap === 'rt' ? $('cRtProvider') : cap === 'off' ? $('cOffProvider')
        : cap === 'vp' ? $('cVpProvider') : cap === 'llm' ? $('cLlmProvider') : null;
      if (sel) { sel.value = b.dataset.p; cfgMarkDirty(); cfgRefresh(); }
    }
  });
  tab.addEventListener('input', (e) => {
    const t = e.target;
    if (!t || !t.matches) return;
    if (t.matches('input,select')) cfgMarkDirty();
    if (t.id === 'cPriceAsr') cfgRefresh();
    if (t.id === 'cThr') $('thrVal').textContent = $('cThr').value;
    if (t.id === 'cVpThr') $('vpThrVal').textContent = (Number($('cVpThr').value) / 100).toFixed(2);
    if (t.id === 'cVpThrB') $('vpThrValB').textContent = (Number($('cVpThrB').value) / 100).toFixed(2);
  });
  tab.addEventListener('change', (e) => {
    const t = e.target;
    if (!t || !t.matches) return;
    if (t.matches('input,select')) cfgMarkDirty();
    if (['cRtEnabled', 'cVpLocalModel', 'cLocalDiarize'].includes(t.id)) cfgRefresh();
  });
})();

async function loadCfg() {
  let c;
  try {
    c = await api('api/config');
  } catch (e) {
    $('cfgMsg').textContent = '读取失败：' + e.message;
    if ($('cfgChips')) $('cfgChips').innerHTML = '<div class="cfg-chain-row off"><span class="k">—</span><b>读取失败</b></div>';
    return;
  }
  $('hdVersion').textContent = 'v' + (c.version || '');
  $('ovPath').textContent = c.admin ? (c.override_path || '') : '仅管理员可见';

  $('cSdkappid').value = c.sdkappid || '';
  setHint('hSdk', c.sdk_configured ? '已配置完整' : '缺少 SecretKey，整段识别不可用',
    c.sdk_configured ? 'ok' : 'warn');
  setHint('hSdkKey', c.sdk_secret_tail
    ? `已配置（尾号 ${c.sdk_secret_tail}），留空不修改` : '未配置',
  c.sdk_secret_tail ? 'ok' : 'warn');

  $('cEngine').value = c.engine || 'bigmodel';
  $('cRtEnabled').checked = c.rt_enabled !== false;
  $('cRtEngine').value = c.rt_engine || 'bigmodel';
  if (!['bigmodel', '16k_zh'].includes($('cEngine').value)) $('cEngine').value = 'bigmodel';
  if (!['bigmodel', '16k_zh'].includes($('cRtEngine').value)) $('cRtEngine').value = 'bigmodel';
  $('cLanguage').value = c.language || 'zh';

  const asrSel = (v) => (v === 'local' ? 'local'
    : (v === 'qwen' ? 'qwen' : (v === 'workbuddy' ? 'workbuddy' : 'tencent')));
  $('cRtProvider').value = asrSel(c.rt_provider);
  $('cOffProvider').value = asrSel(c.off_provider);
  $('cLocalUrl').value = c.local_url || '';
  $('cLocalModel').value = c.local_model || '';
  $('cLocalDiarize').checked = c.local_diarize !== false;
  showLocalHealth(c.local_health);

  // Qwen（阿里云百炼）
  $('cQwenBase').value = c.qwen_base_url || 'https://dashscope.aliyuncs.com';
  $('cQwenModelOff').value = c.qwen_model_off || 'qwen-audio-3.1-asr-flash-filetrans';
  $('cQwenModelRt').value = c.qwen_model_rt || 'qwen-audio-3.1-asr-flash-streaming';
  $('cQwenDiarize').checked = c.qwen_diarize !== false;
  $('cQwenLang').value = (c.qwen_language && c.qwen_language !== 'auto') ? c.qwen_language : '';
  $('cQwenKey').value = '';
  setHint('hQwenKey', c.qwen_configured
    ? `已配置（尾号 ${c.qwen_key_tail || '****'}），留空不修改`
    : '未配置：整段与实时识别都不可用', c.qwen_configured ? 'ok' : 'warn');

  $('cSid').value = '';
  $('cSid').placeholder = '留空不修改';
  $('cSkey').value = '';
  setHint('hSid', c.secretid_tail ? `已配置（尾号 ${c.secretid_tail}）` : '未配置，声纹不可用',
    c.secretid_tail ? 'ok' : 'warn');
  setHint('hSkey', c.api_configured ? '已配置，留空不修改' : '未配置，声纹不可用',
    c.api_configured ? 'ok' : 'warn');

  $('cThr').value = String(Math.round(c.vp_threshold_tc != null ? c.vp_threshold_tc
    : (c.threshold || 70)));
  $('thrVal').textContent = $('cThr').value;

  // 声纹来源与本地声纹参数（tencent / local / builtin 内置模型）
  const vpProv = c.vp_provider === 'builtin' ? 'builtin'
    : (c.vp_provider === 'local' ? 'local' : 'tencent');
  $('cVpProvider').value = vpProv;
  const vpModel = c.vp_local_model || 'wespeaker';
  if (![...$('cVpLocalModel').options].some((o) => o.value === vpModel)) {
    const o = document.createElement('option');
    o.value = vpModel; o.textContent = vpModel;
    $('cVpLocalModel').appendChild(o);
  }
  $('cVpLocalModel').value = vpModel;
  const vpThr = Math.round(c.vp_local_threshold != null ? c.vp_local_threshold : 55);
  $('cVpThr').value = String(vpThr);
  $('vpThrVal').textContent = (vpThr / 100).toFixed(2);
  $('cVpThrB').value = String(vpThr);
  $('vpThrValB').textContent = (vpThr / 100).toFixed(2);
  showVpLocalHealth(c.vp_local_health);
  showVpBuiltinHealth(c.vp_local_health);

  $('cLlmProvider').value = c.llm_provider === 'workbuddy' ? 'workbuddy' : 'api';
  $('cLlmUrl').value = c.llm_base_url || '';
  $('cLlmModel').value = c.llm_model || '';
  $('cLlmKey').value = '';
  setHint('hLlmKey', c.llm_configured ? '已配置，留空不修改' : '未配置，无法生成纪要',
    c.llm_configured ? 'ok' : 'warn');
  $('cWbLlmUrl').value = c.wb_llm_base_url || 'http://127.0.0.1:23882';
  $('cWbLlmModel').value = c.wb_llm_model || 'deepseek-v4.1-flash';
  $('cWbLlmToken').value = '';
  // 界面固定使用内置 CLI（不再提供「外部中继」选择）；新装与保存统一写 WB_MODE=internal
  $('cWbMode').value = 'internal';
  if (c.wb_mode !== 'internal') c.wb_mode = 'internal';
  // 内置 CLI 登录态：状态文案 + 扫码区复位（令牌提示由 cfgRefresh → wbModeTexts 按方式生成）
  wbIntStopPolling();
  if ($('wbIntAuth')) $('wbIntAuth').classList.add('hidden');
  wbIntRenderStatus(c.wb_internal);
  wbRewardsRefresh();
  wbNoticeRefresh();

  const pr = c.ai_price || {};
  $('cPriceAsr').value = pr.asr_hour != null ? pr.asr_hour : '';
  $('cPriceVp').value = pr.vp_kcall != null ? pr.vp_kcall : '';
  $('cPriceIn').value = pr.llm_in != null ? pr.llm_in : '';
  $('cPriceOut').value = pr.llm_out != null ? pr.llm_out : '';
  $('cPriceQwenOffIn').value = pr.qwen_off_in != null ? pr.qwen_off_in : '';
  $('cPriceQwenOffOut').value = pr.qwen_off_out != null ? pr.qwen_off_out : '';
  $('cPriceQwenRtIn').value = pr.qwen_rt_in != null ? pr.qwen_rt_in : '';
  $('cPriceQwenRtOut').value = pr.qwen_rt_out != null ? pr.qwen_rt_out : '';

  CFG_SAVED = c;
  cfgDirty = false;
  $('cfgMsg').classList.remove('dirty');
  $('cfgMsg').textContent = c.admin
    ? (st.canEdit ? '' : '只读视图：外部入口不支持修改参数配置，请通过飞牛 NAS 访问')
    : '只读视图：参数配置由管理员维护';
  cfgRenderChain();
  cfgRefresh();
}

/* 本地识别服务状态：把 /api/health 的探测结果写成一行提示 */
function showLocalHealth(h) {
  const el = $('hLocal');
  if (!el) return;
  if (!h || h.ok === null || h.ok === undefined) {
    el.textContent = '还没探测过，点「检测本地识别服务」试试';
    return;
  }
  if (!h.ok) {
    el.textContent = `连不上 ${h.url || ''}：${h.error || '无响应'}`;
    el.style.color = 'var(--danger, #c33)';
    return;
  }
  const ms = Object.keys(h.models || {});
  el.textContent = `已连通（${h.url}）· 可用模型：${ms.length ? ms.join('、') : '无'}`;
  el.style.color = 'var(--muted)';
}

/* 声纹服务状态：把 /api/sv/models 的探测结果写成一行提示（本地 speech-lab / 内置模型共用） */
function showVpHealthInto(elId, h, builtin) {
  const el = $(elId);
  if (!el) return;
  if (!h || h.ok === null || h.ok === undefined) {
    el.textContent = builtin ? '还没探测过，点「检测内置声纹模型」试试' : '还没探测过，点「检测本地声纹服务」试试';
    el.style.color = '';
    return;
  }
  if (!h.ok) {
    el.textContent = `不可用：${h.error || (builtin ? '内置声纹引擎未启动' : ('连不上 ' + (h.url || '')))}`;
    el.style.color = 'var(--danger, #c33)';
    return;
  }
  const n = (h.models || []).length;
  el.textContent = builtin
    ? `可用：${h.model}（内置 wespeaker，已部署 ${n} 个模型）`
    : `可用：${h.model}（已部署 ${n} 个声纹模型）`;
  el.style.color = 'var(--ok, #1d9b6c)';
}

function showVpLocalHealth(h) { showVpHealthInto('hVpLocal', h, false); }
function showVpBuiltinHealth(h) { showVpHealthInto('hVpBuiltin', h, true); }

/* 点「检测本地声纹服务 / 检测内置声纹模型」：带 provider 参数，哪怕还没保存也按所点的来源探测 */
async function vpProbeClick(btnId, hintId, provider) {
  const btn = $(btnId);
  const el = $(hintId);
  if (!btn || !el) return;
  const builtin = provider === 'builtin';
  btn.disabled = true;
  el.textContent = '检测中…';
  el.style.color = '';
  try {
    const r = await api('api/admin/vp-probe?provider=' + provider, { method: 'POST' });
    if (r.ok) {
      el.textContent = `${builtin ? '内置声纹' : '本地声纹'}可用：${r.model}（${r.dim} 维）· 单段约 ${r.ms} ms`
        + ` · 本地库 ${r.people || 0} 人 / ${r.templates || 0} 份模版`;
      el.style.color = 'var(--ok, #1d9b6c)';
    } else {
      el.textContent = '检测失败：' + (r.error || (builtin ? '内置声纹引擎不可用' : '本地声纹服务不可用'));
      el.style.color = 'var(--danger, #c33)';
    }
  } catch (e) {
    el.textContent = '检测失败：' + e.message;
    el.style.color = 'var(--danger, #c33)';
  } finally {
    btn.disabled = false;
  }
}

if ($('checkVpLocal')) $('checkVpLocal').onclick = () => vpProbeClick('checkVpLocal', 'hVpLocal', 'local');
if ($('checkVpBuiltin')) $('checkVpBuiltin').onclick = () => vpProbeClick('checkVpBuiltin', 'hVpBuiltin', 'builtin');

$('checkLocal').onclick = async () => {
  const btn = $('checkLocal');
  btn.disabled = true;
  $('hLocal').textContent = '检测中…';
  try {
    const h = await api('api/asr/local/check');
    showLocalHealth(h);
    if (h.ok) toast('本地识别服务可用');
    else toast('连不上本地识别服务');
  } catch (e) {
    $('hLocal').textContent = '检测失败：' + e.message;
    $('hLocal').style.color = 'var(--danger, #c33)';
  } finally {
    /* 检测完不无条件启用：本地未启用时这个按钮本来就该是灰的 */
    cfgRefresh();
  }
};

$('cThr').addEventListener('input', () => {
  $('thrVal').textContent = $('cThr').value;
});

$('checkQwen').onclick = async () => {
  const btn = $('checkQwen');
  const el = $('hQwen');
  if ($('cQwenKey').value.trim()) {
    el.textContent = 'API Key 还没保存：请先点下方「保存配置」，再点检测';
    el.style.color = 'var(--danger, #c33)';
    return;
  }
  btn.disabled = true;
  el.textContent = '检测中…';
  el.style.color = '';
  try {
    const h = await api('api/asr/qwen/check');
    if (h.ok) {
      el.textContent = `Qwen 可用：${h.model_off} · 上传通道 ${h.upload_host || '正常'}`
        + ` · 实时 ${h.ws_url}`
        + (h.diarize ? ' · 分离开' : ' · 分离关')
        + (h.speaker_count ? ` · 预估 ${h.speaker_count} 人` : '');
      el.style.color = 'var(--ok, #1d9b6c)';
      toast('Qwen 配置可用');
    } else {
      el.textContent = '检测失败：' + (h.error || 'Qwen 不可用');
      el.style.color = 'var(--danger, #c33)';
    }
  } catch (e) {
    el.textContent = '检测失败：' + e.message;
    el.style.color = 'var(--danger, #c33)';
  } finally {
    btn.disabled = false;
    cfgRefresh();
  }
};

$('checkWbLlm').onclick = async () => {
  const btn = $('checkWbLlm');
  const el = $('hWbLlm');
  const wbInt = $('cWbMode').value === 'internal';
  if (!wbInt && $('cWbLlmToken').value.trim()) {
    el.textContent = '中继令牌还没保存：请先点下方「保存配置」，再点检测';
    el.style.color = 'var(--danger, #c33)';
    return;
  }
  btn.disabled = true;
  el.textContent = '检测中…';
  el.style.color = '';
  try {
    const h = await api('api/asr/wb/check');
    const asrTxt = h.asr_ok
      ? `实时语音识别可用（${h.asr_model}${h.asr_nickname ? ' · 账号 ' + h.asr_nickname : ''}`
        + `${h.asr_token_exp ? ' · 令牌至 ' + h.asr_token_exp.slice(0, 10) : ''}）`
      : '实时语音识别不可用' + (h.asr_error ? '：' + h.asr_error : '');
    if (h.ok) {
      el.textContent = `WorkBuddy 可用${wbInt ? '（内置 CLI）' : ''}：网关 ${h.gateway || '已连接'}`
        + (h.version ? ` · 客户端 ${h.version}` : '') + ` · 纪要模型 ${h.model}`
        + ` ｜ ${asrTxt}`;
      el.style.color = 'var(--ok, #1d9b6c)';
      toast('WorkBuddy 通道可用');
    } else {
      el.textContent = '检测失败：' + (h.error || 'WorkBuddy 不可用') + ` ｜ ${asrTxt}`;
      el.style.color = 'var(--danger, #c33)';
    }
  } catch (e) {
    el.textContent = '检测失败：' + e.message;
    el.style.color = 'var(--danger, #c33)';
  } finally {
    btn.disabled = false;
    cfgRefresh();
  }
};

$('checkWbCredits').onclick = async () => {
  const btn = $('checkWbCredits');
  const el = $('hWbCredits');
  if ($('cWbMode').value !== 'internal' && $('cWbLlmToken').value.trim()) {
    el.style.display = '';
    el.textContent = '中继令牌还没保存：请先点下方「保存配置」，再查询';
    el.style.color = 'var(--danger, #c33)';
    return;
  }
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = '查询中…';
  el.style.display = '';
  el.textContent = '查询中…';
  el.style.color = '';
  try {
    const h = await api('api/asr/wb/credits');
    renderCreditsHistory(h.history || []);
    $('creditsModal').classList.remove('hidden');
    if (h.ok) {
      const fmt = (n) => Number(n || 0).toLocaleString('zh-CN', { maximumFractionDigits: 2 });
      const groups = (h.groups || []).filter(g => Number(g.remain) > 0)
        .map(g => `${g.name} ${fmt(g.remain)}`).join(' / ');
      el.textContent = `${h.nickname || 'WorkBuddy'} 剩余积分 ${fmt(h.total)}`
        + (h.subscription ? `（${h.subscription}${h.is_paid_user ? ' · 付费' : ''}）` : '')
        + (groups ? ` ｜ ${groups}` : '');
      el.style.color = 'var(--ok, #1d9b6c)';
      toast('积分查询成功');
    } else {
      el.textContent = '积分查询失败：' + (h.error || '未知错误');
      el.style.color = 'var(--danger, #c33)';
    }
  } catch (e) {
    el.textContent = '积分查询失败：' + e.message;
    el.style.color = 'var(--danger, #c33)';
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
};

/* 内置 WorkBuddy CLI 扫码登录：POST api/wb/login/start 取登录地址 → 渲染二维码 → 每 2s 轮询 api/wb/login/poll
   外部中继方式沿用 NAS 客户端登录态，不在这里登录；这里只服务「内置 CLI」方式 */
var wbIntTimer = null;

function wbIntStopPolling() {
  if (wbIntTimer) clearInterval(wbIntTimer);
  wbIntTimer = null;
}

function wbIntSetMsg(text, color) {
  const el = $('wbIntMsg');
  if (!el) return;
  el.textContent = text;
  el.style.color = color || '';
}

/* 用 qrcode.js（全局 qrcode）把登录地址画成 SVG 二维码；库缺失时只保留链接 */
function wbIntDrawQr(url) {
  const box = $('wbIntQr');
  if (!box) return;
  box.innerHTML = '';
  if (typeof qrcode !== 'function') return;
  try {
    const qr = qrcode(0, 'M');
    qr.addData(url);
    qr.make();
    box.innerHTML = qr.createSvgTag({ cellSize: 5, margin: 6, scalable: true, alt: 'WorkBuddy 登录二维码' });
  } catch (e) {
    box.innerHTML = '';
  }
}

/* 把内置 CLI 的登录态渲染到「内置 CLI 登录」区块：
   已登录 → 标题旁绿标「已登录 · 昵称」，按钮「切换登录」并显示「退出登录」；
   未登录 → 标题旁橙标「未登录」，提示去扫码，按钮「扫码登录」。wi 来自 api/config 或 api/wb/login/status */
function wbIntRenderStatus(wi) {
  const el = $('hWbIntLogin');
  const login = $('wbIntLogin');
  const logout = $('wbIntLogout');
  const who = $('wbIntWho');
  if (!el) return;
  wi = wi || {};
  let ok = false;
  let text = '';
  let color = '';
  if (wi.cli_present === false) {
    text = '未检测到内置 CLI：安装包内缺少 bin/wb-cli，无法使用内置方式（可切回「外部中继」）';
    color = 'var(--danger, #c33)';
  } else if (!wi.node) {
    text = '未找到 Node.js：请先在应用中心安装 nodejs_v22（内置 CLI 依赖它运行）';
    color = 'var(--danger, #c33)';
  } else if (wi.authenticated) {
    ok = true;
    const name = wi.nickname || 'WorkBuddy';
    const tail = wi.uid_tail ? `（${wi.uid_tail}）` : '';
    const exp = wi.expires_at ? ` · 令牌至 ${String(wi.expires_at).slice(0, 10)}` : '';
    const stale = wi.expired ? '（已过期，调用时自动刷新）' : '';
    const gw = wi.gateway_ready ? ' · 网关就绪' : ' · 网关未启动（首次调用时自动拉起）';
    text = `已登录：${name}${tail}${exp}${stale}${gw}`;
    color = 'var(--ok, #1d9b6c)';
  } else {
    text = '未登录：请点「扫码登录」，用手机 WorkBuddy 扫码或在弹出的链接里登录'
      + (wi.error ? `（${wi.error}）` : '');
    color = 'var(--warn, #d97316)';
  }
  el.textContent = text;
  el.style.color = color;
  // 标题旁的登录态徽标（CLI / Node 缺失时不显示账号状态）
  if (who) {
    const usable = wi.cli_present !== false && !!wi.node;
    who.style.display = usable ? '' : 'none';
    who.className = 'tagline ' + (ok ? 'ok' : 'warn');
    who.textContent = ok ? `已登录 · ${wi.nickname || 'WorkBuddy'}` : '未登录';
  }
  if (login) {
    const blocked = wi.cli_present === false || !wi.node;
    login.disabled = blocked;
    login.textContent = ok ? '切换登录' : '扫码登录';
  }
  if (logout) logout.classList.toggle('hidden', !ok || !st.canEdit);
}

/* 内置 WorkBuddy 未登录提示（参数配置页顶部）：用了内置 WorkBuddy 但没登录时显示，
   点「去扫码登录」跳到当前使用 WorkBuddy 的分区并滚动到登录块 */
async function wbNoticeRefresh() {
  const el = $('wbLoginWarn');
  if (!el) return;
  let r = null;
  try { r = await api('api/wb/notice'); } catch (e) { el.classList.add('hidden'); return; }
  if (!r || !r.show) { el.classList.add('hidden'); return; }
  const needAction = ['not_logged_in', 'expired'].indexOf(r.reason) >= 0;
  const canFix = st.admin && st.canEdit;
  let msg = r.message || '当前使用内置 WorkBuddy，但内置 CLI 尚未登录。';
  if (needAction) {
    msg += canFix ? '请到下方 WorkBuddy 登录块点「扫码登录」。'
      : (st.admin ? '请通过飞牛 NAS 访问后扫码登录。' : '请联系管理员扫码登录。');
  } else {
    msg += canFix ? '请查看 WorkBuddy 登录块。'
      : (st.admin ? '请通过飞牛 NAS 访问后查看 WorkBuddy 登录块。' : '请联系管理员处理。');
  }
  const txt = $('wbLoginWarnText');
  if (txt) txt.textContent = msg;
  const go = $('wbLoginWarnGo');
  if (go) go.classList.toggle('hidden', !canFix);
  el.classList.remove('hidden');
}

if ($('wbLoginWarnGo')) $('wbLoginWarnGo').onclick = () => {
  const p = (typeof cfgProviders === 'function' && $('cRtProvider')) ? cfgProviders() : null;
  const sec = p ? (p.wbRt ? 'rt' : (p.wbOff ? 'off' : (p.llmWb ? 'llm' : 'rt'))) : 'rt';
  if (typeof cfgSwitchSec === 'function') cfgSwitchSec(sec);
  setTimeout(() => {
    const target = $('boxWbInt') || $('hWbIntLogin');
    if (target && target.scrollIntoView) target.scrollIntoView({ behavior: 'smooth', block: 'center' });
  }, 60);
};

/* 内置 CLI 每日积分任务（Buddy 加油站签到 + Buddy 旅行派猫猫）：
   状态行展示最近一次结果；「签到+派猫」「领奖」按钮手动执行并弹出最近执行记录（含自动任务） */
function rewardCheckinText(ck) {
  ck = ck || {};
  if (ck.status === 'success') return `签到成功 +${ck.credit != null ? ck.credit : '?'} 积分`;
  if (ck.status === 'already_checked') return '今日已签到';
  if (ck.status === 'failed') return '签到失败：' + (ck.reason || '未知错误');
  return '';
}

function rewardTravelText(tv) {
  tv = tv || {};
  if (tv.status === 'claimed') return `派猫领奖 +${tv.reward_credit != null ? tv.reward_credit : '?'} 积分`;
  if (tv.status === 'departed') {
    return `已派出猫猫${tv.location ? '（' + tv.location + '）' : ''}（预计 ${tv.arrive_at_local || '稍后'} 到站）`;
  }
  if (tv.status === 'traveling') return `派猫进行中（预计 ${tv.arrive_at_local || '稍后'} 到站）`;
  if (tv.status === 'daily_limit_reached') return '今日派猫次数已完成';
  if (tv.status === 'failed') return '派猫失败：' + (tv.reason || '未知错误');
  return '';
}

function wbRewardsText(r) {
  if (!r || !r.enabled) return '';
  const prefix = '每日积分任务（每天 00:10 签到 + 派猫，05:00 补领奖）：';
  if (!r.authenticated) return prefix + '登录内置 CLI 后自动运行';
  const last = r.last || null;
  if (!last) return prefix + '已启用，等待本轮自动运行';
  const parts = [rewardCheckinText(last.checkin), rewardTravelText(last.travel)].filter(Boolean);
  if (last.error && !parts.some((t) => t.indexOf('失败') >= 0)) parts.push(String(last.error));
  if (!parts.length) return prefix + '已启用，等待本轮自动运行';
  const tag = last.trigger === 'auto' ? '自动' : '手动';
  return prefix + `最近一次（${tag} ${last.at || ''}）：` + parts.join(' · ');
}

async function wbRewardsRefresh() {
  const el = $('hWbRewards');
  if (!el || !st.admin) return;
  try {
    const r = await api('api/wb/rewards/status');
    if (!r || !r.enabled) { el.style.display = 'none'; return; }
    el.style.display = '';
    el.textContent = wbRewardsText(r);
    const last = r.last || {};
    const bad = last.ok === false;
    el.style.color = bad ? 'var(--warn, #c77700)' : 'var(--muted)';
  } catch (e) {
    el.style.display = 'none';
  }
}

/* 积分任务执行记录（最新在前，自动/手动都列出）：与积分查询记录弹窗同款样式 */
function renderRewardsHistory(list) {
  const box = $('rwBody');
  if (!box) return;
  const items = Array.isArray(list) ? list : [];
  if (!items.length) {
    box.innerHTML = '<div class="cr-empty">还没有执行记录</div>';
    return;
  }
  box.innerHTML = items.map((r) => {
    const at = esc(r.at || '—');
    const auto = r.trigger === 'auto';
    const lines = [rewardCheckinText(r.checkin), rewardTravelText(r.travel)].filter(Boolean);
    if (r.error && !lines.some((t) => t.indexOf('失败') >= 0)) lines.push(String(r.error));
    if (!lines.length) lines.push(r.ok ? '已完成' : '执行失败');
    const acct = r.account && r.account.nickname ? `<div class="cr-meta">账号：${esc(r.account.nickname)}</div>` : '';
    return `<div class="cr-item">
      <div class="cr-top">
        <span class="cr-time">${at}</span>
        <span class="cr-tag ${auto ? 'auto' : 'manual'}">${auto ? '自动' : '手动'}</span>
        <span class="cr-tag ${r.ok ? 'ok' : 'bad'}">${r.ok ? '成功' : '失败'}</span>
      </div>
      ${lines.map((t) => `<div class="cr-meta">${esc(t)}</div>`).join('')}
      ${acct}
    </div>`;
  }).join('');
}

async function wbRewardsRun(tasks, btn) {
  if (!st.admin || !btn) return;
  const label = btn.textContent;
  btn.disabled = true;
  btn.textContent = '执行中…';
  try {
    const r = await api('api/wb/rewards/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tasks: tasks }),
    });
    renderRewardsHistory((r && r.history) || []);
    if ($('rwTitle')) {
      $('rwTitle').textContent = tasks.length > 1 ? '签到+派猫 · 执行记录' : '领奖 · 执行记录';
    }
    $('rewardsModal').classList.remove('hidden');
    wbRewardsRefresh();
    if (r && r.ok) toast(tasks.length > 1 ? '签到+派猫已执行' : '领奖已执行');
    else toast('积分任务未全部成功：' + ((r && r.error) || '未知错误'));
  } catch (e) {
    toast('执行失败：' + e.message);
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

if ($('rwClose')) $('rwClose').onclick = () => $('rewardsModal').classList.add('hidden');
if ($('rewardsModal')) $('rewardsModal').addEventListener('click', (ev) => {
  if (ev.target === $('rewardsModal')) $('rewardsModal').classList.add('hidden');
});
if ($('wbRewardsRunPrimary')) {
  $('wbRewardsRunPrimary').onclick = () => wbRewardsRun(['checkin', 'travel'], $('wbRewardsRunPrimary'));
}
if ($('wbRewardsRunClaim')) {
  $('wbRewardsRunClaim').onclick = () => wbRewardsRun(['travel'], $('wbRewardsRunClaim'));
}

/* 确认内置 CLI 登录状态（GET api/wb/login/status）：只读登录态与网关状态，不拉起网关、不覆盖表单 */
async function wbIntRefreshStatus(showToast) {
  if (!st.admin) return null;
  const hint = $('hWbIntLogin');
  try {
    const wi = await api('api/wb/login/status');
    if (CFG_SAVED) CFG_SAVED.wb_internal = wi;
    wbIntRenderStatus(wi);
    wbNoticeRefresh();
    if (showToast) {
      toast(wi.authenticated
        ? `内置 CLI 已登录：${wi.nickname || 'WorkBuddy'}`
        : '内置 CLI 未登录，请扫码登录');
    }
    return wi;
  } catch (e) {
    if (hint) {
      hint.textContent = '确认登录状态失败：' + e.message;
      hint.style.color = 'var(--danger, #c33)';
    }
    if (showToast) toast('刷新状态失败：' + e.message);
    return null;
  }
}

function wbIntPoll(state, expiresIn) {
  wbIntStopPolling();
  let fails = 0;
  const deadline = Date.now() + (Number(expiresIn) || 1800) * 1000;
  wbIntTimer = setInterval(async () => {
    if (Date.now() > deadline) {
      wbIntStopPolling();
      wbIntSetMsg('登录链接已过期，请重新点「扫码登录」', 'var(--danger, #c33)');
      return;
    }
    let r;
    try {
      r = await api('api/wb/login/poll?state=' + encodeURIComponent(state || ''));
    } catch (e) {
      fails += 1;
      if (fails >= 3) {
        wbIntStopPolling();
        wbIntSetMsg('查询登录结果失败：' + e.message, 'var(--danger, #c33)');
      }
      return;
    }
    if (r && r.done === false) return;
    if (r && r.ok) {
      wbIntStopPolling();
      const who = (r.account && (r.account.nickname || '')) || 'WorkBuddy';
      const exp = r.expires_at ? ` · 令牌至 ${String(r.expires_at).slice(0, 10)}` : '';
      wbIntSetMsg(`登录成功：${who}。实时上屏、整段识别、纪要与积分已可用。`, 'var(--ok, #1d9b6c)');
      if ($('wbIntAuth')) $('wbIntAuth').classList.add('hidden');
      toast('WorkBuddy 内置 CLI 登录成功');
      wbIntRenderStatus({
        cli_present: true, node: true, authenticated: true, gateway_ready: true,
        nickname: who, uid_tail: (r.account && r.account.uid_tail) || '', expires_at: r.expires_at || '',
      });
      wbRewardsRefresh();
      wbNoticeRefresh();
      return;
    }
    // 登录未完成：偶发竞态（网关还没标记 pending）再重试几次，连续失败才报错
    fails += 1;
    if (fails < 3) return;
    wbIntStopPolling();
    wbIntSetMsg((r && r.error) || '登录未完成，请重新发起', 'var(--danger, #c33)');
  }, 2000);
}

if ($('wbIntLogin')) $('wbIntLogin').onclick = async () => {
  const btn = $('wbIntLogin');
  const box = $('wbIntAuth');
  if (!box) return;
  btn.disabled = true;
  box.classList.remove('hidden');
  if ($('wbIntQr')) $('wbIntQr').innerHTML = '';
  if ($('wbIntLink')) { $('wbIntLink').href = '#'; $('wbIntLink').textContent = ''; }
  wbIntSetMsg('正在生成登录二维码…');
  wbIntStopPolling();
  try {
    const r = await api('api/wb/login/start', { method: 'POST' });
    if (!r || !r.url) throw new Error((r && r.error) || '未取得登录地址');
    $('wbIntLink').href = r.url;
    $('wbIntLink').textContent = r.url;
    wbIntDrawQr(r.url);
    wbIntSetMsg('等待扫码登录…（登录成功后这里会自动提示）');
    wbIntPoll(r.state, r.expires_in);
  } catch (e) {
    wbIntSetMsg('发起失败：' + e.message, 'var(--danger, #c33)');
  } finally {
    btn.disabled = false;
  }
};

if ($('wbIntCopy')) $('wbIntCopy').onclick = async () => {
  const url = ($('wbIntLink') && $('wbIntLink').textContent) || '';
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    toast('链接已复制');
  } catch (e) {
    window.prompt('复制下面的登录链接', url);
  }
};

if ($('wbIntLogout')) $('wbIntLogout').onclick = async () => {
  const btn = $('wbIntLogout');
  if (!window.confirm('退出内置 WorkBuddy CLI 的当前账号？\n退出后实时上屏、整段识别、纪要与积分查询都不可用，需要重新扫码登录。')) return;
  btn.disabled = true;
  try {
    await api('api/wb/logout', { method: 'POST' });
    wbIntStopPolling();
    if ($('wbIntAuth')) $('wbIntAuth').classList.add('hidden');
    wbIntRenderStatus({ cli_present: true, node: true, authenticated: false });
    toast('已退出内置 WorkBuddy 登录');
    await wbIntRefreshStatus(false);
    wbRewardsRefresh();
  } catch (e) {
    toast('退出失败：' + e.message);
  } finally {
    btn.disabled = false;
  }
};

$('saveCfg').onclick = async () => {
  if (!st.canEdit) { toast('当前只读，请通过飞牛 NAS 访问后修改参数配置'); return; }
  const body = {};
  const put = (k, v) => { if (v) body[k] = v; };
  put('TC_SDKAPPID', $('cSdkappid').value.trim());
  put('TC_SECRETKEY', $('cSdkKey').value.trim());
  put('TC_API_SECRETID', $('cSid').value.trim());
  put('TC_API_SECRETKEY', $('cSkey').value.trim());
  put('TC_ENGINE', $('cEngine').value);
  body.RT_ENABLED = $('cRtEnabled').checked ? '1' : '0';
  put('TC_RT_ENGINE', $('cRtEngine').value);
  put('TC_LANGUAGE', $('cLanguage').value.trim());
  put('ASR_RT_PROVIDER', $('cRtProvider').value);
  put('ASR_OFF_PROVIDER', $('cOffProvider').value);
  put('ASR_LOCAL_URL', $('cLocalUrl').value.trim());
  put('ASR_LOCAL_MODEL', $('cLocalModel').value.trim());
  body.ASR_LOCAL_DIARIZE = $('cLocalDiarize').checked ? '1' : '0';
  // Qwen（阿里云百炼）
  put('QWEN_BASE_URL', $('cQwenBase').value.trim());
  put('QWEN_API_KEY', $('cQwenKey').value.trim());
  put('QWEN_MODEL_OFF', $('cQwenModelOff').value.trim());
  put('QWEN_MODEL_RT', $('cQwenModelRt').value.trim());
  body.QWEN_DIARIZE = $('cQwenDiarize').checked ? '1' : '0';
  body.QWEN_SPEAKER_COUNT = '0';
  put('QWEN_LANGUAGE', $('cQwenLang').value.trim() || 'auto');
  // AI 纪要
  put('LLM_PROVIDER', $('cLlmProvider').value === 'workbuddy' ? 'workbuddy' : 'api');
  put('LLM_BASE_URL', $('cLlmUrl').value.trim());
  put('LLM_MODEL', $('cLlmModel').value.trim());
  put('LLM_API_KEY', $('cLlmKey').value.trim());
  put('WB_MODE', 'internal');
  put('WB_LLM_BASE_URL', $('cWbLlmUrl').value.trim());
  put('WB_LLM_TOKEN', $('cWbLlmToken').value.trim());
  put('WB_LLM_MODEL', $('cWbLlmModel').value.trim());
  body.VP_THRESHOLD = $('cThr').value;
  const vpProv = $('cVpProvider').value;
  put('VP_PROVIDER', vpProv);
  put('VP_LOCAL_MODEL', vpProv === 'builtin' ? 'wespeaker' : $('cVpLocalModel').value);
  // 本地模型与内置模型共用同一个相似度阈值（VP_LOCAL_THRESHOLD），取当前显示的那个滑块
  body.VP_LOCAL_THRESHOLD = (vpProv === 'builtin' ? $('cVpThrB') : $('cVpThr')).value;
  put('AI_PRICE_ASR_HOUR', $('cPriceAsr').value.trim());
  put('AI_PRICE_VP_KCALL', $('cPriceVp').value.trim());
  put('AI_PRICE_LLM_IN', $('cPriceIn').value.trim());
  put('AI_PRICE_LLM_OUT', $('cPriceOut').value.trim());
  put('AI_PRICE_QWEN_OFF_IN', $('cPriceQwenOffIn').value.trim());
  put('AI_PRICE_QWEN_OFF_OUT', $('cPriceQwenOffOut').value.trim());
  put('AI_PRICE_QWEN_RT_IN', $('cPriceQwenRtIn').value.trim());
  put('AI_PRICE_QWEN_RT_OUT', $('cPriceQwenRtOut').value.trim());

  const btn = $('saveCfg');
  btn.disabled = true;
  $('cfgMsg').textContent = '保存中…';
  try {
    const r = await api('api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    $('cSdkKey').value = '';
    $('cSkey').value = '';
    $('cLlmKey').value = '';
    $('cWbLlmToken').value = '';
    $('cQwenKey').value = '';
    await loadCfg();
    $('cfgMsg').textContent = '已保存：' + (r.updated || []).join('、');
    toast('配置已生效');
  } catch (e) {
    $('cfgMsg').textContent = '保存失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
};

$('reloadCfg').onclick = loadCfg;

/* ---------- 声纹库 ---------- */

const vpOpen = new Set();   // 展开着的分组（owner_uid + 姓名）

// 「最后会议」单元格：标题可点开详情；模版行后面再挂一个相似度徽标
function vpMeetCell(m, withScore) {
  if (!m || !m.id) {
    return '<span style="color:#8a9099" title="还没有记录：这份模版没被会议自动命中过，'
      + '或者用到他的会议都在 1.9.0 之前（那时还没有匹配留痕）">—</span>';
  }
  const label = m.title || '未命名会议';
  const extra = [
    withScore ? `相似度：${m.score != null ? m.score : '—'}` : '',
    m.ts ? '时间：' + fmtTime(m.ts) : '',
  ].filter(Boolean).join(' · ');
  const score = withScore && m.score
    ? ` <span class="badge" style="background:#e8f3ff;color:#1668dc;padding:1px 6px">${m.score}</span>`
    : '';
  return `<span style="cursor:pointer;color:var(--primary)" data-go="${esc(m.id)}"`
    + ` title="${esc(label + (extra ? '（' + extra + '）' : ''))}">${esc(label)}</span>${score}`;
}

const SPK_COLS = 7;

// 把一个声纹库的分组渲染进对应 tbody（腾讯云 / 本地两套表共用列结构）
function renderSpkTable(tbody, groups, prov) {
  if (!tbody) return;
  if (!groups.length) {
    tbody.innerHTML = `<tr><td colspan="${SPK_COLS}" style="color:#8a9099">${
      prov === 'local'
        ? '本地声纹库还没有登记说话人：点右上角「新增姓名」可先登记预设姓名（无声纹模版），或在会议详情里给说话人命名就会入库'
        : '还没有登记任何说话人：点右上角「新增姓名」可先登记预设姓名（无声纹模版）'
    }</td></tr>`;
    return;
  }
  tbody.innerHTML = groups.map((g) => {
    const key = `${g.provider || prov}|${g.owner_uid || ''}|${g.name}`;
    const open = vpOpen.has(key);
    const tplN = Number(g.templates || 0);
    const who = `${esc(g.name)}`
      + (g.legacy ? ' <span style="font-size:11px;color:#d48806">旧项目组</span>' : '')
      + (tplN === 0 ? ' <span style="font-size:11px;color:#8a9099" title="已登记姓名，还没有声纹模版；在会议详情里指定该说话人后会正式注册模版">仅姓名</span>' : '');
    // 最后项目取「最近一次用到他的会议」，与注册时记的项目可能不是同一个——
    // 自动命中（没注册新模版）时注册项目永远是老的，所以把两者都放进悬停说明里
    const projTip = g.enrolled_project && g.enrolled_project !== g.project
      ? `最近一次使用：${g.project || '未分类'}；注册模版时的项目：${g.enrolled_project}`
      : '最近一次在会议里用到他时，那场会所属的项目';
    const timeTip = [
      g.last_used_at ? '最后使用：' + fmtTime(g.last_used_at) : '最后使用：—',
      g.enrolled_at ? '模版最后注册：' + fmtTime(g.enrolled_at) : '模版最后注册：—',
    ].join(' / ');
    const head = `
    <tr class="vp-g" data-vp-key="${esc(key)}" style="cursor:pointer">
      <td><span style="display:inline-block;width:14px;color:#8a9099">${open ? '▾' : '▸'}</span>${who}</td>
      <td title="${esc(g.templates)} 份模版参与一起比对">${g.templates}</td>
      <td title="在 ${g.uses || 0} 场会议里被用到（自动认出 + 人工命名都算）">${g.uses || 0}</td>
      <td title="${esc(projTip)}">${esc(g.project || '未分类')}</td>
      <td>${vpMeetCell(g.last_meeting, false)}</td>
      <td title="${esc(timeTip)}">${fmtTime(g.updated_at)}</td>
      <td style="white-space:nowrap"><button class="btn-xs" data-trace-uid="${esc(g.owner_uid || '')}"
        data-trace-name="${esc(g.name)}">会议追溯</button>${
          tplN === 0 ? ` <button class="btn-xs danger" data-del-group="${esc(g.owner_uid || '')}"
        data-del-name="${esc(g.name)}" data-del-prov="${esc(g.provider || prov)}">删除</button>` : ''
        }</td>
    </tr>`;
    if (!open) return head;
    // 子行是「一份模版」或「一条预设姓名」，不是「一个人」：引用次数、最后项目这类按人统计的列一律跟分组行一致
    const kidProj = g.project || '未分类';
    let tplNo = 0;
    const kids = (g.items || []).map((it) => {
      const vpid = String(it.voiceprint_id || '');
      if (vpid) tplNo += 1;
      const kidProjTip = '按人统计，与上方分组行一致（最近一次在会议里用到他的项目）。'
        + `这份模版注册时的项目：${it.project || '未填'}`;
      let label;
      let sub;
      let delLabel;
      if (vpid) {
        label = `${esc(g.name)} · 模版 ${tplNo}`;
        sub = esc(vpid.slice(0, 10)) + '…' + (it.seconds ? ' · 样本 ' + it.seconds + ' 秒' : '');
        delLabel = '删除模版';
      } else if (it.preset) {
        label = `${esc(g.name)} · 预设姓名`;
        sub = '仅登记姓名，暂无模版；在会议详情指定该说话人后自动注册';
        delLabel = '删除';
      } else {
        label = `${esc(g.name)} · 未注册`;
        sub = '占位记录（姓名已记下，但没有注册成功声纹）';
        delLabel = '删除';
      }
      return `
      <tr class="vp-kid">
        <td style="padding-left:34px">${label}<div style="font-size:11px;color:#8a9099">${sub}</div></td>
        <td>${vpid ? 1 : 0}</td>
        <td>—</td>
        <td style="color:#8a9099" title="${esc(kidProjTip)}">${vpid ? esc(kidProj) : '—'}</td>
        <td>${vpid ? vpMeetCell(it.last_meeting, true) : '<span style="color:#8a9099">—</span>'}</td>
        <td title="${vpid ? '这份模版的注册时间（分组行显示最后使用与注册中较晚的一个）' : '姓名登记时间'}">${fmtTime(vpid ? (it.enrolled_at || it.updated_at) : it.updated_at)}</td>
        <td style="white-space:nowrap">${
          vpid ? `<button class="btn-xs" data-trace-vp="${esc(vpid)}" data-trace-name="${esc(g.name)}">会议追溯</button> ` : ''
        }<button class="btn-xs danger" data-vp-id="${it.id}">${delLabel}</button></td>
      </tr>`;
    }).join('');
    return head + kids;
  }).join('');
}

async function loadSpeakers() {
  const tcBody = $('spkRows');
  const loBody = $('spkRowsLocal');
  const loading = '<tr><td colspan="7" style="color:#8a9099">加载中…</td></tr>';
  if (tcBody) tcBody.innerHTML = loading;
  if (loBody) loBody.innerHTML = loading;
  let d;
  try {
    d = await api('api/admin/speakers');
  } catch (e) {
    const err = `<tr><td colspan="7" style="color:#e34d59">加载失败：${esc(e.message)}</td></tr>`;
    if (tcBody) tcBody.innerHTML = err;
    if (loBody) loBody.innerHTML = err;
    return;
  }
  const all = (d && d.items) || [];
  // 后端把「内置模型」也归到 local 库（provider=local），两者共用同一套声纹数据
  const cur = (d && d.provider) === 'local' ? 'local' : 'tencent';
  const subLo = $('spkSubLocal');
  if (subLo) {
    const isBi = CFG_SAVED && CFG_SAVED.vp_provider === 'builtin';
    subLo.textContent = isBi ? '内置 wespeaker · 向量存在本地 SQLite' : 'speech-lab · 向量存在本地 SQLite';
  }
  const tc = all.filter((g) => (g.provider || 'tencent') === 'tencent');
  const lo = all.filter((g) => g.provider === 'local');
  // 当前来源的库高亮，另一边整块置灰（不参与比对、不能操作）
  const tcOn = cur === 'tencent';
  const blkTc = $('spkBlockTc');
  const blkLo = $('spkBlockLocal');
  if (blkTc) blkTc.classList.toggle('off', !tcOn);
  if (blkLo) blkLo.classList.toggle('off', tcOn);
  const addTc = $('spkAddTc');
  if (addTc) addTc.disabled = !tcOn;
  const addLo = $('spkAddLocal');
  if (addLo) addLo.disabled = tcOn;
  const tagTc = $('spkTagTc');
  if (tagTc) {
    tagTc.textContent = tcOn ? '在用' : '未使用';
    tagTc.className = 'tag' + (tcOn ? ' ok' : ' gray');
  }
  const tagLo = $('spkTagLocal');
  if (tagLo) {
    tagLo.textContent = tcOn ? '未使用' : '在用';
    tagLo.className = 'tag' + (tcOn ? ' gray' : ' ok');
  }
  renderSpkTable(tcBody, tc, 'tencent');
  renderSpkTable(loBody, lo, 'local');
}

async function onSpkClick(ev) {
  const go = ev.target.closest('[data-go]');
  if (go) {
    openDetail(go.dataset.go);
    return;
  }

  const traceGroup = ev.target.closest('button[data-trace-name]');
  if (traceGroup) {
    ev.stopPropagation();
    openTrace({
      owner_uid: traceGroup.dataset.traceUid || '',
      name: traceGroup.dataset.traceName || '',
      vp_id: traceGroup.dataset.traceVp || '',
    });
    return;
  }

  const delOne = ev.target.closest('button[data-vp-id]');
  if (delOne) {
    const id = delOne.dataset.vpId;
    if (!confirm('删除这份模版？（同一姓名其他模版不受影响；若这是最后一份，分组会移除，管理员新增的预设姓名会保留）')) return;
    delOne.disabled = true;
    try {
      const r = await api('api/admin/speakers/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: Number(id) }),
      });
      const removed = (r && r.groups_removed && r.groups_removed.length)
        ? `，分组「${r.groups_removed.join('、')}」已清空并移除` : '';
      const kept = (r && r.presets_kept && r.presets_kept.length)
        ? `；「${r.presets_kept.join('、')}」仍保留为预设姓名（暂无模版）` : '';
      toast((r && r.cloud_error ? '本地已删，云端删除失败：' + r.cloud_error : '已删除') + removed + kept);
      loadSpeakers();
      loadOverview();
    } catch (e) {
      toast('删除失败：' + e.message);
      delOne.disabled = false;
    }
    return;
  }

  const delGroup = ev.target.closest('button[data-del-group]');
  if (delGroup) {
    const gname = delGroup.dataset.delName || '';
    if (!confirm(`删除预设姓名「${gname}」？（它还没有声纹模版，删除不影响其他模版）`)) return;
    delGroup.disabled = true;
    try {
      const r = await api('api/admin/speakers/delete', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          owner_uid: delGroup.dataset.delGroup || '', name: gname,
          provider: delGroup.dataset.delProv || '',
        }),
      });
      toast((r && r.cloud_error ? '本地已删，云端删除失败：' + r.cloud_error : `已删除预设姓名「${gname}」`));
      loadSpeakers();
      loadOverview();
    } catch (e) {
      toast('删除失败：' + e.message);
      delGroup.disabled = false;
    }
    return;
  }

  const row = ev.target.closest('tr[data-vp-key]');
  if (row) {
    const key = row.dataset.vpKey;
    if (vpOpen.has(key)) vpOpen.delete(key); else vpOpen.add(key);
    loadSpeakers();
  }
}
$('spkRows').addEventListener('click', onSpkClick);
$('spkRowsLocal').addEventListener('click', onSpkClick);

/* ---------- 会议追溯弹窗 ---------- */

async function openTrace(opts) {
  const q = new URLSearchParams();
  if (opts.vp_id) q.set('vp_id', opts.vp_id);
  else {
    q.set('owner_uid', opts.owner_uid || '');
    q.set('name', opts.name || '');
  }
  $('trTitle').textContent = opts.vp_id
    ? `会议追溯 · ${opts.name} 的这份模版`
    : `会议追溯 · ${opts.name}`;
  $('trBody').innerHTML = '<div style="color:#8a9099">加载中…</div>';
  $('traceModal').classList.remove('hidden');
  let d;
  try {
    d = await api('api/admin/speakers/trace?' + q.toString());
  } catch (e) {
    $('trBody').innerHTML = `<div style="color:#e34d59">加载失败：${esc(e.message)}</div>`;
    return;
  }
  const items = (d && d.items) || [];
  if (!items.length) {
    $('trBody').innerHTML = `<div style="color:#8a9099">${
      opts.vp_id ? '这份模版还没有被任何会议自动命中过' : '没有找到用到他的会议'
    }</div>`;
    return;
  }
  $('trBody').innerHTML = `
    <div class="note" style="margin-bottom:10px">共 ${items.length} 场，按会议时间倒序。
      相似度是这场会里${opts.vp_id ? '这份模版' : '他'}自动命中时的分数，手动命名的会议没有分数。</div>
    <div class="tablewrap">
      <table class="grid grid-ops">
        <thead><tr><th>时间</th><th>标题</th><th>项目</th><th>来源</th><th>状态</th>
          <th>时长</th><th>相似度</th><th>操作</th></tr></thead>
        <tbody>${items.map((it) => `
          <tr>
            <td>${fmtTime(it.created_at)}</td>
            <td class="title" title="${esc(it.title)}">${esc(it.title || '未命名会议')}</td>
            <td>${esc(it.project || '—')}</td>
            <td>${srcBadge(it)}</td>
            <td><span class="badge ${esc(it.status)}">${esc(STATUS[it.status] || it.status)}</span></td>
            <td>${it.duration ? fmtDur(it.duration) : '—'}</td>
            <td>${it.score ? `<span class="badge" style="background:#e8f3ff;color:#1668dc">${it.score}</span>` : '<span style="color:#8a9099">—</span>'}</td>
            <td style="white-space:nowrap">
              <button class="btn-xs" data-go="${esc(it.id)}">查看</button>
              ${it.audio_file ? `<a class="btn-xs" href="${BASE}media/${encodeURIComponent(it.audio_file)}?download=1">录音</a>` : '<span style="color:#8a9099;font-size:11px">无录音</span>'}
            </td>
          </tr>`).join('')}</tbody>
      </table>
    </div>`;
}

$('trClose').onclick = () => $('traceModal').classList.add('hidden');
$('traceModal').addEventListener('click', (ev) => {
  if (ev.target === $('traceModal')) {
    $('traceModal').classList.add('hidden');
    return;
  }
  const go = ev.target.closest('[data-go]');
  if (go) {
    $('traceModal').classList.add('hidden');
    openDetail(go.dataset.go);
  }
});

$('spkSearch').onclick = loadSpeakers;

/* 新增预设姓名：只有姓名、没有声纹模版；会议详情可直接选中，生成纪要时带进提示词供 AI 参考 */
document.querySelectorAll('[data-spk-add]').forEach((btn) => {
  btn.onclick = async () => {
    const provider = btn.dataset.spkAdd || '';
    const label = provider === 'local' ? '本地声纹库' : '腾讯云声纹库';
    const name = (prompt(
      `在「${label}」新增预设姓名（只有姓名，没有声纹模版）\n\n`
      + '用途：会议详情「说话人」里可直接选择，保存时正式注册声纹模版；生成纪要时会带进提示词供 AI 参考。\n\n'
      + '请输入姓名：',
    ) || '').trim();
    if (!name) return;
    btn.disabled = true;
    try {
      await api('api/admin/speakers/add', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name, provider }),
      });
      toast(`已新增预设姓名「${name}」（暂无模版）`);
      loadSpeakers();
      loadOverview();
    } catch (e) {
      alert('新增失败：' + e.message);
      btn.disabled = false;
    }
  };
});

$('spkProbe').onclick = async () => {
  const btn = $('spkProbe');
  const out = $('spkProbeOut');
  btn.disabled = true;
  out.style.display = 'block';
  out.textContent = '检测中…';
  try {
    const r = await api('api/admin/vp-probe', { method: 'POST' });
    const lines = [];
    if (r.local) {
      lines.push(`${r.builtin ? '内置模型（本地声纹库）' : '本地声纹库'}：${r.people || 0} 人 / ${r.templates || 0} 份模版`);
      lines.push(`模型：${r.model}${r.dim ? '（' + r.dim + ' 维）' : ''} · 单段向量 ${r.ms || 0} ms`);
      if (r.ok) {
        lines.push(r.builtin
          ? '内置声纹模型可用 ✅ 注册、比对、自动认人都会走随包打包的 wespeaker 模型，不产生腾讯云费用。'
          : '本地声纹服务可用 ✅ 注册、比对、自动认人都会走本地，不产生腾讯云费用。');
      } else if (r.builtin) {
        lines.push('内置声纹模型不可用 ❌ — ' + (r.error || '内置声纹引擎未启动'));
        lines.push('检查：安装包内 vp-engine 是否完整（models/sv 下的 wespeaker 模型 + pylib 依赖），并查看日志 logs/vp-builtin.log。');
      } else {
        lines.push('本地声纹不可用 ❌ — ' + (r.error || '连不上 speech-lab'));
        lines.push(`检查：speech-lab 容器是否在运行、地址 ${r.url || ''} 是否可达、模型 ${r.model} 是否已部署。`);
      }
      out.innerHTML = lines.map((t) => `<div>${esc(t)}</div>`).join('');
      return;
    }
    lines.push(`云端声纹库：${r.groups} 个分组 / ${r.voiceprints} 条声纹`);
    if (r.ok) {
      lines.push('声纹比对接口可用 ✅ 注册和自动认人都能正常工作。');
    } else if (/HasNoFreeAmount|no free amount/i.test(r.error || '')) {
      lines.push('声纹比对接口无可用额度 ❌ — 腾讯云返回 ' + r.error);
      lines.push('处理：腾讯云控制台 → 语音识别 → 声纹识别 → 购买资源包或开通后付费，办好后点上方「检测」复查。');
      lines.push('注意：注册接口不扣额度，所以声纹库里能看到人，但比对会被拒。');
    } else if (/UserNotRegistered|unopened/i.test(r.error || '')) {
      lines.push('声纹比对接口未开通 ❌ — 腾讯云返回 ' + r.error);
      lines.push('处理：腾讯云控制台 → 语音识别 → 声纹识别（说话人识别）→ 开通/申请，或提工单开通后重试。');
    } else {
      lines.push('声纹比对失败 ❌ — ' + (r.error || '未知错误'));
    }
    out.innerHTML = lines.map((t) => `<div>${esc(t)}</div>`).join('');
  } catch (e) {
    out.textContent = '检测失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
};

/* ---------- AI 调用 ---------- */

const AI_KIND = { asr: '语音识别', llm: '纪要生成', vp: '声纹识别' };
const ai = { page: 1, size: 20, pages: 1, total: 0, days: 14 };

function fmtMoney(v, dash) {
  const n = Number(v) || 0;
  if (!n) return dash ? '—' : '¥0';
  if (n < 0.01) return '¥' + n.toFixed(4);
  if (n < 1) return '¥' + n.toFixed(3);
  if (n < 1000) return '¥' + n.toFixed(2);
  return '¥' + Math.round(n).toLocaleString();
}

function fmtSpan(sec) {
  sec = Math.max(0, Math.round(Number(sec) || 0));
  if (!sec) return '—';
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (h) return `${h} 小时 ${m} 分`;
  if (m) return `${m} 分 ${sec % 60} 秒`;
  return `${sec} 秒`;
}

function fmtCredit(v) {
  const n = Number(v) || 0;
  if (!n) return '0';
  return String(Number(n.toFixed(4)));
}

function fmtUsage(it) {
  const cr = Number(it.credit) || 0;
  const crLine = cr > 0
    ? `<div style="font-size:11px;color:#8a9099" title="WorkBuddy 云端返回的本次积分扣减（usage.credit）">${fmtCredit(cr)} 积分</div>`
    : '';
  if (it.unit === 'sec') return (it.amount ? fmtDur(it.amount) : '—') + crLine;
  if (it.unit === 'call') return `${it.amount} 次` + crLine;
  if (it.unit === 'token') {
    const t = (it.in_tokens || 0) + (it.out_tokens || 0);
    return (t ? `${t} token<div style="font-size:11px;color:#8a9099">${it.in_tokens} 入 / ${it.out_tokens} 出</div>` : '—') + crLine;
  }
  if (it.unit === 'session') return '会话' + crLine;
  return '—' + crLine;
}

function dayKeys(days) {
  const out = [];
  const cur = new Date();
  cur.setHours(0, 0, 0, 0);
  for (let i = days - 1; i >= 0; i -= 1) {
    const d = new Date(cur.getTime() - i * 86400000);
    out.push(`${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${
      String(d.getDate()).padStart(2, '0')}`);
  }
  return out;
}

async function loadAiStats() {
  ai.days = Number($('aiDays').value) || 14;
  let d;
  try {
    d = await api('api/admin/ai-stats?days=' + ai.days);
  } catch (e) {
    toast('AI 统计加载失败：' + e.message);
    return;
  }
  const t = d.total || {};
  $('aiCalls').textContent = t.calls || 0;
  $('aiCallsSub').textContent = `成功 ${t.ok || 0} · 失败 ${t.fail || 0}`;
  $('aiCost').textContent = fmtMoney(t.cost, false);
  $('aiCostSub').textContent = `声纹比对 ${t.vcalls || 0} 次`
    + (t.credit ? ` · WorkBuddy 积分 ${fmtCredit(t.credit)}` : '');
  $('aiSec').textContent = fmtSpan(t.sec);
  $('aiSecSub').textContent = `纪要 token ${(t.tin || 0) + (t.tout || 0)}`;
  $('aiFail').textContent = t.fail || 0;
  $('aiFail').style.color = t.fail ? 'var(--danger)' : '';
  const rate = t.calls ? Math.round(((t.ok || 0) / t.calls) * 100) : 100;
  $('aiFailSub').textContent = t.calls ? `成功率 ${rate}%` : '暂无调用';
  $('aiAll').textContent = `累计 ${d.all_calls || 0} 次 · ${fmtMoney(d.all_cost)}`
    + (d.all_credit ? ` · 积分 ${fmtCredit(d.all_credit)}` : '');

  const kindItems = (d.by_kind || []).map((k) => ({
    label: (d.kind_labels || AI_KIND)[k.kind] || k.kind,
    n: k.calls,
    cost: k.cost,
  }));
  const maxKind = Math.max(1, ...kindItems.map((x) => x.n));
  $('aiKindBars').innerHTML = kindItems.length ? kindItems.map((x) => `
    <div class="bar-row">
      <span class="lab">${esc(x.label)}</span>
      <span class="track"><span class="fill" style="width:${Math.max(3, Math.round(x.n / maxKind * 100))}%"></span></span>
      <span class="num" style="width:46px">${x.n}</span>
      <span class="num" style="width:64px;color:#8a9099">${fmtMoney(x.cost)}</span>
    </div>`).join('') : '<div style="color:#8a9099">暂无数据</div>';

  const actItems = (d.by_action || []).slice(0, 8).map((x) => ({
    label: x.action,
    n: x.calls,
    fail: x.fail || 0,
    cost: x.cost,
  }));
  const maxAct = Math.max(1, ...actItems.map((x) => x.n));
  $('aiActBars').innerHTML = actItems.length ? actItems.map((x) => `
    <div class="bar-row" title="${esc(x.label)} · ${x.n} 次${x.fail ? ` · 失败 ${x.fail}` : ''}">
      <span class="lab" style="width:118px;flex:0 0 118px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${esc(x.label)}</span>
      <span class="track"><span class="fill" style="width:${Math.max(3, Math.round(x.n / maxAct * 100))}%"></span></span>
      <span class="num" style="width:40px">${x.n}</span>
      <span class="num" style="width:34px;color:var(--danger)">${x.fail ? '✕' + x.fail : ''}</span>
      <span class="num" style="width:64px;color:#8a9099">${fmtMoney(x.cost)}</span>
    </div>`).join('') : '<div style="color:#8a9099">暂无数据</div>';

  // 每日趋势
  const keys = dayKeys(ai.days);
  const callBy = {};
  const costBy = {};
  (d.daily || []).forEach((x) => {
    callBy[x.d] = (callBy[x.d] || 0) + x.calls;
    costBy[x.d] = (costBy[x.d] || 0) + x.cost;
  });
  const vals = keys.map((k) => callBy[k] || 0);
  const maxV = Math.max(1, ...vals);
  const step = keys.length > 30 ? 10 : keys.length > 14 ? 3 : 1;
  $('aiTrend').innerHTML = keys.map((k, i) => {
    const v = vals[i];
    const [, mm, dd] = k.split('-');
    const lab = (keys.length - 1 - i) % step === 0 ? `<span>${Number(mm)}/${Number(dd)}</span>` : '';
    const bg = v ? '' : 'background:#edf1f6;';
    return `<div class="col" style="height:${Math.max(2, Math.round(v / maxV * 100))}%;${bg}"
      title="${k} · ${v} 次 · ${fmtMoney(costBy[k] || 0)}">${lab}</div>`;
  }).join('');

  // 费用最高的会议
  const top = d.top_meetings || [];
  $('aiTop').innerHTML = top.length ? top.map((m) => `
    <div class="r" style="cursor:pointer" data-go="${esc(m.meeting_id)}">
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(m.title || m.meeting_id.slice(0, 8))}</span>
      <span><b>${fmtMoney(m.cost)}</b> · ${m.calls} 次</span>
    </div>`).join('') : '<div style="color:#8a9099">暂无数据</div>';

  const p = d.pricing || {};
  $('aiPricing').textContent =
    `折算单价：录音识别 ${p.asr_hour} 元/小时 · 声纹比对 ${p.vp_kcall} 元/千次 · `
    + `纪要输入 ${p.llm_in} 元/百万 token · 输出 ${p.llm_out} 元/百万 token。`
    + (st.admin ? '单价可在「参数配置」里调整。' : '单价按系统配置折算。');
}

/* 调用明细的「会议标题」下拉：系统内所有会议，按创建时间倒序 */
async function loadAiTitles() {
  const sel = $('aiFTitle');
  if (!sel) return;
  let d;
  try {
    d = await api('api/admin/ai-calls/titles');
  } catch (e) {
    return;   // 读不到就保留「全部会议」，不影响查询
  }
  const items = (d && d.items) || [];
  const keep = sel.value;
  const dup = {};
  items.forEach((m) => { dup[m.title] = (dup[m.title] || 0) + 1; });
  sel.innerHTML = '<option value="">全部会议</option>' + items.map((m) => {
    // 同名会议（比如一堆「未命名会议」）在后面补上创建日期，避免分不清
    const label = dup[m.title] > 1
      ? `${m.title} · ${fmtDay(m.created_at)}`
      : m.title;
    return `<option value="${esc(m.id)}">${esc(label)}</option>`;
  }).join('');
  sel.value = keep;
}

/* 时间段（精确到分钟）：浏览器里按本地时区换算成时间戳传给后端，
   NAS 与手机/电脑时区不一致也不会差几个小时。datetime-local 的值形如 2026-12-06T20:15。 */
function aiPad2(n) { return String(n).padStart(2, '0'); }

function aiInputOf(ts) {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${aiPad2(d.getMonth() + 1)}-${aiPad2(d.getDate())}`
    + `T${aiPad2(d.getHours())}:${aiPad2(d.getMinutes())}`;
}

function aiRangeParams() {
  const f = $('aiFFrom') ? $('aiFFrom').value : '';
  const t = $('aiFTo') ? $('aiFTo').value : '';
  let from = f ? Math.floor(new Date(f).getTime() / 1000) : null;
  let to = t ? Math.floor(new Date(t).getTime() / 1000) : null;
  if (from !== null && isNaN(from)) from = null;
  if (to !== null && isNaN(to)) to = null;
  // 选到某一分钟就把整分钟算进去（20:15 ~ 20:15 也能查到 20:15:30 的记录）
  if (to !== null) to += 59;
  if (from !== null && to !== null && from > to) { const x = from; from = to; to = x; }
  return { from, to };
}

/* 调用来源的小图标与名称：免费的本地/WorkBuddy 用产品 logo，收费的按厂商用官方 logo；
   云端大模型（provider=llm）按模型名识别厂商，认不出就给通用云端图标 */
function provMeta(it) {
  const p = it.provider;
  if (p === 'local') return { icon: 'fnos-icon.png', name: '本地模型 · 飞牛NAS' };
  if (p === 'workbuddy') return { icon: 'workbuddy-icon.png', name: 'WorkBuddy' };
  if (p === 'tencent') return { icon: 'prov-tencent.png', name: '腾讯云 · 计费' };
  if (p === 'qwen') return { icon: 'prov-qwen.png', name: '通义千问 · 计费' };
  if (p === 'llm') {
    const m = String(it.model || '').toLowerCase();
    const vendors = [
      [/deepseek/, 'prov-deepseek.png', 'DeepSeek · 计费'],
      [/qwen|qwq|tongyi|通义/, 'prov-qwen.png', '通义千问 · 计费'],
      [/doubao|豆包/, 'prov-doubao.png', '豆包 · 计费'],
      [/glm|chatglm|zhipu|智谱/, 'prov-zhipu.png', '智谱 GLM · 计费'],
      [/kimi|moonshot/, 'prov-kimi.png', 'Kimi · 计费'],
      [/gpt|chatgpt|openai|(^|[^a-z])o[134](-|$)/, 'prov-openai.png', 'OpenAI · 计费'],
    ];
    for (const [re, icon, name] of vendors) {
      if (re.test(m)) return { icon, name };
    }
    return { icon: 'prov-cloud.svg', name: '云端大模型 · 计费' };
  }
  return null;
}

async function loadAiCalls() {
  const tbody = $('aiRows');
  // 用户列只给管理员看；普通用户只看到自己的调用，不需要这一列
  const showOwner = !!st.admin;
  const cols = showOwner ? 10 : 9;
  tbody.innerHTML = `<tr><td colspan="${cols}" style="color:#8a9099">加载中…</td></tr>`;
  const q = new URLSearchParams();
  const kind = $('aiFKind').value;
  const okv = $('aiFOk').value;
  const ownerSel = $('aiFOwner');
  const ownerUid = ownerSel && st.admin ? ownerSel.value : '';
  const mid = $('aiFTitle') ? $('aiFTitle').value : '';
  const kw = $('aiFq').value.trim();
  if (kind) q.set('kind', kind);
  if (okv) q.set('ok', okv);
  if (ownerUid) q.set('owner_uid', ownerUid);
  if (mid) q.set('meeting_id', mid);
  if (kw) q.set('q', kw);
  const rg = aiRangeParams();
  if (rg.from !== null) q.set('ts_from', String(rg.from));
  if (rg.to !== null) q.set('ts_to', String(rg.to));
  q.set('page', String(ai.page));
  q.set('size', String(ai.size));
  let d;
  try {
    d = await api('api/admin/ai-calls?' + q.toString());
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="${cols}" style="color:#e34d59">加载失败：${esc(e.message)}</td></tr>`;
    const sumErr = $('aiSumNote');
    if (sumErr) sumErr.textContent = '费用合计加载失败';
    return;
  }
  ai.total = d.total;
  ai.pages = d.pages;
  if (ownerSel && st.admin) {
    const keep = ownerSel.value;
    ownerSel.innerHTML = '<option value="">全部用户</option>' + ((d.owners || []).map((o) =>
      `<option value="${esc(o.uid)}">${esc(o.name || o.uid)}</option>`)).join('');
    ownerSel.value = keep;
    if (ownerSel.value !== keep) ownerSel.value = '';
  }
  if (!d.items.length) {
    tbody.innerHTML = `<tr><td colspan="${cols}" style="color:#8a9099">没有匹配的调用记录</td></tr>`;
  } else {
    tbody.innerHTML = d.items.map((it) => {
      const pm = provMeta(it);
      const tip = (it.model || '') + (pm ? `（${pm.name}）` : '');
      return `
      <tr>
        <td>${fmtTime(it.ts)}</td>
        <td>${esc(AI_KIND[it.kind] || it.kind)}</td>
        <td>${esc(it.action)}</td>
        <td title="${esc(tip)}">${
          pm ? `<img class="prov-ico" src="${pm.icon}" alt="${esc(pm.name)}" title="${esc(pm.name)}">` : ''}${
          esc(it.model || '—')}</td>
        ${showOwner ? `<td>${esc(it.owner_name || it.owner_uid || '—')}</td>` : ''}
        <td class="title" title="${esc(it.meeting_deleted ? '会议已被删除' : (it.title || it.meeting_id))}">${
          it.meeting_deleted
            ? '<span style="color:var(--danger)">已删除会议</span>'
            : (it.meeting_id
              ? `<span style="cursor:pointer;color:var(--primary)" data-go="${esc(it.meeting_id)}">${esc(it.title || it.meeting_id.slice(0, 8))}</span>`
              : `<span style="color:#8a9099">${esc(it.title || '—')}</span>`)}</td>
        <td>${it.ms ? (it.ms < 1000 ? it.ms + ' ms' : (it.ms / 1000).toFixed(1) + ' s') : '—'}</td>
        <td>${fmtUsage(it)}</td>
        <td>${fmtMoney(it.cost)}</td>
        <td>${it.ok ? '<span class="badge done">成功</span>'
          : `<span class="badge failed" title="${esc(it.detail)}">失败</span>`}${
          (!it.ok && it.detail) ? `<div style="font-size:11px;color:#e34d59;max-width:220px;overflow:hidden;
            text-overflow:ellipsis;white-space:nowrap"
            title="${esc(it.detail)}">${esc(String(it.detail).slice(0, 48))}…</div>` : ''}</td>
      </tr>`;
    }).join('');
  }
  // 当前查询条件下的总费用（后端按同一组筛选条件对全部匹配记录求和，不只是当前页）
  const sumNote = $('aiSumNote');
  if (sumNote) {
    const crNote = Number(d.credit) > 0 ? ` · WorkBuddy 积分 <b>${fmtCredit(d.credit)}</b>` : '';
    sumNote.innerHTML = d.total
      ? `当前查询结果：共 <b>${d.total}</b> 条调用 · 费用合计 <b>${fmtMoney(d.cost, false)}</b>${crNote}`
      : (rg.from !== null || rg.to !== null ? '该时间段内没有调用记录，费用合计 ¥0' : '当前查询结果：0 条调用 · 费用合计 ¥0');
  }
  $('aiPagerInfo').textContent = d.total
    ? `共 ${d.total} 条 · 第 ${d.page}/${d.pages} 页`
    : (rg.from !== null || rg.to !== null ? '该时间段内没有调用记录' : '共 0 条');
  $('aiPrev').disabled = d.page <= 1;
  $('aiNext').disabled = d.page >= d.pages;
}

$('aiReload').onclick = () => { ai.page = 1; loadAiTitles(); loadAiStats(); loadAiCalls(); };
$('aiDays').onchange = () => { ai.page = 1; loadAiStats(); };
$('aiSearch').onclick = () => { ai.page = 1; loadAiCalls(); };
$('aiFKind').onchange = () => { ai.page = 1; loadAiCalls(); };
$('aiFOk').onchange = () => { ai.page = 1; loadAiCalls(); };
if ($('aiFOwner')) $('aiFOwner').onchange = () => { ai.page = 1; loadAiCalls(); };
$('aiFTitle').onchange = () => { ai.page = 1; loadAiCalls(); };
$('aiFq').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') { ai.page = 1; loadAiCalls(); }
});

/* 快捷时间段：填进两个输入框（用户能直接看见、也能再改），查询仍走同一套参数 */
$('aiFRange').onchange = () => {
  const v = $('aiFRange').value;
  if (!v) return;
  const now = Math.floor(Date.now() / 1000);
  const d0 = new Date(); d0.setHours(0, 0, 0, 0);
  const mid0 = Math.floor(d0.getTime() / 1000);
  let from = mid0;
  let to = now;
  if (v === 'yesterday') { from = mid0 - 86400; to = mid0 - 1; }
  else if (v === '24h') { from = now - 86400; }
  else if (v === '7d') { from = now - 7 * 86400; }
  else if (v === '30d') { from = now - 30 * 86400; }
  else if (v === 'month') {
    from = Math.floor(new Date(d0.getFullYear(), d0.getMonth(), 1).getTime() / 1000);
  }
  $('aiFFrom').value = aiInputOf(from);
  $('aiFTo').value = aiInputOf(to);
  ai.page = 1;
  loadAiCalls();
};

$('aiFFrom').onchange = $('aiFTo').onchange = () => {
  $('aiFRange').value = '';   // 手工改过就不再是快捷区间了
  ai.page = 1;
  loadAiCalls();
};

/* 调用明细时间条件默认「本月」：本月 1 日 00:00 到现在 */
function aiSetMonthRange() {
  const now = new Date();
  const first = new Date(now.getFullYear(), now.getMonth(), 1, 0, 0, 0);
  $('aiFFrom').value = aiInputOf(Math.floor(first.getTime() / 1000));
  $('aiFTo').value = aiInputOf(Math.floor(now.getTime() / 1000));
  $('aiFRange').value = 'month';
}
aiSetMonthRange();

$('aiFClear').onclick = () => {
  $('aiFFrom').value = '';
  $('aiFTo').value = '';
  $('aiFRange').value = '';
  ai.page = 1;
  loadAiCalls();
};
$('aiPageSize').onchange = () => {
  ai.size = Number($('aiPageSize').value) || 20;
  ai.page = 1;
  loadAiCalls();
};
$('aiPrev').onclick = () => { if (ai.page > 1) { ai.page -= 1; loadAiCalls(); } };
$('aiNext').onclick = () => { if (ai.page < ai.pages) { ai.page += 1; loadAiCalls(); } };

$('tab-ai').addEventListener('click', (ev) => {
  const el = ev.target.closest('[data-go]');
  if (el) openDetail(el.dataset.go);
});

/* ---------- 腾讯会议 ---------- */

const tmd = { page: 1, pages: 1, timer: null };

function tmStat(k, v, s, small) {
  return `<div class="stat"><div class="k">${esc(k)}</div>`
    + `<div class="v" style="font-size:${small ? 15 : 20}px">${esc(v)}</div>`
    + `<div class="s">${esc(s || '')}</div></div>`;
}

async function loadTmeet() {
  let s;
  try {
    s = await api('api/tmeet/status');
  } catch (e) {
    $('tmStats').innerHTML = tmStat('连接状态', '读取失败', e.message, true);
    return;
  }
  const cards = [];
  if (!s.installed) {
    cards.push(tmStat('连接状态', '组件缺失', '安装包里没有 app/bin/tmeet，请重装完整包', true));
  } else if (!s.logged_in) {
    cards.push(tmStat('连接状态', '未连接', '点下方「连接腾讯会议」授权一次', true));
    cards.push(tmStat('自动同步', s.auto_sync ? `每天 ${s.sync_hour}:00` : '已关闭', `范围 ${s.sync_days} 天`));
  } else {
    cards.push(tmStat('连接状态', '已连接', s.user_name || ''));
    cards.push(tmStat('腾讯会议账号', s.user_name || '—',
      s.openid ? 'OpenID …' + String(s.openid).slice(-8) : '', true));
    cards.push(tmStat('刷新令牌',
      s.refresh_days >= 0 ? s.refresh_days + ' 天' : '—',
      s.refresh_expire ? '到期 ' + s.refresh_expire : '每次同步自动续期'));
    cards.push(tmStat('上次同步',
      s.last_sync ? String(s.last_sync).slice(5, 16) : '从未',
      s.last_auto ? '自动同步 ' + s.last_auto : ''));
    cards.push(tmStat('自动同步',
      s.auto_sync ? `每天 ${s.sync_hour}:00` : '已关闭', `范围 ${s.sync_days} 天`));
    const b = s.backfill || {};
    if (b.state) {
      const label = { running: '回溯中', quota: '等明天', done: '已完成', error: '中断' }[b.state] || b.state;
      const sub = b.state === 'done'
        ? `累计新增 ${b.created || 0} 条`
        : (b.cursor ? `已到 ${b.cursor}` : `起点 ${b.to || '—'}`);
      cards.push(tmStat('历史回溯', label, sub, b.state === 'quota' || b.state === 'error'));
    }
  }
  $('tmStats').innerHTML = cards.join('');
  if (s.sync_hour != null) $('tmHour').value = s.sync_hour;
  if (s.sync_days != null) $('tmRange').value = s.sync_days;
  $('tmAuto').value = s.auto_sync ? 'on' : 'off';
  $('tmLogin').textContent = s.logged_in ? '重新授权' : '连接腾讯会议';
  $('tmSync').disabled = !s.logged_in;
}

function tmPollLogin() {
  clearInterval(tmd.timer);
  tmd.timer = setInterval(async () => {
    let st;
    try { st = await api('api/tmeet/login-status'); } catch (e) { return; }
    if (st.state === 'starting' || st.state === 'waiting') {
      if (st.url) {
        $('tmAuthLink').href = st.url;
        $('tmAuthLink').textContent = st.url;
        $('tmAuthMsg').textContent = '等待你在浏览器里确认授权…（确认后这里会自动变成"已连接"）';
      }
      return;
    }
    clearInterval(tmd.timer);
    if (st.state === 'done') {
      $('tmAuth').classList.add('hidden');
      toast(st.msg || '已连接腾讯会议');
      loadTmeet();
      loadTmeetItems();
    } else if (st.state === 'failed') {
      $('tmAuthMsg').textContent = st.msg || '授权未完成，请重新发起';
      toast('授权未完成');
      loadTmeet();
    }
  }, 2000);
}

$('tmLogin').onclick = async () => {
  const btn = $('tmLogin');
  btn.disabled = true;
  $('tmAuth').classList.remove('hidden');
  $('tmAuthMsg').textContent = '正在生成授权链接…';
  $('tmAuthLink').textContent = '';
  $('tmAuthLink').href = '#';
  try {
    const r = await api('api/tmeet/login', { method: 'POST' });
    if (r.url) {
      $('tmAuthLink').href = r.url;
      $('tmAuthLink').textContent = r.url;
      $('tmAuthMsg').textContent = '等待你在浏览器里确认授权…';
    }
    tmPollLogin();
  } catch (e) {
    $('tmAuthMsg').textContent = '发起失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
};

$('tmCopy').onclick = async () => {
  const url = $('tmAuthLink').textContent || '';
  if (!url) return;
  try {
    await navigator.clipboard.writeText(url);
    toast('链接已复制');
  } catch (e) {
    window.prompt('复制下面的链接', url);
  }
};

/* 今年全部：走后台回溯（腾讯会议读纪要有 20 篇/天/人的额度，撞到上限会停住，次日自动接着来） */
function tmBfText(b) {
  const st = (b && b.state) || '';
  if (st === 'done') return `今年全部已同步完成：累计扫描 ${b.scanned} 场，新增 ${b.created} 条`;
  if (st === 'quota') {
    return `今日腾讯会议读取额度（20 篇/天）已用完，已停在 ${b.cursor || '—'}，`
      + '明天会自动接着往回同步，不用再点';
  }
  if (st === 'error') return '回溯中断了，请稍后再点一次';
  if (st === 'running') {
    return `正在回溯：已到 ${b.cursor || '—'}，累计扫描 ${b.scanned || 0} 场、新增 ${b.created || 0} 条…`;
  }
  return '';
}

function tmResultLine(r) {
  return `扫描 ${r.scanned} 场：新增 ${r.created}，更新 ${r.updated}，`
    + `已同步跳过 ${r.skipped}，无纪要 ${r.no_minute}，失败 ${r.failed}`;
}

$('tmSync').onclick = async () => {
  const btn = $('tmSync');
  const out = $('tmOut');
  const sel = $('tmDays').value;
  btn.disabled = true;
  out.style.display = 'block';
  out.textContent = '正在拉取腾讯会议纪要，会议多时会慢一点…';
  try {
    if (sel === 'year') {
      const y = new Date().getFullYear();
      await api('api/tmeet/backfill', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ start: `${y}-01-01` }),
      });
      /* 前 30 秒盯一下进度，之后交给后台（每 5 分钟推进一段） */
      for (let i = 0; i < 10; i += 1) {
        const s = await api('api/tmeet/status');
        const b = s.backfill || {};
        out.innerHTML = `<div>${esc(tmBfText(b) || '正在排队…')}</div>`
          + `<div style="color:#8a9099">额度有限，整年按段回溯；撞到上限会停住，第二天自动继续</div>`;
        if (b.state === 'done' || b.state === 'quota' || b.state === 'error') break;
        await new Promise((r) => setTimeout(r, 3000));
      }
    } else {
      const days = Number(sel) || 7;
      const r = await api('api/tmeet/sync', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ days }),
      });
      const lines = [
        tmResultLine(r),
        `拉取范围 ${String(r.start).replace('T', ' ')} ~ ${String(r.end).replace('T', ' ')}`,
      ];
      if (r.errors && r.errors.length) lines.push('失败详情：' + r.errors.slice(0, 3).join('；'));
      out.innerHTML = lines.map((t) => `<div>${esc(t)}</div>`).join('');
    }
    loadTmeet();
    loadTmeetItems();
    loadOverview();
    loadList();
  } catch (e) {
    out.textContent = '同步失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
};

$('tmLogout').onclick = async () => {
  if (!confirm('断开腾讯会议？已同步的会议记录不受影响，但需要重新授权才能继续同步。')) return;
  try {
    await api('api/tmeet/logout', { method: 'POST' });
    toast('已断开');
    loadTmeet();
  } catch (e) {
    toast('断开失败：' + e.message);
  }
};

$('tmSaveCfg').onclick = async () => {
  try {
    await api('api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        TMEET_AUTO_SYNC: $('tmAuto').value,
        TMEET_SYNC_HOUR: $('tmHour').value,
        TMEET_SYNC_DAYS: $('tmRange').value,
      }),
    });
    toast('同步设置已保存');
    loadTmeet();
  } catch (e) {
    toast('保存失败：' + e.message);
  }
};

async function loadTmeetItems() {
  const tb = $('tmRows');
  let d;
  try {
    d = await api('api/tmeet/items?page=' + tmd.page);
  } catch (e) {
    tb.innerHTML = `<tr><td colspan="6" style="color:#e34d59">加载失败：${esc(e.message)}</td></tr>`;
    return;
  }
  tmd.pages = d.pages;
  if (!d.items.length) {
    tb.innerHTML = '<tr><td colspan="6" style="color:#8a9099">还没有同步记录</td></tr>';
  } else {
    tb.innerHTML = d.items.map((it) => `
      <tr>
        <td>${esc(it.start_date || '—')}</td>
        <td class="title" title="${esc(it.subject)}">${esc(it.subject || '—')}</td>
        <td>${esc(it.meeting_code)}</td>
        <td><span class="badge ${it.status === 'ok' ? 'done' : 'failed'}">${it.status === 'ok' ? '已同步' : '失败'}</span></td>
        <td>${fmtTime(it.synced_at)}</td>
        <td class="title" title="${esc(it.error || '')}" style="color:#8a9099">${esc((it.error || '').slice(0, 40))}</td>
      </tr>`).join('');
  }
  $('tmPagerInfo').textContent = `共 ${d.total} 条 · 第 ${d.page}/${d.pages} 页`;
  $('tmPrev').disabled = d.page <= 1;
  $('tmNext').disabled = d.page >= d.pages;
}

$('tmPrev').onclick = () => { if (tmd.page > 1) { tmd.page -= 1; loadTmeetItems(); } };
$('tmNext').onclick = () => { if (tmd.page < tmd.pages) { tmd.page += 1; loadTmeetItems(); } };

/* ---------- 运行日志 ---------- */

const lg = { file: 'server.log', level: 'all', timer: null, data: null };

function logFiltered() {
  const d = lg.data;
  if (!d) return [];
  return (d.lines || []).filter((l) => lg.level === 'all' || (l.lv || 'INFO') === lg.level);
}

function logRender() {
  const box = $('logBox');
  if (!box) return;
  const d = lg.data;
  if (!d) return;
  const lines = logFiltered();
  if (!lines.length) {
    box.innerHTML = `<div class="ln empty">${d.exists === false ? (esc(d.file) + ' 还不存在（还没产生日志）')
      : '没有匹配的日志行'}</div>`;
    return;
  }
  box.innerHTML = lines.map((l) => `<div class="ln ${esc(String(l.lv || 'INFO').toLowerCase())}">`
    + `<span class="t">${esc(l.t || '')}</span>`
    + `<span class="lv">${esc(l.lv || 'INFO')}</span>`
    + `<span class="m">${esc(l.m || '')}</span></div>`).join('');
  box.scrollTop = box.scrollHeight;
}

async function loadLogs() {
  const meta = $('logMeta');
  const box = $('logBox');
  if (!meta || !box) return;
  try {
    const d = await api('api/admin/logs?file=' + encodeURIComponent(lg.file) + '&lines=300');
    lg.data = d;
    meta.textContent = d.exists === false
      ? d.file + ' 不存在'
      : `${d.path} · ${fmtBytes(d.size)} · 更新于 ${fmtTime(d.mtime)} · ${(d.lines || []).length} 行`;
    logRender();
  } catch (e) {
    lg.data = null;
    meta.textContent = '读取失败';
    box.innerHTML = `<div class="ln empty">读取失败：${esc(e.message)}</div>`;
  }
}

function stopLogTimer() {
  if (lg.timer) { clearInterval(lg.timer); lg.timer = null; }
}
function startLogTimer() {
  stopLogTimer();
  lg.timer = setInterval(() => {
    if (!$('tab-logs').classList.contains('hidden')) loadLogs();
  }, 5000);
}

$('logFiles').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (!b || !b.dataset.file) return;
  lg.file = b.dataset.file;
  $('logFiles').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
  lg.data = null;
  $('logBox').innerHTML = '<div class="ln empty">加载中…</div>';
  loadLogs();
});
$('logLevel').onchange = () => { lg.level = $('logLevel').value; logRender(); };
$('logRefresh').onclick = () => { loadLogs(); };
$('logAuto').onchange = () => {
  if ($('logAuto').checked) startLogTimer(); else stopLogTimer();
};
$('logDownload').onclick = () => {
  const lines = logFiltered();
  if (!lines.length) { toast('当前没有可下载的日志行'); return; }
  downloadText(lg.file, lines.map((l) => `${l.t || ''} ${l.lv || 'INFO'} ${l.m || ''}`.trim()).join('\n') + '\n');
};

/* ---------- 账号管理（1.19.0） ---------- */

const accSt = { items: [], nasUsers: [], gateway: null, editingId: 0, tokens: [] };

function setAccMsg(id, msg, kind) {
  const el = $(id);
  if (!el) return;
  if (!msg) { el.classList.add('hidden'); el.textContent = ''; return; }
  el.textContent = msg;
  el.classList.remove('hidden');
  el.classList.remove('err', 'ok');
  if (kind) el.classList.add(kind);
}

function accCountsText(c) {
  c = c || {};
  const parts = [];
  if (c.meetings) parts.push(c.meetings + ' 场会议');
  if (c.voiceprints) parts.push(c.voiceprints + ' 条声纹');
  if (c.vp_matches) parts.push(c.vp_matches + ' 条声纹命中');
  if (c.ai_calls) parts.push(c.ai_calls + ' 条 AI 调用');
  if (c.tmeet_sync) parts.push(c.tmeet_sync + ' 条腾讯会议同步');
  return parts.join('、') || '无';
}

async function loadAccounts() {
  if (!st.admin) return;
  try {
    const [gw, acc, nas, tok, src] = await Promise.all([
      api('api/admin/auth-gateway'),
      api('api/admin/accounts'),
      api('api/admin/accounts/nas-users'),
      api('api/admin/tokens'),
      api('api/sources'),
    ]);
    accSt.gateway = gw;
    accSt.items = (acc && acc.items) || [];
    accSt.nasUsers = (nas && nas.items) || [];
    accSt.tokens = (tok && tok.items) || [];
    if (src) applySourceDict(src.items, src.icons);
    setAccMsg('accMsg', '');
    renderGateway();
    renderAccounts();
    renderTokens();
  } catch (e) {
    setAccMsg('accMsg', '加载账号信息失败：' + e.message, 'err');
  }
}

async function reloadGatewayOnly() {
  try {
    accSt.gateway = await api('api/admin/auth-gateway');
    renderGateway();
  } catch (e) { /* ignore */ }
}

function renderGateway() {
  const gw = accSt.gateway;
  if (!gw) return;
  const s = gw.settings || {};
  const srv = gw.server || {};
  $('agEnabled').checked = !!s.enabled;
  $('agPort').value = s.port || 12771;
  const bindSel = $('agBind');
  let hasOpt = false;
  Array.from(bindSel.options).forEach((o) => { if (o.value === (s.bind || '127.0.0.1')) hasOpt = true; });
  if (!hasOpt) {
    const o = document.createElement('option');
    o.value = s.bind; o.textContent = s.bind + '（自定义监听地址）';
    bindSel.appendChild(o);
  }
  bindSel.value = s.bind || '127.0.0.1';
  $('agHttpsOnly').checked = s.https_only !== false;
  const badge = $('agStatus');
  const sub = $('agStatusText');
  if (srv.running) {
    badge.textContent = '监听中 · ' + srv.bind + ':' + srv.port;
    badge.className = 'acc-badge on';
    sub.textContent = '正在监听 ' + srv.bind + ':' + srv.port + '，可通过反代 HTTPS 域名账号密码登录';
  } else if (s.enabled) {
    badge.textContent = '已开启但未监听';
    badge.className = 'acc-badge err';
    sub.textContent = '启动失败：' + (srv.error || '端口可能被占用，请修改端口后重试');
  } else {
    badge.textContent = '已关闭';
    badge.className = 'acc-badge';
    sub.textContent = '当前未开启，外部端口不监听';
  }
  const warn = $('agWarn');
  if ((s.bind || '127.0.0.1') !== '127.0.0.1') {
    warn.textContent = '⚠ 监听地址不是 127.0.0.1：请务必让 Lucky 终止 HTTPS 并传递 X-Forwarded-Proto: https，'
      + '同时用 NAS 防火墙限制只有 Lucky 所在网段可访问该端口，切勿直接端口映射到公网。';
    warn.classList.remove('hidden');
  } else {
    warn.classList.add('hidden');
  }
  const isLoop = (s.bind || '127.0.0.1') === '127.0.0.1';
  $('agExample').textContent = 'Lucky 反代配置：后端地址 ' + (isLoop ? 'http://127.0.0.1:' : 'http://172.17.0.1:')
    + (s.port || 12771) + '（' + (isLoop ? 'Lucky 需与 NAS 同机 host 网络' : 'Docker bridge 模式推荐，或 http://NAS局域网IP:' + (s.port || 12771))
    + '）；子规则切到「定制模式」并开启「追加客户端协议头到指定Header」，Key 填 X-Forwarded-Proto；'
    + '建议同时开启「追加客户端IP到指定Header」，Key 填 X-Real-IP；前端地址填你的 https:// 域名';
}

function renderAccounts() {
  const body = $('accBody');
  if (!body) return;
  const items = accSt.items || [];
  if (!items.length) {
    body.innerHTML = '<tr><td colspan="7" style="color:#8a9099">还没有本地账号，点击右上角「新增账号」创建。'
      + '未创建账号前无法开启外部登录入口。</td></tr>';
    return;
  }
  body.innerHTML = items.map((a) => {
    const role = a.is_admin ? '<span class="acc-role admin">管理员</span>' : '<span class="acc-role">普通用户</span>';
    let link = '';
    if (a.linked_uid) {
      link = `<b>${esc(a.linked_name || a.linked_uid)}</b><div class="acc-sub">NAS uid ${esc(a.linked_uid)}</div>`;
      const c = a.data_counts || {};
      const n = (c.meetings || 0) + (c.voiceprints || 0);
      if (n) link += `<div class="acc-sub">共享数据：${(c.meetings || 0)} 场会议 · ${(c.voiceprints || 0)} 条声纹</div>`;
    } else {
      link = '独立账号<div class="acc-sub">ext:' + a.id + '</div>';
      const c = a.ext_counts || a.data_counts || {};
      const total = Object.keys(c).reduce((s, k) => s + (Number(c[k]) || 0), 0);
      if (total) link += `<div class="acc-sub">独立数据：${esc(accCountsText(c))}</div>`;
    }
    let state = '';
    if (!a.enabled) state = '<span class="acc-state off">已停用</span>';
    else if (a.locked) state = `<span class="acc-state lock">已锁定</span><div class="acc-sub">至 ${esc(fmtTime(a.locked_until))}</div>`;
    else state = '<span class="acc-state">正常</span>';
    if (a.must_change_password) state += '<div class="acc-sub">待改初始密码</div>';
    if (a.locked) state += `<div class="acc-sub">连续失败 ${a.failed_count} 次</div>`;
    const last = a.last_login_at
      ? `${esc(fmtTime(a.last_login_at))}<div class="acc-sub">${esc(a.last_login_ip || '')}</div>`
      : '<span style="color:#9aa1ab">从未登录</span>';
    const ops = [];
    if (st.canEdit) {
      ops.push(`<button type="button" class="btn-xs" data-act="edit" data-id="${a.id}">编辑</button>`);
      ops.push(`<button type="button" class="btn-xs" data-act="pwd" data-id="${a.id}">重置密码</button>`);
      ops.push(`<button type="button" class="btn-xs" data-act="toggle" data-id="${a.id}">${a.enabled ? '停用' : '启用'}</button>`);
      if (a.active_sessions) {
        ops.push(`<button type="button" class="btn-xs" data-act="revoke" data-id="${a.id}">强制下线</button>`);
      }
      if (a.locked) ops.push(`<button type="button" class="btn-xs" data-act="unlock" data-id="${a.id}">解锁</button>`);
    }
    ops.push(`<button type="button" class="btn-xs" data-act="sessions" data-id="${a.id}">会话/审计</button>`);
    if (st.canEdit) {
      ops.push(`<button type="button" class="btn-xs danger" data-act="delete" data-id="${a.id}">删除</button>`);
    }
    return `<tr>
      <td><b>${esc(a.username)}</b><div class="acc-sub">显示名：${esc(a.display_name || a.username)}</div></td>
      <td>${role}</td>
      <td>${link}</td>
      <td>${state}</td>
      <td>${last}</td>
      <td><button type="button" class="btn-xs" data-act="sessions" data-id="${a.id}"
        style="border:1px solid #dfe6f0;border-radius:7px;background:#fff;padding:4px 9px;cursor:pointer;font-size:11.5px;font-family:inherit">${a.active_sessions || 0} 个活跃</button></td>
      <td><div class="acc-ops">${ops.join('')}</div></td>
    </tr>`;
  }).join('');
}

/* ---------- 设备令牌（1.20.0） ---------- */

const TOK_SCOPE_LABEL = { upload: '上传音频', read: '读取会议' };

function tokSourceLabel(v) {
  if (!v) return '—';
  const it = (SOURCE_ITEMS || []).find((x) => x.value === v);
  return it ? (it.label || it.value) : (SRC[v] || v);
}

function updateTokExample() {
  const el = $('tokExample');
  if (!el) return;
  const sv = ($('tokFSource') && $('tokFSource').value)
    || (SOURCE_ITEMS[0] && SOURCE_ITEMS[0].value) || 'record';
  el.textContent = 'POST https://你的域名/api/import/audio · Header: Authorization: Bearer fnm_…'
    + ' · 表单字段 source=' + sv + ', file=音频';
}

function renderTokens() {
  const body = $('tokBody');
  if (!body) return;
  const items = accSt.tokens || [];
  if (!items.length) {
    body.innerHTML = '<tr><td colspan="8" style="color:#8a9099">还没有设备令牌。点击右上角「生成令牌」，'
      + '选择来源描述后即可为快捷指令 / 脚本生成上传令牌。</td></tr>';
    return;
  }
  body.innerHTML = items.map((t) => {
    const scopes = (t.scopes || []).map((x) => TOK_SCOPE_LABEL[x] || x).join('、') || '—';
    const last = t.last_used_at
      ? `${esc(fmtTime(t.last_used_at))}<div class="acc-sub">${esc(t.last_used_ip || '')}</div>`
      : '<span style="color:#9aa1ab">从未使用</span>';
    const exp = t.expires_at ? esc(fmtTime(t.expires_at)) : '<span style="color:#9aa1ab">永不过期</span>';
    let state = '<span class="acc-state">正常</span>';
    if (t.revoked) state = '<span class="acc-state off">已吊销</span>';
    else if (t.expired) state = '<span class="acc-state lock">已过期</span>';
    const ops = st.canEdit && t.active
      ? `<button type="button" class="btn-xs danger" data-act="tok-revoke" data-id="${t.id}">吊销</button>`
      : '';
    const src = t.source
      ? `${SRC_ICON[t.source] || iconSvg(t.source_icon || 'link')}${esc(t.source_label || tokSourceLabel(t.source))}`
      : '<span style="color:#9aa1ab">未指定</span>';
    return `<tr>
      <td><b>${esc(t.name || '')}</b><div class="acc-sub">${esc(t.token_prefix || '')}…（仅存哈希）</div></td>
      <td>${esc(t.account_name || '')}</td>
      <td>${src}</td>
      <td>${esc(scopes)}</td>
      <td>${last}</td>
      <td>${exp}<div class="acc-sub">创建：${esc(fmtTime(t.created_at))}</div></td>
      <td>${state}</td>
      <td><div class="acc-ops">${ops}</div></td>
    </tr>`;
  }).join('');
}

function syncTokNameFromSource() {
  const sel = $('tokFSource');
  const nameEl = $('tokFName');
  if (!sel || !nameEl) return;
  if (nameEl.dataset.auto === '1' || !nameEl.value.trim()) {
    nameEl.value = tokSourceLabel(sel.value) + ' 快捷指令';
  }
  updateTokExample();
}

function openTokModal() {
  if (!st.canEdit) { toast('当前只读，请通过飞牛 NAS 访问后生成设备令牌'); return; }
  const sel = $('tokFAcc');
  const enabled = (accSt.items || []).filter((a) => a.enabled);
  if (!enabled.length) {
    setAccMsg('tokMsg', '请先创建并启用一个本地账号，再生成设备令牌。', 'err');
    return;
  }
  sel.innerHTML = enabled.map((a) => `<option value="${a.id}">${esc(a.username)}（${esc(a.display_name || a.username)}）</option>`).join('');
  const srcSel = $('tokFSource');
  const list = (SOURCE_ITEMS && SOURCE_ITEMS.length)
    ? SOURCE_ITEMS
    : Object.keys(SRC_DEFAULT).map((v) => ({ value: v, label: SRC_DEFAULT[v] }));
  srcSel.innerHTML = list.map((it) => `<option value="${esc(it.value)}">${esc(it.label || it.value)}</option>`).join('');
  const prefer = list.find((it) => it.value === 'Apple Watch') || list[0];
  if (prefer) srcSel.value = prefer.value;
  $('tokFName').dataset.auto = '1';
  syncTokNameFromSource();
  $('tokFExp').value = '0';
  $('tokModalErr').classList.add('hidden');
  $('tokModal').classList.remove('hidden');
}

function closeTokModal() {
  $('tokModal').classList.add('hidden');
}

async function tokSave() {
  if (!st.canEdit) return;
  const errEl = $('tokModalErr');
  errEl.classList.add('hidden');
  const srcVal = $('tokFSource').value || '';
  const payload = {
    account_id: Number($('tokFAcc').value || 0),
    name: $('tokFName').value.trim() || (tokSourceLabel(srcVal) + ' 快捷指令'),
    source: srcVal,
    expires_days: Number($('tokFExp').value || 0),
  };
  const btn = $('tokModalSave');
  btn.disabled = true;
  try {
    const r = await api('api/admin/tokens/create', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    closeTokModal();
    const accName = (r.info && r.info.account_name) || '';
    showPwdModal('设备令牌已生成',
      '账号「' + accName + '」的设备令牌如下（只显示一次，请立即复制到快捷指令的 Authorization 请求头）：',
      r.token,
      '请求头写法：Authorization: Bearer ' + r.token + '\n关闭后将无法再次查看，丢失只能吊销后重新生成。',
      '复制令牌');
    await loadAccounts();
  } catch (e) {
    errEl.textContent = e.message || '生成失败';
    errEl.classList.remove('hidden');
  } finally {
    btn.disabled = false;
  }
}

async function revokeToken(id) {
  if (!st.canEdit) { toast('当前只读，请通过飞牛 NAS 访问后吊销设备令牌'); return; }
  const t = (accSt.tokens || []).find((x) => x.id === id);
  if (!confirm('确定吊销设备令牌「' + ((t && t.name) || id) + '」？吊销后使用该令牌的快捷指令/脚本将立即无法上传。')) return;
  try {
    await api('api/admin/tokens/revoke', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id: id }),
    });
    toast('令牌已吊销');
    await loadAccounts();
  } catch (e) {
    toast('操作失败：' + e.message);
  }
}

/* ---------- 来源配置弹窗（1.23.0）：系统预设固定，自定义来源可维护来源值/显示名与图标 ---------- */

const SRC_PRESET = ['record', 'tmeet', 'audio', 'text', 'Apple Watch', 'iPhone'];
let srcDraft = [];
let iconPickIdx = -1;
let iconPickGroup = '全部';
let iconPickQuery = '';

function isPresetSource(value) {
  return SRC_PRESET.indexOf(value) >= 0;
}

function sourceIconList() {
  if (SOURCE_ICONS && SOURCE_ICONS.length) return SOURCE_ICONS;
  return Object.keys(ICON_SVGS).map((k) => ({ key: k, name: k, group: '常用' }));
}

function iconMeta(key) {
  const hit = sourceIconList().find((x) => x.key === key);
  return hit || { key: key, name: key, group: '常用' };
}

function renderSourceRows() {
  const box = $('srcRows');
  if (!box) return;
  box.innerHTML = srcDraft.map((it, idx) => {
    const preset = isPresetSource(it.value);
    const icon = it.icon || 'link';
    const iconCell = preset
      ? `<span class="src-prev" title="系统预设来源，显示名与图标不可修改">${iconSvg(icon)}</span>`
      : `<button type="button" class="src-icon-btn" data-src-icon="${idx}" title="点击打开图标库选择图标">`
        + `<span class="src-prev">${iconSvg(icon)}</span>`
        + `<span class="src-icon-name">${esc(iconMeta(icon).name || icon)}</span></button>`;
    const ops = preset
      ? '<span class="src-tag" title="系统预设来源不可修改、不可删除">预设</span>'
      : `<button type="button" class="btn-xs danger" data-src-del="${idx}">删除</button>`;
    return `
    <div class="src-row${preset ? ' preset' : ''}" data-idx="${idx}">
      <input type="hidden" data-f="icon" value="${esc(icon)}">
      ${iconCell}
      <input data-f="value" value="${esc(it.value || '')}" maxlength="32" placeholder="来源值（如 会议室终端）"
        ${preset ? 'readonly' : ''}>
      <input data-f="label" value="${esc(it.label || '')}" maxlength="32" placeholder="显示名"
        ${preset ? 'readonly' : ''}>
      ${ops}
    </div>`;
  }).join('');
}

function renderIconGrid() {
  const grid = $('iconGrid');
  if (!grid) return;
  const list = sourceIconList();
  const groups = ['全部'];
  list.forEach((ic) => {
    const g = ic.group || '常用';
    if (groups.indexOf(g) < 0) groups.push(g);
  });
  if (groups.indexOf(iconPickGroup) < 0) iconPickGroup = '全部';
  const tabs = $('iconTabs');
  if (tabs) {
    tabs.innerHTML = groups.map((g) => `<button type="button" class="icon-tab${g === iconPickGroup ? ' on' : ''}"`
      + ` data-icon-group="${esc(g)}">${esc(g)}</button>`).join('');
  }
  const q = iconPickQuery.trim().toLowerCase();
  const cur = (srcDraft[iconPickIdx] && srcDraft[iconPickIdx].icon) || '';
  const shown = list.filter((ic) => {
    if (iconPickGroup !== '全部' && (ic.group || '常用') !== iconPickGroup) return false;
    if (!q) return true;
    return (ic.name || ic.key).toLowerCase().indexOf(q) >= 0 || ic.key.toLowerCase().indexOf(q) >= 0;
  });
  grid.innerHTML = shown.length
    ? shown.map((ic) => `<button type="button" class="icon-cell${ic.key === cur ? ' on' : ''}"`
      + ` data-icon-key="${esc(ic.key)}" title="${esc(ic.name || ic.key)}">`
      + `<span class="icon-cell-svg">${iconSvg(ic.key)}</span>`
      + `<span class="icon-cell-name">${esc(ic.name || ic.key)}</span></button>`).join('')
    : '<div class="icon-empty">没有匹配的图标</div>';
}

function openIconPicker(idx) {
  srcDraft = srcCollect();
  iconPickIdx = idx;
  iconPickGroup = '全部';
  iconPickQuery = '';
  if ($('iconSearch')) $('iconSearch').value = '';
  renderIconGrid();
  $('iconModal').classList.remove('hidden');
}

function closeIconPicker() {
  $('iconModal').classList.add('hidden');
  iconPickIdx = -1;
}

function pickIcon(key) {
  const idx = iconPickIdx;
  if (idx < 0 || !srcDraft[idx]) { closeIconPicker(); return; }
  srcDraft[idx].icon = key;
  const row = document.querySelector(`#srcRows .src-row[data-idx="${idx}"]`);
  if (row) {
    const hid = row.querySelector('[data-f="icon"]');
    if (hid) hid.value = key;
    const prev = row.querySelector('.src-prev');
    if (prev) prev.innerHTML = iconSvg(key);
    const nameEl = row.querySelector('.src-icon-name');
    if (nameEl) nameEl.textContent = iconMeta(key).name || key;
  }
  closeIconPicker();
}

function openSourceModal() {
  if (!st.canEdit) { toast('当前只读，请通过飞牛 NAS 访问后修改来源配置'); return; }
  const list = (SOURCE_ITEMS && SOURCE_ITEMS.length)
    ? SOURCE_ITEMS
    : Object.keys(SRC_DEFAULT).map((v) => ({ value: v, label: SRC_DEFAULT[v], icon: 'link' }));
  srcDraft = list.map((it) => Object.assign({}, it));
  const err = $('srcErr');
  if (err) { err.classList.add('hidden'); err.textContent = ''; }
  renderSourceRows();
  $('srcModal').classList.remove('hidden');
}

function closeSourceModal() {
  closeIconPicker();
  $('srcModal').classList.add('hidden');
}

function srcCollect() {
  const rows = Array.from(document.querySelectorAll('#srcRows .src-row'));
  return rows.map((row) => ({
    value: (row.querySelector('[data-f="value"]').value || '').trim(),
    label: (row.querySelector('[data-f="label"]').value || '').trim(),
    icon: row.querySelector('[data-f="icon"]').value || 'link',
  }));
}

async function srcSave() {
  if (!st.canEdit) return;
  const errEl = $('srcErr');
  if (errEl) { errEl.classList.add('hidden'); errEl.textContent = ''; }
  const items = srcCollect();
  const btn = $('srcSave');
  btn.disabled = true;
  try {
    const r = await api('api/admin/sources', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ items: items }),
    });
    applySourceDict(r.items, r.icons);
    closeSourceModal();
    renderTokens();
    loadList();
    toast('来源配置已保存');
  } catch (e) {
    if (errEl) { errEl.textContent = e.message || '保存失败'; errEl.classList.remove('hidden'); }
  } finally {
    btn.disabled = false;
  }
}

async function saveGateway() {
  if (!st.canEdit) {
    const gw = accSt.gateway || {};
    const cur = gw.settings || {};
    if ($('agEnabled')) $('agEnabled').checked = !!cur.enabled;
    toast('当前只读，请通过飞牛 NAS 访问后修改外部登录入口');
    return;
  }
  const gw = accSt.gateway || {};
  const cur = gw.settings || {};
  const enabled = $('agEnabled').checked;
  if (!enabled && cur.enabled && !confirm('关闭外部登录入口会立即停止监听，并吊销全部外部账号的登录会话（需要重新登录）。确定关闭吗？')) {
    $('agEnabled').checked = true;
    return;
  }
  const port = Number($('agPort').value);
  const payload = {
    enabled: enabled,
    port: port,
    bind: $('agBind').value,
    https_only: $('agHttpsOnly').checked,
  };
  const btn = $('agSave');
  btn.disabled = true;
  setAccMsg('agMsg', enabled ? '正在保存并启动外部监听…' : '正在关闭外部入口…', '');
  try {
    const r = await api('api/admin/auth-gateway', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
    });
    let msg = enabled
      ? '外部登录入口已开启，监听 ' + r.server.bind + ':' + r.server.port
      : '外部登录入口已关闭，端口已停止监听，全部外部登录会话已失效';
    if (r.warning) msg += '\n' + r.warning;
    setAccMsg('agMsg', msg, 'ok');
    accSt.gateway = Object.assign({}, gw, { settings: r.settings, server: r.server });
    renderGateway();
    renderAccounts();
    toast(enabled ? '外部登录入口已开启' : '外部登录入口已关闭');
  } catch (e) {
    setAccMsg('agMsg', e.message || '保存失败', 'err');
    $('agEnabled').checked = !!cur.enabled;
    renderGateway();
  } finally {
    btn.disabled = false;
  }
}

function buildLinkOptions(currentAcc) {
  const sel = $('accFLink');
  const curLink = currentAcc ? (currentAcc.linked_uid || '') : '';
  let html = '<option value="">不关联（独立账号，数据存于独立命名空间）</option>';
  const seen = new Set();
  (accSt.nasUsers || []).forEach((u) => {
    if (!u.uid || seen.has(u.uid)) return;
    seen.add(u.uid);
    const occupied = !!u.linked_account_id && (!currentAcc || u.linked_account_id !== currentAcc.id);
    const owner = occupied ? (accSt.items.find((x) => x.id === u.linked_account_id) || null) : null;
    const label = (u.name || '未命名') + '（uid ' + u.uid + '）'
      + (occupied ? ' · 已被 ' + (owner ? owner.username : '其他账号') + ' 关联' : '');
    html += `<option value="${esc(u.uid)}"${occupied ? ' disabled' : ''}`
      + `${u.uid === curLink ? ' selected' : ''}>${esc(label)}</option>`;
  });
  if (curLink && !seen.has(curLink)) {
    html += `<option value="${esc(curLink)}" selected>当前关联：${esc(curLink)}</option>`;
  }
  html += '<option value="__custom__">手动输入其他 NAS uid…</option>';
  sel.innerHTML = html;
  $('accFCustomUid').value = '';
  $('accFCustomUid').classList.add('hidden');
}

function openAccModal(acc) {
  if (!st.canEdit) { toast('当前只读，请通过飞牛 NAS 访问后编辑账号'); return; }
  accSt.editingId = acc ? acc.id : 0;
  $('accModalTitle').textContent = acc ? ('编辑账号 · ' + acc.username) : '新增账号';
  $('accFUser').value = acc ? acc.username : '';
  $('accFUser').disabled = !!acc;
  $('accFName').value = acc ? (acc.display_name || '') : '';
  $('accFAdmin').checked = !!(acc && acc.is_admin);
  $('accFMust').checked = acc ? !!acc.must_change_password : true;
  $('accFPwWrap').classList.toggle('hidden', !!acc);
  $('accFPw').value = '';
  buildLinkOptions(acc || null);
  const err = $('accModalErr');
  err.classList.add('hidden');
  err.textContent = '';
  $('accModal').classList.remove('hidden');
  setTimeout(() => { try { (acc ? $('accFName') : $('accFUser')).focus(); } catch (e) { /* ignore */ } }, 30);
}

function closeAccModal() {
  $('accModal').classList.add('hidden');
  accSt.editingId = 0;
}

function showPwdModal(title, who, password, tip, copyLabel) {
  $('accPwdTitle').textContent = title;
  $('accPwdWho').textContent = who;
  $('accPwdVal').textContent = password;
  $('accPwdTip').textContent = tip;
  $('accPwdCopy').textContent = copyLabel || '复制密码';
  $('accPwdModal').classList.remove('hidden');
}

async function accSave() {
  if (!st.canEdit) return;
  const id = accSt.editingId;
  const errEl = $('accModalErr');
  errEl.classList.add('hidden');
  let link = $('accFLink').value;
  if (link === '__custom__') link = $('accFCustomUid').value.trim();
  const base = {
    display_name: $('accFName').value.trim(),
    is_admin: $('accFAdmin').checked,
    linked_uid: link,
    must_change_password: $('accFMust').checked,
  };
  let payload;
  if (!id) {
    payload = Object.assign({ username: $('accFUser').value.trim(), password: $('accFPw').value }, base);
  } else {
    payload = Object.assign({ id: id }, base);
  }
  const btn = $('accModalSave');
  btn.disabled = true;
  try {
    let res;
    try {
      res = await api(id ? 'api/admin/accounts/update' : 'api/admin/accounts/create', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
      });
    } catch (e) {
      if (e.status === 409 && e.data && e.data.code === 'needs_merge') {
        const msg = '该账号当前有独立数据：' + accCountsText(e.data.counts) + '。\n'
          + '关联后这些数据会合并到目标 NAS 账号名下，且该账号当前登录会话会被强制下线，确定合并并关联吗？';
        if (!confirm(msg)) return;
        payload.merge_data = true;
        res = await api('api/admin/accounts/update', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
        });
      } else {
        throw e;
      }
    }
    closeAccModal();
    if (!id && res && res.generated_password && res.initial_password) {
      showPwdModal('初始密码', '账号「' + payload.username + '」已创建，初始密码如下（只显示一次）：',
        res.initial_password, '请立即复制并交给用户，关闭后无法再查看。若该账号创建时未关联 NAS 账号，后续仍可在「编辑」中关联。');
    } else {
      toast(id ? '账号已更新' : '账号已创建');
    }
    await loadAccounts();
  } catch (e) {
    errEl.textContent = e.message || '保存失败';
    errEl.classList.remove('hidden');
  } finally {
    btn.disabled = false;
  }
}

async function openSessModal(acc) {
  $('accSessTitle').textContent = '会话与认证记录 · ' + acc.username;
  const body = $('accSessBody');
  body.innerHTML = '<div style="color:#8a9099;font-size:12.5px">加载中…</div>';
  $('accSessModal').classList.remove('hidden');
  try {
    const data = await api('api/admin/accounts/sessions?account_id=' + encodeURIComponent(acc.id));
    const sessions = data.sessions || [];
    const audit = data.audit || [];
    const labels = {
      login_ok: '登录成功', login_fail: '登录失败', lockout: '账号锁定', logout: '退出登录',
      password_change: '修改密码', password_reset: '重置密码', account_create: '新增账号',
      account_update: '更新账号', account_disable: '停用账号', account_delete: '删除账号',
      link_change: '关联变更', gateway_on: '开启外部入口', gateway_off: '关闭外部入口',
      session_revoke: '强制下线',
      token_create: '生成设备令牌', token_revoke: '吊销设备令牌',
      token_fail: '设备令牌无效', token_denied: '设备令牌越权', sources_update: '来源配置修改',
      nas_write_denied: '外部入口修改被拒',
    };
    let html = `<div class="note" style="margin-bottom:8px"><strong>活跃会话（${sessions.length}）</strong>`;
    if (sessions.length && st.canEdit) {
      html += ` <button type="button" class="btn" id="accSessRevoke" data-id="${acc.id}"
        style="padding:4px 10px;font-size:12px;margin-left:8px">全部强制下线</button>`;
    }
    html += '</div>';
    if (!sessions.length) {
      html += '<div style="color:#8a9099;font-size:12.5px;margin-bottom:12px">当前没有活跃会话。</div>';
    } else {
      html += sessions.map((s) => `<div class="acc-sess-item">
        <b>IP：</b>${esc(s.ip || '—')} <span class="acc-sub">（${esc(s.username || '')}）</span><br>
        <b>最近活跃：</b>${esc(fmtTime(s.last_seen_at))}
        <b style="margin-left:10px">登录时间：</b>${esc(fmtTime(s.created_at))}
        <b style="margin-left:10px">过期：</b>${esc(fmtTime(s.expires_at))}<br>
        <span class="acc-sub">UA：${esc(s.user_agent || '—')}</span>
      </div>`).join('');
    }
    html += `<div class="note" style="margin:14px 0 6px"><strong>最近认证记录（${audit.length}）</strong></div>`;
    if (!audit.length) {
      html += '<div style="color:#8a9099;font-size:12.5px">暂无认证记录。</div>';
    } else {
      html += audit.map((r) => `<div class="acc-audit-item">
        <span class="tm">${esc(fmtTime(r.ts))}</span>
        <span class="${r.ok ? 'ok' : 'bad'}">${esc(labels[r.action] || r.action)}${r.ok ? '' : '（失败）'}</span>
        <span>${esc(r.username || '')}</span>
        <span class="acc-sub">${esc(r.ip || '')}</span>
        <span class="acc-sub" style="flex-basis:100%">${esc(r.detail || '')}</span>
      </div>`).join('');
    }
    body.innerHTML = html;
    const rb = $('accSessRevoke');
    if (rb) {
      rb.onclick = async () => {
        if (!confirm('确定强制下线「' + acc.username + '」的全部会话？')) return;
        try {
          await api('api/admin/accounts/revoke', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: acc.id }),
          });
          toast('已强制下线');
          await openSessModal(acc);
          loadAccounts();
        } catch (e) { toast('操作失败：' + e.message); }
      };
    }
  } catch (e) {
    body.innerHTML = `<div class="acc-msg err">加载失败：${esc(e.message)}</div>`;
  }
}

async function accAct(act, id) {
  if (!st.canEdit && act !== 'sessions') {
    toast('当前只读，请通过飞牛 NAS 访问后修改账号');
    return;
  }
  const acc = (accSt.items || []).find((x) => x.id === id);
  if (!acc) return;
  try {
    if (act === 'edit') { openAccModal(acc); return; }
    if (act === 'sessions') { openSessModal(acc); return; }
    if (act === 'pwd') {
      if (!confirm('确定重置「' + acc.username + '」的密码？重置后该账号全部登录会话立即失效。')) return;
      const r = await api('api/admin/accounts/password', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id, must_change_password: true }),
      });
      showPwdModal('重置密码成功', '账号「' + acc.username + '」的新临时密码如下（只显示一次，登录后需修改）：',
        r.password, '该账号原有会话已全部失效，请立即复制并交给用户。');
      await loadAccounts();
      return;
    }
    if (act === 'toggle') {
      const next = !acc.enabled;
      if (!next && !confirm('确定停用「' + acc.username + '」？停用后该账号无法登录，现有会话立即失效。')) return;
      await api('api/admin/accounts/update', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id, enabled: next }),
      });
      toast(next ? '账号已启用' : '账号已停用');
      await loadAccounts();
      return;
    }
    if (act === 'revoke') {
      if (!confirm('确定强制「' + acc.username + '」的全部会话下线？')) return;
      await api('api/admin/accounts/revoke', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id }),
      });
      toast('已强制下线');
      await loadAccounts();
      return;
    }
    if (act === 'unlock') {
      await api('api/admin/accounts/unlock', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ id: id }),
      });
      toast('已解除登录锁定');
      await loadAccounts();
      return;
    }
    if (act === 'delete') {
      const linked = !!acc.linked_uid;
      let msg = '确定删除本地账号「' + acc.username + '」？删除后无法用该账号登录。';
      if (linked) msg += '\n该账号关联了 NAS 账号，删除只会移除本地账号，不会删除 NAS 账号名下的任何数据。';
      if (!confirm(msg)) return;
      let payload = { id: id, delete_data: false };
      try {
        await api('api/admin/accounts/delete', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        });
      } catch (e) {
        if (e.status === 409 && e.data && e.data.code === 'needs_delete_data') {
          const msg2 = '该账号名下有独立数据：' + accCountsText(e.data.counts) + '。\n'
            + '继续删除会同时永久删除这些会议、声纹、AI 调用记录与相关录音文件，确定删除吗？';
          if (!confirm(msg2)) return;
          payload.delete_data = true;
          await api('api/admin/accounts/delete', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          });
        } else {
          throw e;
        }
      }
      toast('账号已删除');
      await loadAccounts();
      return;
    }
  } catch (e) {
    toast('操作失败：' + e.message);
  }
}

$('agEnabled').onchange = () => { saveGateway(); };
$('agSave').onclick = () => { saveGateway(); };
$('agBind').onchange = () => {
  const warn = $('agWarn');
  if ($('agBind').value !== '127.0.0.1') {
    warn.textContent = '⚠ 监听地址不是 127.0.0.1：请务必让 Lucky 终止 HTTPS 并传递 X-Forwarded-Proto: https，'
      + '同时用 NAS 防火墙限制只有 Lucky 所在网段可访问该端口，切勿直接端口映射到公网。';
    warn.classList.remove('hidden');
  } else {
    warn.classList.add('hidden');
  }
};
$('agCopy').onclick = async () => {
  const txt = $('agExample').textContent;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(txt);
    } else {
      const ta = document.createElement('textarea');
      ta.value = txt; document.body.appendChild(ta); ta.select();
      document.execCommand('copy'); ta.remove();
    }
    toast('配置说明已复制');
  } catch (e) { toast('复制失败，请手动复制'); }
};
$('accAdd').onclick = () => openAccModal(null);
$('accModalClose').onclick = closeAccModal;
$('accModalCancel').onclick = closeAccModal;
$('accModalSave').onclick = accSave;
$('accModal').addEventListener('click', (e) => { if (e.target === $('accModal')) closeAccModal(); });
$('accPwdClose').onclick = () => $('accPwdModal').classList.add('hidden');
$('accPwdModal').addEventListener('click', (e) => { if (e.target === $('accPwdModal')) $('accPwdModal').classList.add('hidden'); });
$('accPwdCopy').onclick = async () => {
  const txt = $('accPwdVal').textContent || '';
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(txt);
    else {
      const range = document.createRange(); range.selectNodeContents($('accPwdVal'));
      const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
      document.execCommand('copy');
    }
    toast('已复制到剪贴板');
  } catch (e) { toast('复制失败，请手动选择复制'); }
};
$('accSessClose').onclick = () => $('accSessModal').classList.add('hidden');
$('accSessModal').addEventListener('click', (e) => { if (e.target === $('accSessModal')) $('accSessModal').classList.add('hidden'); });
$('accGenPw').onclick = () => {
  const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789!@#%+-_';
  let pw = '';
  const arr = new Uint32Array(16);
  if (window.crypto && window.crypto.getRandomValues) window.crypto.getRandomValues(arr);
  for (let i = 0; i < 16; i += 1) {
    const idx = window.crypto && window.crypto.getRandomValues
      ? arr[i] % chars.length : Math.floor(Math.random() * chars.length);
    pw += chars[idx];
  }
  $('accFPw').value = pw;
  $('accFPw').type = 'text';
  toast('已生成随机密码，请复制保存');
};
$('accFLink').onchange = () => {
  $('accFCustomUid').classList.toggle('hidden', $('accFLink').value !== '__custom__');
};
$('accBody').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  accAct(btn.dataset.act, Number(btn.dataset.id));
});
$('tokAdd').onclick = openTokModal;
$('tokModalClose').onclick = closeTokModal;
$('tokModalCancel').onclick = closeTokModal;
$('tokModalSave').onclick = tokSave;
$('tokModal').addEventListener('click', (e) => { if (e.target === $('tokModal')) closeTokModal(); });
$('tokFSource').onchange = syncTokNameFromSource;
$('tokFName').addEventListener('input', () => { $('tokFName').dataset.auto = '0'; });
$('srcCfgBtn').onclick = openSourceModal;
$('srcModalClose').onclick = closeSourceModal;
$('srcModalCancel').onclick = closeSourceModal;
$('srcSave').onclick = srcSave;
$('srcAddRow').onclick = () => {
  srcDraft = srcCollect();
  srcDraft.push({ value: '', label: '', icon: 'link' });
  renderSourceRows();
};
$('srcModal').addEventListener('click', (e) => { if (e.target === $('srcModal')) closeSourceModal(); });
$('srcRows').addEventListener('click', (e) => {
  const iconBtn = e.target.closest('[data-src-icon]');
  if (iconBtn) { openIconPicker(Number(iconBtn.dataset.srcIcon)); return; }
  const btn = e.target.closest('[data-src-del]');
  if (!btn) return;
  const idx = Number(btn.dataset.srcDel);
  srcDraft = srcCollect();
  if (srcDraft[idx] && isPresetSource(srcDraft[idx].value)) return;
  srcDraft.splice(idx, 1);
  renderSourceRows();
});
$('iconModalClose').onclick = closeIconPicker;
$('iconModalCancel').onclick = closeIconPicker;
$('iconModal').addEventListener('click', (e) => { if (e.target === $('iconModal')) closeIconPicker(); });
$('iconTabs').addEventListener('click', (e) => {
  const tab = e.target.closest('[data-icon-group]');
  if (!tab) return;
  iconPickGroup = tab.dataset.iconGroup || '全部';
  renderIconGrid();
});
$('iconGrid').addEventListener('click', (e) => {
  const cell = e.target.closest('[data-icon-key]');
  if (!cell) return;
  pickIcon(cell.dataset.iconKey);
});
$('iconSearch').addEventListener('input', () => {
  iconPickQuery = $('iconSearch').value || '';
  renderIconGrid();
});
$('tokBody').addEventListener('click', (e) => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  if (btn.dataset.act === 'tok-revoke') revokeToken(Number(btn.dataset.id));
});
$('tokCopyExample').onclick = async () => {
  const txt = $('tokExample').textContent;
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(txt);
    toast('说明已复制');
  } catch (e) { toast('复制失败，请手动复制'); }
};
const hdLogoutBtn = $('hdLogout');
if (hdLogoutBtn) hdLogoutBtn.onclick = fnLogout;

/* ---------- Tab ---------- */

const ALL_TABS = ['history', 'ai', 'config', 'speakers', 'tmeet', 'accounts', 'logs'];
const USER_TABS = ['history', 'ai', 'config', 'speakers', 'tmeet'];

function switchTab(tab) {
  const allowed = st.admin ? ALL_TABS : USER_TABS;
  if (allowed.indexOf(tab) < 0) tab = 'history';
  document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('on', b.dataset.tab === tab));
  ALL_TABS.forEach((k) => {
    $('tab-' + k).classList.toggle('hidden', k !== tab);
  });
  // 概览只在历史记录页显示，其他页留出干净的版面
  $('overviewCard').classList.toggle('hidden', tab !== 'history');
  // 每次访问「参数配置」都确认一次内置 CLI 登录状态（首次 loadCfg 已带最新状态，之后只轻量刷新登录态）
  if (tab === 'config') {
    if (!st.loaded.config) {
      st.loaded.config = true;
      loadCfg();
    } else {
      wbIntRefreshStatus(false);
      wbRewardsRefresh();
    }
  }
  // 声纹库每次进来都刷新：配置页刚切过「声纹来源」时，两块库的灰化状态要跟着变
  if (tab === 'speakers') { st.loaded.speakers = true; loadSpeakers(); }
  if (tab === 'tmeet' && !st.loaded.tmeet) {
    st.loaded.tmeet = true;
    loadTmeet();
    loadTmeetItems();
  }
  if (tab === 'accounts') loadAccounts();
  if (tab === 'logs') loadLogs();
  if (tab !== 'logs') stopLogTimer();
  if (tab === 'history') loadList();
  if (tab === 'ai') { loadAiTitles(); loadAiStats(); loadAiCalls(); }
  if (location.hash !== '#' + tab) history.replaceState(null, '', '#' + tab);
}

document.querySelectorAll('.tab').forEach((btn) => {
  btn.onclick = () => switchTab(btn.dataset.tab);
});

/* ---------- 筛选项 ---------- */

$('fSearch').onclick = () => { st.page = 1; loadList(); };
$('fReset').onclick = () => {
  ['fq', 'fProject', 'fFrom', 'fTo'].forEach((id) => { $(id).value = ''; });
  ['fLevel', 'fStatus', 'fSource'].forEach((id) => { $(id).value = ''; });
  st.page = 1;
  loadList();
};
$('fq').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') { st.page = 1; loadList(); }
});
$('fProject').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') { st.page = 1; loadList(); }
});
$('fLevel').onchange = () => { st.page = 1; loadList(); };
$('fStatus').onchange = () => { st.page = 1; loadList(); };
$('fSource').onchange = () => { st.page = 1; loadList(); };
$('fFrom').onchange = () => { st.page = 1; loadList(); };
$('fTo').onchange = () => { st.page = 1; loadList(); };
$('pageSize').onchange = () => {
  st.size = Number($('pageSize').value) || 20;
  st.page = 1;
  loadList();
};
$('prevPage').onclick = () => {
  if (st.page > 1) { st.page -= 1; loadList(); }
};
$('nextPage').onclick = () => {
  if (st.page < st.pages) { st.page += 1; loadList(); }
};

/* ---------- 启动 ---------- */

function applyUserRole() {
  // 普通用户只能使用 历史记录 / AI 调用 / 声纹库 / 腾讯会议 四个模块；
  // 数据范围由后端按 owner_uid 收敛（这里的隐藏只是界面简化）。
  const hide = (el) => { if (el) el.classList.add('hidden'); };
  // 参数配置对普通用户开放只读视图：能看到当前链路/模型/单价，但不能切换模型或保存
  const cfgNote = $('cfgReadonlyNote');
  if (cfgNote) {
    cfgNote.textContent = CFG_RO_NOTE_USER;
    cfgNote.classList.remove('hidden');
  }
  hide($('cfgHeroNote'));        // 只读时不再提示「保存后生效 / 写入路径」
  hide(document.querySelector('.tab[data-tab="accounts"]'));  // 账号管理仅管理员可用
  hide(document.querySelector('.tab[data-tab="logs"]'));
  hide($('aiFOwner'));          // 调用明细：普通用户只看到自己发起的调用，无需按用户筛选
  hide($('aiOwnerTh'));         // 调用明细的「用户」列也只给管理员看
  hide($('spkProbe'));          // 声纹服务检测是全局诊断，仍由管理员操作
  hide($('spkMigrate'));        // 旧声纹迁移是全局维护操作
  // 腾讯会议：普通用户连接的是自己的账号，授权 / 同步 / 断开 / 回溯都可用；
  // 仅「同步计划」（每日自动同步时间与范围）是全局配置，仍由管理员设置
  hide($('tmPlan'));
  $('tmReadonlyNote').classList.remove('hidden');
  const titleEl = document.querySelector('header .atitle');
  if (titleEl) titleEl.textContent = '会议助手 · 工作台';
  document.title = '工作台 · AI 会议助手';
}

/* 管理员经外部入口（Lucky 反代 / 独立登录端口）访问：参数配置与账号管理只读，
   只能查看、不能修改；修改必须通过飞牛 NAS 的网关入口进入本应用。 */
function applyNasViewOnly() {
  if (!st.admin || st.canEdit) return;
  const hide = (el) => { if (el) el.classList.add('hidden'); };
  const cfgNote = $('cfgReadonlyNote');
  if (cfgNote) {
    cfgNote.textContent = CFG_RO_NOTE_NAS;
    cfgNote.classList.remove('hidden');
  }
  hide($('cfgHeroNote'));
  ['agEnabled', 'agPort', 'agBind', 'agHttpsOnly'].forEach((id) => {
    const el = $(id);
    if (el) el.disabled = true;
  });
  ['agSave', 'accAdd', 'tokAdd', 'srcCfgBtn'].forEach((id) => { hide($(id)); });
  const accNote = $('accReadonlyNote');
  if (accNote) accNote.classList.remove('hidden');
}

(async () => {
  try {
    const me = await api('api/me');
    if (me && (me.auth === 'external' || me.auth === 'session')) EXT_MODE = true;
    if (EXT_MODE && me.authenticated === false) {
      location.replace(BASE + 'login.html');
      return;
    }
    if (me && me.auth === 'session') {
      if (me.must_change_password) { location.replace(BASE + 'login.html?change=1'); return; }
      try {
        const sess = await api('api/auth/session');
        if (sess && sess.csrf_token) CSRF_TOKEN = sess.csrf_token;
      } catch (e) { /* 忽略 */ }
      const lo = $('hdLogout');
      if (lo) lo.classList.remove('hidden');
    }
    st.admin = !!me.admin;
    // 只有通过飞牛 NAS 入口（gateway / 本机调试）访问时管理员才能修改配置与账号；
    // 外部入口即便管理员账号也只能查看（后端同样以 nas_only 拦截写接口）。
    st.canEdit = st.admin && !EXT_MODE;
    $('hdUser').textContent = (me.admin ? '管理员 · ' : '') + (me.name || '');
  } catch (e) { /* 继续：未登录时各接口会分别拦截 */ }
  if (!st.admin) applyUserRole();
  applyNasViewOnly();
  // 顶栏版本号：先由健康检查填上，打开参数配置后 loadCfg 会再刷一次
  api('api/health').then((h) => {
    if (h && h.version) $('hdVersion').textContent = 'v' + h.version;
  }).catch(() => {});
  loadOverview();
  loadSourceDict();
  loadList();
  const hash = (location.hash || '').replace('#', '');
  const early = st.admin ? ['history', 'config', 'speakers', 'ai', 'tmeet', 'accounts', 'logs']
    : ['history', 'config', 'ai', 'speakers', 'tmeet'];
  if (early.includes(hash)) switchTab(hash);
})();

$('spkMigrate').onclick = async () => {
  const btn = $('spkMigrate');
  const out = $('spkProbeOut');
  if (!confirm('把旧版本按项目注册的声纹，重新注册到各自登录账号名下？\n会用原会议录音重新注册，已迁移过的会跳过。')) return;
  btn.disabled = true;
  out.style.display = 'block';
  out.textContent = '重建中，请稍候（每个声纹要切音频 + 调一次腾讯云注册接口）…';
  try {
    const r = await api('api/admin/vp-migrate', { method: 'POST' });
    if (r.skipped) {
      out.innerHTML = `<div>${esc(r.error || '当前声纹来源是本地库，旧腾讯声纹无需迁移')}</div>`;
      return;
    }
    out.innerHTML = [
      `共 ${r.total} 条旧记录：迁移 ${r.migrated}，已存在跳过 ${r.reused}，失败 ${r.failed}，清理旧声纹 ${r.removed_old}`,
      r.error ? '错误：' + r.error : '',
    ].filter(Boolean).map((t) => `<div>${esc(t)}</div>`).join('');
    loadSpeakers();
    loadOverview();
  } catch (e) {
    out.textContent = '重建失败：' + e.message;
  } finally {
    btn.disabled = false;
  }
};
