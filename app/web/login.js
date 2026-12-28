/* 外部账号密码登录页（仅外部登录入口使用） */
'use strict';

(function () {
  const path = location.pathname;
  const BASE = path.indexOf('/app/fn-meeting') === 0
    ? '/app/fn-meeting/'
    : (path.replace(/[^/]*$/, '') || '/');
  const $ = (id) => document.getElementById(id);
  let CSRF = '';

  function showErr(msg) {
    const el = $('lgErr');
    el.textContent = msg || '操作失败';
    el.classList.add('show');
    $('lgOk').classList.remove('show');
  }
  function showOk(msg) {
    const el = $('lgOk');
    el.textContent = msg || '';
    el.classList.add('show');
    $('lgErr').classList.remove('show');
  }
  function clearMsg() {
    $('lgErr').classList.remove('show');
    $('lgOk').classList.remove('show');
  }

  async function request(pathPart, opt) {
    const r = await fetch(BASE + pathPart, Object.assign({ credentials: 'same-origin' }, opt || {}));
    let data = null;
    try { data = await r.json(); } catch (e) { data = null; }
    return { ok: r.ok, status: r.status, data: data || {} };
  }

  function showLogin() {
    $('loginForm').classList.remove('hidden');
    $('chgForm').classList.add('hidden');
    $('lgTitle').textContent = '登录 AI 会议助手';
    $('lgSub').textContent = '使用管理员为你创建的账号登录，登录后可同步自己的会议与声纹数据。';
    setTimeout(() => { try { $('lgUser').focus(); } catch (e) { /* ignore */ } }, 30);
  }

  function showChange(prefillOld) {
    $('loginForm').classList.add('hidden');
    $('chgForm').classList.remove('hidden');
    $('lgTitle').textContent = '修改初始密码';
    $('lgSub').textContent = '首次登录或密码被重置后需要先设置新密码，才能继续使用。';
    if (prefillOld) $('chgOld').value = prefillOld;
    clearMsg();
    setTimeout(() => { try { ($('chgOld').value ? $('chgNew') : $('chgOld')).focus(); } catch (e) { /* ignore */ } }, 30);
  }

  function enterApp() {
    location.replace(BASE + 'index.html');
  }

  $('loginForm').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    clearMsg();
    const username = $('lgUser').value.trim();
    const password = $('lgPass').value;
    if (!username || !password) { showErr('请输入用户名和密码'); return; }
    const btn = $('lgBtn');
    btn.disabled = true;
    btn.textContent = '登录中…';
    try {
      const res = await request('api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username, password: password }),
      });
      if (!res.ok) {
        let msg = res.data.detail || '登录失败';
        if (res.status === 429 && res.data.retry_after) {
          const mins = Math.max(1, Math.ceil(Number(res.data.retry_after) / 60));
          msg += '（约 ' + mins + ' 分钟后再试）';
        }
        showErr(msg);
        return;
      }
      CSRF = res.data.csrf_token || '';
      const mustChange = !!res.data.must_change_password;
      if (mustChange) {
        showChange(password);
        $('lgPass').value = '';
        return;
      }
      enterApp();
    } catch (e) {
      showErr('网络错误，请稍后重试');
    } finally {
      btn.disabled = false;
      btn.textContent = '登录';
    }
  });

  $('chgForm').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    clearMsg();
    const oldPw = $('chgOld').value;
    const newPw = $('chgNew').value;
    const newPw2 = $('chgNew2').value;
    if (!oldPw || !newPw) { showErr('请填写当前密码和新密码'); return; }
    if (newPw.length < 8) { showErr('新密码至少 8 位'); return; }
    if (newPw !== newPw2) { showErr('两次输入的新密码不一致'); return; }
    const btn = $('chgBtn');
    btn.disabled = true;
    btn.textContent = '提交中…';
    try {
      const res = await request('api/auth/password', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF },
        body: JSON.stringify({ old_password: oldPw, new_password: newPw }),
      });
      if (!res.ok) {
        showErr(res.data.detail || '修改密码失败');
        return;
      }
      CSRF = res.data.csrf_token || CSRF;
      showOk('密码已修改，正在进入…');
      setTimeout(enterApp, 300);
    } catch (e) {
      showErr('网络错误，请稍后重试');
    } finally {
      btn.disabled = false;
      btn.textContent = '修改密码并进入';
    }
  });

  (async function init() {
    try {
      const res = await request('api/auth/session');
      if (res.status === 404) {
        showErr('该页面仅支持通过外部登录入口访问。请使用管理员配置的 HTTPS 域名打开。');
        $('loginForm').classList.add('hidden');
        return;
      }
      if (res.ok && res.data && res.data.authenticated) {
        CSRF = res.data.csrf_token || '';
        if (res.data.must_change_password) {
          showChange('');
          return;
        }
        enterApp();
        return;
      }
    } catch (e) { /* 显示登录表单 */ }
    showLogin();
  })();
})();
