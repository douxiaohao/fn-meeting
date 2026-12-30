/* AI 会议助手 前端逻辑
 * 录音按 15 秒切段只是为了持续落盘（多份小文件，断了不丢），
 * 录音中不再单独识别；结束后合并分片，用整段音频做一次识别再生成纪要。
 * 过程上屏交给「实时转写」：连得上边录边看，连不上就录完再出字。 */

const $ = (id) => document.getElementById(id);
/* 桌面版（web.html）在 body 上标了 data-layout="web"，仅用于少量展示层差异，手机端 H5 不受影响 */
const IS_WEB = document.body && document.body.dataset.layout === 'web';
const SEG_MS = 15000;
const RT_FRAME = 3200;   // 200ms @ 16kHz 16bit 单声道 = 6400 字节 / 3200 采样点
const RT_RATE = 16000;
const LOCAL_FRAME = 16000;   // 本地识别每片 1 秒，一次 HTTP 推上去
const LOCAL_BACKLOG = 4;     // 允许积压的片数，超了就丢最旧的

// 统一网关下页面可能挂在 /app/fn-meeting 或 /app/fn-meeting/，
// 统一补成以 / 结尾，保证相对接口与媒体地址解析正确。
const PREFIX = '/app/fn-meeting/';
const BASE = location.pathname.indexOf('/app/fn-meeting') === 0
  ? PREFIX
  : (location.pathname.replace(/[^/]*$/, '') || '/');

const st = {
  me: null,
  recording: false,
  sessionId: null,
  seq: 0,
  queue: [],
  uploading: false,
  seconds: 0,
  stream: null,
  mr: null,
  segTimer: null,
  tick: null,
  poll: null,
  currentId: null,
  current: null,
  segPlay: null,
  mime: 'audio/mp4',
  ext: 'm4a',
  caps: { realtime: false, voiceprint: false },
};

/* 纪要 AI 编辑（方案 A 行内指令条）：只改编辑框里的纪要文本，diff 预览后人工应用，保存才落盘 */
const aiEdit = { busy: false, pending: null, undo: [], lastIns: '' };

/* 实时转写：腾讯云走 WebSocket 直连；本地模型走「分片 POST 回本应用」 */
const rt = {
  on: false,
  mode: 'tencent',
  sid: '',
  ws: null,
  ctx: null,
  src: null,
  proc: null,
  mute: null,
  pending: [],
  pendingLen: 0,
  segs: new Map(),
  segSeq: 0,
  partial: '',
  lastSend: 0,
  dropped: 0,
  queue: [],        // 待推送的本地 PCM 分片（ArrayBuffer）
  busy: false,      // 是否有一片正在 POST
};

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

/* ---------- 基础 ---------- */

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

/* ---------- 纪要渲染 ---------- */
/* mdRender / mdInline 由 report-md.js 提供，首页与后台共用一份实现。 */

