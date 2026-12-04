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

const st = { page: 1, size: 20, pages: 1, total: 0, overview: null, loaded: {} };

/* ---------- 工具 ---------- */

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

async function api(path, opt) {
  const r = await fetch(BASE + path, Object.assign({ credentials: 'same-origin' }, opt || {}));
  const ct = r.headers.get('content-type') || '';
  const data = ct.indexOf('json') >= 0 ? await r.json() : await r.text();
  if (!r.ok) {
    const msg = (data && data.detail) || (typeof data === 'string' ? data : '') || ('HTTP ' + r.status);
    throw new Error(msg);
  }
  return data;
}

function fmtTime(ts) {
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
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
  $('stStoreSub').textContent = `${d.files} 个文件 · 库 ${fmtBytes(d.db_bytes)}`;

  $('stVp').textContent = d.voiceprints;
  $('stVpSub').textContent = `共 ${d.speaker_names} 个名字`;

  const statusItems = Object.keys(d.by_status || {}).map((k) => ({
    label: STATUS[k] || k, n: d.by_status[k],
  }));
  bars($('statusBars'), statusItems, 'label', 'n', d.total);
  const ownerItems = (d.owners || []).slice(0, 8).map((o) => ({
    label: o.owner_name || o.owner_uid || '未知用户', n: o.c,
  }));
  bars($('ownerBars'), ownerItems, 'label', 'n', d.total);

  // 用户筛选下拉
  const sel = $('fOwner');
  const keep = sel.value;
  sel.innerHTML = '<option value="">全部用户</option>' + (d.owners || []).map((o) =>
    `<option value="${esc(o.owner_uid)}">${esc(o.owner_name || o.owner_uid)}（${o.c}）</option>`).join('');
  sel.value = keep;

  // 项目 datalist
  const dl = $('projList');
  dl.innerHTML = (d.projects || []).map((p) => `<option value="${esc(p.project)}"></option>`).join('');

  // 趋势：补齐最近 30 天，缺失按 0 画
  const byDay = {};
  (d.daily || []).forEach((x) => { byDay[x.d] = x.c; });
  const days = [];
  const cursor = new Date();
  cursor.setHours(0, 0, 0, 0);
  for (let i = 29; i >= 0; i -= 1) {
    const dt = new Date(cursor.getTime() - i * 86400000);
    const key = `${dt.getFullYear()}-${String(dt.getMonth() + 1).padStart(2, '0')}-${
      String(dt.getDate()).padStart(2, '0')}`;
    days.push({ d: key, c: byDay[key] || 0, i });
  }
  const maxC = Math.max(1, ...days.map((x) => x.c));
  $('trend').innerHTML = days.map((x) => {
    const h = Math.round((x.c / maxC) * 100);
    const showLab = x.i % 10 === 0;
    const [, mm, dd] = x.d.split('-');
    const dim = x.c ? '' : 'background:#edf1f6;';
    return `<div class="col" style="height:${Math.max(2, h)}%;${dim}" title="${x.d} · ${x.c} 场">${
      showLab ? `<span>${Number(mm)}/${Number(dd)}</span>` : ''}</div>`;
  }).join('');
}

/* ---------- 历史记录 ---------- */

function levelBadge(level) {
  if (!level) return '<span style="color:#8a9099">—</span>';
  const color = level === '重要' ? '#e34d59' : level === '参考' ? '#8a9099' : '#1a73e8';
  return `<span class="badge" style="color:${color};background:#f5f7fa">${esc(level)}</span>`;
}