/* 编辑留痕的时间：12-07 11:32 */
function fmtWhen(ts) {
  if (!ts) return '';
  const d = new Date(Number(ts) * 1000);
  if (isNaN(d.getTime())) return '';
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function mmss(sec) {
  if (sec == null) return '';
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

/* 数据来源标识：库里 source 为空的老记录一律当「本系统」；来源字典与图标可由后台「来源配置」维护 */
const SRC_DEFAULT = { record: '本系统', tmeet: '腾讯会议', audio: '语音导入', text: '文本导入', 'Apple Watch': 'Apple Watch', iPhone: 'iPhone' };
let SRC = Object.assign({}, SRC_DEFAULT);

function srcOf(m) {
  return (m && (m.source || 'record')) || 'record';
}

function srcLabel(m) {
  const s = srcOf(m);
  return (m && m.source_label) || SRC[s] || s;
}

/* 来源小图标：腾讯会议用官方标志（48px PNG 内联，离线可用），其余用同色系线性图标；
   key 与后端 sources.py 的 ICONS 一一对应 */
const TM_LOGO = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAYAAABXAvmHAAAAAXNSR0IArs4c6QAAAERlWElmTU0AKgAAAAgAAYdpAAQAAAABAAAAGgAAAAAAA6ABAAMAAAABAAEAAKACAAQAAAABAAAAMKADAAQAAAABAAAAMAAAAADbN2wMAAAHw0lEQVRoBcVZTahVVRRe52n+vdT8AcVqZpOKCrJRBGF/Rg0yDIzMxDSIoECiUVODhjVoUpn90WtQDbJBRA4aPRpEk9KMgn4GGoqGmpX2Tt+3zl77rLPOPu9eMW3DvXuvtb/1rW/tn3Pvu6+a2DVTSyUiVY0Xeja1XR990S7FETORKD3fuLE+xvjJNwcEZmM4t8666YXB5oaDNicSfBAzAwi4XD6FjsXvuRmFBa7m9MnmKiPAxFdk5k4wa0edoka/mVJL7uyGX5OMR+0lUPxlKTaomEudukqWVAEwPAF90TYf+05sH9vn72MG+Sl+HpIzf6FpAfTroqOvbEBVUbSRRMEF4ujSEOrwsaP4iZ9HUZGttXMB6gK5rpYajt0N41S2ORgl7nzuBFd+ARJPzKIeKfMdiEKo5X+7ExPIvhAC8NQZ1ZodCCvcP7MgDJiezUy2WH4nzO98ff4USwzFLwLViJUnLVv3CDU+fbercEnvBFd8Evs+xsqb1LaAuMJEYDEu2Z3gykN83kVTOKJvCyAwHgFnc3cv2p3go2lREs9ETTIqGtm6l9jgFE6S1PpnFpMB07MZ6xbAuLT3sTwuXjzm8rcDi+8Ed43uDnTnOtZFuRMQX/FpYwVZD1fehBFFNAW4wKy65APrf3YnongmdrtupuqfpYgJDbJA9v5FFjbzNZba3GZWs3h+JbvvrGTZAocz/EC/ZrHIu5tEllqM4825GDtG6x4hqzQGh92wO7EYAt7bUssqFDHvbCUvTNdy/K+UNcSoFz6K37+tkmtWVLJ2eS33fFjL738HpU4HpahpvgBtnrgDK9VZjYBZPJ/iRW5aUwn+opAV+Nh/7hbsBPw5zpKlWBW/vRHPqXWrK/n0wUqW8vtO4Pd2s9tG1u2bI0SfJ4g255xvCcU/SvHJjfmz50SWYyd23VzJFb6IFKviH2/FN5GFIlyerMnAhb69A76AINgT6cpvhfgrWzbuwLl/mtdyfPV95kYU4VZVxe/oizeGvBOFwhUD/qFdaAsgslSE81P81LaueMbM4FvmWRRgr2XYiaduaI7GmiU48zshfuXAISY/mhax0R0nOof0cC61tgCCrcVA2EXxCc/VsR2wfhl24lkcp/1PjBZvaXtFBB2lXRjrDvBpM7UdK3+Vper2cQd4H+bjT8An8XgdtfJdpsKdYBHWMI5FjHwK6crPIp7cegcgmsJ5jBbg/G++TWTZ5Zb5/Pp1q/B0suPE0LATaifK9ghFIGxd+R1Y+asTeqBjARTO47MQK//I7Xgi4Xl/Ia1ThC8ApDStiLYA9aYJjCexilNjiFcu4FU8Yh5bj8+ECxRPTjYt4gF82vMXiaDPjtKEDRRAUAI+f19aeQsk40DjHViIJ9T2uyAeT53/srGIF28Fo2lzPbXnO5ALYXZM3Hu9k2FBzuWHc/GlfOfdIivPQ/yMJvQsw+ONa9Mj2HRYjxA9QrT15w6bQH8mfj8hP+dDO/SbyLYPRA4cLUwGrJnTv9Zy7Su1HBwz5vRZRDptxkNfvgNcEJWQgO9/mWGDA4p/aK/IT8dF7n9N5IsflWEQz4npX2rZ8HYt3x8TuQP9OEW8+U0Sl7T5YnIBmpW/2yTQS5+JfPRVQUvSeOiIyKY9IkdPAwPfaXwL1SJ+SIBCqIp/q5aT/MYK2OGTIutHFDF1sJbd0w3eC7dxvgPqsKQg58V8+p1yEYcOQ/zrIseSeMay8FMsAv7STqj4va14E3AERQztxNSBWrZ+UquWqM/imx2gcAiwF4e8E6UivuPKB/EMZ2NMU0TdKWL6ZxybN/riTdThU/0ipr6F+H1BvNNosZU8jI8h+57F3l5UhP2hOYH+5S0i1+Eb6KZXsfJ/OJwCWrtK9uT8Wvbh6/M8PKE27IF4PhSM23ruv43Rr8bnx+dbKvkad2vrxxCP6UZAF+d9lWxOBZCIzRGaTVET+MfCEjwmT5wJmCCC8frDFPrJBbUWXxTPPIXYlZOif9Vl8SWci5v9T0oGpzaD8QmeeefTMbfVms3BR/fpP+HgD1a6LQ7ocBaqPfxHsbuE65+tJRx9jgob3HWoHUDCf+uwWeAIYsIUknksME04k7R5UZJf43OsIpq3gq+7Aw5rQ/2fFA2f1I85VyBWEYpzk27IsNwKfHyqEZ5bKRa+9nchIj0RA3DW6NJPac6zlYh8nGHQd0UgkI7YZuHT3MSXMPQDMLwDvChsPmeJKPqiTQ67A55L/QV++j2uyEcQWq8AgtmC+PxrnCcmLpJHGxDGMpH+MMyYxtBRR2iaaibSO2K7uwh/yNG/xBQfhcKmi7G5BSL1xziHaeIToIQjQfQ7uOZ2fKajvQMEFwDms6kikTqHBTBZE4994IUaEEqctjH4DNregVJQk1WxOafz5WR50mjRB5xC1Mc3thQUcDFOocAoGm8Wbf52BxynTVoOtfGmHzCeJCbPQAySPnWlrLb4lU7CaY6hOPpdDhvqM4FzyNG/AyGIpjZE24WiNpJ1RNJWZ8GfislxBEbxjE84DrWRz/lyvPO1RyjFaOcAkUhJhoTyC4w9wQb4crw9nogb4os6ANUnovOnAlKpJaI05fVwVVRIx5mEOPKisMTXxJtRSFJwKV/it/ypAJgjArJW4HofqIxlS+Q6noXPw5q8HU9fS+AnWl14+xdK15GJKkAVjAAAAABJRU5ErkJggg==';
const SVG_ATTR = 'class="src-ico" viewBox="0 0 16 16" width="12" height="12" fill="none" '
  + 'stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"';
const SVG24_ATTR = 'class="src-ico" viewBox="0 0 24 24" width="12" height="12" fill="none" '
  + 'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"';

const ICON_SVGS = {
  mic: `<svg ${SVG_ATTR}><rect x="6.2" y="2.6" width="3.6" height="5.8" rx="1.8"/>`
    + '<path d="M4.4 7.6a3.6 3.6 0 0 0 7.2 0M8 11.2v2"/></svg>',
  tmeet: `<img class="src-ico" src="${TM_LOGO}" width="12" height="12" alt="">`,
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

function iconSvg(key) {
  return ICON_SVGS[key] || ICON_SVGS.link;
}

function populateSourceFilter() {
  const sel = $('filterSource');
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

function applySourceDict(items) {
  if (!Array.isArray(items) || !items.length) { populateSourceFilter(); return; }
  SOURCE_ITEMS = items;
  const labels = {};
  const icons = {};
  items.forEach((it) => {
    if (!it || !it.value) return;
    labels[it.value] = it.label || it.value;
    icons[it.value] = iconSvg(it.icon);
  });
  SRC = labels;
  SRC_ICON = icons;
  // 兼容旧版本库里可能残留的 watch / iphone 小写来源值
  if (SRC['Apple Watch']) { SRC.watch = SRC['Apple Watch']; SRC_ICON.watch = SRC_ICON['Apple Watch']; }
  if (SRC.iPhone) { SRC.iphone = SRC.iPhone; SRC_ICON.iphone = SRC_ICON.iPhone; }
  populateSourceFilter();
  if (historyItems.length) renderList();
}

async function loadSourceDict() {
  try {
    const d = await api('api/sources');
    applySourceDict(d && d.items);
  } catch (e) {
    populateSourceFilter();
  }
}

function srcBadge(m) {
  const s = srcOf(m);
  const tip = m.source_ref ? ` title="来源：${esc(m.source_ref)}"` : '';
  return `<span class="badge src ${esc(s)}"${tip}>${SRC_ICON[s] || ICON_SVGS.link}${esc(srcLabel(m))}</span>`;
}

let CSRF_TOKEN = '';
let EXT_MODE = false;

async function api(path, opts) {
  const o = Object.assign({ credentials: 'same-origin' }, opts || {});
  const method = (o.method || 'GET').toUpperCase();
  if (method !== 'GET' && method !== 'HEAD') {
    // 外部模式下写操作都要带 CSRF 令牌；页面刚打开还没取到令牌时先补取一次，避免首次录音/删除误报 CSRF
    if (EXT_MODE && !CSRF_TOKEN && path !== 'api/auth/login') {
      try {
        const r0 = await fetch(BASE + 'api/auth/session', { credentials: 'same-origin' });
        const s0 = await r0.json();
        if (s0 && s0.csrf_token) CSRF_TOKEN = s0.csrf_token;
      } catch (e) { /* 取不到仍按原样发送，由服务端判定 */ }
    }
    o.headers = Object.assign({}, o.headers || {});
    if (CSRF_TOKEN && !o.headers['X-CSRF-Token']) o.headers['X-CSRF-Token'] = CSRF_TOKEN;
  }
  const r = await fetch(BASE + path, o);
  let data = null;
  try { data = await r.json(); } catch (e) { data = null; }
  if (!r.ok) {
    if (EXT_MODE && r.status === 401 && path !== 'api/auth/login') {
      location.replace(BASE + 'login.html');
    }
    if (r.status === 403 && data && data.code === 'must_change_password') {
      location.replace(BASE + 'login.html?change=1');
    }
    throw new Error((data && data.detail) || `请求失败 ${r.status}`);
  }
  return data;
}

async function fnLogout() {
  try { await api('api/auth/logout', { method: 'POST' }); } catch (e) { /* ignore */ }
  location.replace(BASE + 'login.html');
}
const logoutBtn = document.getElementById('logoutBtn');
if (logoutBtn) logoutBtn.addEventListener('click', fnLogout);


/* 内置 WorkBuddy 未登录提示（首页顶部）：参数配置选了内置 WorkBuddy 但还没登录时显示 */
async function wbNoticeRefresh() {
  const el = $('wbLoginWarn');
  if (!el) return;
  let r = null;
  try { r = await api('api/wb/notice'); } catch (e) { el.classList.add('hidden'); return; }
  if (!r || !r.show) { el.classList.add('hidden'); return; }
  const admin = !!(st.me && st.me.admin);
  const needAction = ['not_logged_in', 'expired'].indexOf(r.reason) >= 0;
  let msg = r.message || '当前使用内置 WorkBuddy，但内置 CLI 尚未登录。';
  if (needAction) {
    msg += admin ? '请前往「参数配置 → WorkBuddy」点「扫码登录」。'
      : '请联系管理员在「参数配置 → WorkBuddy」扫码登录。';
  } else {
    msg += admin ? '请前往「参数配置 → WorkBuddy」查看。' : '请联系管理员处理。';
  }
  const txt = $('wbLoginWarnText');
  if (txt) txt.textContent = msg;
  const link = $('wbLoginWarnLink');
  if (link) {
    link.textContent = admin ? (needAction ? '去扫码登录' : '去参数配置') : '';
    link.classList.toggle('hidden', !admin);
  }
  el.classList.remove('hidden');
}

/* ---------- 录音 ---------- */

if (!window.isSecureContext) {
  $('httpsWarn').classList.remove('hidden');
  $('recBtn').disabled = true;
}

$('recBtn').addEventListener('click', async () => {
  if (!st.recording) {
    try {
      // 必须在点击同步栈里调 getUserMedia
      st.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      await startRecording();
    } catch (err) {
      $('status').textContent = '麦克风不可用：' + friendlyError(err);
    }
  } else {
    await stopRecording();
  }
});

/* ---------- 录音电平指示 ---------- */
/* 单独一路 AnalyserNode，只做可视化：不参与录音，也不依赖实时转写开没开。
   麦克风流可以被多个 AudioContext 共用；这里任何一步失败就静默降级，不影响录音本身。 */

const METER_SEGS = 20;
/* 低于这个就当底噪，直接算作没声音（手机麦克风静音时读数在 -54 左右） */
const METER_SILENT_DB = -50;
let meter = null;

function meterBuild() {
  const box = $('meterSegs');
  if (!box || box.childElementCount) return box;
  for (let i = 0; i < METER_SEGS; i += 1) {
    const el = document.createElement('i');
    if (i >= 16) el.className = 'm-hot';
    else if (i >= 12) el.className = 'm-warn';
    box.appendChild(el);
  }
  return box;
}

function meterStop() {
  const m = meter;
  meter = null;
  if (m) {
    if (m.raf) cancelAnimationFrame(m.raf);
    try { m.src.disconnect(); } catch (e) { /* ignore */ }
    if (m.an) { try { m.an.disconnect(); } catch (e) { /* ignore */ } }
    try { m.ctx.close(); } catch (e) { /* ignore */ }
  }
  const box = $('meterBox');
  if (box) box.classList.add('hidden');
  const seg = $('meterSegs');
  if (seg) Array.from(seg.children).forEach((el) => el.classList.remove('on'));
}

function meterStart() {
  meterStop();
  const box = $('meterBox');
  const tip = $('meterTip');
  const segs = meterBuild();
  if (!box || !segs || !st.stream) return;
  box.classList.remove('hidden');
  if (tip) { tip.textContent = '正在收音…'; tip.classList.remove('is-warn'); }

  let ctx = null;
  let src = null;
  let an = null;
  try {
    const AC = window.AudioContext || window.webkitAudioContext;
    if (!AC) { box.classList.add('hidden'); return; }
    ctx = new AC();
    if (ctx.state === 'suspended') { try { ctx.resume(); } catch (e) { /* ignore */ } }
    src = ctx.createMediaStreamSource(st.stream);
    an = ctx.createAnalyser();
    an.fftSize = 1024;
    an.smoothingTimeConstant = 0.55;
    src.connect(an);
  } catch (e) {
    if (ctx) { try { ctx.close(); } catch (err) { /* ignore */ } }
    box.classList.add('hidden');
    return;
  }

  const nodes = Array.from(segs.children);
  const buf = new Uint8Array(an.fftSize);
  let disp = 0;
  let last = performance.now();
  let silentSince = -1;

  const tick = () => {
    if (!meter) return;
    const now = performance.now();
    const dt = Math.min(0.12, Math.max(0.001, (now - last) / 1000));
    last = now;

    an.getByteTimeDomainData(buf);
    let sum = 0;
    for (let i = 0; i < buf.length; i += 1) {
      const v = (buf[i] - 128) / 128;
      sum += v * v;
    }
    const rms = Math.sqrt(sum / buf.length);
    const db = 20 * Math.log10(rms || 1e-7);
    /* METER_SILENT_DB 以下视为底噪，直接 0；再往上 40dB 映射到 0～1 */
    const lv = db <= METER_SILENT_DB ? 0 : Math.min(1, (db - METER_SILENT_DB) / 40);

    if (lv <= 0) {
      if (silentSince < 0) silentSince = now;
    } else {
      if (silentSince >= 0 && tip && tip.classList.contains('is-warn')) {
        tip.textContent = '正在收音';
        tip.classList.remove('is-warn');
      }
      silentSince = -1;
    }
    const silentFor = silentSince > 0 ? now - silentSince : 0;

    /* 没声音就不留残影：静音 0.6 秒后直接清零。
       只做缓慢衰减的话，底噪会把最前面几格一直点着，看着像没停下来。 */
    if (silentFor > 600) disp = 0;
    else disp = lv > disp ? lv : Math.max(0, disp - dt * 1.4);

    const filled = Math.round(disp * METER_SEGS);
    for (let i = 0; i < nodes.length; i += 1) {
      nodes[i].classList.toggle('on', i < filled);
    }

    if (tip && silentFor > 1500) {
      tip.textContent = '没有收到声音 · 检查麦克风是否被静音';
      tip.classList.add('is-warn');
    }

    meter.raf = requestAnimationFrame(tick);
  };

  meter = { ctx, src, an, raf: 0 };
  meter.raf = requestAnimationFrame(tick);
}

function pickMime() {
  const list = ['audio/mp4', 'audio/webm;codecs=opus', 'audio/webm'];
  for (const c of list) {
    if (window.MediaRecorder && MediaRecorder.isTypeSupported(c)) return c;
  }
  return '';
}

/* ---------- 导入：语音文件（走和录音一样的识别 + 纪要流程） ---------- */

$('importAudioBtn').addEventListener('click', () => {
  if (st.recording) {
    $('status').textContent = '正在录音，先结束录音再导入文件';
    return;
  }
  $('audioInput').click();
});

$('audioInput').addEventListener('change', async () => {
  const input = $('audioInput');
  const f = input.files && input.files[0];
  if (!f) return;
  const name = f.name || '录音';
  input.value = '';                       // 允许再次选择同一个文件

  const title = $('title').value.trim() || name.replace(/\.[^.]+$/, '') || '导入的录音';
  const fd = new FormData();
  fd.append('file', f, name);
  fd.append('title', title);
  fd.append('project', $('project').value.trim());
  fd.append('level', $('level').value);
  fd.append('source', 'audio');

  const btn = $('importAudioBtn');
  const lbl = $('importAudioLabel') || btn;
  const old = lbl.textContent;
  const mb = Math.round((f.size / 1024 / 1024) * 10) / 10;
  btn.disabled = true;
  lbl.textContent = '上传中…';
  $('status').textContent = `正在上传 ${name}（${mb} MB）…`;

  try {
    const d = await api('api/import/audio', { method: 'POST', body: fd });
    $('status').textContent = '已上传，正在识别并生成纪要（可关闭页面）';
    $('title').value = '';
    addProjectOption($('project').value.trim());
    await loadList();
    openDetail(d.id);
  } catch (e) {
    $('status').textContent = '导入失败：' + e.message;
  } finally {
    btn.disabled = false;
    lbl.textContent = old;
  }
});

/* ---------- 导入：文本（AI 直接整理成纪要，不走识别） ---------- */

$('importTextBtn').addEventListener('click', () => {
  const card = $('textCard');
  card.classList.remove('hidden');
  card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  if (!$('txTitle').value.trim()) $('txTitle').value = $('title').value.trim();
  if (!$('txProject').value.trim()) $('txProject').value = $('project').value.trim();
  if (!$('txLevel').value) $('txLevel').value = $('level').value;
  setTimeout(() => $('txBody').focus(), 300);
});

$('closeText').addEventListener('click', () => $('textCard').classList.add('hidden'));

$('txSubmit').addEventListener('click', async () => {
  const text = $('txBody').value.trim();
  if (text.length < 20) {
    $('txStatus').textContent = '原文太短，至少 20 个字才能整理成纪要';
    return;
  }
  const btn = $('txSubmit');
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = '提交中…';
  $('txStatus').textContent = '正在提交…';
  try {
    const d = await api('api/import/text', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        title: $('txTitle').value.trim(),
        project: $('txProject').value.trim(),
        level: $('txLevel').value,
        origin: $('txOrigin').value.trim(),
        text,
        source: 'text',
      }),
    });
    $('txStatus').textContent = '已提交，AI 正在整理纪要…';
    addProjectOption($('txProject').value.trim());
    $('txTitle').value = '';
    $('txOrigin').value = '';
    $('txBody').value = '';
    $('textCard').classList.add('hidden');
    await loadList();
    openDetail(d.id);
  } catch (e) {
    $('txStatus').textContent = '提交失败：' + e.message;
  } finally {
    btn.disabled = false;
    btn.textContent = old;
  }
});

async function startRecording() {
  st.queue = [];
  st.seq = 0;
  st.seconds = 0;
  st.startedAt = Date.now();
  st.mime = pickMime() || 'audio/mp4';
  st.ext = st.mime.indexOf('mp4') >= 0 ? 'm4a' : 'webm';

  const payload = {
    title: $('title').value.trim() || '未命名会议',
    project: $('project').value.trim(),
    level: $('level').value,
  };
  const created = await api('api/meetings/init', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  st.sessionId = created.id;
  st.silentTip = false;

  st.recording = true;
  $('recLabel').textContent = '结束并生成纪要';
  $('recBtn').classList.add('recording');
  $('liveBox').classList.remove('hidden');
  $('liveBox').innerHTML = '<span class="live-dot"></span><span class="ph">正在连接实时转写…</span>';
  if ($('rtCount')) $('rtCount').textContent = '已识别 0 字';

  beginSegment();

  // 实时转写是增强项：连不上就录完再识别，录音本身不受影响
  rtReset();
  rtStart().then((ok) => {
    if (!st.recording) return;
    if (ok) {
      renderRt();
    } else {
      const why = (st.caps && st.caps.rt_why)
        ? `${st.caps.rt_why}，本次不做实时上屏，结束录音后统一识别`
        : '实时转写未启用，本次不做实时上屏，结束录音后统一识别';
      $('liveBox').innerHTML = `<span class="live-dot"></span><span class="ph">${why}</span>`;
    }
  });

  st.tick = setInterval(() => {
    // 用墙钟差值而不是自增计数：浏览器会节流后台标签页的定时器，自增会少计一半
    st.seconds = Math.max(0, Math.floor((Date.now() - (st.startedAt || Date.now())) / 1000));
    $('status').innerHTML = `<span class="timer">${mmss(st.seconds)}</span> · 正在录音，再点一次结束`;
  }, 500);

  meterStart();
}

/* ---------- 实时转写（腾讯云 WebSocket，浏览器直连） ---------- */

function rtReset() {
  rt.on = false;
  rt.mode = 'tencent';
  rt.sid = '';
  rt.pending = [];
  rt.pendingLen = 0;
  rt.segs = new Map();
  rt.segSeq = 0;
  rt.partial = '';
  rt.lastSend = 0;
  rt.dropped = 0;
  rt.queue = [];
  rt.busy = false;
}

function downsamplePcm(input, inRate, outRate) {
  if (inRate <= outRate) return input;
  const ratio = inRate / outRate;
  const outLen = Math.floor(input.length / ratio);
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(input.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    let n = 0;
    for (let j = start; j < end; j++) { sum += input[j]; n++; }
    out[i] = n ? sum / n : 0;
  }
  return out;
}

function floatToPcm16(f32) {
  const out = new Int16Array(f32.length);
  for (let i = 0; i < f32.length; i++) {
    let s = f32[i];
    s = s < -1 ? -1 : (s > 1 ? 1 : s);
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
  }
  return out;
}

function flushRt(ws) {
  while (rt.pendingLen >= RT_FRAME) {
    const now = performance.now();
    // 腾讯云限制 1 秒内最多送 3 秒音频，发太快会被断开；不够 150ms 就等下一轮
    if (rt.lastSend && now - rt.lastSend < 150) return;
    const frame = new Int16Array(RT_FRAME);
    let off = 0;
    while (off < RT_FRAME) {
      const c = rt.pending[0];
      if (off + c.length <= RT_FRAME) {
        frame.set(c, off);
        off += c.length;
        rt.pending.shift();
      } else {
        frame.set(c.subarray(0, RT_FRAME - off), off);
        rt.pending[0] = c.subarray(RT_FRAME - off);
        off = RT_FRAME;
      }
    }
    rt.pendingLen -= RT_FRAME;
    if (!ws || ws.readyState !== 1) return;
    try { ws.send(frame.buffer); } catch (e) { return; }
    rt.lastSend = now;
  }
}

/* ---------- 本地识别：1 秒一片 POST 回本应用 ---------- */

function flushLocal() {
  while (rt.pendingLen >= LOCAL_FRAME) {
    if (rt.queue.length >= LOCAL_BACKLOG) {   // 追不上就丢最旧的，保证「现在」能上屏
      rt.queue.shift();
      rt.dropped++;
    }
    const frame = new Int16Array(LOCAL_FRAME);
    let off = 0;
    while (off < LOCAL_FRAME) {
      const c = rt.pending[0];
      if (off + c.length <= LOCAL_FRAME) {
        frame.set(c, off);
        off += c.length;
        rt.pending.shift();
      } else {
        frame.set(c.subarray(0, LOCAL_FRAME - off), off);
        rt.pending[0] = c.subarray(LOCAL_FRAME - off);
        off = LOCAL_FRAME;
      }
    }
    rt.pendingLen -= LOCAL_FRAME;
    rt.queue.push(frame.buffer);
  }
  pumpLocal();
}

function rtModeName(mode) {
  return mode === 'local' ? '本地' : (mode === 'qwen' ? 'Qwen'
    : (mode === 'workbuddy' ? 'WorkBuddy' : '实时'));
}

function applyLocal(d) {
  if (!d) return;
  (d.lines || []).forEach((x) => {
    const t = x && x[2] ? String(x[2]).trim() : '';
    if (t) rt.segs.set(rt.segSeq++, t);
  });
  if (typeof d.text === 'string') rt.partial = d.text;
  renderRt();
}

async function pumpLocal() {
  if (rt.busy || !rt.queue.length) return;
  rt.busy = true;
  const buf = rt.queue.shift();
  try {
    // 走统一 api()：外部登录入口下会自动带上 X-CSRF-Token，否则会被 CSRF 校验拦掉
    const d = await api('api/asr/live?sid=' + encodeURIComponent(rt.sid), {
      method: 'POST',
      headers: { 'Content-Type': 'application/octet-stream' },
      body: buf,
    });
    applyLocal(d);
  } catch (e) {
    rt.busy = false;
    rt.queue = [];
    rtFail((rt.mode === 'qwen' ? 'Qwen 识别中断：'
      : (rt.mode === 'workbuddy' ? 'WorkBuddy 识别中断：' : '本地识别中断：'))
      + (e && e.message ? e.message : e));
    return;
  }
  rt.busy = false;
  if (rt.on) pumpLocal();
}

/* 等队列排空：停止录音时先把手里的分片发完，再收尾 */
async function waitLocalIdle(ms) {
  const until = Date.now() + ms;
  while ((rt.busy || rt.queue.length) && Date.now() < until) await sleep(60);
}

function startCapture(ws) {
  const AC = window.AudioContext || window.webkitAudioContext;
  const ctx = new AC();
  if (ctx.state === 'suspended') { try { ctx.resume(); } catch (e) { /* ignore */ } }
  const src = ctx.createMediaStreamSource(st.stream);
  const proc = ctx.createScriptProcessor(4096, 1, 1);
  const mute = ctx.createGain();
  mute.gain.value = 0;   // 不把麦克风回放出来
  const inRate = ctx.sampleRate || 48000;

  proc.onaudioprocess = (ev) => {
    if (!rt.on) return;
    const input = ev.inputBuffer.getChannelData(0);
    const pcm = floatToPcm16(downsamplePcm(input, inRate, RT_RATE));
    if (!pcm.length) return;
    rt.pending.push(pcm);
    rt.pendingLen += pcm.length;
    if (rt.mode === 'local' || rt.mode === 'qwen' || rt.mode === 'workbuddy') flushLocal();
    else flushRt(ws);
  };

  src.connect(proc);
  proc.connect(mute);
  mute.connect(ctx.destination);

  rt.ctx = ctx;
  rt.src = src;
  rt.proc = proc;
  rt.mute = mute;
}

function rtStopCapture() {
  if (rt.proc) { rt.proc.onaudioprocess = null; try { rt.proc.disconnect(); } catch (e) { /* ignore */ } }
  if (rt.src) { try { rt.src.disconnect(); } catch (e) { /* ignore */ } }
  if (rt.mute) { try { rt.mute.disconnect(); } catch (e) { /* ignore */ } }
  if (rt.ctx) { try { rt.ctx.close(); } catch (e) { /* ignore */ } }
  rt.proc = null; rt.src = null; rt.mute = null; rt.ctx = null;
}

function syncRtToggle() {
  const box = $('rtToggle');
  const hint = $('rtHint');
  if (!box) return;
  // 勾选状态只反映「用户开没开」；真不可用（比如本地服务连不上）写在提示里
  const enabled = !st.caps || st.caps.rt_enabled !== false;
  const usable = !st.caps || st.caps.realtime === true;
  const isAdmin = !!(st.me && st.me.admin);
  box.checked = enabled;
  // 实时识别开关是全局配置，只有管理员能改；普通用户只读展示当前状态
  box.disabled = !isAdmin;
  box.title = isAdmin ? '' : '实时识别开关由管理员统一设置';
  hint.textContent = !enabled
    ? '未开启：结束录音后整段识别'
    : (usable ? '' : (st.caps.rt_why || '实时识别当前不可用，结束录音后整段识别'));
  if (!isAdmin) {
    hint.textContent = (hint.textContent ? hint.textContent + ' · ' : '') + '由管理员统一开启/关闭';
  }
}

async function rtStart() {
  // 开关可能在别处被改过，每次开录都重新问一次服务端
  try { st.caps = await api('api/caps'); } catch (e) { /* 用上一次的结果 */ }
  syncRtToggle();
  if (!st.caps || !st.caps.realtime) return false;

  let ticket;
  try {
    // 带上会议号，服务端据此记住这场会用的是哪条通道，结束时才能记对账
    ticket = await api('api/asr/ticket' + (st.sessionId
      ? '?meeting=' + encodeURIComponent(st.sessionId) : ''));
  } catch (e) { return false; }
  if (!ticket || !ticket.url) return false;

  // 本地模型 / Qwen：不开 WebSocket，改成把 PCM 分片 POST 回本应用（穿网关最稳）
  if (ticket.mode === 'local' || ticket.mode === 'qwen' || ticket.mode === 'workbuddy') {
    rt.mode = ticket.mode;
    rt.sid = ticket.sid || '';
    try {
      startCapture(null);
    } catch (e) {
      rt.sid = '';
      rt.mode = 'tencent';
      return false;
    }
    rt.on = true;
    rt.used = true;
    return true;
  }

  let ws;
  try { ws = new WebSocket(ticket.url); } catch (e) { return false; }
  ws.binaryType = 'arraybuffer';
  rt.ws = ws;

  const opened = await new Promise((resolve) => {
    let settled = false;
    const done = (v) => { if (!settled) { settled = true; resolve(v); } };
    ws.onopen = () => {
      // v3 协议：鉴权信息在首帧文本里，3 秒内不发首帧会被判 4008
      try { ws.send(JSON.stringify(ticket.start)); } catch (e) { /* 下面统一处理 */ }
      done(true);
    };
    ws.onerror = () => done(false);
    ws.onclose = () => done(false);
    setTimeout(() => done(false), 5000);
  });
  if (!opened) { try { ws.close(); } catch (e) { /* ignore */ } rt.ws = null; return false; }

  ws.onmessage = (ev) => onRtMessage(ws, ev);
  ws.onerror = () => rtFail('实时转写连接异常');
  ws.onclose = () => { if (st.recording) rtFail('实时转写连接已断开'); };

  try {
    startCapture(ws);
  } catch (e) {
    try { ws.close(); } catch (err) { /* ignore */ }
    rt.ws = null;
    return false;
  }
  rt.on = true;
  rt.used = true;
  return true;
}

function onRtMessage(ws, ev) {
  let d;
  try { d = JSON.parse(ev.data); } catch (e) { return; }
  if (d.code && d.code !== 0) { rtFail(d.message || ('实时识别错误 ' + d.code)); return; }
  const r = d.result;
  if (r) {
    const idx = Number(r.index || 0);
    const text = String(r.voice_text_str || '');
    if (r.slice_type === 2) {
      rt.segs.set(idx, text);
      rt.partial = '';
    } else if (r.slice_type === 1) {
      rt.partial = text;
    }
    renderRt();
  }
  if (d.final === 1) rt.on = false;
}

function renderRt() {
  const box = $('liveBox');
  if (!box) return;
  const lines = [...rt.segs.entries()]
    .sort((a, b) => a[0] - b[0])
    .map((x) => x[1])
    .filter(Boolean);
  if ($('rtCount')) {
    $('rtCount').textContent = '已识别 ' + (lines.join('').length + (rt.partial || '').length) + ' 字';
  }
  let html = `<span class="live-dot"></span><span class="rt-tag">${rtModeName(rt.mode)}</span>`;
  if (!lines.length && !rt.partial) {
    box.innerHTML = html + '<span class="ph">正在听…</span>';
    return;
  }
  if (IS_WEB) {
    // 桌面端每段做成独立气泡更好读；手机端保持原来的纯文本换行
    html = `<div class="rt-head">${html}</div>`;
    html += lines.map((t) => `<div class="rt-line">${esc(t)}</div>`).join('');
    if (rt.partial) html += `<div class="rt-line rt-partial">${esc(rt.partial)}</div>`;
  } else {
    html += lines.map(esc).join('<br>');
    if (rt.partial) {
      html += (lines.length ? '<br>' : '') + `<span class="rt-partial">${esc(rt.partial)}</span>`;
    }
  }
  box.innerHTML = html;
  const auto = $('autoScroll');
  if (!IS_WEB || !auto || auto.checked) box.scrollTop = box.scrollHeight;
}

function rtFail(msg) {
  if (!rt.on) return;
  rt.on = false;
  rtStopCapture();
  if (st.recording) {
    $('liveBox').insertAdjacentHTML('afterbegin',
      `<div class="rt-note">${esc(msg)}，本次不再实时上屏，录音结束后统一识别</div>`);
  }
}

async function rtStop() {
  rt.on = false;
  rtStopCapture();
  if (rt.mode === 'local' || rt.mode === 'qwen' || rt.mode === 'workbuddy') {
    const sid = rt.sid;
    rt.sid = '';
    rt.mode = 'tencent';
    await waitLocalIdle(1500);        // 先把还没发出去的分片发完
    if (sid) {
      try {
        const d = await api('api/asr/live/end?sid=' + encodeURIComponent(sid), { method: 'POST' });
        applyLocal(d);
      } catch (e) { /* 收尾失败不影响主流程 */ }
    }
    return;
  }
  const ws = rt.ws;
  rt.ws = null;
  if (ws && ws.readyState === 1) {
    try { ws.send(JSON.stringify({ type: 'end' })); } catch (e) { /* ignore */ }
    await sleep(900);       // 等最后一段稳态结果
    try { ws.close(); } catch (e) { /* ignore */ }
  }
}

function beginSegment() {
  const mr = new MediaRecorder(st.stream, st.mime ? { mimeType: st.mime } : undefined);
  st.mr = mr;
  const chunks = [];
  mr.ondataavailable = (e) => { if (e.data && e.data.size > 0) chunks.push(e.data); };
  mr.onstop = () => {
    const blob = new Blob(chunks, { type: st.mime });
    // 分片只用于落盘成整段音频（结束时合并后统一识别），录音中不再单独调用识别。
    if (blob.size > 400) {
      st.queue.push(blob);
      pump();
    }
  };
  mr.start();
  clearTimeout(st.segTimer);
  st.segTimer = setTimeout(() => {
    if (st.recording && mr.state === 'recording') {
      try { mr.stop(); } catch (e) { /* ignore */ }
      beginSegment();
    }
  }, SEG_MS);
}

async function pump() {
  if (st.uploading) return;
  st.uploading = true;
  try {
    while (st.queue.length) {
      const blob = st.queue.shift();
      const fd = new FormData();
      fd.append('file', blob, `part.${st.ext}`);
      fd.append('seq', String(st.seq++));
      fd.append('dur', String(SEG_MS / 1000));
      try {
        const d = await api(`api/meetings/${st.sessionId}/chunk`, { method: 'POST', body: fd });
        // 人声检测（纯算法）依旧返回：实时识别在跑时也可能麦克风被静音，
        // 这种情况实时这边不会有文字，正好用这个提示提醒一下。
        if (d && d.silent && !st.silentTip) {
          const hasRtText = rt.on && rt.segs.size > 0;
          if (!hasRtText) {
            st.silentTip = true;
            $('liveBox').innerHTML = '<span class="live-dot"></span>' +
              '<span class="ph">这一段没检测到人声，确认麦克风没被静音</span>';
          }
        }
      } catch (e) {
        $('status').innerHTML = `<span class="timer">${mmss(st.seconds)}</span> · 录音中（有一段上传失败，不影响整体）`;
      }
    }
  } finally {
    st.uploading = false;
  }
}

async function stopRecording() {
  st.recording = false;
  meterStop();
  clearTimeout(st.segTimer);
  clearInterval(st.tick);
  if (st.mr && st.mr.state !== 'inactive') {
    try { st.mr.stop(); } catch (e) { /* ignore */ }
  }
  await rtStop();
  if (st.stream) st.stream.getTracks().forEach((t) => t.stop());
  $('recBtn').disabled = true;
  $('status').textContent = '录音结束，正在合并音频…';

  // 等待剩余分片上传完
  for (let i = 0; i < 240 && (st.uploading || st.queue.length); i++) await sleep(250);

  const fd = new FormData();
  fd.append('duration', String(st.seconds));
  try {
    await api(`api/meetings/${st.sessionId}/finish`, { method: 'POST', body: fd });
    $('status').textContent = '已提交，正在整段识别并生成纪要（可关闭页面）';
    $('title').value = '';
    addProjectOption($('project').value.trim());
    await loadList();
    openDetail(st.sessionId);
  } catch (e) {
    $('status').textContent = '提交失败：' + e.message;
  } finally {
    $('recBtn').disabled = false;
    $('recLabel').textContent = '开始录音';
    $('recBtn').classList.remove('recording');
    $('liveBox').classList.add('hidden');
    if ($('rtCount')) $('rtCount').textContent = '已识别 0 字';
  }
}

function friendlyError(err) {
  if (err.name === 'NotAllowedError') return '请在浏览器/系统设置里允许麦克风权限';
  if (err.name === 'NotFoundError') return '未找到麦克风设备';
  if (err.name === 'NotReadableError') return '麦克风被其他应用占用';
  return err.message || '未知错误';
}

/* 浮在底部的短提示：详情页很长，声纹入库结果写在页面顶部会被滚走看不见 */
function toast(msg, ms = 6500) {
  let box = document.getElementById('toastBox');
  if (!box) {
    box = document.createElement('div');
    box.id = 'toastBox';
    document.body.appendChild(box);
  }
  const el = document.createElement('div');
  el.className = 'toast-item';
  el.textContent = msg;
  box.appendChild(el);
  setTimeout(() => el.remove(), ms);
}

/* ---------- 列表 ---------- */

/* 历史会议默认只展示最近 3 条，点「更多」展开全部；筛选条件变化时收回 */
const HISTORY_PREVIEW = IS_WEB ? Number(document.body.dataset.preview || 5) : 3;
let historyItems = [];
let historyOpen = false;

function listTime(ts) {
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  const hm = `${p(d.getHours())}:${p(d.getMinutes())}`;
  const now = new Date();
  const day0 = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const t = d.getTime();
  if (t >= day0) return `今天 ${hm}`;
  if (t >= day0 - 86400000) return `昨天 ${hm}`;
  return `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
}

function listDur(sec) {
  if (!sec) return '';
  const m = Math.floor(sec / 60);
  const s = Math.floor(sec % 60);
  return m ? ` · ${m} 分钟` : ` · ${s} 秒`;
}

function renderList() {
  const box = $('list');
  if ($('histCount')) $('histCount').textContent = '共 ' + historyItems.length + ' 条';
  if (!historyItems.length) {
    box.innerHTML = '<div class="list-empty">暂无记录</div>';
    return;
  }

  const map = { done: '已完成', failed: '失败', pending: '排队', transcribing: '转写中', summarizing: '生成中', recording: '未完成' };
  const shown = historyOpen ? historyItems : historyItems.slice(0, HISTORY_PREVIEW);
  let html = shown.map((m) => {
    const cls = m.status === 'done' ? 'done' : (m.status === 'failed' ? 'failed' : (m.status === 'recording' ? 'recording' : ''));
    const tags = [m.project, m.level].filter(Boolean).map(esc).join(' · ');
    const owner = m.owner_name && m.owner_name !== '未识别用户' ? ` · ${esc(m.owner_name)}` : '';
    return `<div class="list-item" data-id="${m.id}">
      <span class="dot ${cls}"></span>
      <div class="mid">
        <div class="ttl"><span class="t">${esc(m.title)}</span>${srcBadge(m)}</div>
        <div class="meta">${listTime(m.created_at)}${listDur(m.duration)}${tags ? ' · ' + tags : ''}${owner}</div>
      </div>
      <span class="badge ${cls}">${map[m.status] || esc(m.status)}</span>
    </div>`;
  }).join('');

  if (historyItems.length > HISTORY_PREVIEW) {
    html += `<button type="button" class="more-btn" data-more="1" data-open="${historyOpen ? '1' : '0'}">
      <span>${historyOpen ? '收起' : `更多（共 ${historyItems.length} 条）`}</span>
      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>
    </button>`;
  }
  box.innerHTML = html;
}

async function loadList() {
  const qs = new URLSearchParams();
  const p = $('filterProject').value.trim();
  const l = $('filterLevel').value;
  const s = $('filterSource') ? $('filterSource').value : '';
  if (p) qs.set('project', p);
  if (l) qs.set('level', l);
  if (s) qs.set('source', s);
  const rg = histRangeParams();
  if (rg.from !== null) qs.set('ts_from', String(rg.from));
  if (rg.to !== null) qs.set('ts_to', String(rg.to));

  let items = [];
  try { items = await api('api/meetings?' + qs.toString()); } catch (e) { items = []; }
  historyItems = items;
  renderList();
}

/* 时间段（精确到分钟）：按浏览器本地时区换算成时间戳传给后端，免得 NAS 与手机/电脑时区不同差出几个小时 */
function histPad2(n) { return String(n).padStart(2, '0'); }

function histInputOf(ts) {
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${histPad2(d.getMonth() + 1)}-${histPad2(d.getDate())}`
    + `T${histPad2(d.getHours())}:${histPad2(d.getMinutes())}`;
}

function histRangeParams() {
  const f = $('filterFrom') ? $('filterFrom').value : '';
  const t = $('filterTo') ? $('filterTo').value : '';
  let from = f ? Math.floor(new Date(f).getTime() / 1000) : null;
  let to = t ? Math.floor(new Date(t).getTime() / 1000) : null;
  if (from !== null && isNaN(from)) from = null;
  if (to !== null && isNaN(to)) to = null;
  // 结束时间选到某一分钟就把整分钟算进去（20:15 ~ 20:15 也能查到 20:15:30 的记录）
  if (to !== null) to += 59;
  if (from !== null && to !== null && from > to) { const x = from; from = to; to = x; }
  return { from, to };
}

$('list').addEventListener('click', (e) => {
  if (e.target.closest('[data-more]')) {
    historyOpen = !historyOpen;
    renderList();
    return;
  }
  const el = e.target.closest('.list-item');
  if (el) openDetail(el.dataset.id);
});

/* ---------- 详情 ---------- */

async function openDetail(id) {
  clearInterval(st.poll);
  // 切换记录时退出编辑态并清掉上一条的 AI 编辑临时状态；
  // 否则 st.editing 残留会让 refreshDetail 跳过重绘，详情一直停在「加载中…」。
  st.editing = '';
  aiEdit.busy = false;
  aiEdit.pending = null;
  aiEdit.undo = [];
  st.currentId = id;
  st.current = null;
  $('detailCard').classList.remove('hidden');
  $('detailBody').innerHTML = IS_WEB
    ? '<div class="dload">加载中…</div>'
    : '<div style="color:var(--muted);font-size:13px">加载中…</div>';
  await refreshDetail();
  if (st.currentId !== id) return;
  try { history.replaceState(null, '', '#/detail/' + id); } catch (e) { /* ignore */ }
  // 桌面版详情是居中弹层，不需要滚动定位；H5 仍是页内卡片，滚动到可见位置
  if (!IS_WEB) $('detailCard').scrollIntoView({ behavior: 'smooth', block: 'start' });
  st.poll = setInterval(pollDetail, 4000);
}

async function refreshDetail() {
  if (!st.currentId) return;
  const id = st.currentId;
  let m;
  try { m = await api(`api/meetings/${id}`); } catch (e) { return; }
  if (st.currentId !== id) return;   // 等待期间已切到别的记录，丢弃过期响应
  const changed = !st.current || st.current.status !== m.status ||
    st.current.report !== m.report || st.current.title !== m.title ||
    st.current.project !== m.project || st.current.level !== m.level ||
    JSON.stringify(st.current.speaker_map) !== JSON.stringify(m.speaker_map) ||
    st.current.spk_auto !== m.spk_auto ||
    st.current.transcript !== m.transcript;
  st.current = m;
  // 正在手工编辑纪要 / 逐字稿时不要重绘，否则轮询会把用户还没保存的内容冲掉
  if (changed && !st.editing) renderDetail(m);
}

async function pollDetail() {
  if (!st.current) return;
  if (['done', 'failed'].indexOf(st.current.status) >= 0) { clearInterval(st.poll); return; }
  await refreshDetail();
  if (st.current && ['done', 'failed'].indexOf(st.current.status) >= 0) {
    clearInterval(st.poll);
    loadList();
  }
}

function speakerName(map, spk) {
  return (map && map[String(spk)]) || `说话人${Number(spk) + 1}`;
}

function groupSegments(segs) {
  const out = [];
  for (const s of segs || []) {
    if (s.spk == null) { out.push({ kind: 'note', text: s.text }); continue; }
    const last = out[out.length - 1];
    if (last && last.kind === 'say' && last.spk === s.spk) {
      last.text += s.text;
      last.end = s.end;
    } else {
      out.push({ kind: 'say', spk: s.spk, start: s.start, end: s.end, text: s.text });
    }
  }
  return out;
}

/* ---------- 纪要 AI 编辑（方案 A 行内指令条） ---------- */

/* 第一道防线（前端）：聊天/提问类指令直接拦住，不发给后端、不消耗模型调用 */
const AI_EDIT_RE = /(替换|改为|改成|换成|精简|缩写|压缩|润色|改写|正式|书面|口语|删除|删掉|去掉|补全|统一|修正|纠错|错别字|调整|整理|改名)/;
const AI_CHAT_RE = /([?？]|吗$|^你好|^hi\b|^hello|你是谁|什么|怎么|为什么|谁是|几点|哪里|多少|介绍一下|讲讲|写一|写个|翻译|笑话|故事)/i;

function guardAiInstruction(ins) {
  const t = String(ins || '').trim();
  if (!t) return { ok: false, kind: 'empty', msg: '请先输入修改指令，例如：把“小明”改成“晓明”。' };
  const isEdit = AI_EDIT_RE.test(t);
  const isChat = AI_CHAT_RE.test(t);
  if (isChat && !isEdit) {
    return {
      ok: false, kind: 'chat',
      msg: '越权指令已拦截：AI 只修改这份会议纪要的文字，不聊天、不回答问题。请换成修改指令，例如：把“小明”改成“晓明”。',
    };
  }
  if (!isEdit) {
    return {
      ok: false, kind: 'unknown',
      msg: '看不出要改哪里。支持的说法：把 A 替换为 B / 精简 / 改为正式语气 / 删掉某句。',
    };
  }
  return { ok: true, kind: '' };
}

function aiEls() {
  return {
    ta: $('reportText'), input: $('aiInput'), go: $('aiGo'), bar: $('aiBar'),
    block: $('aiBlock'), blockMsg: $('aiBlockMsg'),
    warn: $('aiWarn'), warnMsg: $('aiWarnMsg'),
    done: $('aiDone'), doneMsg: $('aiDoneMsg'),
    pv: $('aiPv'), pvDiff: $('pvDiff'), pvStat: $('pvStat'), pvNote: $('pvNote'),
  };
}

function aiHideAlerts(el) {
  if (el.block) el.block.classList.add('hidden');
  if (el.warn) el.warn.classList.add('hidden');
}

function aiShowBlock(el, msg) {
  aiHideAlerts(el);
  if (!el.block) return;
  el.blockMsg.textContent = msg;
  el.block.classList.remove('hidden');
}

function aiShowWarn(el, msg) {
  aiHideAlerts(el);
  if (!el.warn) return;
  el.warnMsg.textContent = msg;
  el.warn.classList.remove('hidden');
}

function aiSetBusy(el, b) {
  aiEdit.busy = b;
  if (el.bar) el.bar.classList.toggle('busy', b);
  if (el.go) {
    el.go.disabled = b;
    el.go.textContent = b ? 'AI 修改中…' : 'AI 修改';
  }
}

function aiAutoSize(ta) {
  if (!ta) return;
  ta.style.height = 'auto';
  ta.style.height = `${Math.min(560, Math.max(240, ta.scrollHeight + 10))}px`;
}

/* 文本 diff（行级 + 成对行字级高亮），只用于展示 AI 改了什么 */
function diffOps(a, b) {
  const A = String(a || '').split('\n');
  const B = String(b || '').split('\n');
  const n = A.length;
  const m = B.length;
  const dp = Array.from({ length: n + 1 }, () => new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      dp[i][j] = A[i] === B[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const ops = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (A[i] === B[j]) { ops.push({ t: 'eq', s: A[i] }); i += 1; j += 1; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) { ops.push({ t: 'del', s: A[i] }); i += 1; }
    else { ops.push({ t: 'add', s: B[j] }); j += 1; }
  }
  while (i < n) { ops.push({ t: 'del', s: A[i] }); i += 1; }
  while (j < m) { ops.push({ t: 'add', s: B[j] }); j += 1; }
  return ops;
}

function hlPair(oldS, newS) {
  let p = 0;
  while (p < oldS.length && p < newS.length && oldS.charAt(p) === newS.charAt(p)) p += 1;
  let q = 0;
  while (q < oldS.length - p && q < newS.length - p
    && oldS.charAt(oldS.length - 1 - q) === newS.charAt(newS.length - 1 - q)) q += 1;
  const mk = (s) => {
    const mid = s.slice(p, s.length - q);
    return esc(s.slice(0, p)) + (mid ? '<span class="hl">' + esc(mid) + '</span>' : '') + esc(s.slice(s.length - q));
  };
  return { o: mk(oldS), n: mk(newS) };
}

function diffHtml(oldText, newText) {
  const ops = diffOps(oldText, newText);
  const ctx = 2;
  const keep = new Array(ops.length).fill(false);
  ops.forEach((op, k) => {
    if (op.t === 'eq') return;
    for (let x = Math.max(0, k - ctx); x <= Math.min(ops.length - 1, k + ctx); x += 1) keep[x] = true;
  });
  const html = [];
  let k = 0;
  while (k < ops.length) {
    if (ops[k].t === 'eq' && !keep[k]) {
      let e = k;
      while (e < ops.length && ops[e].t === 'eq' && !keep[e]) e += 1;
      html.push('<div class="ln gap">⋯ 省略 ' + (e - k) + ' 行未改动内容 ⋯</div>');
      k = e;
      continue;
    }
    if (ops[k].t === 'eq') {
      html.push('<div class="ln eq"><span class="sg"></span><span class="tx">' + esc(ops[k].s || ' ') + '</span></div>');
      k += 1;
      continue;
    }
    const dels = [];
    const adds = [];
    while (k < ops.length && ops[k].t !== 'eq') {
      if (ops[k].t === 'del') dels.push(ops[k].s);
      else adds.push(ops[k].s);
      k += 1;
    }
    if (dels.length === adds.length) {
      for (let x = 0; x < dels.length; x += 1) {
        const h = hlPair(dels[x], adds[x]);
        html.push('<div class="ln del"><span class="sg">−</span><span class="tx">' + h.o + '</span></div>');
        html.push('<div class="ln add"><span class="sg">+</span><span class="tx">' + h.n + '</span></div>');
      }
    } else {
      dels.forEach((d) => {
        html.push('<div class="ln del"><span class="sg">−</span><span class="tx">' + esc(d || ' ') + '</span></div>');
      });
      adds.forEach((a) => {
        html.push('<div class="ln add"><span class="sg">+</span><span class="tx">' + esc(a || ' ') + '</span></div>');
      });
    }
  }
  return html.join('');
}

function diffStat(oldText, newText) {
  const ops = diffOps(oldText, newText);
  let add = 0;
  let del = 0;
  ops.forEach((o) => { if (o.t === 'add') add += 1; else if (o.t === 'del') del += 1; });
  return { add, del, lines: Math.max(add, del), changed: add + del > 0 };
}

function aiShowPreview(el) {
  const p = aiEdit.pending;
  if (!p) return;
  const stt = diffStat(p.before, p.after);
  el.pvStat.textContent = `修改 ${stt.lines} 行（+${stt.add} −${stt.del}）`;
  el.pvDiff.innerHTML = diffHtml(p.before, p.after);
  el.pvNote.textContent = '只改当前纪要的文字；应用后仍需点「保存纪要」才会保存。'
    + (p.cleaned ? '（已自动去掉模型的开场白 / 代码块包裹）' : '');
  el.pv.classList.remove('hidden');
  el.pv.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

async function aiAsk() {
  if (aiEdit.busy) return;
  const el = aiEls();
  if (!el.ta || !el.input || !st.currentId) return;
  const ins = (el.input.value || '').trim();
  aiHideAlerts(el);
  if (el.done) el.done.classList.add('hidden');
  if (el.pv) el.pv.classList.add('hidden');
  aiEdit.pending = null;
  const g = guardAiInstruction(ins);
  if (!g.ok) {
    if (g.kind === 'empty') { aiShowWarn(el, g.msg); el.input.focus(); }
    else aiShowBlock(el, g.msg);
    return;
  }
  const base = el.ta.value;
  if (!base.trim()) { aiShowWarn(el, '纪要内容为空，没有可修改的文本。'); return; }
  aiSetBusy(el, true);
  el.pvDiff.innerHTML = '<div class="pv-loading"><span class="dot-spin"></span>AI 正在按要求修改纪要文本…</div>';
  el.pvStat.textContent = '';
  el.pvNote.textContent = '只改当前纪要的文字；应用后仍需点「保存纪要」才会保存。';
  el.pv.classList.remove('hidden');
  try {
    const r = await api(`api/meetings/${st.currentId}/ai-edit`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: base, instruction: ins }),
    });
    aiSetBusy(el, false);
    if (!r || !r.ok) {
      el.pv.classList.add('hidden');
      const msg = (r && r.message) || 'AI 修改失败';
      if (r && (r.stage === 'guard' || r.stage === 'output')) aiShowBlock(el, msg);
      else aiShowWarn(el, msg);
      return;
    }
    if (r.unchanged || r.text === base) {
      el.pv.classList.add('hidden');
      aiShowWarn(el, '未产生改动：AI 返回的内容与原文一致（可能指令没对上原文，或不属于可执行的修改）。');
      return;
    }
    aiEdit.pending = { before: base, after: r.text, ins, cleaned: !!r.cleaned };
    aiShowPreview(el);
  } catch (e) {
    aiSetBusy(el, false);
    el.pv.classList.add('hidden');
    aiShowWarn(el, 'AI 修改失败：' + ((e && e.message) || e));
  }
}

function aiApply() {
  const el = aiEls();
  const p = aiEdit.pending;
  if (!p || !el.ta) return;
  if (el.ta.value !== p.before) {
    if (!confirm('文本框在 AI 修改期间被改动过，仍要应用这份 AI 建议并覆盖当前文本吗？')) return;
  }
  aiEdit.undo.push(el.ta.value);
  el.ta.value = p.after;
  aiEdit.lastIns = p.ins || '';
  aiEdit.pending = null;
  el.pv.classList.add('hidden');
  aiAutoSize(el.ta);
  el.doneMsg.innerHTML = '已应用到文本框（<b>尚未保存</b>）。确认无误后点「保存纪要」落盘。 '
    + '<button class="btn-link" data-ai="undo" type="button">撤销这次 AI 修改</button>';
  el.done.classList.remove('hidden');
  el.input.value = '';
  el.ta.focus();
}

function aiUndo() {
  const el = aiEls();
  if (!el.ta || !aiEdit.undo.length) return;
  el.ta.value = aiEdit.undo.pop();
  aiEdit.lastIns = '';
  if (el.done) el.done.classList.add('hidden');
  aiAutoSize(el.ta);
  toast('已撤销这次 AI 修改');
}

async function aiClick(aiEl) {
  const act = aiEl.dataset.ai;
  if (act === 'chip') {
    const el = aiEls();
    if (!el.input || aiEdit.busy) return;
    el.input.value = aiEl.dataset.ins || '';
    await aiAsk();
    return;
  }
  if (act === 'go') { await aiAsk(); return; }
  if (act === 'drop') {
    const el = aiEls();
    aiEdit.pending = null;
    if (el.pv) el.pv.classList.add('hidden');
    toast('已放弃这次 AI 建议，文本没有变化');
    return;
  }
  if (act === 'apply') { aiApply(); return; }
  if (act === 'undo') { aiUndo(); }
}

/* ---------- 纪要版本记录（1.21.0）：查看历次修改、与当前对比、按版本回退 ---------- */
const rv = { items: [], v: 0, detail: null, cache: {}, mode: 'diff', busy: false, currentReport: '' };

function rvWhen(ts) {
  if (!ts) return '';
  const d = new Date(Number(ts) * 1000);
  if (isNaN(d.getTime())) return '';
  const p = (n) => String(n).padStart(2, '0');
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

function rvEnsureMask() {
  let mask = document.getElementById('rvMask');
  if (mask) return mask;
  mask = document.createElement('div');
  mask.id = 'rvMask';
  mask.className = 'rv-mask hidden';
  mask.innerHTML = `<div class="rv-dialog" role="dialog" aria-modal="true" aria-label="纪要版本记录">
    <div class="rv-head">
      <h3>纪要版本记录</h3>
      <span class="rv-sub" id="rvSub"></span>
      <span class="rv-sp"></span>
      <button class="rv-close" type="button" data-rv="close" aria-label="关闭" title="关闭">
        <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>
      </button>
    </div>
    <div class="rv-body">
      <div class="rv-list" id="rvList"></div>
      <div class="rv-pane" id="rvPane"></div>
    </div>
  </div>`;
  document.body.appendChild(mask);
  mask.addEventListener('click', (e) => {
    // 点遮罩空白处关闭
    if (e.target === mask) { closeReportVersions(); return; }
    if (e.target.closest('[data-rv="close"]')) { closeReportVersions(); return; }
    const revBtn = e.target.closest('[data-rv-revert]');
    if (revBtn) { rvRevert(revBtn); return; }
    const modeBtn = e.target.closest('[data-rv-mode]');
    if (modeBtn) {
      rv.mode = modeBtn.dataset.rvMode === 'text' ? 'text' : 'diff';
      rvRenderPane();
      return;
    }
    const item = e.target.closest('.rv-item');
    if (item) rvSelect(Number(item.dataset.rvV));
  });
  return mask;
}

function closeReportVersions() {
  const mask = document.getElementById('rvMask');
  if (mask) mask.classList.add('hidden');
  rv.busy = false;
}

async function openReportVersions() {
  if (!st.currentId) return;
  const mask = rvEnsureMask();
  rv.items = [];
  rv.v = 0;
  rv.detail = null;
  rv.cache = {};
  rv.mode = 'diff';
  rv.busy = false;
  mask.classList.remove('hidden');
  $('rvSub').textContent = '加载中…';
  $('rvList').innerHTML = '<div class="rv-empty">正在读取版本记录…</div>';
  $('rvPane').innerHTML = '';
  try {
    const r = await api(`api/meetings/${st.currentId}/versions`);
    rv.items = r.items || [];
    rv.currentReport = r.current_report != null ? r.current_report
      : ((st.current && st.current.report) || '');
    const cur = r.current_version || (rv.items[0] && rv.items[0].version) || 0;
    $('rvSub').textContent = rv.items.length
      ? `共 ${rv.items.length} 个版本 · 当前 v${cur}` : '暂无版本记录';
    rvRenderList();
    // 默认选中「上一个版本」直接看它与当前版本的差异；只有一个版本时选中它看正文
    const pick = rv.items.length > 1 ? rv.items[1].version
      : (rv.items[0] ? rv.items[0].version : 0);
    if (pick) await rvSelect(pick);
    else $('rvPane').innerHTML = '<div class="rv-empty">这条会议还没有纪要版本记录。</div>';
  } catch (e) {
    $('rvSub').textContent = '';
    $('rvList').innerHTML = `<div class="rv-empty">加载失败：${esc((e && e.message) || e)}</div>`;
  }
}

function rvRenderList() {
  const box = $('rvList');
  if (!box) return;
  if (!rv.items.length) {
    box.innerHTML = '<div class="rv-empty">还没有版本记录。</div>';
    return;
  }
  box.innerHTML = rv.items.map((it) => `
    <button class="rv-item${it.version === rv.v ? ' sel' : ''}${it.current ? ' cur' : ''}" type="button" data-rv-v="${it.version}">
      <span class="rv-ver">v${it.version}</span>
      <span class="rv-info">
        <span class="rv-line1"><b>${esc(it.source_label || '修改')}</b>${it.current ? '<em class="rv-cur">当前</em>' : ''}</span>
        <span class="rv-meta">${esc(rvWhen(it.created_at))}${it.actor_name ? ' · ' + esc(it.actor_name) : ''} · ${Number(it.chars || 0).toLocaleString()} 字</span>
        <span class="rv-prev">${esc(it.preview || '（无预览）')}</span>
      </span>
    </button>`).join('');
}

async function rvSelect(v) {
  rv.v = v;
  rvRenderList();
  const pane = $('rvPane');
  if (!pane) return;
  if (!rv.cache[v]) {
    pane.innerHTML = `<div class="rv-loading">正在读取 v${v} 的内容…</div>`;
    try {
      const d = await api(`api/meetings/${st.currentId}/versions/${v}`);
      rv.cache[v] = d;
    } catch (e) {
      if (rv.v === v) pane.innerHTML = `<div class="rv-empty">读取失败：${esc((e && e.message) || e)}</div>`;
      return;
    }
  }
  if (rv.v !== v) return;   // 期间又点了别的版本
  rv.detail = rv.cache[v];
  rvRenderPane();
}

function rvRenderPane() {
  const pane = $('rvPane');
  const d = rv.detail;
  if (!pane) return;
  if (!d) {
    pane.innerHTML = '<div class="rv-empty">选择左侧版本查看内容与差异</div>';
    return;
  }
  const curText = st.current ? (st.current.report || '') : rv.currentReport || '';
  const isCur = !!d.current;
  const mode = isCur ? 'text' : rv.mode;
  const stt = isCur ? { add: 0, del: 0, changed: false } : diffStat(d.report, curText);
  const html = [];
  html.push(`<div class="rv-vhead">
      <span class="rv-ver big">v${d.version}</span>
      <div class="rv-vmeta">
        <b>${esc(d.source_label || '修改')}</b>
        <span>${esc(rvWhen(d.created_at))}${d.actor_name ? ' · ' + esc(d.actor_name) : ''} · ${Number(d.chars || 0).toLocaleString()} 字</span>
      </div>
      <span class="rv-sp"></span>
      ${isCur
        ? '<span class="rv-cur">当前版本</span>'
        : `<span class="rv-modes">
             <button type="button" class="rv-mbtn${mode === 'diff' ? ' on' : ''}" data-rv-mode="diff">与当前对比</button>
             <button type="button" class="rv-mbtn${mode === 'text' ? ' on' : ''}" data-rv-mode="text">版本内容</button>
           </span>
           <button type="button" class="rv-revert" data-rv-revert="${d.version}">回退到此版本</button>`}
    </div>`);
  if (isCur) {
    html.push('<div class="rv-note">这是当前纪要正在使用的版本。</div>');
    html.push(`<div class="rv-content report">${mdRender(d.report)}</div>`);
  } else if (mode === 'diff') {
    html.push(`<div class="rv-dstat">从 v${d.version} 到当前版本：修改 ${Math.max(stt.add, stt.del)} 行（<span class="add">+${stt.add}</span> <span class="del">−${stt.del}</span>）</div>`);
    html.push(stt.changed
      ? `<div class="rv-diff diff">${diffHtml(d.report, curText)}</div>`
      : '<div class="rv-note">这个版本与当前纪要内容完全一致。</div>');
  } else {
    html.push(`<div class="rv-content report">${mdRender(d.report)}</div>`);
  }
  pane.innerHTML = html.join('');
  pane.scrollTop = 0;
}

async function rvRevert(btn) {
  const v = Number(btn.dataset.rvRevert);
  const d = rv.cache[v];
  if (!d || rv.busy) return;
  const ok = confirm(`确定把会议纪要回退到 v${v}（${d.source_label || '修改'} ${rvWhen(d.created_at)}）吗？\n\n`
    + '当前内容会留在版本记录里，回退本身也会生成一个新版本，随时可以再退回去。'
    + (st.editing === 'report' ? '\n\n注意：编辑框里尚未保存的修改会被丢弃。' : ''));
  if (!ok) return;
  rv.busy = true;
  btn.disabled = true;
  const old = btn.textContent;
  btn.textContent = '回退中…';
  try {
    const m = await api(`api/meetings/${st.currentId}/versions/${v}/revert`, { method: 'POST' });
    rv.busy = false;
    closeReportVersions();
    st.editing = '';
    aiEdit.busy = false;
    aiEdit.pending = null;
    aiEdit.undo = [];
    aiEdit.lastIns = '';
    st.current = m;
    renderDetail(m);
    flashNote(`已回退到 v${v}，本次操作记为 v${m.report_version || ''}；原内容仍可在版本记录里找到。`, 9000);
  } catch (e) {
    rv.busy = false;
    btn.disabled = false;
    btn.textContent = old;
    alert('回退失败：' + ((e && e.message) || e));
  }
}

/* 纪要头部的「版本记录」按钮：带当前版本号 / 版本总数，无记录时不显示 */
function reportVersionBtn(m) {
  if (!m || !m.report) return '';
  const n = Number(m.report_version_count || 0);
  const cur = Number(m.report_version || 0);
  const label = n ? `版本记录 (${n})` : '版本记录';
  return `<button class="btn-sm" type="button" data-act="report-versions"`
    + ` title="查看纪要历次修改记录，可对比差异或回退（当前 v${cur || 1}）">${label}</button>`;
}

/* 桌面版详情弹层（方案 E）：顶部会议信息，下方左纪要 / 右说话人 + 逐字稿，底部删除。
   DOM 全部写在 #detailBody 里，因此现有的事件委托（click/input/change/keydown）照常生效。 */
function renderDetailWeb(m) {
  const sm = parseMap(m);
  const segs = groupSegments(m.segments || []);
  const spks = [...new Set((m.segments || []).filter((s) => s.spk != null).map((s) => s.spk))].sort((a, b) => a - b);
  const editable = m.status === 'done' || m.status === 'failed';
  const src = srcOf(m);
  const isText = src === 'text';
  const isFailed = m.status === 'failed';
  const statusText = {
    recording: '这段录音还没结束（可能中途关掉了页面）。可以点下方「结束并生成纪要」继续处理。',
    pending: '已提交，排队中…',
    transcribing: '正在转写（云端识别中）…',
    summarizing: '正在生成结构化纪要…',
  }[m.status] || '';
  const badgeText = {
    done: '已完成', failed: '失败', pending: '排队中',
    transcribing: '转写中', summarizing: '生成中', recording: '未完成',
  }[m.status] || (m.status || '');
  const badgeCls = m.status === 'done' ? 'done'
    : (m.status === 'failed' ? 'failed' : (m.status === 'recording' ? 'recording' : ''));

  /* 来源补充说明 */
  let srcExtra = '';
  if (src === 'tmeet') {
    srcExtra = '元宝纪要' + (m.source_ref ? `（会议号 ${esc(m.source_ref)}）` : '')
      + (m.parties ? ` · 参会：${esc(m.parties)}` : '');
  } else if (m.source_ref) {
    srcExtra = `来自 ${esc(m.source_ref)}`;
  }
  const notes = [];
  if (srcExtra) notes.push(srcExtra);
  if (src === 'tmeet') notes.push('该记录由腾讯会议 AI 生成，不含逐字稿，也不能用本地模型重新生成。');
  if (src === 'text') notes.push('该记录由导入文本整理而成，没有录音；可随时按原文重新生成纪要。');

  /* 记录时间与时长 */
  let when = '';
  if (m.created_at) {
    const d = new Date(Number(m.created_at) * 1000);
    if (!isNaN(d.getTime())) {
      const p = (n) => String(n).padStart(2, '0');
      when = `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    }
  }
  let durTxt = '';
  if (m.duration) {
    const sec = Math.max(0, Math.round(Number(m.duration) || 0));
    const mm = Math.floor(sec / 60);
    durTxt = mm ? `${mm} 分 ${sec % 60} 秒` : `${sec} 秒`;
  }
  const minfo = [when, durTxt].filter(Boolean).join(' · ');

  /* 状态提示（失败 / 处理中 / 未完成的录音） */
  let stateHtml = '';
  if (statusText || isFailed) {
    stateHtml = `<div class="dh-state${isFailed ? ' is-failed' : ''}">
      <span>${isFailed ? '处理失败' + (m.error ? '：' + esc(m.error) : '') : esc(statusText)}</span>
      ${(m.status === 'recording' || isFailed) && src !== 'text'
        ? `<button class="btn-sm" type="button" data-act="finish">${m.audio_file ? '重新处理音频' : '结束并生成纪要'}</button>` : ''}
      ${isFailed && src === 'text' ? '<button class="btn-sm primary" type="button" data-act="resummarize">重新生成纪要</button>' : ''}
    </div>`;
  }

  /* 录音回放与下载 */
  const audioSrc = m.audio_file ? `${BASE}media/${encodeURIComponent(m.audio_file)}` : '';
  const dlIco = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><path d="M7 11l5 5 5-5"/><path d="M4 20h16"/></svg>';
  let links = '';
  if (audioSrc) links += `<a class="link-btn" href="${audioSrc}?download=1" download>${dlIco}下载录音</a>`;
  if (m.report) links += `<button class="link-btn" type="button" data-act="dl-report">${dlIco}下载会议纪要</button>`;
  if (m.transcript) links += `<button class="link-btn" type="button" data-act="dl-transcript">${dlIco}下载${isText ? '原文' : '逐字稿'}</button>`;
  let audioHtml = '';
  if (audioSrc) {
    audioHtml = `<div class="dh-audio">
      <button class="play-btn" id="audioPlay" type="button" aria-label="播放录音">
        <svg id="playIco" width="12" height="12" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></svg>
      </button>
      <span class="atime" id="audioTime">00:00 / ${durTxt ? mmss(m.duration) : '--:--'}</span>
      <div class="atrack" id="audioTrack"><span id="audioBar" style="width:4%"></span></div>
      <audio id="detailAudio" preload="metadata" src="${audioSrc}" hidden></audio>
      <div class="ahaul">${links}</div>
    </div>`;
  } else if (links) {
    audioHtml = `<div class="dh-audio empty"><div class="ahaul">${links}</div></div>`;
  }

  const headHtml = `<header class="dh">
    <div class="dh-top">
      <div class="dh-title">
        <div class="eyebrow">会议详情</div>
        <input class="title-input" id="editTitle" value="${esc(m.title)}" autocomplete="off" aria-label="会议标题">
      </div>
      <div class="dh-right">
        <span class="badge ${badgeCls}">${esc(badgeText)}</span>
        <button class="icon-btn" type="button" id="closeDetail" data-act="close-detail" title="关闭" aria-label="关闭">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>
        </button>
      </div>
    </div>
    <div class="dh-meta">
      <div class="mfield"><label for="editProject">项目</label>
        <input id="editProject" value="${esc(m.project || '')}" list="projectList" autocomplete="off" aria-label="项目分类"></div>
      <div class="mfield"><label for="editLevel">级别</label>
        <select id="editLevel" aria-label="级别分类">
          ${['', '重要', '一般', '参考'].map((v) => `<option value="${v}"${(m.level || '') === v ? ' selected' : ''}>${v || '未分类'}</option>`).join('')}
        </select>
      </div>
      <button class="btn-sm primary" type="button" data-act="save-meta">保存修改</button>
      <span id="metaHint" class="saved"></span>
      <span class="vsep"></span>
      ${srcBadge(m)}
      ${minfo ? `<span class="minfo">${esc(minfo)}</span>` : ''}
      ${m.report_edited_at ? `<span class="edited-tag" title="AI 生成后又被人工修改过">纪要已人工修改 · ${esc(fmtWhen(m.report_edited_at))}</span>` : ''}
      ${m.transcript_edited_at ? `<span class="edited-tag" title="这份逐字稿被人工修改过">逐字稿已人工修改 · ${esc(fmtWhen(m.transcript_edited_at))}</span>` : ''}
    </div>
    ${notes.length ? `<div class="dh-note">${notes.join(' · ')}</div>` : ''}
    ${stateHtml}
    ${audioHtml}
  </header>`;

  /* 左栏：会议纪要 */
  let reportPane = '';
  if (m.report) {
    reportPane = `<section class="pane report-pane">
      <div class="phead">
        <h2>会议纪要</h2>
        ${m.report_edited_at ? '<span class="edited-tag">已人工修改</span>' : ''}
        <span class="spacer"></span>
        ${isText ? '<button class="btn-sm" type="button" data-act="resummarize">重新生成纪要</button>' : ''}
        ${reportVersionBtn(m)}
        ${editable ? '<button class="btn-sm" type="button" data-act="edit-report" id="editReportBtn">编辑纪要</button>' : ''}
      </div>
      <div class="pbody report-body">
        <div class="report" id="reportView">${mdRender(m.report)}</div>
      </div>
      <div class="pbody editor hidden" id="reportEdit">
        <textarea id="reportText" rows="18" spellcheck="false" placeholder="按 Markdown 写，# 是标题，- 是列表"></textarea>
        <div class="ai-bar" id="aiBar">
          <span class="ai-lock" title="AI 只接收并返回上方文本框里的纪要内容，不改其他字段，也不会自动保存">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>
            仅改写当前纪要文本
          </span>
          <input id="aiInput" class="ai-input" placeholder="例如：把“小明”改成“晓明”" autocomplete="off">
          <button class="btn-sm primary" id="aiGo" data-ai="go" type="button">AI 修改</button>
        </div>
        <div class="ai-chips">
          <button type="button" class="chip" data-ai="chip" data-ins="精简一下，去掉口语化的词">精简一下</button>
          <button type="button" class="chip" data-ai="chip" data-ins="改为更正式的书面语气">改为正式书面语气</button>
          <button type="button" class="chip" data-ai="chip" data-ins="修正错别字和同音字">修正错别字和同音字</button>
        </div>
        <div class="ai-alert block hidden" id="aiBlock"><span class="ic">⛔</span><div id="aiBlockMsg"></div></div>
        <div class="ai-alert warn hidden" id="aiWarn"><span class="ic">⚠️</span><div id="aiWarnMsg"></div></div>
        <div class="ai-pv hidden" id="aiPv">
          <div class="pv-head">
            <b>AI 建议</b>
            <span class="stat" id="pvStat"></span>
            <span class="right">
              <button class="btn-sm" data-ai="drop" type="button">放弃</button>
              <button class="btn-sm primary" data-ai="apply" type="button">应用到文本</button>
            </span>
          </div>
          <div class="diff" id="pvDiff"></div>
          <div class="ai-foot"><span id="pvNote">只改当前纪要的文字；应用后仍需点「保存纪要」才会保存。</span></div>
        </div>
        <div class="ai-alert ok hidden" id="aiDone"><span class="ic">✓</span><div id="aiDoneMsg"></div></div>
        <div class="editor-foot">
          <button class="btn-sm primary" type="button" data-act="save-report">保存纪要</button>
          <button class="btn-sm" type="button" data-act="cancel-edit">取消</button>
          <span>支持 Markdown：# 标题、- 列表、**粗体**、| 表格 |；清空一行再删掉就是删除该段。</span>
        </div>
      </div>
    </section>`;
  } else {
    reportPane = `<section class="pane report-pane">
      <div class="phead"><h2>会议纪要</h2><span class="spacer"></span></div>
      <div class="pbody"><div class="report-empty">${isFailed ? '纪要生成失败，暂无内容' : (statusText ? '纪要生成中，稍候自动刷新…' : '这次会议没有生成纪要')}</div></div>
    </section>`;
  }

  /* 右上：说话人 */
  let spkPane = '';
  if (spks.length) {
    let auto = {};
    try { auto = JSON.parse(m.spk_auto || '{}') || {}; } catch (e) { auto = {}; }
    let vpDebug = {};
    try { vpDebug = JSON.parse(m.vp_debug || '{}') || {}; } catch (e) { vpDebug = {}; }
    const vpOn = st.caps && st.caps.voiceprint;
    const vpProv = (st.caps && st.caps.vp_provider) || 'tencent';
    const vpProbeErr = (st.caps && st.caps.voiceprint_error) || '';
    const vpProbeBlocked = !!(st.caps && st.caps.voiceprint_ready === false);
    const vpErr = vpDebug.error || vpProbeErr;
    const vpBlocked = vpOn && (vpProbeBlocked || !!vpDebug.error);
    const vpQuota = /HasNoFreeAmount|no free amount/i.test(vpErr);
    const vpClosed = !vpQuota && /UserNotRegistered|unopened/i.test(vpErr);
    const tipText = vpOn
      ? (vpBlocked
        ? `云端按声音区分说话人；${vpProv === 'local' ? '本地声纹' : '声纹'}比对暂时不可用，无法跨会议自动认人（原因见下）。`
        : `云端按声音区分说话人；${vpProv === 'local' ? '声纹在本地比对（speech-lab）' : '声纹走腾讯云'}，命名一次就会记住这个人的声音，之后的会议会自动标上名字。`)
      : (vpProv === 'local'
        ? '云端按声音区分说话人。本地声纹服务未连接，声音记忆不可用，名字只按项目记住供下次选。'
        : '云端按声音区分说话人。未配置腾讯云 API 密钥，声音记忆不可用，名字只按项目记住供下次选。');
    let warn = '';
    if (vpBlocked && vpQuota) {
      warn = `<div class="spk-hint warn" style="margin-bottom:10px">
        <b>自动认人未生效：声纹比对没有可用额度。</b><br>
        报错 <code>${esc(vpErr)}</code>。注册接口不受限，声纹已经存进云端，
        但每次比对要扣额度，额度用尽后接口直接拒绝，所以只能手动填名字。<br>
        开通办法：腾讯云控制台 → 语音识别 → 声纹识别 → 购买资源包或开通后付费。
        办好后回到这里点「重新识别声纹」，历史会议会自动补上名字，无需重新注册。
      </div>`;
    } else if (vpBlocked && vpClosed) {
      warn = `<div class="spk-hint warn" style="margin-bottom:10px">
        <b>自动认人未生效：腾讯云声纹比对服务未开通。</b><br>
        报错 <code>${esc(vpErr)}</code>。声音能存进去（注册接口可用），但比对接口返回「服务未开通」。<br>
        开通办法：腾讯云 → 语音识别 → 声纹识别（说话人识别）→ 提交开通/工单申请，
        通过后回到这里点「重新识别声纹」，历史会议会自动补上名字，无需重新注册。
      </div>`;
    } else if (vpBlocked) {
      warn = `<div class="spk-hint warn" style="margin-bottom:10px">
        声纹比对调用失败：${esc(vpErr || '未知错误')}
      </div>`;
    }
    const rows = spks.map((k) => {
      const a = auto[String(k)];
      const near = (vpDebug.scores || {})[String(k)];
      let hint = '';
      if (a) {
        hint = `<div class="spk-hint">声纹自动匹配：${esc(a.name)} · 相似度 ${a.score}</div>`;
      } else if (vpDebug.skip) {
        hint = `<div class="spk-hint warn">${esc(vpDebug.skip)}，可点下方「重新识别声纹」再试</div>`;
      } else if (near && near.name) {
        hint = `<div class="spk-hint warn">最接近「${esc(near.name)}」· ${near.score} 分，低于阈值未自动命名</div>`;
      } else if (vpOn && !vpBlocked) {
        hint = '<div class="spk-hint warn">新面孔：起个名字建新分组，或从右侧选一个已有的人 / 预设姓名（保存后正式注册声纹模版）</div>';
      }
      const cur = String(sm[String(k)] || '').trim();
      const row = (a || cur)
        ? `<input data-spk="${k}" list="speakerList" value="${esc(cur)}" placeholder="填名字，如：李主任">`
        : `<input data-spk="${k}" list="speakerList" value="${esc(cur)}" placeholder="新名字，如：李主任">
           <span class="or">或</span>
           <select data-spkpick="${k}" title="从声纹库选一个人（可以是只有姓名的预设），保存时会把这段声音加成他的声纹模版">
             <option value="">从声纹库选择…</option>
           </select>`;
      return `<div class="spk-row${cur ? '' : ' unnamed'}">
        <input type="checkbox" class="pick" data-pick="${k}" title="勾选多个可合并为同一人">
        <span class="n">说话人${k + 1}</span>
        ${row}
      </div>${hint}`;
    }).join('');
    const unnamed = spks.filter((k) => !String(sm[String(k)] || '').trim()).length;
    const sumText = spks.map((k) => String(sm[String(k)] || '').trim() || `说话人${k + 1}`).join('、');
    const needRenumber = spks.some((k, i) => k !== i);
    spkPane = `<section class="pane spk-pane${unnamed ? ' has-unnamed' : ''}" id="spkPane">
      <div class="phead" id="spkHead">
        <h2>说话人</h2>
        <span class="count">${spks.length} 位</span>
        <span class="spk-sum" id="spkSum" title="${esc(sumText)}">${esc(sumText)}</span>
        <span class="spk-warn" id="spkWarn" role="status" title="有说话人还没指定姓名">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4l9 16H3z"/><path d="M12 10v4"/><circle cx="12" cy="17" r=".7" fill="currentColor" stroke="none"/></svg>
          <span class="spk-warn-txt" id="spkWarnTxt">${unnamed} 位未指定，请先指定说话人</span>
        </span>
        <span class="spacer"></span>
        <span class="phint" title="同一个人被拆成两个时，勾选这两行再点「合并选中」，编号会自动重排并从「说话人1」开始。">${spks.length > 1 ? '勾选两位以上可合并为同一人' : ''}</span>
        <button class="spk-toggle" type="button" id="spkToggle" aria-expanded="false" aria-controls="spkPane">
          <span class="t-open">${unnamed ? '展开指定' : '展开修改'}</span><span class="t-close">收起</span>
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 9l6 6 6-6"/></svg>
        </button>
      </div>
      <div class="pbody">
        <p class="ptip">${esc(tipText)}</p>
        ${warn}
        ${rows}
        <datalist id="speakerList"></datalist>
      </div>
      <div class="pfoot">
        <button class="btn-sm primary" type="button" data-act="save-spk">保存说话人</button>
        ${spks.length > 1 ? '<button class="btn-sm" type="button" data-act="merge-spk" disabled>合并选中</button>' : ''}
        ${needRenumber ? '<button class="btn-sm" type="button" data-act="renumber">整理编号</button>' : ''}
        ${vpOn && m.audio_file ? '<button class="btn-sm" type="button" data-act="vp-retry">重新识别声纹</button>' : ''}
        ${m.report ? '<button class="btn-sm" type="button" data-act="resummarize">按说话人重新生成纪要</button>' : ''}
      </div>
    </section>`;
  }

  /* 右下：逐字稿 / 导入原文 */
  let segPane = '';
  if (segs.length) {
    const rows = segs.map((s) => {
      if (s.kind === 'note') {
        return `<div class="seg"><div class="who"></div>`
          + `<div class="txt" style="color:var(--muted)">${esc(s.text)}</div></div>`;
      }
      return `<div class="seg">
        <div class="who"><span class="wn">${esc(speakerName(sm, s.spk))}</span><div class="tm"><span>${mmss(s.start)}</span>${segPlayBtn(s, !!m.audio_file)}</div></div>
        <div class="txt">${esc(s.text)}</div>
      </div>`;
    }).join('');
    segPane = `<section class="pane seg-pane">
      <div class="phead">
        <h2>${isText ? '导入原文' : '逐字稿'}</h2>
        <span class="count">${segs.length} ${isText ? '行' : '段'}</span>
        ${m.transcript_edited_at ? `<span class="edited-tag" title="这份内容被人工修改过 ${esc(fmtWhen(m.transcript_edited_at))}">已人工修改</span>` : ''}
        <span class="spacer"></span>
        ${editable ? `<button class="btn-sm" type="button" data-act="edit-transcript" id="editSegBtn">编辑${isText ? '原文' : '逐字稿'}</button>` : ''}
      </div>
      <div class="pbody" id="segView">${rows}</div>
      <div class="pbody editor hidden" id="segEdit"></div>
    </section>`;
  }

  const right = spkPane + segPane;
  const bodyHtml = `<div class="dbody${right ? '' : ' single'}">
    ${reportPane}
    ${right ? `<div class="rcol">${right}</div>` : ''}
  </div>`;
  const footHtml = `<footer class="dfoot">
    <span class="fnote">删除后无法恢复，录音、纪要与逐字稿会一并删除</span>
    <span class="spacer"></span>
    <button class="btn-sm danger" type="button" data-act="delete">删除这条记录</button>
  </footer>`;

  $('detailBody').innerHTML = headHtml + bodyHtml + footHtml;

  // 勾选两个以上说话人才能合并，按钮上直接显示选中数量
  const picks = [...document.querySelectorAll('#detailBody input[data-pick]')];
  const mergeBtn = document.querySelector('#detailBody [data-act="merge-spk"]');
  if (mergeBtn && picks.length) {
    const syncPick = () => {
      const n = picks.filter((el) => el.checked).length;
      mergeBtn.disabled = n < 2;
      mergeBtn.textContent = n >= 2 ? `合并选中（${n}）` : '合并选中';
    };
    picks.forEach((el) => el.addEventListener('change', syncPick));
    syncPick();
  }

  loadSpeakerOptions();
  bindDetailAudio();
  bindSegPlayback();
  bindSpkCollapse();
}

/* 电脑端详情：小窗紧凑模式下说话人折叠为一行摘要，点击展开浮层（方案 A） */
function syncSpkSummary() {
  const pane = $('spkPane');
  if (!pane) return;
  const inputs = [...pane.querySelectorAll('input[data-spk]')];
  if (!inputs.length) return;
  const names = inputs.map((inp) => {
    const row = inp.closest('.spk-row');
    const sel = row && row.querySelector('select[data-spkpick]');
    return inp.value.trim() || (sel ? sel.value.trim() : '');
  });
  const unnamed = names.filter((n) => !n).length;
  inputs.forEach((inp, i) => {
    const row = inp.closest('.spk-row');
    if (row) row.classList.toggle('unnamed', !names[i]);
  });
  pane.classList.toggle('has-unnamed', unnamed > 0);
  const sum = $('spkSum');
  if (sum) {
    const text = inputs.map((inp, i) => names[i] || `说话人${Number(inp.dataset.spk) + 1}`).join('、');
    sum.textContent = text;
    sum.title = text;
  }
  const warnTxt = $('spkWarnTxt');
  if (warnTxt) warnTxt.textContent = `${unnamed} 位未指定，请先指定说话人`;
  const tOpen = pane.querySelector('#spkToggle .t-open');
  if (tOpen) tOpen.textContent = unnamed > 0 ? '展开指定' : '展开修改';
}

function setSpkOpen(open) {
  const pane = $('spkPane');
  if (!pane) return;
  pane.classList.toggle('open', open);
  const tg = $('spkToggle');
  if (tg) tg.setAttribute('aria-expanded', open ? 'true' : 'false');
  if (open) {
    const pb = pane.querySelector('.pbody');
    if (pb) pb.scrollTop = 0;
  }
}

function bindSpkCollapse() {
  syncSpkSummary();
  const pane = $('spkPane');
  const head = $('spkHead');
  if (!pane || !head) return;
  head.addEventListener('click', (e) => {
    if (!document.documentElement.classList.contains('compact')) return;
    if (e.target.closest('input, select, textarea, a')) return;
    if (e.target.closest('button') && !e.target.closest('#spkToggle')) return;
    setSpkOpen(!pane.classList.contains('open'));
  });
}

/* 逐字稿逐行回放：每行旁边的小按钮把录音跳到这句的起始时间，播到结束时间自动停 */
function segPlayBtn(seg, hasAudio) {
  if (!hasAudio || seg.start == null || seg.end == null) return '';
  const a = Number(seg.start), b = Number(seg.end);
  if (!isFinite(a) || !isFinite(b) || b <= a) return '';
  return `<button class="seg-play" type="button" data-act="seg-play" data-start="${a}" data-end="${b}"`
    + ` title="播放这一句（${mmss(a)}–${mmss(b)}）" aria-label="播放这一句">`
    + '<svg class="ico-play" width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5.5v13l11-6.5z"/></svg>'
    + '<svg class="ico-pause" width="10" height="10" viewBox="0 0 24 24" fill="currentColor"><rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/></svg>'
    + '</button>';
}

function clearSegPlay() {
  st.segPlay = null;
  document.querySelectorAll('#detailBody .seg-play.on').forEach((b) => b.classList.remove('on'));
  document.querySelectorAll('#detailBody .seg.playing').forEach((r) => r.classList.remove('playing'));
}

function playSegLine(btn) {
  const audio = $('detailAudio');
  if (!audio) return;
  const start = Number(btn.dataset.start);
  const end = Number(btn.dataset.end);
  if (!isFinite(start) || !isFinite(end) || end <= start) return;
  // 再点一次正在播放的这一句 = 暂停
  if (st.segPlay && st.segPlay.btn === btn && !audio.paused) {
    audio.pause();
    clearSegPlay();
    return;
  }
  clearSegPlay();
  st.segPlay = { start, end, btn };
  btn.classList.add('on');
  const row = btn.closest('.seg');
  if (row) row.classList.add('playing');
  const begin = () => {
    try { audio.currentTime = Math.max(0, start); } catch (e) { /* ignore */ }
    const p = audio.play();
    if (p && p.catch) p.catch(() => clearSegPlay());
  };
  if (audio.readyState >= 1) begin();
  else {
    audio.addEventListener('loadedmetadata', begin, { once: true });
    try { audio.load(); } catch (e) { /* ignore */ }
  }
}

function bindSegPlayback() {
  const audio = $('detailAudio');
  if (!audio) return;
  audio.addEventListener('timeupdate', () => {
    const sp = st.segPlay;
    if (!sp) return;
    if (audio.currentTime >= sp.end - 0.03) {
      audio.pause();
      clearSegPlay();
    }
  });
  audio.addEventListener('pause', () => {
    // 手动暂停（系统播放器控件 / 顶部播放键）后清掉行高亮
    if (st.segPlay && audio.paused) clearSegPlay();
  });
  audio.addEventListener('ended', clearSegPlay);
}

/* 详情弹层顶部的自绘录音回放条：播放/暂停、进度、点击跳转 */
function bindDetailAudio() {
  const audio = $('detailAudio');
  if (!audio) return;
  const playBtn = $('audioPlay');
  const track = $('audioTrack');
  const bar = $('audioBar');
  const time = $('audioTime');
  const ico = $('playIco');
  const fallback = Number(st.current && st.current.duration) || 0;
  const total = () => (isFinite(audio.duration) && audio.duration > 0 ? audio.duration : fallback);
  const fmt = (sec) => {
    const t = Math.max(0, Math.floor(sec || 0));
    return `${String(Math.floor(t / 60)).padStart(2, '0')}:${String(t % 60).padStart(2, '0')}`;
  };
  const paint = () => {
    const tt = total();
    const cur = audio.currentTime || 0;
    if (time) time.textContent = `${fmt(cur)} / ${tt ? fmt(tt) : '--:--'}`;
    if (bar) bar.style.width = `${tt ? Math.max(4, Math.min(100, (cur / tt) * 100)) : 4}%`;
    if (ico) {
      ico.innerHTML = audio.paused
        ? '<path d="M8 5.5v13l11-6.5z"/>'
        : '<rect x="6" y="5" width="4" height="14" rx="1"/><rect x="14" y="5" width="4" height="14" rx="1"/>';
    }
  };
  ['loadedmetadata', 'timeupdate', 'play', 'pause', 'ended'].forEach((ev) => audio.addEventListener(ev, paint));
  if (playBtn) {
    playBtn.addEventListener('click', () => {
      if (audio.paused) audio.play().catch(() => {});
      else audio.pause();
    });
  }
  if (track) {
    track.addEventListener('click', (e) => {
      const tt = total();
      if (!tt) return;
      clearSegPlay();
      const r = track.getBoundingClientRect();
      const ratio = Math.min(1, Math.max(0, (e.clientX - r.left) / r.width));
      try { audio.currentTime = ratio * tt; } catch (err) { /* ignore */ }
      paint();
    });
  }
  paint();
}

function renderDetail(m) {
  clearSegPlay();
  if (IS_WEB) { renderDetailWeb(m); return; }
  $('detailHeading').textContent = m.title;
  let sm = {};
  try { sm = JSON.parse(m.speaker_map || '{}') || {}; } catch (e) { sm = {}; }
  const segs = groupSegments(m.segments || []);
  const spks = [...new Set((m.segments || []).filter((s) => s.spk != null).map((s) => s.spk))].sort((a, b) => a - b);

  // 只有处理结束（或失败）的记录才允许人工校对：识别/生成中会被后台覆盖，边录边传还会错位
  const editable = m.status === 'done' || m.status === 'failed';

  const statusText = {
    recording: '这段录音还没结束（可能中途关掉了页面）。可以点下方「结束并生成纪要」继续处理。',
    pending: '已提交，排队中…',
    transcribing: '正在转写（云端识别中）…',
    summarizing: '正在生成结构化纪要…',
  }[m.status] || '';

  let html = '';

  const src = srcOf(m);
  /* 基本信息（可编辑） */
  html += `
    <div class="filters">
      <div><label>会议标题</label><input id="editTitle" value="${esc(m.title)}"></div>
    </div>
    <div class="filters" style="margin-top:2px">
      <div><label>项目分类</label><input id="editProject" value="${esc(m.project || '')}" list="projectList"></div>
      <div><label>级别分类</label>
        <select id="editLevel">
          ${['', '重要', '一般', '参考'].map((v) => `<option value="${v}"${(m.level || '') === v ? ' selected' : ''}>${v || '未分类'}</option>`).join('')}
        </select>
      </div>
    </div>
    <div class="row" style="margin-top:12px">
      <button class="btn-sm primary" data-act="save-meta">保存修改</button>
      <span id="metaHint" style="font-size:12px;color:var(--ok)"></span>
    </div>`;

  /* 来源标识：本系统 / 腾讯会议 / 语音导入 / 文本导入 */
  let srcExtra = '';
  if (src === 'tmeet') {
    srcExtra = ' · 元宝纪要' + (m.source_ref ? `（会议号 ${esc(m.source_ref)}）` : '')
      + (m.parties ? ` · 参会：${esc(m.parties)}` : '');
  } else if (m.source_ref) {
    srcExtra = ` · 来自 ${esc(m.source_ref)}`;
  }
  html += `<div style="margin-top:14px;font-size:12px;color:var(--muted);line-height:1.7">
    来源 ${srcBadge(m)}${srcExtra}
    ${src === 'tmeet' ? '<br>该记录由腾讯会议 AI 生成，不含逐字稿，也不能用本地模型重新生成。' : ''}
    ${src === 'text' ? '<br>该记录由导入文本整理而成，没有录音；可随时按原文重新生成纪要。' : ''}
  </div>`;

  /* 状态提示（failed 没有 statusText，但必须显示失败原因） */
  if (statusText || m.status === 'failed') {
    const isFailed = m.status === 'failed';
    html += `<div class="divider"></div>
      <div style="font-size:13px;color:${isFailed ? 'var(--danger)' : 'var(--muted)'}">
        ${isFailed ? '处理失败：' + esc(m.error || '') : esc(statusText)}
      </div>`;
    if ((m.status === 'recording' || isFailed) && src !== 'text') {
      const label = m.audio_file ? '重新处理音频' : '结束并生成纪要';
      html += `<div class="row" style="margin-top:10px">
        <button class="btn-sm" data-act="finish">${label}</button>
      </div>`;
    } else if (isFailed && src === 'text') {
      html += `<div class="row" style="margin-top:10px">
        <button class="btn-sm primary" data-act="resummarize">重新生成纪要</button>
      </div>`;
    }
  }

  /* 录音回放与下载 */
  if (m.audio_file) {
    const src = `${BASE}media/${encodeURIComponent(m.audio_file)}`;
    html += `<div class="divider"></div>
      <label>录音回放</label>
      <audio id="detailAudio" controls preload="metadata" src="${src}"></audio>
      <div class="row wrap" style="margin-top:6px">
        <a class="btn-sm" href="${src}?download=1" download>下载录音</a>
        ${m.report ? '<button class="btn-sm" data-act="dl-report">下载会议纪要</button>' : ''}
        ${m.transcript ? '<button class="btn-sm" data-act="dl-transcript">下载逐字稿</button>' : ''}
      </div>`;
  }

  /* 纪要（可人工校对：改错别字、删多余段落） */
  if (m.report) {
    html += `<div class="divider"></div>
      <div class="sec-head">
        <h2>会议纪要</h2>
        ${reportVersionBtn(m)}
        ${editable ? '<button class="btn-sm" data-act="edit-report">编辑纪要</button>' : ''}
        ${m.report_edited_at ? `<span class="edited-tag" title="AI 生成后又被人工修改过">已人工修改 ${fmtWhen(m.report_edited_at)}</span>` : ''}
      </div>
      <div class="report" id="reportView">${mdRender(m.report)}</div>
      <div id="reportEdit" class="hidden">
        <textarea id="reportText" rows="18" spellcheck="false" placeholder="按 Markdown 写，# 是标题，- 是列表"></textarea>

        <div class="ai-bar" id="aiBar">
          <span class="ai-lock" title="AI 只接收并返回上方文本框里的纪要内容，不改其他字段，也不会自动保存">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/></svg>
            仅改写当前纪要文本
          </span>
          <input id="aiInput" class="ai-input" placeholder="例如：把“小明”改成“晓明”" autocomplete="off">
          <button class="btn-sm primary" id="aiGo" data-ai="go" type="button">AI 修改</button>
        </div>
        <div class="ai-chips">
          <button type="button" class="chip" data-ai="chip" data-ins="精简一下，去掉口语化的词">精简一下</button>
          <button type="button" class="chip" data-ai="chip" data-ins="改为更正式的书面语气">改为正式书面语气</button>
          <button type="button" class="chip" data-ai="chip" data-ins="修正错别字和同音字">修正错别字和同音字</button>
        </div>
        <div class="ai-alert block hidden" id="aiBlock"><span class="ic">⛔</span><div id="aiBlockMsg"></div></div>
        <div class="ai-alert warn hidden" id="aiWarn"><span class="ic">⚠️</span><div id="aiWarnMsg"></div></div>
        <div class="ai-pv hidden" id="aiPv">
          <div class="pv-head">
            <b>AI 建议</b>
            <span class="stat" id="pvStat"></span>
            <span class="right">
              <button class="btn-sm" data-ai="drop" type="button">放弃</button>
              <button class="btn-sm primary" data-ai="apply" type="button">应用到文本</button>
            </span>
          </div>
          <div class="diff" id="pvDiff"></div>
          <div class="ai-foot"><span id="pvNote">只改当前纪要的文字；应用后仍需点「保存纪要」才会保存。</span></div>
        </div>
        <div class="ai-alert ok hidden" id="aiDone"><span class="ic">✓</span><div id="aiDoneMsg"></div></div>

        <div class="row wrap" style="margin-top:10px">
          <button class="btn-sm primary" data-act="save-report">保存纪要</button>
          <button class="btn-sm" data-act="cancel-edit">取消</button>
          <span style="font-size:12px;color:var(--muted)">支持 Markdown：# 标题、- 列表、**粗体**、| 表格 |；清空一行再删掉就是删除该段。</span>
        </div>
      </div>`;
  }

  /* 没有录音的记录（文本导入 / 腾讯会议）操作区单独给一份 */
  if (!m.audio_file) {
    const dl = m.report ? '<button class="btn-sm" data-act="dl-report">下载会议纪要</button>' : '';
    if (src === 'text') {
      html += `<div class="row wrap" style="margin-top:10px">${dl}
        ${m.transcript ? '<button class="btn-sm" data-act="dl-transcript">下载原文</button>' : ''}
        <button class="btn-sm" data-act="resummarize">重新生成纪要</button>
      </div>`;
    } else if (dl) {
      html += `<div class="row wrap" style="margin-top:10px">${dl}</div>`;
    }
  }

  /* 说话人 */
  if (spks.length) {
    let auto = {};
    try { auto = JSON.parse(m.spk_auto || '{}') || {}; } catch (e) { auto = {}; }
    let vpDebug = {};
    try { vpDebug = JSON.parse(m.vp_debug || '{}') || {}; } catch (e) { vpDebug = {}; }
    const vpOn = st.caps && st.caps.voiceprint;
    const vpProv = (st.caps && st.caps.vp_provider) || 'tencent';
    const vpProbeErr = (st.caps && st.caps.voiceprint_error) || '';
    const vpProbeBlocked = !!(st.caps && st.caps.voiceprint_ready === false);
    const vpErr = vpDebug.error || vpProbeErr;
    const vpBlocked = vpOn && (vpProbeBlocked || !!vpDebug.error);
    const vpQuota = /HasNoFreeAmount|no free amount/i.test(vpErr);
    const vpClosed = !vpQuota && /UserNotRegistered|unopened/i.test(vpErr);
    html += `<div class="divider"></div>
      <h2 style="font-size:15px;margin:0 0 10px">说话人</h2>
      <div style="font-size:12px;color:var(--muted);margin-bottom:10px">
        ${vpOn
          ? (vpBlocked
            ? `云端按声音区分说话人；${vpProv === 'local' ? '本地声纹' : '声纹'}比对暂时不可用，无法跨会议自动认人（原因见下）。`
            : `云端按声音区分说话人；${vpProv === 'local' ? '声纹在本地比对（speech-lab）' : '声纹走腾讯云'}，命名一次就会记住这个人的声音，之后的会议会自动标上名字。`)
          : (vpProv === 'local'
            ? '云端按声音区分说话人。本地声纹服务未连接，声音记忆不可用，名字只按项目记住供下次选。'
            : '云端按声音区分说话人。未配置腾讯云 API 密钥，声音记忆不可用，名字只按项目记住供下次选。')}
      </div>`;
    if (vpBlocked && vpQuota) {
      html += `<div class="spk-hint warn" style="margin-bottom:10px">
        <b>自动认人未生效：声纹比对没有可用额度。</b><br>
        报错 <code>${esc(vpErr)}</code>。注册接口不受限，声纹已经存进云端，
        但每次比对要扣额度，额度用尽后接口直接拒绝，所以只能手动填名字。<br>
        开通办法：腾讯云控制台 → 语音识别 → 声纹识别 → 购买资源包或开通后付费。
        办好后回到这里点「重新识别声纹」，历史会议会自动补上名字，无需重新注册。
      </div>`;
    } else if (vpBlocked && vpClosed) {
      html += `<div class="spk-hint warn" style="margin-bottom:10px">
        <b>自动认人未生效：腾讯云声纹比对服务未开通。</b><br>
        报错 <code>${esc(vpErr)}</code>。声音能存进去（注册接口可用），但比对接口返回「服务未开通」。<br>
        开通办法：腾讯云 → 语音识别 → 声纹识别（说话人识别）→ 提交开通/工单申请，
        通过后回到这里点「重新识别声纹」，历史会议会自动补上名字，无需重新注册。
      </div>`;
    } else if (vpBlocked) {
      html += `<div class="spk-hint warn" style="margin-bottom:10px">
        声纹比对调用失败：${esc(vpErr || '未知错误')}
      </div>`;
    }
    html += spks.map((k) => {
      const a = auto[String(k)];
      const near = (vpDebug.scores || {})[String(k)];
      let hint = '';
      if (a) {
        hint = `<div class="spk-hint">声纹自动匹配：${esc(a.name)} · 相似度 ${a.score}</div>`;
      } else if (vpDebug.skip) {
        hint = `<div class="spk-hint warn">${esc(vpDebug.skip)}，可点下方「重新识别声纹」再试</div>`;
      } else if (near && near.name) {
        hint = `<div class="spk-hint warn">最接近「${esc(near.name)}」· ${near.score} 分，低于阈值未自动命名</div>`;
      } else if (vpOn && !vpBlocked) {
        hint = '<div class="spk-hint warn">新面孔：起个名字建新分组，或从右侧选一个已有的人 / 预设姓名（保存后正式注册声纹模版）</div>';
      }
      const cur = sm[String(k)] || '';
      // 未匹配到声纹库的说话人给两个互斥入口：起个新名字（建新分组），
      // 或者从已有声纹库里挑一个人（给那个分组追加一份模版）。
      const row = (a || cur)
        ? `<input data-spk="${k}" list="speakerList" value="${esc(cur)}" placeholder="填名字，如：李主任">`
        : `<input data-spk="${k}" list="speakerList" value="${esc(cur)}" placeholder="新名字，如：李主任">
           <span class="or">或</span>
           <select data-spkpick="${k}" title="从声纹库选一个人（可以是只有姓名的预设），保存时会把这段声音加成他的声纹模版">
             <option value="">从声纹库选择…</option>
           </select>`;
      return `<div class="spk-row">
        <input type="checkbox" data-pick="${k}" title="勾选多个可合并为同一人">
        <span class="n">说话人${k + 1}</span>
        ${row}
      </div>${hint}`;
    }).join('');
    const needRenumber = spks.some((k, i) => k !== i);
    html += `<datalist id="speakerList"></datalist>
      <div class="row wrap" style="margin-top:10px">
        <button class="btn-sm primary" data-act="save-spk">保存说话人</button>
        ${spks.length > 1 ? '<button class="btn-sm" data-act="merge-spk">合并选中</button>' : ''}
        ${needRenumber ? '<button class="btn-sm" data-act="renumber">整理编号</button>' : ''}
        ${vpOn && m.audio_file ? '<button class="btn-sm" data-act="vp-retry">重新识别声纹</button>' : ''}
        ${m.report ? '<button class="btn-sm" data-act="resummarize">按说话人重新生成纪要</button>' : ''}
      </div>
      ${spks.length > 1 ? '<div class="spk-hint" style="margin-top:6px">同一个人被拆成两个时，勾选这两行再点「合并选中」，编号会自动重排并从「说话人1」开始。</div>' : ''}`;
  }

  /* 逐字稿 / 导入原文（可人工校对：逐段改错别字、删掉不需要的段落） */
  if (segs.length) {
    const isText = src === 'text';
    const rows = segs.map((s) => {
      if (s.kind === 'note') {
        return `<div class="seg"><div class="who"></div>`
          + `<div class="txt" style="color:var(--muted)">${esc(s.text)}</div></div>`;
      }
      return `<div class="seg">
        <div class="who"><span class="wn">${esc(speakerName(sm, s.spk))}</span><div class="tm"><span>${mmss(s.start)}</span>${segPlayBtn(s, !!m.audio_file)}</div></div>
        <div class="txt">${esc(s.text)}</div>
      </div>`;
    }).join('');
    html += `<div class="divider"></div>
      <details ${m.report ? '' : 'open'} id="segBox">
        <summary>${isText ? '查看导入原文' : '查看逐字稿'}（${segs.length} ${isText ? '行' : '段'}）${
          m.transcript_edited_at
            ? ` <span class="edited-tag" title="这份内容被人工修改过 ${esc(fmtWhen(m.transcript_edited_at))}">已人工修改</span>`
            : ''}</summary>
        ${editable ? `<div class="row wrap" id="segTool" style="margin:10px 0 0">
          <button class="btn-sm" data-act="edit-transcript">编辑${isText ? '原文' : '逐字稿'}</button>
          <span style="font-size:12px;color:var(--muted)">可以逐段改错别字、删掉不需要的段落；录音与说话人不受影响。</span>
        </div>` : ''}
        <div id="segView" style="margin-top:8px">${rows}</div>
        <div id="segEdit" class="hidden"></div>
      </details>`;
  }

  /* 删除 */
  html += `<div class="divider"></div>
    <button class="btn-sm danger" data-act="delete">删除这条记录</button>`;

  $('detailBody').innerHTML = html;

  // 勾选两个以上说话人才能合并，按钮上直接显示选中数量
  const picks = [...document.querySelectorAll('#detailBody input[data-pick]')];
  const mergeBtn = document.querySelector('#detailBody [data-act="merge-spk"]');
  if (mergeBtn && picks.length) {
    const syncPick = () => {
      const n = picks.filter((el) => el.checked).length;
      mergeBtn.disabled = n < 2;
      mergeBtn.textContent = n >= 2 ? `合并选中（${n}）` : '合并选中';
    };
    picks.forEach((el) => el.addEventListener('change', syncPick));
    syncPick();
  }

  // 载入本人声纹库里的人名，供输入框联想（1.5.0 起按登录账号存，不分项目）
  loadSpeakerOptions();
  bindSegPlayback();
}

/* 详情页临时提示（几秒后自己消失）；桌面版弹层里直接走底部浮层，避免插进弹窗顶部破坏布局 */
function flashNote(text, ms) {
  if (IS_WEB) { toast(text, ms || 6000); return; }
  const body = $('detailBody');
  if (!body) return;
  const tip = document.createElement('div');
  tip.className = 'rt-note';
  tip.textContent = text;
  body.prepend(tip);
  setTimeout(() => tip.remove(), ms || 6000);
}

/* 需要一直留在详情里的说明（重写纪要中等）；桌面版同样用底部浮层提示 */
function detailStickyNote(text) {
  if (IS_WEB) { toast(text, 12000); return; }
  const body = $('detailBody');
  if (!body) return;
  const tip = document.createElement('div');
  tip.className = 'rt-note';
  tip.textContent = text;
  body.prepend(tip);
}

/* 逐字稿编辑：按「识别行」逐段给文本框，可改字、可整段删除。
   行的下标和后端 parse_transcript_lines 一致，保存只发改动过的那几行。 */
function openSegEditor() {
  const m = st.current;
  const box = $('segEdit');
  const view = $('segView');
  if (!m || !box || !view) return;
  const segs = m.segments || [];
  const sm = parseMap(m);
  const segBox = $('segBox');
  if (segBox) segBox.open = true;

  box.innerHTML = segs.map((s, i) => {
    const who = s.spk == null ? '非发言行' : speakerName(sm, s.spk);
    const tm = s.start == null ? '' : mmss(s.start);
    return `<div class="seg-edit" data-i="${i}">
      <div class="se-head">
        <span class="se-who">${esc(who)}</span>
        ${tm ? `<span class="se-tm">${tm}</span>` : ''}
        <button class="btn-xs danger se-del">删除这段</button>
      </div>
      <textarea rows="2" spellcheck="false"></textarea>
    </div>`;
  }).join('');

  box.querySelectorAll('.seg-edit').forEach((row) => {
    const i = Number(row.dataset.i);
    const ta = row.querySelector('textarea');
    const text = String((segs[i] || {}).text || '');
    ta.value = text;
    if (IS_WEB) {
      // 电脑端按实际内容撑高（右栏较窄，固定 300px 或按字数估算都不准）
      ta.rows = 1;
      ta.addEventListener('input', () => segAutoGrow(ta));
    } else {
      // 先按字数给个大致高度，长段落不用每条都拖
      const lines = Math.min(9, Math.max(2, Math.ceil(text.length / 40)));
      ta.rows = lines;
    }
    const del = row.querySelector('.se-del');
    del.addEventListener('click', () => {
      const on = row.classList.toggle('del');
      del.textContent = on ? '撤销删除' : '删除这段';
      ta.disabled = on;
    });
  });

  box.insertAdjacentHTML('beforeend', `
    <div class="row wrap" style="margin-top:10px">
      <button class="btn-sm primary" data-act="save-transcript">保存逐字稿</button>
      <button class="btn-sm" data-act="cancel-edit">取消</button>
      <span style="font-size:12px;color:var(--muted)">
        按识别行展开（平时显示时，同一人连续说的话会合并成一段）。点「删除这段」整段去掉，
        再点一次撤销；把文字清空也等于删除。时间戳与说话人保留，录音回放和声纹都不受影响。
      </span>
    </div>`);

  view.classList.add('hidden');
  box.classList.remove('hidden');
  if (IS_WEB) {
    // 必须等容器可见后再量高度，否则 scrollHeight 为 0
    box.querySelectorAll('.seg-edit textarea').forEach(segAutoGrow);
  }
  const tool = $('segTool');
  if (tool) tool.classList.add('hidden');   // 编辑中不再显示「编辑」按钮，免得点第二次丢掉改动
  st.editing = 'transcript';
}

/* 电脑端逐字稿编辑框随内容自动撑高，最高 240px 后改为内部滚动 */
function segAutoGrow(ta) {
  ta.style.height = 'auto';
  const h = Math.min(240, Math.max(36, ta.scrollHeight));
  ta.style.height = h + 'px';
  ta.style.overflowY = ta.scrollHeight > 240 ? 'auto' : 'hidden';
}

async function loadSpeakerOptions() {
  try {
    const names = await api('api/speakers');
    const dl = $('speakerList');
    if (dl) dl.innerHTML = (names || []).map((n) => `<option value="${esc(n)}"></option>`).join('');
  } catch (e) { /* ignore */ }
  // 「从声纹库选择」下拉：带模版数，方便知道这个人已经有几份样本
  try {
    const groups = await api('api/speaker-groups');
    const opts = (groups || []).map((g) => {
      const n = Number(g.templates || 0);
      const pre = Number(g.presets || 0) > 0;
      const tag = n ? `（${n} 个模版）` : (pre ? '（预设姓名）' : '（暂无模版）');
      return `<option value="${esc(g.name)}">${esc(g.name)}${tag}</option>`;
    }).join('');
    document.querySelectorAll('#detailBody select[data-spkpick]').forEach((sel) => {
      const keep = sel.value;
      sel.innerHTML = '<option value="">从声纹库选择…</option>' + opts;
      sel.value = keep;
    });
  } catch (e) { /* ignore */ }
}

/* 新名字与「从声纹库选择」互斥：动了一个就清空另一个 */
$('detailBody').addEventListener('input', (e) => {
  const inp = e.target.closest('input[data-spk]');
  if (!inp) return;
  const row = inp.closest('.spk-row');
  const sel = row && row.querySelector('select[data-spkpick]');
  if (sel && inp.value.trim()) sel.value = '';
  if (IS_WEB) syncSpkSummary();
});
$('detailBody').addEventListener('change', (e) => {
  const sel = e.target.closest('select[data-spkpick]');
  if (!sel) return;
  const row = sel.closest('.spk-row');
  const inp = row && row.querySelector('input[data-spk]');
  if (inp && sel.value) inp.value = '';
  if (IS_WEB) syncSpkSummary();
});
$('detailBody').addEventListener('keydown', (e) => {
  if (e.target && e.target.id === 'aiInput' && e.key === 'Enter' && !e.isComposing) {
    e.preventDefault();
    aiAsk();
  }
});

/* 详情区事件委托 */
$('detailBody').addEventListener('click', async (e) => {
  const aiEl = e.target.closest('[data-ai]');
  if (aiEl) { await aiClick(aiEl); return; }
  const btn = e.target.closest('[data-act]');
  if (!btn) return;
  const act = btn.dataset.act;
  const id = st.currentId;

  if (act === 'close-detail') { closeDetail(); return; }
  if (act === 'seg-play') { playSegLine(btn); return; }
  if (act === 'report-versions') { openReportVersions(); return; }

  if (act === 'save-meta') {
    btn.disabled = true;
    try {
      const m = await api(`api/meetings/${id}/update`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          title: $('editTitle').value.trim(),
          project: $('editProject').value.trim(),
          level: $('editLevel').value,
        }),
      });
      st.current = m;
      renderDetail(m);
      $('metaHint').textContent = '已保存';
      addProjectOption(m.project);
      await loadList();
      setTimeout(() => { const h = $('metaHint'); if (h) h.textContent = ''; }, 2000);
    } catch (err) {
      alert('保存失败：' + err.message);
    } finally {
      btn.disabled = false;
    }
    return;
  }

  if (act === 'edit-report') {
    if (st.editing === 'report') {   // 再次点击 = 取消编辑
      st.editing = '';
      renderDetail(st.current);
      return;
    }
    const view = $('reportView');
    const box = $('reportEdit');
    const ta = $('reportText');
    if (!view || !box || !ta) return;
    aiEdit.busy = false;
    aiEdit.pending = null;
    aiEdit.undo = [];
    aiEdit.lastIns = '';
    ta.value = st.current.report || '';
    view.classList.add('hidden');
    box.classList.remove('hidden');
    st.editing = 'report';
    btn.textContent = '取消编辑';
    // 长纪要给个够用的高度，省得一开始就在小框里滚
    aiAutoSize(ta);
    ta.setSelectionRange(0, 0);
    ta.scrollTop = 0;
    ta.focus({ preventScroll: true });
    return;
  }

  if (act === 'save-report') {
    const ta = $('reportText');
    if (!ta) return;
    const text = (ta.value || '').trim();
    if (!text) {
      alert('纪要不能存成空的；如果不想要这份纪要，先点「取消」。');
      return;
    }
    // 应用了 AI 修改再保存的，记成「AI 编辑」并把指令一起记入版本记录
    const body = { report: text };
    if (aiEdit.lastIns) {
      body.report_source = 'ai_edit';
      body.report_note = String(aiEdit.lastIns).slice(0, 80);
    }
    btn.disabled = true;
    btn.textContent = '保存中…';
    try {
      const m = await api(`api/meetings/${id}/update`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      st.editing = '';
      aiEdit.lastIns = '';
      st.current = m;
      renderDetail(m);
      const v = Number(m.report_version || 0);
      flashNote(`纪要已保存（${v ? `第 v${v} 版` : '人工修改'}）。下载会议纪要拿到的也是这一版；可在「版本记录」里查看历史或回退。`);
    } catch (err) {
      alert('保存失败：' + err.message);
      btn.disabled = false;
      btn.textContent = '保存纪要';
    }
    return;
  }

  if (act === 'edit-transcript') {
    if (st.editing === 'transcript') {   // 再次点击 = 取消编辑
      st.editing = '';
      renderDetail(st.current);
      return;
    }
    openSegEditor();
    btn.textContent = '取消编辑';
    return;
  }

  if (act === 'save-transcript') {
    const rows = [...document.querySelectorAll('#segEdit .seg-edit')];
    const segs = st.current.segments || [];
    const edits = [];
    rows.forEach((row) => {
      const i = Number(row.dataset.i);
      const ta = row.querySelector('textarea');
      const orig = String((segs[i] || {}).text || '').trim();
      const text = ((ta && ta.value) || '').trim();
      if (row.classList.contains('del') || !text) {
        if (orig) edits.push({ i, del: true });
        return;
      }
      if (text !== orig) edits.push({ i, text });
    });
    if (!edits.length) {
      flashNote('没有改动，不用保存。');
      return;
    }
    if (rows.length && edits.filter((e) => e.del).length === rows.length) {
      if (!confirm('这样会把整份逐字稿清空（纪要还在，但之后无法按原文重新生成）。确定？')) return;
    }
    const gone = edits.filter((e) => e.del).length;
    const kept = edits.length - gone;
    btn.disabled = true;
    btn.textContent = '保存中…';
    try {
      const m = await api(`api/meetings/${id}/update`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ transcript_edits: edits }),
      });
      st.editing = '';
      st.current = m;
      renderDetail(m);
      flashNote(`逐字稿已保存：改 ${kept} 段、删 ${gone} 段。`
        + (m.report && (kept + gone)
          ? ' 纪要是按修改前的内容生成的，需要的话点上面「重新生成纪要」按新逐字稿重写一遍。' : ''),
      10000);
    } catch (err) {
      alert('保存失败：' + err.message);
      btn.disabled = false;
      btn.textContent = '保存逐字稿';
    }
    return;
  }

  if (act === 'cancel-edit') {
    st.editing = '';
    renderDetail(st.current);
    return;
  }

  if (act === 'vp-retry') {
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = '识别中…';
    try {
      const m = await api(`api/meetings/${id}/vp-retry`, { method: 'POST' });
      st.current = m;
      renderDetail(m);
      const dbg = (() => { try { return JSON.parse(m.vp_debug || '{}') || {}; } catch (e) { return {}; } })();
      let hit = {};
      try { hit = JSON.parse(m.spk_auto || '{}') || {}; } catch (e) { hit = {}; }
      let msg;
      if (Object.keys(hit).length) {
        msg = '声纹匹配成功：' + Object.values(hit).map((v) => `${v.name}（${v.score} 分）`).join('、');
      } else if (dbg.error) {
        msg = '声纹识别失败：' + dbg.error;
      } else {
        msg = '没有匹配到已登记的声音（相似度未达阈值，已显示最接近的候选）';
      }
      flashNote(msg, 9000);
      if (m.rewriting) {
        detailStickyNote('正在按识别出的名字重写纪要，稍等几秒…');
        clearInterval(st.poll);
        st.poll = setInterval(pollDetail, 4000);
      }
    } catch (err) {
      alert('识别失败：' + err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = old;
    }
    return;
  }

  if (act === 'merge-spk' || act === 'renumber') {
    const isMerge = act === 'merge-spk';
    let picked = [];
    if (isMerge) {
      picked = [...document.querySelectorAll('#detailBody input[data-pick]')]
        .filter((el) => el.checked).map((el) => el.dataset.pick);
      if (picked.length < 2) {
        alert('请先勾选要合并的说话人（同一个人被拆成了两行）');
        return;
      }
      const names = picked.map((k) => `说话人${Number(k) + 1}`).join('、');
      if (!confirm(`把 ${names} 合并成「说话人${Number(picked[0]) + 1}」？\n\n`
        + '合并后会重排编号，并自动重新生成纪要。')) return;
    } else if (!confirm('把说话人编号整理成「说话人1、2、3…」？\n\n会自动重新生成纪要。')) {
      return;
    }
    btn.disabled = true;
    try {
      const m = await api(`api/meetings/${id}/merge-speakers`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(isMerge ? { sources: picked, target: picked[0] } : { sources: [] }),
      });
      st.current = m;
      renderDetail(m);
      await loadList();
      detailStickyNote(isMerge
        ? '已合并，正在重排编号并重写纪要，稍等几秒…'
        : '编号已整理，正在重写纪要，稍等几秒…');
      clearInterval(st.poll);
      st.poll = setInterval(pollDetail, 4000);
    } catch (err) {
      alert('操作失败：' + err.message);
    } finally {
      btn.disabled = false;
    }
    return;
  }

  if (act === 'save-spk') {
    let orig = {};
    try { orig = JSON.parse((st.current && st.current.speaker_map) || '{}') || {}; } catch (e) { orig = {}; }
    const map = {};
    // 只把「人工动过」的说话人报给后端入库：新起的名字（mode=new，库里没有才建组）、
    // 从声纹库选的人（mode=pick，给那个分组追加模版）。自动命中的行原样带过去，
    // 后端不会给他加模版——都能认出来了，再存一份只是白占云端名额。
    const enroll = {};
    document.querySelectorAll('#detailBody input[data-spk]').forEach((inp) => {
      const v = inp.value.trim();
      const k = inp.dataset.spk;
      if (!v) return;
      map[k] = v;
      if (v !== String(orig[k] || '')) enroll[k] = { name: v, mode: 'new' };
    });
    // 从声纹库挑的那一列（与输入框互斥，同一个说话人只会有一个来源）
    document.querySelectorAll('#detailBody select[data-spkpick]').forEach((sel) => {
      const v = (sel.value || '').trim();
      const k = sel.dataset.spkpick;
      if (!v) return;
      map[k] = v;
      enroll[k] = { name: v, mode: 'pick' };
    });
    btn.disabled = true;
    try {
      const m = await api(`api/meetings/${id}/update`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ speaker_map: map, speaker_enroll: enroll }),
      });
      st.current = m;
      renderDetail(m);
      await loadList();
      if (m.rewriting) {
        detailStickyNote('说话人已保存，正在按新名字重写纪要，稍等几秒…');
        clearInterval(st.poll);
        st.poll = setInterval(pollDetail, 4000);
      } else if (st.caps && st.caps.voiceprint) {
        let tipText = '';
        let dbg = {};
        try { dbg = JSON.parse(m.vp_debug || '{}') || {}; } catch (e) { dbg = {}; }
        const notOpened = /UserNotRegistered|unopened|HasNoFreeAmount|no free amount/i.test(dbg.error || '')
          || (st.caps && st.caps.voiceprint_ready === false);
        const ve = m.vp_enroll;
        if (!ve) {
          // 只改了自动认出的名字，或只改了个没名字的：这次没有任何人需要入库
          tipText = '已保存。自动认出的人不会重复加模版；要给某个人补一份声音，'
            + '清空那一行的名字，再用右侧「从声纹库选择」选他。';
        } else if (ve.full) {
          tipText = '已保存，但云端声纹分组已满（最多 20 个），这段声音没能入库：'
            + '请到后台「声纹库」删掉不用的模版后再保存一次。';
        } else if (ve.ok) {
          tipText = `已保存。这段声音作为新模版进了声纹库（本次新增 ${ve.ok} 份），`
            + '同名的多份模版会一起比对，之后的会议更容易认出他。';
        } else if (ve.last) {
          tipText = '已保存，但这段声音没入库：' + ve.last;
        } else if (ve.skip) {
          tipText = '已保存。这个人本次的声音之前已经入过库，没有重复注册。';
        } else {
          tipText = notOpened
            ? '已保存，声音也注册到云端了。但声纹比对当前不可用（原因见上方提示），恢复后点「重新识别声纹」即可。'
            : '已保存。这段声音已作为模版存进声纹库（同名的多份模版会一起比对），之后的会议更容易认出他。';
        }
        flashNote(tipText, 8000);
        // 同一句话浮在屏幕底部再说一次：详情页滚到说话人区时看不见顶部提示，
        // 「到底有没有入库」正是最容易漏掉的信息
        let brief = '';
        if (ve && ve.full) brief = `声纹没入库：云端分组已满（${20} 个上限）`;
        else if (ve && ve.ok) brief = `声纹已入库：本次新增 ${ve.ok} 份模版`;
        else if (ve && ve.last) brief = `声纹没入库：${ve.last}`;
        else if (ve && ve.skip) brief = '本次未新增模版（这个人这场已经入过库）';
        if (brief) toast(brief);
      }
    } catch (err) {
      alert('保存失败：' + err.message);
    } finally { btn.disabled = false; }
    return;
  }

  if (act === 'resummarize') {
    btn.disabled = true;
    btn.textContent = '已提交，生成中…';
    try {
      await api(`api/meetings/${id}/resummarize`, { method: 'POST' });
      st.current.status = 'summarizing';
      renderDetail(st.current);
      clearInterval(st.poll);
      st.poll = setInterval(pollDetail, 4000);
    } catch (err) {
      alert('提交失败：' + err.message);
      btn.disabled = false;
      btn.textContent = '按说话人重新生成纪要';
    }
    return;
  }

  if (act === 'finish') {
    const oldLabel = btn.textContent;
    btn.disabled = true;
    btn.textContent = '正在提交…';
    try {
      const fd = new FormData();
      fd.append('duration', String(st.current.duration || 0));
      await api(`api/meetings/${id}/finish`, { method: 'POST', body: fd });
      clearInterval(st.poll);
      st.poll = setInterval(pollDetail, 4000);
      await refreshDetail();
    } catch (err) {
      alert('提交失败：' + err.message);
      btn.disabled = false;
      btn.textContent = oldLabel;
    }
    return;
  }

  if (act === 'dl-report') {
    downloadText(`${st.current.title}-会议纪要.md`, mdNormalize(st.current.report || ''));
    return;
  }

  if (act === 'dl-transcript') {
    const isText = srcOf(st.current) === 'text';
    const text = isText ? (st.current.transcript || '')
      : (st.current.transcript || '')
        .replace(/\[([0-9]+):([0-9.]+),([0-9]+):([0-9.]+),\s*spk:(\d+)\]/g,
          (all, m1, s1, m2, s2, spk) => `[${mmmss(m1, s1)}] ${speakerName(parseMap(st.current), spk)}：`)
        .replace(/\n{2,}/g, '\n');
    downloadText(`${st.current.title}-${isText ? '原文' : '逐字稿'}.txt`, text);
    return;
  }

  if (act === 'delete') {
    if (!confirm('确定删除这条会议记录？录音也会一起删除。')) return;
    try {
      // 走统一 api()：外部登录入口下需要 X-CSRF-Token，且失败会正确抛错提示
      await api(`api/meetings/${encodeURIComponent(id)}`, { method: 'DELETE' });
      closeDetail();
      await loadList();
    } catch (err) {
      alert('删除失败：' + err.message);
    }
  }
});

function parseMap(m) {
  try { return JSON.parse(m.speaker_map || '{}') || {}; } catch (e) { return {}; }
}

function mmmss(m, s) {
  return `${String(m).padStart(2, '0')}:${String(Math.floor(Number(s))).padStart(2, '0')}`;
}

function downloadText(filename, text) {
  const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 3000);
}

function closeDetail() {
  clearInterval(st.poll);
  st.editing = '';
  aiEdit.busy = false;
  aiEdit.pending = null;
  aiEdit.undo = [];
  aiEdit.lastIns = '';
  clearSegPlay();
  closeReportVersions();
  const audio = $('detailAudio');
  if (audio) { try { audio.pause(); } catch (e) { /* ignore */ } }
  st.currentId = null;
  st.current = null;
  setSpkOpen(false);
  $('detailCard').classList.add('hidden');
  try {
    history.replaceState(null, '', location.pathname + location.search);
  } catch (e) { /* ignore */ }
}

/* 记住当前视图：刷新页面或从别处打开链接时，直接回到那条记录 / 文本导入面板 */
function applyHash() {
  const h = (location.hash || '').replace(/^#\/?/, '');
  if (!h) return;
  if (h === 'import-text') {
    $('textCard').classList.remove('hidden');
    return;
  }
  const m = h.match(/^detail\/([0-9a-f-]{36})$/i);
  if (m) openDetail(m[1]);
}

function addProjectOption(p) {
  if (!p) return;
  const dl = $('projectList');
  if (![...dl.options].some((o) => o.value === p)) {
    const opt = document.createElement('option');
    opt.value = p;
    dl.appendChild(opt);
  }
}

/* ---------- 管理员入口 ---------- */

function showAdminLink() {
  const el = $('adminLink');
  if (!el) return;
  el.href = BASE + 'admin';
  el.classList.remove('hidden');
}

/* ---------- 初始化 ---------- */

/* 电脑端详情的小窗紧凑模式：视口高度 ≤760px 或宽度 ≤1120px 时启用（手机端 H5 不受影响） */
const COMPACT_MQ = (IS_WEB && window.matchMedia)
  ? window.matchMedia('(max-height: 760px), (max-width: 1120px)')
  : null;
function syncCompact() {
  const on = !!(IS_WEB && COMPACT_MQ && COMPACT_MQ.matches);
  document.documentElement.classList.toggle('compact', on);
  if (!on) setSpkOpen(false);
}
syncCompact();
if (COMPACT_MQ) {
  if (COMPACT_MQ.addEventListener) COMPACT_MQ.addEventListener('change', syncCompact);
  else if (COMPACT_MQ.addListener) COMPACT_MQ.addListener(syncCompact);
}

/* 点击说话人浮层以外的区域或按 Esc：收起浮层（Esc 不再连带关闭整个详情弹层） */
document.addEventListener('click', (e) => {
  if (!IS_WEB) return;
  const pane = $('spkPane');
  if (!pane || !pane.classList.contains('open')) return;
  if (pane.contains(e.target)) return;
  setSpkOpen(false);
});
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  // 版本记录弹层打开时，Esc 只关它，不连带关闭详情（桌面端 web.html 的 Esc 处理器在 app.js 之后注册）
  const rvMask = document.getElementById('rvMask');
  if (rvMask && !rvMask.classList.contains('hidden')) {
    e.stopImmediatePropagation();
    closeReportVersions();
    return;
  }
  if (!IS_WEB) return;
  const pane = $('spkPane');
  if (pane && pane.classList.contains('open')) {
    e.stopImmediatePropagation();
    setSpkOpen(false);
  }
});

function reloadListFromFilter() {
  historyOpen = false;
  loadList();
}
$('filterProject').addEventListener('change', reloadListFromFilter);
$('filterLevel').addEventListener('change', reloadListFromFilter);
$('filterSource').addEventListener('change', reloadListFromFilter);

/* 快捷时间段（同管理后台调用明细）：选中后填进两个输入框，用户仍可再改 */
$('filterRange').addEventListener('change', () => {
  const v = $('filterRange').value;
  if (v === 'custom') return;   // 手工编辑时间，保持输入框原样
  if (v === 'all') {
    $('filterFrom').value = '';
    $('filterTo').value = '';
    reloadListFromFilter();
    return;
  }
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
  $('filterFrom').value = histInputOf(from);
  $('filterTo').value = histInputOf(to);
  reloadListFromFilter();
});

$('filterFrom').addEventListener('change', () => {
  $('filterRange').value = 'custom';   // 手工改过就不再是快捷区间了
  reloadListFromFilter();
});
$('filterTo').addEventListener('change', () => {
  $('filterRange').value = 'custom';
  reloadListFromFilter();
});
$('filterTimeClear').addEventListener('click', () => {
  $('filterFrom').value = '';
  $('filterTo').value = '';
  $('filterRange').value = 'all';
  reloadListFromFilter();
});
// H5 详情卡片顶部有静态「关闭」按钮；桌面版按钮在弹层里动态生成，走 detailBody 的事件委托
const closeBtnStatic = $('closeDetail');
if (closeBtnStatic) closeBtnStatic.addEventListener('click', closeDetail);

$('rtToggle').addEventListener('change', async (e) => {
  const on = e.target.checked;
  $('rtHint').textContent = '保存中…';
  try {
    await api('api/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ RT_ENABLED: on ? '1' : '0' }),
    });
    try { st.caps = await api('api/caps'); } catch (err) { /* ignore */ }
    syncRtToggle();
  } catch (err) {
    e.target.checked = !on;
    $('rtHint').textContent = '保存失败：' + err.message;
  }
});

(async () => {
  let me = null;
  try {
    me = await api('api/me');
  } catch (e) { /* 忽略 */ }
  if (me && (me.auth === 'external' || me.auth === 'session')) EXT_MODE = true;
  if (EXT_MODE && (!me || me.authenticated === false)) {
    location.replace(BASE + 'login.html');
    return;
  }
  if (me && me.auth === 'session') {
    if (me.must_change_password) { location.replace(BASE + 'login.html?change=1'); return; }
    try {
      const s = await api('api/auth/session');
      if (s && s.csrf_token) CSRF_TOKEN = s.csrf_token;
    } catch (e) { /* 忽略 */ }
    const lb = $('logoutBtn');
    if (lb) lb.classList.remove('hidden');
  }
  const el = $('whoami');
  if (el && me && me.name) el.textContent = (me.admin ? '管理员 · ' : '') + me.name;
  st.me = me || { admin: false };
  // 登录用户都能进工作台（普通用户可用历史/AI/声纹/腾讯会议与只读参数配置）
  if (me && me.authenticated !== false && (me.uid || me.name || me.admin)) showAdminLink();
  wbNoticeRefresh();
  try {
    const c = await api('api/caps');
    if (c) st.caps = c;
  } catch (e) { /* 忽略 */ }
  syncRtToggle();
})();

(async () => {
  try {
    const items = await api('api/meetings');
    [...new Set(items.map((m) => m.project).filter(Boolean))].forEach(addProjectOption);
  } catch (e) { /* 忽略 */ }
})();

loadSourceDict();
loadList();
applyHash();