function currentQuery() {
  const q = new URLSearchParams();
  const pairs = [
    ['q', $('fq').value.trim()],
    ['owner_uid', $('fOwner').value.trim()],
    ['project', $('fProject').value.trim()],
    ['level', $('fLevel').value],
    ['status', $('fStatus').value],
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
        <td><span class="badge ${esc(m.status)}">${esc(STATUS[m.status] || m.status)}</span></td>
        <td>${m.duration ? fmtDur(m.duration) : '—'}</td>
        <td>${esc(m.owner_name || m.owner_uid || '—')}</td>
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
  const map = {};
  try { Object.assign(map, JSON.parse(m.speaker_map || '{}')); } catch (e) { /* ignore */ }
  const segs = m.segments || [];
  if (segs.length) {
    return '<div class="seg-list">' + segs.map((s) => {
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
      <span>状态：${esc(STATUS[m.status] || m.status)}</span>
      <span>时长：${m.duration ? fmtDur(m.duration) : '—'}</span>
    </div>
    ${m.error ? `<div style="color:#e34d59;font-size:12px;margin-bottom:12px">错误：${esc(m.error)}</div>` : ''}
    ${audioUrl ? `<audio controls preload="none" src="${audioUrl}"></audio>` : '<div style="color:#8a9099;font-size:12px;margin-bottom:12px">没有录音文件</div>'}
    <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:16px">
      ${audioUrl ? `<a class="btn-xs" href="${audioUrl}?download=1">下载录音</a>` : ''}
      ${m.report ? '<button class="btn-xs" id="dlReport">下载纪要</button>' : ''}
      ${m.transcript ? '<button class="btn-xs" id="dlTranscript">下载逐字稿</button>' : ''}
      ${m.transcript ? '<button class="btn-xs" id="regen">重新生成纪要</button>' : ''}
    </div>
    <h3 style="font-size:13px;color:#8a9099;margin:0 0 8px">会议纪要</h3>
    <div class="report" style="margin-bottom:18px">${esc(m.report || '（尚未生成）')}</div>
    <h3 style="font-size:13px;color:#8a9099;margin:0 0 8px">逐字稿</h3>
    ${fmtSegments(m)}`;

  const dlReport = $('dlReport');
  if (dlReport) dlReport.onclick = () => downloadText(`${baseName}-纪要.md`, m.report || '');
  const dlT = $('dlTranscript');
  if (dlT) dlT.onclick = () => downloadText(`${baseName}-逐字稿.txt`, m.transcript || '');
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
  if (ev.key === 'Escape') $('modal').classList.add('hidden');
});

/* ---------- 参数配置 ---------- */

function setHint(id, text, cls) {
  const el = $(id);
  el.textContent = text;
  el.className = 'hint' + (cls ? ' ' + cls : '');
}

async function loadCfg() {
  let c;
  try {
    c = await api('api/config');
  } catch (e) {
    $('cfgMsg').textContent = '读取失败：' + e.message;
    return;
  }
  if (!c.admin) {
    location.href = BASE;
    return;
  }
  $('hdVersion').textContent = 'v' + (c.version || '');
  $('ovPath').textContent = c.override_path || '';

  $('cSdkappid').value = c.sdkappid || '';
  setHint('hSdk', c.sdk_configured ? '已配置完整' : '缺少 SecretKey，整段识别不可用',
    c.sdk_configured ? 'ok' : 'warn');
  setHint('hSdkKey', c.sdk_secret_tail
    ? `已配置（尾号 ${c.sdk_secret_tail}），留空不修改` : '未配置',
  c.sdk_secret_tail ? 'ok' : 'warn');

  $('cEngine').value = c.engine || 'bigmodel';
  $('cRtEngine').value = c.rt_engine || 'bigmodel';
  if (!['bigmodel', '16k_zh'].includes($('cEngine').value)) $('cEngine').value = 'bigmodel';
  if (!['bigmodel', '16k_zh'].includes($('cRtEngine').value)) $('cRtEngine').value = 'bigmodel';
  $('cLanguage').value = c.language || 'zh';

  $('cSid').value = '';
  $('cSid').placeholder = '留空不修改';
  $('cSkey').value = '';
  setHint('hSid', c.secretid_tail ? `已配置（尾号 ${c.secretid_tail}）` : '未配置，声纹不可用',
    c.secretid_tail ? 'ok' : 'warn');
  setHint('hSkey', c.api_configured ? '已配置，留空不修改' : '未配置，声纹不可用',
    c.api_configured ? 'ok' : 'warn');

  $('cThr').value = String(Math.round(c.threshold || 75));
  $('thrVal').textContent = $('cThr').value;

  $('cLlmUrl').value = c.llm_base_url || '';
  $('cLlmModel').value = c.llm_model || '';
  $('cLlmKey').value = '';
  setHint('hLlmKey', c.llm_configured ? '已配置，留空不修改' : '未配置，无法生成纪要',
    c.llm_configured ? 'ok' : 'warn');

  const pr = c.ai_price || {};
  $('cPriceAsr').value = pr.asr_hour != null ? pr.asr_hour : '';
  $('cPriceVp').value = pr.vp_kcall != null ? pr.vp_kcall : '';
  $('cPriceIn').value = pr.llm_in != null ? pr.llm_in : '';
  $('cPriceOut').value = pr.llm_out != null ? pr.llm_out : '';

  $('cfgMsg').textContent = c.override_keys && c.override_keys.length
    ? `已在页面覆盖：${c.override_keys.join('、')}` : '当前使用安装向导的配置';
}

$('cThr').addEventListener('input', () => {
  $('thrVal').textContent = $('cThr').value;
});

$('saveCfg').onclick = async () => {
  const body = {};
  const put = (k, v) => { if (v) body[k] = v; };
  put('TC_SDKAPPID', $('cSdkappid').value.trim());
  put('TC_SECRETKEY', $('cSdkKey').value.trim());
  put('TC_API_SECRETID', $('cSid').value.trim());
  put('TC_API_SECRETKEY', $('cSkey').value.trim());
  put('TC_ENGINE', $('cEngine').value);
  put('TC_RT_ENGINE', $('cRtEngine').value);
  put('TC_LANGUAGE', $('cLanguage').value.trim());
  put('LLM_BASE_URL', $('cLlmUrl').value.trim());
  put('LLM_MODEL', $('cLlmModel').value.trim());
  put('LLM_API_KEY', $('cLlmKey').value.trim());
  body.VP_THRESHOLD = $('cThr').value;
  put('AI_PRICE_ASR_HOUR', $('cPriceAsr').value.trim());
  put('AI_PRICE_VP_KCALL', $('cPriceVp').value.trim());
  put('AI_PRICE_LLM_IN', $('cPriceIn').value.trim());
  put('AI_PRICE_LLM_OUT', $('cPriceOut').value.trim());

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

async function loadSpeakers() {
  const tbody = $('spkRows');
  tbody.innerHTML = '<tr><td colspan="7" style="color:#8a9099">加载中…</td></tr>';
  const owner = $('spkOwner').value.trim();
  let rows;
  try {
    rows = await api('api/admin/speakers' + (owner ? '?owner=' + encodeURIComponent(owner) : ''));
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:#e34d59">加载失败：${e.message}</td></tr>`;
    return;
  }
  // 用户候选：给筛选框做提示
  const seen = new Set();
  $('ownerList').innerHTML = rows.map((s) => {
    const k = s.owner_uid || '';
    if (seen.has(k)) return '';
    seen.add(k);
    return `<option value="${esc((s.owner_name || '未知用户') + (k ? ' · ' + k.slice(-6) : ''))}"></option>`;
  }).join('');
  if (!rows.length) {
    tbody.innerHTML = '<tr><td colspan="7" style="color:#8a9099">还没有登记任何说话人</td></tr>';
    return;
  }
  tbody.innerHTML = rows.map((s) => {
    const uid = s.owner_uid || '';
    const who = `${esc(s.owner_name || '未知用户')}<div style="font-size:11px;color:#8a9099;margin-top:2px">${esc(uid ? uid.slice(-8) : '无 uid')}</div>`;
    const legacy = String(s.group_id || '').startsWith('g_')
      ? '<div style="font-size:11px;color:#d48806;margin-top:2px">旧项目组</div>' : '';
    return `
    <tr>
      <td>${who}</td>
      <td>${esc(s.name)}</td>
      <td>${s.enrolled_at
        ? '<span class="badge done">已注册</span>'
        : '<span class="badge failed">仅登记</span>'}${s.voiceprint_id
        ? `<div style="font-size:11px;color:#8a9099;margin-top:2px">${esc(String(s.voiceprint_id).slice(0, 8))}…</div>`
        : ''}${legacy}</td>
      <td>${s.uses || 0}</td>
      <td>${esc(s.project || '未分类')}</td>
      <td>${fmtTime(s.updated_at)}</td>
      <td><button class="btn-xs danger" data-spk-uid="${esc(uid)}"
        data-spk-name="${esc(s.name)}">删除</button></td>
    </tr>`;
  }).join('');
}

$('spkRows').addEventListener('click', async (ev) => {
  const btn = ev.target.closest('button[data-spk-name]');
  if (!btn) return;
  const owner_uid = btn.dataset.spkUid;
  const name = btn.dataset.spkName;
  if (!confirm(`从声纹库移除「${name}」？之后这个账号的会议不会再自动认出他。`)) return;
  btn.disabled = true;
  try {
    await api('api/admin/speakers/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ owner_uid, name }),
    });
    toast('已移除');
    loadSpeakers();
    loadOverview();
  } catch (e) {
    toast('移除失败：' + e.message);
    btn.disabled = false;
  }
});

$('spkSearch').onclick = loadSpeakers;

$('spkProbe').onclick = async () => {
  const btn = $('spkProbe');
  const out = $('spkProbeOut');
  btn.disabled = true;
  out.style.display = 'block';
  out.textContent = '检测中…';
  try {
    const r = await api('api/admin/vp-probe', { method: 'POST' });
    const lines = [];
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

function fmtUsage(it) {
  if (it.unit === 'sec') return it.amount ? fmtDur(it.amount) : '—';
  if (it.unit === 'call') return `${it.amount} 次`;
  if (it.unit === 'token') {
    const t = (it.in_tokens || 0) + (it.out_tokens || 0);
    return t ? `${t} tok<div style="font-size:11px;color:#8a9099">${it.in_tokens} 入 / ${it.out_tokens} 出</div>` : '—';
  }
  if (it.unit === 'session') return '会话';
  return '—';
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
  $('aiCostSub').textContent = `声纹比对 ${t.vcalls || 0} 次`;
  $('aiSec').textContent = fmtSpan(t.sec);
  $('aiSecSub').textContent = `纪要 token ${(t.tin || 0) + (t.tout || 0)}`;
  $('aiFail').textContent = t.fail || 0;
  $('aiFail').style.color = t.fail ? 'var(--danger)' : '';
  const rate = t.calls ? Math.round(((t.ok || 0) / t.calls) * 100) : 100;
  $('aiFailSub').textContent = t.calls ? `成功率 ${rate}%` : '暂无调用';
  $('aiAll').textContent = `累计 ${d.all_calls || 0} 次 · ${fmtMoney(d.all_cost)}`;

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

  // 最近的失败
  const errs = d.recent_errors || [];
  $('aiErr').innerHTML = errs.length ? errs.map((e) => {
    const short = (e.detail || '').slice(0, 60);
    return `
    <div class="r">
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${
        fmtTime(e.ts)} · ${esc(e.action)}${e.title ? ' · ' + esc(e.title) : ''}</span>
      <span style="color:var(--danger);max-width:48%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
        title="${esc(e.detail)}">${esc(short)}${(e.detail || '').length > 60 ? '…' : ''}</span>
    </div>`;
  }).join('') : '<div style="color:#8a9099">没有失败记录</div>';

  const p = d.pricing || {};
  $('aiPricing').textContent =
    `折算单价：录音识别 ${p.asr_hour} 元/小时 · 声纹比对 ${p.vp_kcall} 元/千次 · `
    + `纪要输入 ${p.llm_in} 元/百万 token · 输出 ${p.llm_out} 元/百万 token。`
    + '单价可在「参数配置」里调整。';
}

async function loadAiCalls() {
  const tbody = $('aiRows');
  tbody.innerHTML = '<tr><td colspan="9" style="color:#8a9099">加载中…</td></tr>';
  const q = new URLSearchParams();
  const kind = $('aiFKind').value;
  const okv = $('aiFOk').value;
  const kw = $('aiFq').value.trim();
  if (kind) q.set('kind', kind);
  if (okv) q.set('ok', okv);
  if (kw) q.set('q', kw);
  q.set('page', String(ai.page));
  q.set('size', String(ai.size));
  let d;
  try {
    d = await api('api/admin/ai-calls?' + q.toString());
  } catch (e) {
    tbody.innerHTML = `<tr><td colspan="9" style="color:#e34d59">加载失败：${esc(e.message)}</td></tr>`;
    return;
  }
  ai.total = d.total;
  ai.pages = d.pages;
  if (!d.items.length) {
    tbody.innerHTML = '<tr><td colspan="9" style="color:#8a9099">没有匹配的调用记录</td></tr>';
  } else {
    tbody.innerHTML = d.items.map((it) => `
      <tr>
        <td>${fmtTime(it.ts)}</td>
        <td>${esc(AI_KIND[it.kind] || it.kind)}</td>
        <td>${esc(it.action)}</td>
        <td title="${esc(it.model)}">${esc(it.model || '—')}</td>
        <td class="title" title="${esc(it.title || it.meeting_id)}">${
          it.meeting_id
            ? `<span style="cursor:pointer;color:var(--primary)" data-go="${esc(it.meeting_id)}">${esc(it.title || it.meeting_id.slice(0, 8))}</span>`
            : `<span style="color:#8a9099">${esc(it.title || '—')}</span>`}</td>
        <td>${it.ms ? (it.ms < 1000 ? it.ms + ' ms' : (it.ms / 1000).toFixed(1) + ' s') : '—'}</td>
        <td>${fmtUsage(it)}</td>
        <td>${fmtMoney(it.cost)}</td>
        <td>${it.ok ? '<span class="badge done">成功</span>'
          : `<span class="badge failed" title="${esc(it.detail)}">失败</span>`}${
          (!it.ok && it.detail) ? `<div style="font-size:11px;color:#e34d59;max-width:220px;overflow:hidden;
            text-overflow:ellipsis;white-space:nowrap"
            title="${esc(it.detail)}">${esc(String(it.detail).slice(0, 48))}…</div>` : ''}</td>
      </tr>`).join('');
  }
  $('aiPagerInfo').textContent = d.total
    ? `共 ${d.total} 条 · 第 ${d.page}/${d.pages} 页 · 合计 ${fmtMoney(d.cost)}`
    : '共 0 条';
  $('aiPrev').disabled = d.page <= 1;
  $('aiNext').disabled = d.page >= d.pages;
}

$('aiReload').onclick = () => { ai.page = 1; loadAiStats(); loadAiCalls(); };
$('aiDays').onchange = () => { ai.page = 1; loadAiStats(); };
$('aiSearch').onclick = () => { ai.page = 1; loadAiCalls(); };
$('aiFKind').onchange = () => { ai.page = 1; loadAiCalls(); };
$('aiFOk').onchange = () => { ai.page = 1; loadAiCalls(); };
$('aiFq').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') { ai.page = 1; loadAiCalls(); }
});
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

/* ---------- Tab ---------- */

function switchTab(tab) {
  document.querySelectorAll('.tab').forEach((b) => b.classList.toggle('on', b.dataset.tab === tab));
  ['history', 'ai', 'config', 'speakers'].forEach((k) => {
    $('tab-' + k).classList.toggle('hidden', k !== tab);
  });
  // 概览只在历史记录页显示，其他页留出干净的版面
  $('overviewCard').classList.toggle('hidden', tab !== 'history');
  if (tab === 'config' && !st.loaded.config) { st.loaded.config = true; loadCfg(); }
  if (tab === 'speakers' && !st.loaded.speakers) { st.loaded.speakers = true; loadSpeakers(); }
  if (tab === 'history') loadList();
  if (tab === 'ai') { loadAiStats(); loadAiCalls(); }
  if (location.hash !== '#' + tab) history.replaceState(null, '', '#' + tab);
}

document.querySelectorAll('.tab').forEach((btn) => {
  btn.onclick = () => switchTab(btn.dataset.tab);
});

/* ---------- 筛选项 ---------- */

$('fSearch').onclick = () => { st.page = 1; loadList(); };
$('fReset').onclick = () => {
  ['fq', 'fProject', 'fFrom', 'fTo'].forEach((id) => { $(id).value = ''; });
  ['fOwner', 'fLevel', 'fStatus'].forEach((id) => { $(id).value = ''; });
  st.page = 1;
  loadList();
};
$('fq').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') { st.page = 1; loadList(); }
});
$('fProject').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter') { st.page = 1; loadList(); }
});
$('fOwner').onchange = () => { st.page = 1; loadList(); };
$('fLevel').onchange = () => { st.page = 1; loadList(); };
$('fStatus').onchange = () => { st.page = 1; loadList(); };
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

(async () => {
  try {
    const me = await api('api/me');
    $('hdUser').textContent = (me.admin ? '管理员 · ' : '') + (me.name || '');
    if (!me.admin) {
      document.body.innerHTML =
        '<div style="padding:48px;text-align:center;color:#8a9099">只有管理员可以打开管理后台</div>';
      return;
    }
  } catch (e) { /* 继续，接口会再拦一次 */ }
  loadOverview();
  loadList();
  const hash = (location.hash || '').replace('#', '');
  if (['config', 'speakers', 'ai'].includes(hash)) switchTab(hash);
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
