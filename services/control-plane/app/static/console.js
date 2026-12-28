'use strict';

const $ = id => document.getElementById(id);

function esc(value) {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function fmtBjTime(raw, short = false) {
  if (!raw) return '—';
  let s = String(raw).trim();
  if (!s) return '—';
  if (/^\d{4}-\d{2}-\d{2} \d{2}:\d{2}/.test(s)) s = s.replace(' ', 'T');
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(s)) s += 'Z';
  const d = new Date(s);
  if (Number.isNaN(d.getTime())) return String(raw);
  const bj = new Date(d.getTime() + 8 * 3600 * 1000);
  const pad = n => String(n).padStart(2, '0');
  const Y = bj.getUTCFullYear();
  const M = pad(bj.getUTCMonth() + 1);
  const D = pad(bj.getUTCDate());
  const h = pad(bj.getUTCHours());
  const m = pad(bj.getUTCMinutes());
  const sec = pad(bj.getUTCSeconds());
  return short ? `${M}-${D} ${h}:${m}` : `${Y}-${M}-${D} ${h}:${m}:${sec}`;
}

function renderSafeMarkdown(text) {
  const escaped = esc(text);
  return escaped
    .split(/\r?\n/)
    .map(line => {
      let out = line;
      const isBullet = /^\s*[-*]\s+/.test(out);
      if (isBullet) {
        out = out.replace(/^\s*[-*]\s+/, '');
      }
      out = out
        .replace(/`([^`\n]+)`/g, '<code class="mono" style="background:#f2f3f5;padding:1px 5px;border-radius:4px;font-size:12px;color:#1f2329;">$1</code>')
        .replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>')
        .replace(/(^|[\s：:，,（(])(@[A-Za-z0-9_.-]+)/g, '$1<span style="color:var(--lark-blue);font-weight:600;">$2</span>');
      return isBullet
        ? `<div style="padding-left:12px;text-indent:-10px;">• ${out}</div>`
        : (out ? `<div>${out}</div>` : '<div style="height:6px;"></div>');
    })
    .join('');
}

function showToast(msg, isError = false) {
  const wrap = $('toast-container');
  const el = document.createElement('div');
  el.className = isError ? 'toast error' : 'toast';
  const textSpan = document.createElement('span');
  textSpan.textContent = msg;
  const closeBtn = document.createElement('button');
  closeBtn.type = 'button';
  closeBtn.className = 'toast-close';
  closeBtn.setAttribute('aria-label', '关闭提示');
  closeBtn.textContent = '×';
  closeBtn.onclick = () => el.remove();
  el.appendChild(textSpan);
  el.appendChild(closeBtn);
  wrap.appendChild(el);
  setTimeout(() => { if (el.isConnected) el.remove(); }, isError ? 8500 : 3800);
}

// ---------------- Centered Custom Confirm / Prompt Dialogs ----------------
function openFdeDialog(opts = {}) {
  return new Promise(resolve => {
    const mode = opts.mode || 'confirm';
    const tone = opts.tone || (opts.danger ? 'danger' : 'info');
    const defaultIcon = tone === 'danger' ? '⚠️' : (tone === 'warn' ? '⚡' : (tone === 'success' ? '✅' : 'ℹ️'));
    const icon = opts.icon || defaultIcon;
    const title = opts.title || (mode === 'prompt' ? '请填写信息' : '请确认操作');
    const subtitle = opts.subtitle || '';
    const message = opts.message || '';
    const note = opts.note || '';
    const noteTone = opts.noteTone || (tone === 'danger' ? 'danger' : (tone === 'warn' ? 'warn' : 'safe'));
    const confirmText = opts.confirmText || '确认';
    const cancelText = opts.cancelText || '取消';

    const prevFocus = document.activeElement;
    const backdrop = document.createElement('div');
    backdrop.className = 'fde-dialog-backdrop';
    backdrop.setAttribute('role', 'dialog');
    backdrop.setAttribute('aria-modal', 'true');

    const card = document.createElement('div');
    card.className = 'fde-dialog-card';
    const confirmCls = tone === 'danger'
      ? 'btn btn-primary fde-dialog-btn-danger'
      : (tone === 'success' ? 'btn btn-primary fde-dialog-btn-success' : 'btn btn-primary');

    const titleId = `fde-dlg-title-${Date.now()}-${Math.floor(Math.random() * 1000)}`;
    backdrop.setAttribute('aria-labelledby', titleId);

    let inputHtml = '';
    if (mode === 'prompt') {
      const ph = esc(opts.placeholder || '');
      const val = esc(opts.defaultValue ?? '');
      if (opts.multiline) {
        inputHtml = `<div class="fde-dialog-field">
          <textarea class="fde-dialog-input" rows="3" placeholder="${ph}">${val}</textarea>
          ${opts.hint ? `<div class="fde-dialog-hint">${renderSafeMarkdown(opts.hint)}</div>` : ''}
          <div class="fde-dialog-err" hidden></div>
        </div>`;
      } else {
        const itype = esc(opts.inputType || 'text');
        inputHtml = `<div class="fde-dialog-field">
          <input class="fde-dialog-input" type="${itype}" value="${val}" placeholder="${ph}" autocomplete="off">
          ${opts.hint ? `<div class="fde-dialog-hint">${renderSafeMarkdown(opts.hint)}</div>` : ''}
          <div class="fde-dialog-err" hidden></div>
        </div>`;
      }
    }

    card.innerHTML = `
      <div class="fde-dialog-head">
        <span class="fde-dialog-icon ${esc(tone)}" aria-hidden="true">${esc(icon)}</span>
        <div class="fde-dialog-title-wrap">
          <h3 class="fde-dialog-title" id="${titleId}">${esc(title)}</h3>
          ${subtitle ? `<div class="fde-dialog-subtitle">${esc(subtitle)}</div>` : ''}
        </div>
        <button type="button" class="fde-dialog-close" aria-label="关闭">✕</button>
      </div>
      <div class="fde-dialog-body">
        ${message ? `<div>${renderSafeMarkdown(message)}</div>` : ''}
        ${note ? `<div class="fde-dialog-note ${esc(noteTone)}">${renderSafeMarkdown(note)}</div>` : ''}
        ${inputHtml}
      </div>
      <div class="fde-dialog-foot">
        <button type="button" class="btn btn-outline fde-dialog-cancel">${esc(cancelText)}</button>
        <button type="button" class="fde-dialog-ok ${confirmCls}">${esc(confirmText)}</button>
      </div>
    `;
    backdrop.appendChild(card);
    document.body.appendChild(backdrop);

    const closeBtn = card.querySelector('.fde-dialog-close');
    const cancelBtn = card.querySelector('.fde-dialog-cancel');
    const okBtn = card.querySelector('.fde-dialog-ok');
    const inputEl = card.querySelector('.fde-dialog-input');
    const errEl = card.querySelector('.fde-dialog-err');

    let settled = false;
    function finish(result) {
      if (settled) return;
      settled = true;
      document.removeEventListener('keydown', onKeyDown, true);
      backdrop.classList.add('closing');
      window.setTimeout(() => {
        if (backdrop.isConnected) backdrop.remove();
        if (prevFocus && typeof prevFocus.focus === 'function' && prevFocus.isConnected) {
          try { prevFocus.focus(); } catch (_) { }
        }
      }, 110);
      resolve(result);
    }

    function submit() {
      if (mode === 'prompt') {
        const val = inputEl ? inputEl.value : '';
        if (typeof opts.validate === 'function') {
          const errMsg = opts.validate(val);
          if (errMsg) {
            if (errEl) { errEl.textContent = errMsg; errEl.hidden = false; }
            if (inputEl) inputEl.focus();
            return;
          }
        }
        finish(val);
      } else {
        finish(true);
      }
    }

    function cancel() {
      finish(mode === 'prompt' ? null : false);
    }

    function onKeyDown(ev) {
      if (ev.key === 'Escape') {
        ev.preventDefault();
        ev.stopPropagation();
        cancel();
      } else if (ev.key === 'Enter') {
        if (mode === 'prompt' && opts.multiline) {
          if (ev.ctrlKey || ev.metaKey) {
            ev.preventDefault();
            submit();
          }
        } else if (document.activeElement !== cancelBtn && document.activeElement !== closeBtn) {
          ev.preventDefault();
          submit();
        }
      }
    }

    document.addEventListener('keydown', onKeyDown, true);
    backdrop.addEventListener('click', ev => { if (ev.target === backdrop) cancel(); });
    closeBtn.addEventListener('click', cancel);
    cancelBtn.addEventListener('click', cancel);
    okBtn.addEventListener('click', submit);
    if (inputEl && errEl) {
      inputEl.addEventListener('input', () => { errEl.hidden = true; });
    }

    window.requestAnimationFrame(() => {
      if (inputEl) {
        inputEl.focus();
        if (!opts.multiline && inputEl.type !== 'password' && inputEl.value) {
          try { inputEl.select(); } catch (_) { }
        }
      } else {
        okBtn.focus();
      }
    });
  });
}

function fdeConfirm(opts) {
  if (typeof opts === 'string') return openFdeDialog({ mode: 'confirm', message: opts });
  return openFdeDialog({ ...opts, mode: 'confirm' });
}

function fdePrompt(opts) {
  if (typeof opts === 'string') return openFdeDialog({ mode: 'prompt', message: opts });
  return openFdeDialog({ ...opts, mode: 'prompt' });
}

async function copyText(text, successMsg = '已复制到剪贴板') {
  try {
    await navigator.clipboard.writeText(text);
    showToast(successMsg);
  } catch (_) {
    const ta = document.createElement('textarea');
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    ta.remove();
    showToast(successMsg);
  }
}

const _API_FIELD_LABELS = {
  username: '登录账号',
  display_name: '显示姓名',
  password: '密码',
  current_password: '当前密码',
  new_password: '新密码',
  role: '账号角色',
  feishu_open_id: '飞书 Open ID',
  app_group_ids: '负责业务项目',
  code: '项目代号',
  name: '名称',
  title: '标题',
  description: '详细说明',
  reason: '原因',
  comment: '备注',
  chat_id: '飞书群 ID',
  bot_open_id: '机器人 Open ID',
};

function formatApiError(detail, fallback = '请求失败') {
  if (!detail) return fallback;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    const msgs = detail.map(item => {
      if (typeof item === 'string') return item;
      if (!item || typeof item !== 'object') return String(item);
      const loc = Array.isArray(item.loc) ? item.loc.filter(x => x !== 'body' && x !== 'query') : [];
      const rawField = loc.length ? String(loc[loc.length - 1]) : '';
      const fieldLabel = _API_FIELD_LABELS[rawField] || rawField;
      let msg = String(item.msg || '格式不正确');
      const mMin = msg.match(/at least (\d+) character/i);
      const mMax = msg.match(/at most (\d+) character/i);
      if (mMin) msg = `长度至少需要 ${mMin[1]} 位`;
      else if (mMax) msg = `长度不能超过 ${mMax[1]} 位`;
      else if (/field required/i.test(msg)) msg = '不能为空';
      else if (/should match pattern/i.test(msg)) msg = '格式不符合要求';
      else if (/extra inputs are not permitted/i.test(msg)) msg = '包含不支持的字段';
      return fieldLabel ? `「${fieldLabel}」${msg}` : msg;
    }).filter(Boolean);
    return msgs.length ? msgs.join('；') : fallback;
  }
  if (typeof detail === 'object') {
    return detail.message || detail.error || JSON.stringify(detail);
  }
  return String(detail);
}

async function apiGet(path) {
  const r = await fetch(path, { credentials: 'same-origin' });
  if (r.status === 401) {
    window.location.replace('/login');
    throw new Error('会话已过期，请重新登录');
  }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(formatApiError(d.detail, '请求失败'));
  return d;
}

async function apiPost(path, body) {
  const r = await fetch(path, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (r.status === 401 && path !== '/api/product/auth/login') {
    window.location.replace('/login');
    throw new Error('会话已过期，请重新登录');
  }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(formatApiError(d.detail, '操作失败'));
  return d;
}

async function apiPut(path, body) {
  const r = await fetch(path, {
    method: 'PUT',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  if (r.status === 401) {
    window.location.replace('/login');
    throw new Error('会话已过期，请重新登录');
  }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(formatApiError(d.detail, '保存失败'));
  return d;
}

async function apiDelete(path) {
  const r = await fetch(path, { method: 'DELETE', credentials: 'same-origin' });
  if (r.status === 401) {
    window.location.replace('/login');
    throw new Error('会话已过期，请重新登录');
  }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(formatApiError(d.detail, '删除失败'));
  return d;
}

// ---------------- App State ----------------
const state = {
  managedProduct: false,
  role: 'admin',
  isAdmin: true,
  isQa: false,
  authUsername: 'admin',
  authMode: '',
  projects: [],
  appGroups: [],
  personDirectory: [],
  personDirMap: {},
  personDirGitLabMembers: [],
  tasksData: null,
  taskView: 'split',
  selectedTaskId: null,
  auditItems: [],
  onboardingCollapsed: false,
  chipEditors: {},
  gitlabOAuth: { oauth_configured: false, connected: false, user: null, callback_url: '' },
  matrixModules: [],
  matrixMembers: [],
  reqsItems: [],
  reqsTotal: 0,
  reqsHasMore: false,
  pendingDeepLinkReq: null,
  currentReqDetail: null,
  selectedReqId: null,
  selectedSubtaskId: null,
  lastReqFingerprint: null,
  reqPollTimer: null,
  deployPollTimer: null,
};

const ADMIN_ONLY_TABS = new Set(['tab-tasks', 'tab-pipeline', 'tab-register', 'tab-audit', 'tab-settings']);

// ---------------- Reusable Tag Chip Editor ----------------
function createChipEditor(containerId, hiddenInput, placeholder) {
  const container = $(containerId);
  let tags = [];

  function syncHidden() {
    if (hiddenInput) hiddenInput.value = tags.join(', ');
  }

  function render() {
    container.innerHTML = '';
    for (const tag of tags) {
      const span = document.createElement('span');
      span.className = 'chip-tag';
      span.innerHTML = `<span>${esc(tag)}</span><button type="button" aria-label="移除">×</button>`;
      span.querySelector('button').onclick = () => {
        tags = tags.filter(x => x !== tag);
        syncHidden();
        render();
      };
      container.appendChild(span);
    }
    const input = document.createElement('input');
    input.type = 'text';
    input.className = 'chip-input';
    input.placeholder = tags.length ? '继续添加...' : placeholder;
    input.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ',') {
        e.preventDefault();
        addValues(input.value);
        input.value = '';
      } else if (e.key === 'Backspace' && !input.value && tags.length) {
        tags.pop();
        syncHidden();
        render();
      }
    });
    input.addEventListener('blur', () => {
      if (input.value.trim()) {
        addValues(input.value);
        input.value = '';
      }
    });
    container.appendChild(input);
    container.onclick = e => { if (e.target === container) input.focus(); };
  }

  function addValues(raw) {
    const items = String(raw || '').split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
    let changed = false;
    for (const item of items) {
      if (!tags.includes(item)) {
        tags.push(item);
        changed = true;
      }
    }
    if (changed) {
      syncHidden();
      render();
    }
  }

  function setValues(raw) {
    tags = [];
    addValues(raw);
    if (!tags.length) {
      syncHidden();
      render();
    }
  }

  render();
  return { setValues, getValues: () => [...tags] };
}

// ---------------- Navigation & Sidebar ----------------
function switchTab(tabId) {
  if (!state.isAdmin && ADMIN_ONLY_TABS.has(tabId)) {
    tabId = 'tab-requirements';
  }
  if (state.isQa && tabId === 'tab-tasks') {
    tabId = 'tab-requirements';
  }
  document.querySelectorAll('.nav-item').forEach(btn => {
    const active = btn.dataset.tab === tabId;
    btn.classList.toggle('active', active);
    if (active) {
      $('topbar-page-title').textContent = btn.dataset.title || btn.textContent.trim();
    }
  });
  document.querySelectorAll('.tab-panel').forEach(panel => {
    const show = panel.id === tabId;
    panel.hidden = !show;
    panel.classList.toggle('active', show);
  });
  if (tabId !== 'tab-requirements') {
    if (state.reqPollTimer) {
      clearTimeout(state.reqPollTimer);
      state.reqPollTimer = null;
    }
    if (state.deployPollTimer) {
      clearTimeout(state.deployPollTimer);
      state.deployPollTimer = null;
    }
    window.history.replaceState({}, '', `${window.location.pathname}#${tabId}`);
  } else {
    const curCode = state.currentReqDetail?.requirement?.code;
    const reqUrl = curCode
      ? `${window.location.pathname}?req=${encodeURIComponent(curCode)}#tab-requirements`
      : `${window.location.pathname}#tab-requirements`;
    window.history.replaceState({}, '', reqUrl);
  }
  window.scrollTo({ top: 0, behavior: 'instant' });
  if (tabId === 'tab-overview') loadOverview();
  if (tabId === 'tab-requirements') {
    loadAppGroups().then(() => loadRequirements());
  }
  if (tabId === 'tab-tasks') loadTasks();
  if (tabId === 'tab-pipeline' && state.isAdmin) populatePipelineTaskPicker();
  if (tabId === 'tab-register' && state.isAdmin) {
    loadAppGroups();
    loadPersonDirectory();
    loadProjectModules();
    loadProjectStandards();
  }
  if (tabId === 'tab-knowledge') loadKnowledgeAndBindings();
  if (tabId === 'tab-audit' && state.isAdmin) loadAudit();
  if (tabId === 'tab-settings' && state.isAdmin) {
    loadSettings();
    loadAppGroups().then(() => loadQaUsers());
  }
}

function closeMobileNav() {
  document.body.classList.remove('mobile-nav-open');
  if ($('sidebar-backdrop')) $('sidebar-backdrop').hidden = true;
}

function toggleMobileNav() {
  const open = !document.body.classList.contains('mobile-nav-open');
  document.body.classList.toggle('mobile-nav-open', open);
  if ($('sidebar-backdrop')) $('sidebar-backdrop').hidden = !open;
}

document.querySelectorAll('.nav-item').forEach(btn => {
  btn.addEventListener('click', () => {
    closeMobileNav();
    switchTab(btn.dataset.tab);
  });
});

$('btn-sidebar-toggle').addEventListener('click', () => {
  if (window.innerWidth <= 780) {
    closeMobileNav();
  } else {
    $('app-shell').classList.toggle('sidebar-collapsed');
  }
});

if ($('btn-mobile-menu')) $('btn-mobile-menu').addEventListener('click', toggleMobileNav);
if ($('sidebar-backdrop')) $('sidebar-backdrop').addEventListener('click', closeMobileNav);

$('btn-jump-register').addEventListener('click', () => switchTab('tab-register'));
if ($('btn-overview-jump-reqs')) {
  $('btn-overview-jump-reqs').addEventListener('click', () => switchTab('tab-requirements'));
}

// User menu dropdown
$('btn-user-menu').addEventListener('click', e => {
  e.stopPropagation();
  const dd = $('user-dropdown');
  dd.hidden = !dd.hidden;
  $('btn-user-menu').setAttribute('aria-expanded', String(!dd.hidden));
});
document.addEventListener('click', () => {
  $('user-dropdown').hidden = true;
  $('btn-user-menu').setAttribute('aria-expanded', 'false');
});

async function loadGitlabOAuthStatus() {
  try {
    const gl = await apiGet('/api/product/gitlab/oauth/status');
    state.gitlabOAuth = gl;
    const hint = $('gitlab-oauth-callback-hint');
    if (hint && gl.callback_url) hint.textContent = gl.callback_url;
    const btn = $('btn-gitlab-identity');
    if (btn) {
      if (!state.isAdmin) {
        btn.hidden = true;
      } else if (gl.connected && gl.user) {
        btn.hidden = false;
        btn.className = 'btn btn-secondary btn-sm';
        btn.textContent = `GitLab: @${gl.user.username}`;
        btn.title = `已绑定真实审核身份 ${gl.user.name} (@${gl.user.username})，点击可解除关联`;
      } else {
        btn.hidden = false;
        btn.className = 'btn btn-outline btn-sm';
        btn.textContent = '关联 GitLab 身份';
        btn.title = gl.oauth_configured
          ? '通过 GitLab OAuth 关联本人账号，用于在页面内直接批准/合入 MR'
          : '请先在「系统与集成设置」配置 GitLab OAuth Client ID 与 Secret';
      }
    }
  } catch (_) { }
}

function startGitlabOAuthFlow() {
  if (!state.gitlabOAuth.oauth_configured) {
    showToast('尚未配置 GitLab OAuth Client ID 与 Secret，已为你跳转到系统设置', true);
    switchTab('tab-settings');
    return;
  }
  window.location.href = '/api/product/gitlab/oauth/login';
}

$('btn-gitlab-identity').addEventListener('click', async () => {
  if (state.gitlabOAuth.connected && state.gitlabOAuth.user) {
    const ok = await fdeConfirm({
      title: '解除 GitLab 审核身份关联',
      icon: '🔗',
      tone: 'warn',
      message: `当前已关联 GitLab 审核身份 @${state.gitlabOAuth.user.username}，确认解除关联吗？`,
      note: '解除后需要重新授权才能执行合并分支或终审操作。',
      noteTone: 'warn',
      confirmText: '确认解除',
    });
    if (!ok) return;
    try {
      await apiPost('/api/product/gitlab/oauth/logout', {});
      showToast('已解除 GitLab 审核身份关联');
      await loadGitlabOAuthStatus();
      if (state.selectedTaskId && !$('tab-tasks').hidden) {
        selectProductTask(state.selectedTaskId);
      }
    } catch (e) {
      showToast(e.message, true);
    }
    return;
  }
  startGitlabOAuthFlow();
});

// ---------------- Auth Status, Change Password & Logout ----------------
function applyRoleVisibility() {
  document.body.classList.toggle('role-admin', Boolean(state.isAdmin));
  document.querySelectorAll('[data-admin-only="true"]').forEach(el => {
    el.hidden = !state.isAdmin;
  });
  document.querySelectorAll('[data-non-qa="true"]').forEach(el => {
    el.hidden = state.isQa;
  });
  document.querySelectorAll('[data-password-user="true"]').forEach(el => {
    el.hidden = !(state.isAdmin || state.isQa);
  });
  const jumpReg = $('btn-jump-register');
  if (jumpReg) jumpReg.hidden = !state.isAdmin;
  const glBtn = $('btn-gitlab-identity');
  if (glBtn && !state.isAdmin) glBtn.hidden = true;
}

async function loadAuthStatus() {
  try {
    const auth = await apiGet('/api/product/auth/status');
    state.role = auth.role || (auth.is_admin === false ? 'member' : 'admin');
    state.authUsername = auth.username || 'admin';
    state.isAdmin = state.role === 'admin';
    state.isQa = state.role === 'qa';
    state.authMode = auth.auth_mode || '';
    const displayName = state.isAdmin
      ? (auth.username || 'admin')
      : state.isQa
        ? `QA: ${auth.display_name || auth.username}`
        : `@${auth.username || 'member'}`;
    $('user-display-name').textContent = displayName;
    const avatar = document.querySelector('#btn-user-menu .user-avatar');
    if (avatar) {
      avatar.textContent = state.isQa ? 'Q' : (auth.username || 'A').charAt(0).toUpperCase();
    }
    const ddName = $('user-dropdown-name');
    if (ddName) {
      ddName.textContent = state.isAdmin
        ? `管理员 (${auth.username || 'admin'})`
        : state.isQa
          ? `测试人员 ${auth.display_name || auth.username} (${auth.username})`
          : `${auth.display_name || auth.username} (@${auth.username})`;
    }
    $('user-auth-mode-label').textContent = !auth.managed_product
      ? '本地联调模式'
      : state.isAdmin
        ? (auth.auth_mode === 'cookie' ? '系统管理员 · 完整管理权限' : '系统管理员 · 凭据已验证')
        : state.isQa
          ? '独立测试人员 · 整平台验证与提 Bug 权限'
          : 'GitLab 成员 · 代码评审与审批权限';
    $('runtime-mode-chip').textContent = !auth.managed_product
      ? '本地联调模式'
      : state.isAdmin
        ? 'Docker 独立产品模式 · 管理员'
        : state.isQa
          ? 'QA 整平台测试工作台'
          : '研发 / 审核协同工作台';
    $('btn-logout').hidden = !auth.managed_product;
    applyRoleVisibility();
  } catch (_) { }
}

$('btn-logout').addEventListener('click', async () => {
  try {
    await apiPost('/api/product/auth/logout', {});
    window.location.replace('/login');
  } catch (e) {
    showToast('退出失败: ' + e.message, true);
  }
});

$('btn-open-change-pw').addEventListener('click', () => {
  $('user-dropdown').hidden = true;
  $('form-change-pw').reset();
  if ($('modal-change-pw-title')) {
    $('modal-change-pw-title').textContent = state.authUsername ? `修改登录密码（${state.authUsername}）` : '修改登录密码';
  }
  $('modal-change-pw').showModal();
});
$('btn-close-pw').addEventListener('click', () => $('modal-change-pw').close());
$('btn-cancel-pw').addEventListener('click', () => $('modal-change-pw').close());
$('form-change-pw').addEventListener('submit', async e => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const newPw = String(fd.get('new_password') || '');
  const confirmPw = String(fd.get('confirm_password') || '');
  if (newPw !== confirmPw) {
    showToast('两次输入的新密码不一致', true);
    return;
  }
  try {
    const res = await apiPost('/api/product/auth/change-password', {
      current_password: String(fd.get('current_password') || ''),
      new_password: newPw,
    });
    showToast(res.message || '管理员密码已修改');
    $('modal-change-pw').close();
  } catch (err) {
    showToast(err.message, true);
  }
});

// ---------------- Dynamic Project Dropdowns ----------------
function populateProjectSelects(projects) {
  state.projects = projects || [];
  const filterSelects = [$('task-project-filter'), $('audit-project-filter')];
  for (const sel of filterSelects) {
    if (!sel) continue;
    const prev = sel.value;
    sel.innerHTML = '<option value="">全部项目</option>';
    for (const p of state.projects) {
      const opt = document.createElement('option');
      opt.value = p.id;
      opt.textContent = `${p.path} (ID: ${p.id})`;
      sel.appendChild(opt);
    }
    sel.value = prev;
  }
  const requiredSelects = [$('modal-task-project'), $('binding-project-select'), $('matrix-project-select'), $('standards-project-select')];
  for (const sel of requiredSelects) {
    if (!sel) continue;
    const prev = sel.value;
    sel.innerHTML = '';
    if (!state.projects.length) {
      sel.innerHTML = '<option value="">请先登记项目</option>';
      continue;
    }
    for (const p of state.projects) {
      const opt = document.createElement('option');
      opt.value = p.id;
      opt.textContent = `${p.label} (${p.path})`;
      sel.appendChild(opt);
    }
    if (prev && state.projects.some(p => String(p.id) === String(prev))) {
      sel.value = prev;
    }
  }
  renderRegisteredProjectsGrid();
}

// ---------------- Tab 1: Overview & Onboarding ----------------
async function loadOnboarding() {
  if (!state.isAdmin) return;
  try {
    const ob = await apiGet('/api/product/onboarding');
    const card = $('onboarding-card');
    card.hidden = false;
    $('onboarding-badge').textContent = `${ob.completed} / ${ob.total} 已完成`;
    $('onboarding-badge').className = ob.all_done ? 'pill pill-ok pill-nodot num' : 'pill pill-info pill-nodot num';
    $('onboarding-fill').style.width = `${Math.round((ob.completed / Math.max(ob.total, 1)) * 100)}%`;

    const wrap = $('onboarding-steps');
    wrap.innerHTML = '';
    ob.steps.forEach((step, idx) => {
      const div = document.createElement('div');
      div.className = step.done ? 'onboard-step done' : 'onboard-step';
      div.innerHTML = `
        <div class="onboard-step-head">
          <span class="step-check">${step.done ? '✓' : idx + 1}</span>
          <div>
            <h4>${esc(step.title)}</h4>
            <p>${esc(step.desc)}</p>
          </div>
        </div>
        <div>
          <button type="button" class="btn ${step.done ? 'btn-ghost' : 'btn-secondary'} btn-sm" style="width:100%;">${esc(step.action_label)}</button>
        </div>
      `;
      div.querySelector('button').onclick = () => switchTab(step.target_tab);
      wrap.appendChild(div);
    });
    if (ob.all_done && !state.onboardingCollapsed) {
      wrap.hidden = true;
      $('btn-toggle-onboarding').textContent = '展开清单';
    }
  } catch (_) { }
}

$('btn-toggle-onboarding').addEventListener('click', () => {
  const wrap = $('onboarding-steps');
  wrap.hidden = !wrap.hidden;
  state.onboardingCollapsed = wrap.hidden;
  $('btn-toggle-onboarding').textContent = wrap.hidden ? '展开清单' : '收起';
});

function renderMyTodos(data) {
  const kpiWrap = $('my-todos-kpis');
  const listWrap = $('my-todos-list');
  const badge = $('my-todos-total-badge');
  if (!kpiWrap || !listWrap) return;
  const counts = (data && data.counts) || {};
  const items = (data && data.items) || [];
  const totalActionable = Number(counts.contract_review || 0)
    + Number(counts.owner_review || 0)
    + Number(counts.main_review || 0)
    + Number(counts.testing || 0);
  if (badge) {
    badge.textContent = totalActionable > 0 ? `${totalActionable} 项待处理` : '当前无阻塞待办';
    badge.className = totalActionable > 0 ? 'pill pill-warn pill-nodot num' : 'pill pill-ok pill-nodot num';
  }
  const pills = state.isQa
    ? [
      { label: '待部署 / 整平台测试中', val: counts.testing || 0, urgent: true },
      { label: 'AI 后台修复中', val: counts.ai_working || 0, urgent: false },
    ]
    : [
      { label: '待确认接口契约', val: counts.contract_review || 0, urgent: true },
      { label: '待我初审合 dev', val: counts.owner_review || 0, urgent: true },
      { label: '待我终审合 main', val: counts.main_review || 0, urgent: true },
      { label: '待测试 / 联调验收', val: counts.testing || 0, urgent: false },
      { label: 'AI 后台执行中', val: counts.ai_working || 0, urgent: false },
    ];
  kpiWrap.innerHTML = pills.map(p => {
    const cls = p.val > 0 ? (p.urgent ? 'todo-kpi-pill urgent' : 'todo-kpi-pill has-items') : 'todo-kpi-pill';
    return `<span class="${cls}"><span>${esc(p.label)}</span><strong class="num">${esc(p.val)}</strong></span>`;
  }).join('');

  if (!items.length) {
    listWrap.innerHTML = '<div class="card-sub" style="padding:4px 0;">当前没有需要您立即处理的活跃需求，可点击右上角「＋ 发起业务需求」或进入需求协同看板浏览历史记录。</div>';
    return;
  }
  listWrap.innerHTML = '';
  for (const item of items) {
    const row = document.createElement('div');
    row.className = 'todo-item-row';
    const meta = REQ_STATUS_META[item.status] || { label: item.status, cls: 'pill-info' };
    const tagCls = item.priority <= 2 ? 'pill-warn' : 'pill-info';
    row.innerHTML = `
      <div style="display:flex;align-items:center;gap:8px;min-width:0;flex:1;overflow:hidden;">
        <span class="pill ${tagCls} pill-nodot" style="flex-shrink:0;">${esc(item.action_tag)}</span>
        <span class="mono" style="font-size:12px;font-weight:700;color:var(--lark-blue);flex-shrink:0;">${esc(item.code)}</span>
        <strong style="font-size:13.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;" title="${esc(item.title)}">${esc(item.title)}</strong>
      </div>
      <div style="display:flex;align-items:center;gap:8px;flex-shrink:0;">
        ${renderPill(meta, item.status)}
        <span class="btn btn-outline btn-sm">立即处理 →</span>
      </div>
    `;
    row.onclick = () => {
      state.selectedReqId = item.id;
      switchTab('tab-requirements');
    };
    listWrap.appendChild(row);
  }
}

async function loadOverview() {
  try {
    const [ov, projs, todos, tasks] = await Promise.all([
      apiGet('/api/product/overview'),
      apiGet('/api/product/projects'),
      apiGet('/api/product/my-todos').catch(() => ({ counts: {}, items: [] })),
      state.isAdmin ? apiGet('/api/product/tasks').catch(() => ({ tasks: [] })) : Promise.resolve({ tasks: [] }),
    ]);
    state.managedProduct = Boolean(ov.managed_product);
    state.tasksData = tasks;
    populateProjectSelects(projs.projects || []);
    if ($('nav-tasks-count')) $('nav-tasks-count').textContent = String((tasks.tasks || []).length);
    renderMyTodos(todos);
    if ($('btn-jump-register')) $('btn-jump-register').hidden = !state.isAdmin;

    $('register-image-label').hidden = !state.managedProduct;
    $('register-apply').hidden = !state.managedProduct;

    if (ov.environments?.gitlab) $('ext-link-gitlab').href = ov.environments.gitlab;
    if (ov.environments?.jenkins) $('ext-link-jenkins').href = ov.environments.jenkins;

    $('kpi-containers').textContent = `${ov.healthy_count} / ${ov.total_count}`;
    const pill = $('health-pill');
    if (ov.healthy_count === ov.total_count) {
      pill.textContent = `全部 ${ov.total_count} 项服务在线`;
      pill.className = 'pill pill-ok';
    } else {
      pill.textContent = `${ov.healthy_count} / ${ov.total_count} 服务在线`;
      pill.className = 'pill pill-warn';
    }

    const plist = projs.projects || [];
    $('kpi-projects-count').textContent = `${plist.length} 个`;
    $('kpi-projects-desc').textContent = plist.length
      ? (plist.map(p => p.path).slice(0, 2).join(' · ') + (plist.length > 2 ? ` 等 ${plist.length} 个` : ''))
      : '尚未登记项目，点击右侧接入';

    const tlist = tasks.tasks || [];
    const reviewCnt = tlist.filter(t => t.state === 'review').length;
    $('kpi-tasks-summary').textContent = `${reviewCnt} / ${tlist.length}`;
    $('kpi-tasks-desc').textContent = `待审核 ${reviewCnt} 项 · 累计处理 ${tlist.length} 项`;

    if (ov.managed_product) {
      $('kpi-env-summary').textContent = '独立容器栈';
      $('kpi-env-desc').textContent = `GitLab: ${ov.environments.gitlab || '未配置'}`;
    } else {
      const vueEnv = ov.environments.vue_preview || {};
      $('kpi-env-summary').textContent = vueEnv.version_info?.revision ? vueEnv.version_info.revision.slice(0, 10) : (vueEnv.online ? '在线' : '离线');
      $('kpi-env-desc').textContent = vueEnv.online ? 'Vue 预览环境在线 (HTTP 200)' : '本地预览环境未启动';
    }

    // Services table
    let html = '<table><thead><tr><th>服务名称</th><th>容器标识</th><th>状态</th><th>健康度</th><th>入口</th></tr></thead><tbody>';
    for (const s of ov.services || []) {
      const badge = s.healthy ? '<span class="pill pill-ok">正常</span>' : '<span class="pill pill-err">异常</span>';
      const link = s.url && s.url.startsWith('http') && !s.url.includes('://fde-')
        ? `<a href="${esc(s.url)}" target="_blank" style="color:var(--lark-blue);text-decoration:none;">打开 ↗</a>`
        : '<span style="color:var(--ink-muted);">内网隔离</span>';
      html += `<tr><td><strong>${esc(s.label)}</strong></td><td class="mono">${esc(s.container)}</td><td>${badge}</td><td>${esc(s.health)}</td><td>${link}</td></tr>`;
    }
    html += '</tbody></table>';
    $('services-table-wrap').innerHTML = html;

    // Projects list
    const pWrap = $('projects-overview-list');
    pWrap.innerHTML = '';
    if (!plist.length) {
      pWrap.innerHTML = '<div class="empty-state" style="padding:36px 12px;"><h4>暂无已登记项目</h4><p>请先在「系统与集成设置」配置 GitLab Token，再通过「项目接入向导」添加代码仓库。</p></div>';
    } else {
      for (const p of plist) {
        const cfg = p.current_config || {};
        const div = document.createElement('div');
        div.className = 'proj-item';
        div.innerHTML = `
          <h4>
            <span>${esc(p.label)}</span>
            <code class="mono" style="background:#fff;padding:2px 6px;border-radius:4px;border:1px solid var(--border-card);">${esc(p.path)}</code>
            <span class="pill ${cfg.enabled ? 'pill-ok' : 'pill-warn'}">${cfg.enabled ? '已启用' : '只读/禁用'} · v${esc(p.config_version)}</span>
          </h4>
          <div class="proj-meta">
            <div>控制面 ID: <strong>${esc(p.id)}</strong> · GitLab ID: <strong>${esc(p.gitlab_project_id)}</strong> · 默认分支: <code>${esc(p.default_branch)}</code></div>
            <div>最新提交: <code class="mono">${esc((p.gitlab_head_sha || '—').slice(0, 12))}</code> ${esc(p.gitlab_head_title || '')}</div>
            <div>变更说明: ${esc(p.update_reason || '初始配置')}</div>
          </div>
        `;
        pWrap.appendChild(div);
      }
    }

    // Backups summary on Tab 6
    $('backup-p3-name').textContent = ov.backups?.p3?.archive || '暂无备份记录';
    $('backup-p3-time').textContent = ov.backups?.p3?.status ? `状态: ${ov.backups.p3.status}` : '未检测到本地备份回执';
    $('backup-plat-name').textContent = ov.backups?.platform?.gitlab_archive || '暂无备份记录';
    $('backup-plat-time').textContent = ov.backups?.platform?.created_utc ? `时间: ${fmtBjTime(ov.backups.platform.created_utc)}` : '未检测到平台备份回执';
    $('backup-p7-name').textContent = ov.backups?.p7?.backup_name || '暂无备份记录';
    $('backup-p7-time').textContent = ov.backups?.p7?.observed_at ? `时间: ${fmtBjTime(ov.backups.p7.observed_at)}` : '未检测到知识库备份回执';

    loadOnboarding();
  } catch (e) {
    showToast('加载工作台状态失败: ' + e.message, true);
  }
}

$('btn-run-patrol').addEventListener('click', async () => {
  const btn = $('btn-run-patrol');
  const wrap = $('patrol-result-wrap');
  btn.disabled = true;
  wrap.hidden = false;
  wrap.innerHTML = '<div class="pill pill-info">正在执行全量健康巡检...</div>';
  try {
    const res = await apiPost('/api/product/pipeline/run', { step: 'patrol_check' });
    const parsed = res.result || (res.output ? JSON.parse(res.output) : res);
    const ok = res.ok !== false && (res.exit_code === undefined || res.exit_code === 0);
    wrap.innerHTML = `
      <div class="summary-grid">
        <div class="summary-cell"><div class="k">巡检结论</div><div class="v">${ok ? '<span class="pill pill-ok">巡检通过</span>' : '<span class="pill pill-err">发现异常</span>'}</div></div>
        <div class="summary-cell"><div class="k">服务健康数</div><div class="v num">${esc(parsed.healthy_count ?? '—')} / ${esc(parsed.total_count ?? '—')}</div></div>
        <div class="summary-cell"><div class="k">观测时间</div><div class="v mono">${esc(parsed.observed_at ? fmtBjTime(parsed.observed_at) : '刚刚')}</div></div>
      </div>
      <details class="dev-drawer">
        <summary>查看巡检完整 JSON 证据</summary>
        <pre class="code-box" style="margin-top:8px;">${esc(JSON.stringify(parsed, null, 2))}</pre>
      </details>
    `;
    showToast('全量健康巡检完成');
    await loadOverview();
  } catch (e) {
    wrap.innerHTML = `<div class="pill pill-err">巡检异常: ${esc(e.message)}</div>`;
    showToast(e.message, true);
  } finally {
    btn.disabled = false;
  }
});

// ---------------- Tab 2: Tasks, Kanban & Colored Git Diff ----------------
function statePill(st) {
  const map = {
    new: ['pill-info', '待受理'],
    ready: ['pill-info', '已就绪'],
    simulating: ['pill-warn', '执行中'],
    review: ['pill-ok', '待审核'],
    completed: ['pill-ok', '已完成'],
    merged: ['pill-ok', '已合入'],
    cancelled: ['pill-neutral', '已取消'],
    failed: ['pill-err', '失败'],
  };
  const [cls, label] = map[st] || ['', st || '未知'];
  return `<span class="pill ${cls}">${esc(label)}</span>`;
}

function renderColoredDiff(diffs) {
  if (!diffs || !diffs.length) return '';
  let html = '<div class="fde-diff-group" style="margin-top:16px;"><div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px;"><h4 style="margin:0;font-size:14px;">在线代码变更对比 (Git Diff · ' + diffs.length + ' 个文件)</h4><div style="display:flex;gap:6px;flex-wrap:wrap;"><button type="button" class="diff-zoom-btn btn-diff-zoom-all">⛶ 全屏查看全部 Diff</button><button type="button" id="btn-copy-all-diff" class="btn btn-outline btn-sm">复制完整 Diff</button></div></div>';
  for (const f of diffs) {
    const lines = String(f.diff || '').split('\n');
    let addCnt = 0;
    let delCnt = 0;
    const rows = [];
    for (const line of lines) {
      if (line.startsWith('@@')) {
        rows.push(`<div class="diff-line hunk"><span class="diff-gutter">@@</span><span>${esc(line)}</span></div>`);
      } else if (line.startsWith('+') && !line.startsWith('+++')) {
        addCnt++;
        rows.push(`<div class="diff-line add"><span class="diff-gutter">+</span><span>${esc(line.slice(1))}</span></div>`);
      } else if (line.startsWith('-') && !line.startsWith('---')) {
        delCnt++;
        rows.push(`<div class="diff-line del"><span class="diff-gutter">-</span><span>${esc(line.slice(1))}</span></div>`);
      } else {
        rows.push(`<div class="diff-line ctx"><span class="diff-gutter"> </span><span>${esc(line.startsWith(' ') ? line.slice(1) : line)}</span></div>`);
      }
    }
    const fpath = String(f.new_path || f.old_path || 'diff');
    html += `
      <div class="diff-file" data-diff-path="${esc(fpath)}">
        <div class="diff-file-head">
          <span class="diff-file-path mono">${esc(fpath)}</span>
          <div style="display:flex;align-items:center;gap:8px;">
            <span class="diff-stats mono"><span class="diff-add-stat">+${addCnt}</span><span class="diff-del-stat">-${delCnt}</span></span>
            <button type="button" class="diff-zoom-btn btn-diff-zoom-one" title="全屏查看该文件 Diff">⛶ 全屏</button>
          </div>
        </div>
        <div class="diff-body">${rows.join('')}</div>
      </div>
    `;
  }
  html += '</div>';
  return html;
}

function getFilteredTasks() {
  const raw = state.tasksData?.tasks || [];
  const st = $('task-state-filter').value;
  return st ? raw.filter(t => t.state === st) : raw;
}

function renderTaskViews() {
  const tasks = getFilteredTasks();
  $('tasks-total-badge').textContent = `${tasks.length} 项任务`;

  const isKanban = state.taskView === 'kanban';
  $('tasks-kanban-wrap').hidden = !isKanban;
  $('tasks-split-wrap').style.gridTemplateColumns = isKanban ? '1fr' : '';
  $('product-task-list').closest('.card').hidden = isKanban;

  if (isKanban) {
    const columns = [
      { key: 'todo', title: '待受理 / 排队中', match: s => ['new', 'ready'].includes(s) },
      { key: 'doing', title: 'AI 沙箱执行中', match: s => s === 'simulating' },
      { key: 'review', title: '待审核 MR / 验证', match: s => s === 'review' },
      { key: 'done', title: '已结束 / 已取消', match: s => !['new', 'ready', 'simulating', 'review'].includes(s) },
    ];
    const kWrap = $('tasks-kanban-wrap');
    kWrap.innerHTML = '';
    for (const col of columns) {
      const colTasks = tasks.filter(t => col.match(t.state));
      const colEl = document.createElement('div');
      colEl.className = 'kanban-col';
      colEl.innerHTML = `<div class="kanban-col-head"><span>${col.title}</span><span class="pill pill-nodot num">${colTasks.length}</span></div>`;
      if (!colTasks.length) {
        colEl.innerHTML += '<div style="font-size:12px;color:var(--ink-muted);text-align:center;padding:24px 8px;">暂无任务</div>';
      } else {
        for (const t of colTasks) {
          const card = document.createElement('div');
          card.className = 'kanban-card' + (state.selectedTaskId === t.id ? ' active' : '');
          card.innerHTML = `
            <div class="kanban-card-title">${esc(t.title)}</div>
            <div class="kanban-card-meta">
              <span class="mono">${esc(t.project_path)}</span>
              ${statePill(t.state)}
            </div>
          `;
          card.onclick = () => selectProductTask(t.id);
          colEl.appendChild(card);
        }
      }
      kWrap.appendChild(colEl);
    }
  } else {
    const list = $('product-task-list');
    list.innerHTML = '';
    if (!tasks.length) {
      list.innerHTML = '<div class="empty-state" style="padding:36px 12px;"><h4>当前筛选下暂无任务</h4><p>可点击右上角「发起任务」或在飞书群 @机器人派单。</p></div>';
      return;
    }
    for (const t of tasks) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'task-item' + (state.selectedTaskId === t.id ? ' active' : '');
      btn.innerHTML = `
        <h4>${esc(t.title)}</h4>
        <div class="task-item-sub">
          <span><code class="mono">${esc(t.project_path)}</code> · ${statePill(t.state)}</span>
          <span class="mono">${esc(t.id.slice(0, 8))}</span>
        </div>
      `;
      btn.onclick = () => selectProductTask(t.id);
      list.appendChild(btn);
    }
  }
}

async function loadTasks() {
  try {
    const pid = $('task-project-filter').value;
    const url = pid ? `/api/product/tasks?project_id=${encodeURIComponent(pid)}` : '/api/product/tasks';
    state.tasksData = await apiGet(url);
    $('nav-tasks-count').textContent = String((state.tasksData.tasks || []).length);
    const filtered = getFilteredTasks();
    if (filtered.length && !filtered.some(t => t.id === state.selectedTaskId)) {
      state.selectedTaskId = filtered[0].id;
    }
    renderTaskViews();
    if (state.selectedTaskId && filtered.length) {
      selectProductTask(state.selectedTaskId);
    }
  } catch (e) {
    showToast('加载任务列表失败: ' + e.message, true);
  }
}

async function selectProductTask(taskId) {
  state.selectedTaskId = taskId;
  renderTaskViews();
  const detailBox = $('product-task-detail');
  detailBox.innerHTML = '<div class="empty-state"><p>正在加载任务详情、事件流与 GitLab 实时 Diff...</p></div>';
  try {
    const d = await apiGet(`/api/product/tasks/${encodeURIComponent(taskId)}/detail`);
    const t = d.task;

    let mrHtml = '';
    if (d.gitlab_mr) {
      const mr = d.gitlab_mr;
      mrHtml = `
        <div class="proj-item" style="margin:14px 0;background:var(--lark-blue-tint);border-color:#d6e4ff;">
          <h4>
            <span>关联 GitLab MR !${esc(mr.iid)}: ${esc(mr.title)}</span>
            <span class="pill ${mr.state === 'merged' ? 'pill-ok' : 'pill-info'}">${esc(mr.state)}</span>
          </h4>
          <div class="proj-meta">
            <div>分支流向: <code class="mono">${esc(mr.source_branch)}</code> → <code class="mono">${esc(mr.target_branch)}</code></div>
            <div>候选 SHA: <code class="mono">${esc((mr.sha || '').slice(0, 12))}</code> · 合入 SHA: <code class="mono">${esc((mr.merge_commit_sha || '待合入').slice(0, 12))}</code></div>
            <div style="margin-top:8px;">
              <a href="${esc(mr.web_url)}" target="_blank" class="btn btn-primary btn-sm">在 GitLab 查看 MR !${esc(mr.iid)} ↗</a>
            </div>
          </div>
        </div>
      `;
    }

    const timelineHtml = (d.events || []).length
      ? '<div class="timeline">' + d.events.map(ev => `
          <div class="tl-item">
            <span class="tl-dot"></span>
            <div class="tl-head">
              <strong>${esc(ev.action)}</strong>
              <span class="pill pill-nodot">${esc(ev.old_state || 'init')} → ${esc(ev.new_state)}</span>
            </div>
            <div class="tl-sub">操作者: ${esc(ev.actor_name)} · <span class="mono">${esc(fmtBjTime(ev.created_at))}</span></div>
          </div>
        `).join('') + '</div>'
      : '<p class="card-sub">暂无事件流记录</p>';

    let routingHtml = '';
    if (d.routing_preview) {
      const rp = d.routing_preview;
      const stageMap = {
        changed_paths: '按改动文件路径精准命中',
        issue_text: '按问题关键词/目录命中',
        default_module: '默认兜底模块',
        fallback: '全局兜底负责人',
      };
      const modsTxt = (rp.matched_modules || []).map(m => `<span class="pill pill-info pill-nodot">${esc(m.name)} (${esc(m.key)})</span>`).join(' ');
      const ownersTxt = (rp.owners || []).map(p => `@${esc(p.username || ('UID:' + p.id))}`).join('、') || '未配置';
      const revsTxt = (rp.reviewers || []).map(p => `@${esc(p.username || ('UID:' + p.id))}`).join('、') || '未配置';
      const reasonsTxt = (rp.matched_modules || []).flatMap(m => m.reasons || []).slice(0, 4).join('；');
      routingHtml = `
        <div class="proj-item" style="margin:12px 0;background:#f7faff;border-color:#d6e4ff;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:6px;">
            <div><strong>模块责任自动路由</strong> <span class="pill pill-ok pill-nodot" style="margin-left:6px;">${esc(stageMap[rp.stage] || rp.stage)}</span></div>
            <div>${modsTxt}</div>
          </div>
          <div class="proj-meta">
            <div>匹配负责人 (Assignee): <strong>${ownersTxt}</strong> · 匹配审核人 (Reviewer): <strong>${revsTxt}</strong></div>
            ${reasonsTxt ? `<div>命中依据: ${esc(reasonsTxt)}</div>` : ''}
          </div>
        </div>
      `;
    }

    let reviewHtml = '';
    if (d.gitlab_mr) {
      const mr = d.gitlab_mr;
      const gl = state.gitlabOAuth;
      const isOpen = mr.state === 'opened';
      const notes = (d.gitlab_notes || []).filter(n => !n.system);
      const notesHtml = notes.length
        ? `<div class="review-notes-list">${notes.slice(0, 8).map(n => `
            <div class="review-note-item">
              <div class="review-note-meta">
                <strong>@${esc(n.author)}</strong>
                <span class="mono">${esc(fmtBjTime(n.created_at))}</span>
              </div>
              <div style="line-height:1.65;">${renderSafeMarkdown(n.body)}</div>
            </div>
          `).join('')}</div>`
        : '<div class="card-sub" style="margin-top:8px;">暂无人工评审评论记录</div>';

      if (gl.connected && gl.user) {
        const perms = d.reviewer_permissions || {};
        const hasPermInfo = perms.connected === true;
        const canComment = hasPermInfo ? Boolean(perms.can_comment) : true;
        const canApprove = hasPermInfo ? Boolean(perms.can_approve) : true;
        const canMerge = hasPermInfo ? Boolean(perms.can_merge) : true;
        const canClose = hasPermInfo ? Boolean(perms.can_close) : true;
        const canAssign = hasPermInfo ? Boolean(perms.can_assign) : true;
        const hasMaintainerActions = canApprove || canMerge || canClose || canAssign;
        const roleBadge = perms.role_label
          ? `<span class="pill ${hasMaintainerActions ? 'pill-ok' : (canComment ? 'pill-info' : 'pill-nodot')} pill-nodot" style="margin-left:6px;">${esc(perms.role_label)}</span>`
          : '';
        const actionAreaHtml = (!canComment && !hasMaintainerActions)
          ? `<div class="card-sub" style="padding:10px 12px;background:#f7f8fa;border:1px solid var(--border);border-radius:8px;margin-top:8px;">当前账号 <strong>@${esc(gl.user.username)}</strong> 在该项目为「${esc(perms.role_label || '无评审权限')}」，仅支持只读查看代码 Diff 与评审记录。</div>`
          : `
            <textarea id="review-comment-input" rows="3" placeholder="${hasMaintainerActions ? '填写代码评审意见、验证结论或驳回原因（发表评论和驳回时必填，批准/合入时选填）...' : '填写您的代码自查或评审意见（必填）...'}"></textarea>
            <div class="review-actions-bar">
              ${hasMaintainerActions && isOpen ? `
                <label style="display:inline-flex;align-items:center;gap:6px;font-size:12.5px;color:var(--ink-secondary);cursor:pointer;">
                  <input id="review-remove-draft" type="checkbox" checked style="width:auto;">
                  <span>合入时自动解除 Draft / WIP 草稿标记</span>
                </label>
              ` : `<span class="card-sub">${!isOpen ? `MR 当前状态：${esc(mr.state)}` : '当前为项目开发者权限，仅支持发表评审意见；批准与合入由项目审核人 (Maintainer) 操作'}</span>`}
              <div style="display:flex;gap:8px;flex-wrap:wrap;">
                ${canComment ? '<button type="button" class="btn btn-outline btn-sm" data-review-action="comment">仅发表评审评论</button>' : ''}
                ${isOpen && hasMaintainerActions ? `
                  ${canAssign ? '<button type="button" class="btn btn-secondary btn-sm" data-review-action="assign_owners">按命中模块指派 MR</button>' : ''}
                  ${canApprove ? '<button type="button" class="btn btn-success btn-sm" data-review-action="approve">✓ 批准 MR</button>' : ''}
                  ${canMerge ? '<button type="button" class="btn btn-primary btn-sm" data-review-action="merge">批准并合入 MR</button>' : ''}
                  ${canClose ? '<button type="button" class="btn btn-danger-outline btn-sm" data-review-action="close">驳回并关闭 MR</button>' : ''}
                ` : (!isOpen && hasMaintainerActions ? `<span class="pill pill-nodot">MR 当前状态：${esc(mr.state)}</span>` : '')}
              </div>
            </div>
          `;
        reviewHtml = `
          <div class="review-box">
            <div class="review-box-head">
              <div>
                <strong style="font-size:14px;">在线代码审核工作台</strong>
                <span class="pill pill-ok" style="margin-left:8px;">当前账号: @${esc(gl.user.username)} (${esc(gl.user.name)})</span>
                ${roleBadge}
              </div>
              <span class="card-sub">按您在本项目的实时 GitLab 权限动态展示可执行操作</span>
            </div>
            ${actionAreaHtml}
            <div style="margin-top:12px;">
              <div style="font-size:12.5px;font-weight:600;color:var(--ink-secondary);">GitLab MR 评审与批准记录 (${notes.length})</div>
              ${notesHtml}
            </div>
          </div>
        `;
      } else {
        reviewHtml = `
          <div class="review-box">
            <div class="review-box-head" style="margin-bottom:6px;">
              <div>
                <strong style="font-size:14px;">在线代码审核工作台（GitLab OAuth 真实身份直连）</strong>
                <p class="card-sub">为确保审计追责真实有效，请先关联您本人的 GitLab 账号，关联后即可直接在当前页面批准、评论、驳回或合入该 MR。</p>
              </div>
              <button type="button" id="btn-inline-connect-gitlab" class="btn btn-primary btn-sm">关联我的 GitLab 账号开始审核</button>
            </div>
            <div style="margin-top:10px;">
              <div style="font-size:12.5px;font-weight:600;color:var(--ink-secondary);">GitLab MR 评审与批准记录 (${notes.length})</div>
              ${notesHtml}
            </div>
          </div>
        `;
      }
    }

    detailBox.innerHTML = `
      <div class="card-header">
        <div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-bottom:6px;">
            <span class="pill pill-info pill-nodot mono">${esc(t.project_path)}</span>
            ${statePill(t.state)}
          </div>
          <h3>${esc(t.title)}</h3>
        </div>
        <button type="button" id="btn-copy-task-uuid" class="btn btn-outline btn-sm mono">${esc(t.id.slice(0, 8))}… 复制</button>
      </div>
      <div class="summary-grid">
        <div class="summary-cell"><div class="k">创建人</div><div class="v">${esc(t.creator_name)}</div></div>
        <div class="summary-cell"><div class="k">任务来源</div><div class="v mono">${esc(t.source)}</div></div>
        <div class="summary-cell"><div class="k">基线 Commit</div><div class="v mono">${esc((t.base_sha || '—').slice(0, 12))}</div></div>
        <div class="summary-cell"><div class="k">更新时间</div><div class="v mono">${esc(fmtBjTime(t.updated_at))}</div></div>
      </div>
      <div class="proj-item" style="margin-bottom:12px;">
        <div style="font-size:12px;color:var(--ink-muted);margin-bottom:4px;">需求与复现描述</div>
        <div style="white-space:pre-wrap;line-height:1.7;">${esc(t.description || '无详细描述')}</div>
      </div>
      ${mrHtml}
      ${routingHtml}
      ${reviewHtml}
      ${renderColoredDiff(d.gitlab_diffs)}
      <div style="margin-top:18px;">
        <h4 style="margin:0 0 8px;font-size:14px;">全链路事件时间线 (${(d.events || []).length} 条)</h4>
        ${timelineHtml}
      </div>
    `;
    $('btn-copy-task-uuid').onclick = () => copyText(t.id, '任务 UUID 已复制');
    const inlineConnect = $('btn-inline-connect-gitlab');
    if (inlineConnect) inlineConnect.onclick = startGitlabOAuthFlow;
    detailBox.querySelectorAll('[data-review-action]').forEach(btn => {
      btn.addEventListener('click', async () => {
        const action = btn.dataset.reviewAction;
        const comment = ($('review-comment-input')?.value || '').trim();
        const removeDraft = Boolean($('review-remove-draft')?.checked);
        if ((action === 'comment' || action === 'close') && !comment) {
          showToast(action === 'close' ? '驳回并关闭 MR 时请先填写驳回原因' : '请先填写评审意见', true);
          $('review-comment-input')?.focus();
          return;
        }
        if (action === 'merge') {
          const mr = d.gitlab_mr || {};
          const ok = await fdeConfirm({
            title: `确认合入 MR !${mr.iid}`,
            icon: '🔀',
            tone: 'info',
            message: `将以 @${state.gitlabOAuth.user?.username} 身份把 \`${mr.source_branch}\` 合并至目标分支 \`${mr.target_branch}\`。`,
            confirmText: '确认合入',
          });
          if (!ok) return;
        }
        if (action === 'close') {
          const mr = d.gitlab_mr || {};
          const ok = await fdeConfirm({
            title: `确认驳回并关闭 MR !${mr.iid}`,
            icon: '⛔',
            tone: 'danger',
            message: `驳回并关闭 MR !${mr.iid} 后，本次评审将终止。`,
            confirmText: '确认驳回并关闭',
          });
          if (!ok) return;
        }
        const allBtns = detailBox.querySelectorAll('[data-review-action]');
        allBtns.forEach(b => { b.disabled = true; });
        try {
          const res = await apiPost(`/api/product/tasks/${encodeURIComponent(t.id)}/review-action`, {
            action,
            comment,
            remove_draft: removeDraft,
          });
          showToast(res.message || '审核操作已完成');
          await selectProductTask(t.id);
        } catch (err) {
          showToast(err.message, true);
          allBtns.forEach(b => { b.disabled = false; });
        }
      });
    });
    const copyDiffBtn = $('btn-copy-all-diff');
    if (copyDiffBtn) {
      copyDiffBtn.onclick = () => {
        const rawDiff = (d.gitlab_diffs || []).map(f => `--- a/${f.old_path}\n+++ b/${f.new_path}\n${f.diff}`).join('\n\n');
        copyText(rawDiff, '完整 Git Diff 已复制');
      };
    }
  } catch (e) {
    detailBox.innerHTML = `<div class="empty-state"><h4>加载失败</h4><p>${esc(e.message)}</p></div>`;
  }
}

$('task-project-filter').addEventListener('change', loadTasks);
$('task-state-filter').addEventListener('change', renderTaskViews);
document.querySelectorAll('[data-task-view]').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('[data-task-view]').forEach(b => b.classList.remove('active'));
    btn.classList.add('active');
    state.taskView = btn.dataset.taskView;
    renderTaskViews();
  });
});

// ---------------- Tab 3: Pipeline Center ----------------
async function populatePipelineTaskPicker() {
  if (!state.tasksData) {
    try { state.tasksData = await apiGet('/api/product/tasks'); } catch (_) { return; }
  }
  const picker = $('pipe-task-picker');
  picker.innerHTML = '<option value="">— 选择任务自动填充 —</option>';
  const actions = state.tasksData.external_actions || [];
  const links = state.tasksData.intake_links || [];
  for (const act of actions) {
    const link = links.find(l => l.task_id === act.task_id);
    const parentId = link ? link.intake_task_id : act.task_id;
    const opt = document.createElement('option');
    opt.value = JSON.stringify({ parentId, requestId: act.request_id });
    opt.textContent = `MR !${act.mr_iid || '?'} · ${act.source_branch || act.action_kind} (${act.state})`;
    picker.appendChild(opt);
  }
  if (actions.length && !$('pipe-parent-id').value) {
    picker.selectedIndex = 1;
    picker.dispatchEvent(new Event('change'));
  }
  $('pipe-mode-hint').textContent = state.managedProduct ? '独立产品模式（请通过 GitLab/Jenkins 触发）' : '本地联调模式 · 支持网页直连';
}

$('pipe-task-picker').addEventListener('change', e => {
  if (!e.target.value) return;
  try {
    const { parentId, requestId } = JSON.parse(e.target.value);
    $('pipe-parent-id').value = parentId || '';
    $('pipe-request-id').value = requestId || '';
  } catch (_) { }
});

document.querySelectorAll('[data-pipe]').forEach(btn => {
  btn.addEventListener('click', async () => {
    const step = btn.dataset.pipe;
    const out = $('pipeline-output');
    const sum = $('pipeline-summary-wrap');
    btn.disabled = true;
    sum.innerHTML = `<div class="pill pill-info">正在执行阶段 [${esc(step)}]，请稍候...</div>`;
    try {
      const res = await apiPost('/api/product/pipeline/run', {
        step,
        parent_id: $('pipe-parent-id').value.trim() || '00000000-0000-0000-0000-000000000000',
        request_id: $('pipe-request-id').value.trim() || '00000000-0000-0000-0000-000000000000',
        environment: $('pipe-env').value.trim() || 'vue-preview',
      });
      const payload = res.result || res;
      out.textContent = JSON.stringify(payload, null, 2);
      const ok = res.exit_code === undefined || res.exit_code === 0;
      sum.innerHTML = `
        <div class="summary-grid">
          <div class="summary-cell"><div class="k">执行阶段</div><div class="v mono">${esc(step)}</div></div>
          <div class="summary-cell"><div class="k">执行状态</div><div class="v">${ok ? '<span class="pill pill-ok">通过</span>' : '<span class="pill pill-err">失败 (exit ' + esc(res.exit_code) + ')</span>'}</div></div>
          <div class="summary-cell"><div class="k">目标环境</div><div class="v mono">${esc($('pipe-env').value.trim())}</div></div>
        </div>
      `;
      showToast(`阶段 [${step}] 执行完成`);
    } catch (e) {
      out.textContent = e.message;
      sum.innerHTML = `<div class="pill pill-err">${esc(e.message)}</div>`;
      showToast(e.message, true);
    } finally {
      btn.disabled = false;
    }
  });
});

// ---------------- Tab 4: Module Ownership Matrix & Route Simulator ----------------
function renderModuleMatrix() {
  const wrap = $('module-matrix-list');
  if (!wrap) return;
  wrap.innerHTML = '';
  if (!state.matrixModules.length) {
    wrap.innerHTML = '<div class="empty-state" style="padding:28px 12px;"><h4>暂无模块配置</h4><p>请先选择已登记项目，或点击「＋ 新增模块」添加研发责任模块。</p></div>';
    return;
  }
  const memberOptions = ['<option value="">— 从 GitLab 成员快选 —</option>']
    .concat(state.matrixMembers.map(m => `<option value="${esc(m.id)}|${esc(m.username)}|${esc(m.name)}">${esc(m.name)} (@${esc(m.username)} · UID:${esc(m.id)})</option>`))
    .join('');

  const simActorSel = $('sim-actor-select');
  if (simActorSel) {
    const prevActor = simActorSel.value;
    simActorSel.innerHTML = '<option value="">— 不指定（使用模块默认负责人）—</option>'
      + '<option value="__REPORTER__|测试 / 运营提单人">🙋 测试 / 运营提单（非研发岗，无 GitLab 账号）</option>'
      + state.matrixMembers.map(m => `<option value="${esc(m.id)}|${esc(m.username)}|${esc(m.name)}">研发：${esc(m.name)} (@${esc(m.username)} · UID:${esc(m.id)})</option>`).join('');
    if (prevActor) simActorSel.value = prevActor;
  }

  state.matrixModules.forEach((mod, idx) => {
    const owner = mod.owner || {};
    const rev = mod.reviewer || {};
    const mode = mod.ownership_mode === 'shared' ? 'shared' : 'exclusive';
    const card = document.createElement('div');
    card.className = 'module-card';
    card.dataset.modIdx = String(idx);
    card.innerHTML = `
      <div class="module-card-head">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong style="font-size:13.5px;">模块 #${idx + 1}</strong>
          <span class="pill pill-nodot ${mode === 'shared' ? 'mode-badge-shared' : 'mode-badge-exclusive'}" data-mode-pill>${mode === 'shared' ? '公共协作模块' : '专属负责模块'}</span>
          <label style="display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--ink-secondary);cursor:pointer;">
            <input type="radio" name="default-module-radio" data-field="is_default" ${mod.is_default ? 'checked' : ''} style="width:auto;">
            <span>设为默认兜底</span>
          </label>
        </div>
        <button type="button" class="btn btn-ghost btn-sm" data-remove-mod="${idx}" ${state.matrixModules.length <= 1 ? 'disabled' : ''}>删除</button>
      </div>
      <div class="form-row-3">
        <label class="field-label">模块标识 (key)
          <input type="text" class="mono" data-field="key" value="${esc(mod.key || '')}" placeholder="例如 order / auth">
        </label>
        <label class="field-label">模块显示名称
          <input type="text" data-field="name" value="${esc(mod.name || '')}" placeholder="例如 订单与结算">
        </label>
        <label class="field-label">协作归属模式
          <select data-field="ownership_mode">
            <option value="exclusive" ${mode === 'exclusive' ? 'selected' : ''}>专属模块（固定指派下方负责人）</option>
            <option value="shared" ${mode === 'shared' ? 'selected' : ''}>公共模块（所有人可改，指派给提交人）</option>
          </select>
        </label>
      </div>
      <div class="form-row-2">
        <label class="field-label">负责代码目录或文件名（逗号分隔）
          <input type="text" class="mono" data-field="path_prefixes" value="${esc((mod.path_prefixes || [mod.path_prefix || '.']).join(', '))}" placeholder="例如 src/views/order/, server.py, index.html">
        </label>
        <label class="field-label">业务匹配关键词（逗号分隔，快速命中）
          <input type="text" data-field="keywords" value="${esc((mod.keywords || []).join(', '))}" placeholder="例如 订单, 支付, 退款, 登录">
        </label>
      </div>
      <label class="field-label">模块职责说明（可选 · 供 AI 大模型理解大白话提问）
        <input type="text" data-field="description" value="${esc(mod.description || '')}" placeholder="例如：负责页面配色、字体排版、按钮视觉与响应式样式调整">
      </label>
      <div class="form-row-2">
        <div class="proj-item" style="padding:10px;background:#fff;">
          <div style="font-size:12px;font-weight:600;margin-bottom:6px;" data-owner-title>${mode === 'shared' ? '公共模块兜底负责人（提交人未知时生效）' : '专属模块负责人 (MR Assignee)'}</div>
          ${state.matrixMembers.length ? `<select data-pick-member="owner" style="margin-bottom:6px;">${memberOptions}</select>` : ''}
          <div class="form-row-2" style="gap:6px;margin-bottom:6px;">
            <input type="number" min="1" data-field="owner_id" value="${esc(owner.id || '')}" placeholder="GitLab UID">
            <input type="text" data-field="owner_username" value="${esc(owner.username || '')}" placeholder="GitLab 用户名">
          </div>
          <input type="text" class="mono" data-field="owner_feishu" value="${esc(owner.feishu_open_id || '')}" placeholder="飞书 Open ID (ou_...，可选)">
        </div>
        <div class="proj-item" style="padding:10px;background:#fff;">
          <div style="font-size:12px;font-weight:600;margin-bottom:6px;">代码审核人 (MR Reviewer · 合并把关)</div>
          ${state.matrixMembers.length ? `<select data-pick-member="reviewer" style="margin-bottom:6px;">${memberOptions}</select>` : ''}
          <div class="form-row-2" style="gap:6px;margin-bottom:6px;">
            <input type="number" min="1" data-field="reviewer_id" value="${esc(rev.id || '')}" placeholder="GitLab UID">
            <input type="text" data-field="reviewer_username" value="${esc(rev.username || '')}" placeholder="GitLab 用户名">
          </div>
          <input type="text" class="mono" data-field="reviewer_feishu" value="${esc(rev.feishu_open_id || '')}" placeholder="飞书 Open ID (ou_...，可选)">
        </div>
      </div>
    `;
    const modeSel = card.querySelector('[data-field="ownership_mode"]');
    if (modeSel) {
      modeSel.addEventListener('change', () => {
        const isShared = modeSel.value === 'shared';
        const pill = card.querySelector('[data-mode-pill]');
        const titleEl = card.querySelector('[data-owner-title]');
        if (pill) {
          pill.textContent = isShared ? '公共协作模块' : '专属负责模块';
          pill.className = `pill pill-nodot ${isShared ? 'mode-badge-shared' : 'mode-badge-exclusive'}`;
        }
        if (titleEl) {
          titleEl.textContent = isShared ? '公共模块兜底负责人（提交人未知时生效）' : '专属模块负责人 (MR Assignee)';
        }
      });
    }
    card.querySelectorAll('[data-pick-member]').forEach(sel => {
      sel.addEventListener('change', () => {
        if (!sel.value) return;
        const [uid, uname] = sel.value.split('|');
        const role = sel.dataset.pickMember;
        card.querySelector(`[data-field="${role}_id"]`).value = uid;
        card.querySelector(`[data-field="${role}_username"]`).value = uname;
        const dirHit = state.personDirMap[Number(uid)];
        const feishuEl = card.querySelector(`[data-field="${role}_feishu"]`);
        if (dirHit && dirHit.feishu_open_id && feishuEl) {
          feishuEl.value = dirHit.feishu_open_id;
        }
      });
    });
    const rmBtn = card.querySelector('[data-remove-mod]');
    if (rmBtn) {
      rmBtn.addEventListener('click', () => {
        state.matrixModules = collectModulesFromUI();
        state.matrixModules.splice(idx, 1);
        renderModuleMatrix();
      });
    }
    wrap.appendChild(card);
  });
}

function collectModulesFromUI() {
  const cards = document.querySelectorAll('#module-matrix-list .module-card');
  const out = [];
  cards.forEach(card => {
    const val = f => (card.querySelector(`[data-field="${f}"]`)?.value || '').trim();
    const prefixes = val('path_prefixes').split(/[,，\n]+/).map(s => s.trim()).filter(Boolean);
    const keywords = val('keywords').split(/[,，;；\n]+/).map(s => s.trim()).filter(Boolean);
    const makePerson = role => {
      const idNum = Number(val(`${role}_id`));
      const uname = val(`${role}_username`);
      const fid = val(`${role}_feishu`);
      if (!idNum && !uname && !fid) return null;
      return {
        id: idNum > 0 ? idNum : null,
        username: uname,
        name: uname,
        feishu_open_id: fid,
      };
    };
    out.push({
      key: val('key') || 'default',
      name: val('name') || val('key') || '默认模块',
      description: val('description'),
      ownership_mode: val('ownership_mode') === 'shared' ? 'shared' : 'exclusive',
      path_prefixes: prefixes.length ? prefixes : ['.'],
      keywords,
      owner: makePerson('owner'),
      reviewer: makePerson('reviewer'),
      is_default: Boolean(card.querySelector('[data-field="is_default"]')?.checked),
    });
  });
  return out;
}

function renderRegisteredProjectsGrid() {
  const wrap = $('registered-projects-grid');
  const newPanel = $('new-project-panel');
  if (!wrap) return;
  const activePid = $('matrix-project-select')?.value || '';
  if (!state.projects.length) {
    wrap.innerHTML = '<div class="empty-state" style="grid-column:1/-1;padding:24px 12px;"><h4>尚未接入任何 GitLab 项目</h4><p>请先在下方填写项目信息完成预检与登记，登记后即可在「步骤 2」配置多模块负责人。</p></div>';
    if (newPanel) newPanel.hidden = false;
    return;
  }
  wrap.innerHTML = '';
  for (const p of state.projects) {
    const cfg = p.current_config || {};
    const paths = cfg.allowed_paths || [];
    const cmd = Array.isArray(cfg.command) ? cfg.command.join(' ') : (Array.isArray(cfg.test_command) ? cfg.test_command.join(' ') : '未配置');
    const modCount = Array.isArray(cfg.modules) ? cfg.modules.length : 0;
    const testJob = String(cfg.test_jenkins_job || '').trim();
    const prodJob = String(cfg.prod_jenkins_job || '').trim();
    const previewUrl = String(cfg.test_preview_url || '').trim();
    const prodPreviewUrl = String(cfg.prod_preview_url || '').trim();
    const isEnabled = Boolean(cfg.enabled);
    const isActive = String(p.id) === String(activePid);
    const card = document.createElement('div');
    card.className = isActive ? 'managed-proj-card active' : 'managed-proj-card';
    card.innerHTML = `
      <div>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <strong style="font-size:14.5px;">${esc(p.label)}</strong>
            <span class="pill pill-info pill-nodot mono">GL#${esc(p.gitlab_project_id)}</span>
            <span class="pill pill-nodot mono">v${esc(p.config_version || 1)}</span>
            ${isEnabled ? '<span class="pill pill-ok">已启用收单</span>' : '<span class="pill pill-warn">已停用</span>'}
          </div>
          ${isActive ? '<span class="pill pill-info pill-nodot">当前配置中</span>' : ''}
        </div>
        <div class="proj-meta">
          <div class="mono" style="font-size:12px;">${esc(p.path)} · 分支 <strong>${esc(p.default_branch || cfg.default_branch || 'main')}</strong></div>
          <div style="margin-top:4px;">测试命令：<code class="mono">${esc(cmd)}</code> · 模块数：<strong>${modCount}</strong></div>
          <div style="margin-top:4px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span>测试 Job：${testJob ? `<code class="mono" style="color:var(--lark-blue);">${esc(testJob)}</code>` : '<span style="color:var(--ink-muted);">未绑定</span>'}</span>
            ${previewUrl ? `<a href="${esc(previewUrl)}" target="_blank" onclick="event.stopPropagation()" style="font-size:12px;color:var(--lark-blue);">🌐 测试 ${esc(previewUrl)} ↗</a>` : ''}
          </div>
          <div style="margin-top:3px;display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <span>正式 Job：${prodJob ? `<code class="mono" style="color:#087f5b;">${esc(prodJob)}</code>` : '<span style="color:var(--ink-muted);">未绑定</span>'}</span>
            ${prodPreviewUrl ? `<a href="${esc(prodPreviewUrl)}" target="_blank" onclick="event.stopPropagation()" style="font-size:12px;color:#087f5b;">🚀 正式 ${esc(prodPreviewUrl)} ↗</a>` : ''}
          </div>
        </div>
        <div class="managed-proj-tags">
          <span style="font-size:11.5px;color:var(--ink-muted);margin-right:2px;">白名单:</span>
          ${paths.length ? paths.map(x => `<span class="path-tag">${esc(x)}</span>`).join('') : '<span class="path-tag">未设置</span>'}
        </div>
      </div>
      <div style="display:flex;gap:8px;justify-content:space-between;align-items:center;border-top:1px solid var(--border-card);padding-top:10px;flex-wrap:wrap;">
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="btn ${isEnabled ? 'btn-ghost' : 'btn-primary'} btn-sm" data-toggle-project="${esc(p.id)}" data-next-enabled="${isEnabled ? '0' : '1'}">${isEnabled ? '停用项目' : '✓ 启用收单'}</button>
          <button type="button" class="btn btn-ghost btn-sm" data-reset-dev="${esc(p.id)}" title="将测试联调分支 dev 重置对齐为受保护默认分支（清理废弃试验提交）">重置 dev</button>
        </div>
        <div style="display:flex;gap:8px;">
          <button type="button" class="btn btn-outline btn-sm" data-edit-project="${esc(p.id)}">编辑边界与命令</button>
          <button type="button" class="btn ${isActive ? 'btn-primary' : 'btn-secondary'} btn-sm" data-select-project="${esc(p.id)}">${isActive ? '正在配置模块' : '管理模块分工'}</button>
        </div>
      </div>
    `;
    card.addEventListener('click', ev => {
      if (ev.target.closest('[data-edit-project]') || ev.target.closest('[data-toggle-project]') || ev.target.closest('[data-reset-dev]')) return;
      const sel = $('matrix-project-select');
      if (sel) {
        sel.value = String(p.id);
        if ($('standards-project-select')) $('standards-project-select').value = String(p.id);
        renderRegisteredProjectsGrid();
        loadProjectModules();
        loadProjectStandards();
      }
    });
    const toggleBtn = card.querySelector('[data-toggle-project]');
    if (toggleBtn) {
      toggleBtn.addEventListener('click', async ev => {
        ev.stopPropagation();
        const nextEnabled = toggleBtn.dataset.nextEnabled === '1';
        toggleBtn.disabled = true;
        try {
          const res = await apiPost(`/api/product/projects/${encodeURIComponent(p.id)}/toggle`, {
            enabled: nextEnabled,
            reason: nextEnabled ? '通过项目卡片一键启用飞书收单与自动修复' : '通过项目卡片一键停用项目收单',
          });
          showToast(res.message || (nextEnabled ? '项目已启用' : '项目已停用'));
          await loadOverview();
          renderRegisteredProjectsGrid();
          if (String($('matrix-project-select')?.value) === String(p.id)) {
            await loadProjectModules();
          }
        } catch (err) {
          showToast('切换状态失败: ' + err.message, true);
          toggleBtn.disabled = false;
        }
      });
    }
    const editBtn = card.querySelector('[data-edit-project]');
    if (editBtn) {
      editBtn.addEventListener('click', ev => {
        ev.stopPropagation();
        openEditProjectModal(p);
      });
    }
    const resetDevBtn = card.querySelector('[data-reset-dev]');
    if (resetDevBtn) {
      resetDevBtn.addEventListener('click', async ev => {
        ev.stopPropagation();
        const defBr = p.default_branch || cfg.default_branch || 'main';
        const ok = await fdeConfirm({
          title: `重置「${p.label}」的 dev 联调分支`,
          icon: '🧹',
          tone: 'danger',
          message: `确认将测试联调分支 \`dev\` 重置对齐为 \`${defBr}\` 吗？`,
          note: `这会清除 \`dev\` 上尚未合入 \`${defBr}\` 的历史试验提交，不会影响各需求自己的干净功能分支。`,
          noteTone: 'warn',
          confirmText: '确认重置 dev',
        });
        if (!ok) return;
        resetDevBtn.disabled = true;
        resetDevBtn.textContent = '重置中...';
        try {
          const res = await apiPost(`/api/product/projects/${encodeURIComponent(p.id)}/reset-dev`, {
            reason: `管理员手动重置 ${p.label} 的 dev 分支对齐 ${defBr}`,
          });
          showToast(res.message || 'dev 分支已重置对齐主干');
        } catch (err) {
          showToast('重置 dev 失败: ' + err.message, true);
        } finally {
          resetDevBtn.disabled = false;
          resetDevBtn.textContent = '重置 dev';
        }
      });
    }
    wrap.appendChild(card);
  }
}

function openEditProjectModal(project) {
  const modal = $('modal-edit-project');
  const form = $('form-edit-project');
  if (!modal || !form || !project) return;
  const cfg = project.current_config || {};
  $('edit-proj-title').textContent = `编辑项目边界 · ${project.label}`;
  $('edit-proj-subtitle').textContent = `${project.path}（GitLab ID ${project.gitlab_project_id} · 当前版本 v${project.config_version || 1}）`;
  form.elements.project_id.value = project.id;
  form.elements.label.value = project.label || '';
  form.elements.default_branch.value = project.default_branch || cfg.default_branch || 'main';
  const cmdArr = Array.isArray(cfg.command) ? cfg.command : (Array.isArray(cfg.test_command) ? cfg.test_command : []);
  form.elements.command.value = cmdArr.join(' ');
  const mods = Array.isArray(cfg.modules) ? cfg.modules : [];
  const defMod = mods.find(m => m.is_default || m.key === 'default') || mods[0] || {};
  form.elements.owner_id.value = defMod.owner?.id || '';
  form.elements.reviewer_id.value = defMod.reviewer?.id || '';
  form.elements.test_image_digest.value = cfg.image_digest || '';
  if (form.elements.test_jenkins_job) form.elements.test_jenkins_job.value = cfg.test_jenkins_job || '';
  if (form.elements.prod_jenkins_job) form.elements.prod_jenkins_job.value = cfg.prod_jenkins_job || '';
  if (form.elements.test_preview_url) form.elements.test_preview_url.value = cfg.test_preview_url || '';
  if (form.elements.prod_preview_url) form.elements.prod_preview_url.value = cfg.prod_preview_url || '';
  form.elements.reason.value = '通过管理后台调整项目目录白名单与测试配置';
  state.chipEditors.editProjPaths.setValues((cfg.allowed_paths || []).join(','));
  modal.showModal();
}

$('btn-close-edit-proj')?.addEventListener('click', () => $('modal-edit-project').close());
$('btn-cancel-edit-proj')?.addEventListener('click', () => $('modal-edit-project').close());
document.querySelectorAll('[data-edit-cmd-preset]').forEach(btn => {
  btn.addEventListener('click', () => {
    $('form-edit-project').elements.command.value = btn.dataset.editCmdPreset;
  });
});

$('form-edit-project')?.addEventListener('submit', async e => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const pid = Number(fd.get('project_id'));
  const paths = state.chipEditors.editProjPaths.getValues();
  if (!paths.length) {
    showToast('请至少添加一个白名单目录或文件名（严禁填 /）', true);
    return;
  }
  const ownerRaw = String(fd.get('owner_id') || '').trim();
  const revRaw = String(fd.get('reviewer_id') || '').trim();
  const digestRaw = String(fd.get('test_image_digest') || '').trim();
  const payload = {
    label: String(fd.get('label') || '').trim(),
    default_branch: String(fd.get('default_branch') || '').trim(),
    allowed_paths: paths,
    command: String(fd.get('command') || '').trim().split(/\s+/).filter(Boolean),
    owner_id: ownerRaw ? Number(ownerRaw) : null,
    reviewer_id: revRaw ? Number(revRaw) : null,
    test_image_digest: digestRaw || null,
    test_jenkins_job: String(fd.get('test_jenkins_job') || '').trim(),
    prod_jenkins_job: String(fd.get('prod_jenkins_job') || '').trim(),
    test_preview_url: String(fd.get('test_preview_url') || '').trim(),
    prod_preview_url: String(fd.get('prod_preview_url') || '').trim(),
    reason: String(fd.get('reason') || '').trim(),
  };
  try {
    const res = await apiPut(`/api/product/projects/${encodeURIComponent(pid)}`, payload);
    showToast(res.message || '项目边界配置已更新');
    $('modal-edit-project').close();
    await loadOverview();
    if ($('matrix-project-select')) $('matrix-project-select').value = String(pid);
    renderRegisteredProjectsGrid();
    await loadProjectModules();
  } catch (err) {
    showToast('更新失败: ' + err.message, true);
  }
});

$('btn-toggle-new-project')?.addEventListener('click', () => {
  const panel = $('new-project-panel');
  if (!panel) return;
  panel.hidden = !panel.hidden;
  if (!panel.hidden) {
    populateRegisterAppGroupSelect();
    if (!state.gitlabDiscoveredLoaded) {
      discoverGitLabRepos();
    }
    panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
});
$('btn-close-new-project')?.addEventListener('click', () => {
  const panel = $('new-project-panel');
  if (panel) panel.hidden = true;
});

async function loadProjectModules() {
  const sel = $('matrix-project-select');
  const bar = $('matrix-active-project-bar');
  const pid = sel?.value;
  renderRegisteredProjectsGrid();
  if (!pid) {
    state.matrixModules = [];
    state.matrixMembers = [];
    if (bar) bar.hidden = true;
    renderModuleMatrix();
    return;
  }
  try {
    const d = await apiGet(`/api/product/projects/${encodeURIComponent(pid)}/modules`);
    state.matrixModules = d.modules || [];
    state.matrixMembers = d.gitlab_members || [];
    if (bar && d.project) {
      const p = d.project;
      const paths = p.allowed_paths || [];
      bar.hidden = false;
      bar.innerHTML = `
        <div>
          正在为 <strong>${esc(p.label)}</strong>（<code class="mono">${esc(p.path)}</code> · GitLab ID <strong>${esc(p.gitlab_project_id)}</strong> · 配置 v${esc(p.config_version)}）配置模块分工
          <span style="margin-left:10px;color:var(--ink-secondary);">仓库白名单范围：${paths.length ? paths.map(x => `<span class="path-tag">${esc(x)}</span>`).join(' ') : '未设置'}</span>
        </div>
        <button type="button" class="btn btn-outline btn-sm" id="btn-bar-edit-proj">编辑本项目白名单</button>
      `;
      $('btn-bar-edit-proj')?.addEventListener('click', () => {
        const fullProj = state.projects.find(x => String(x.id) === String(pid));
        if (fullProj) openEditProjectModal(fullProj);
      });
    }
    renderModuleMatrix();
  } catch (e) {
    showToast('加载模块责任矩阵失败: ' + e.message, true);
  }
}

$('matrix-project-select').addEventListener('change', loadProjectModules);

$('btn-add-module').addEventListener('click', () => {
  state.matrixModules = collectModulesFromUI();
  const n = state.matrixModules.length + 1;
  state.matrixModules.push({
    key: `module_${n}`,
    name: `业务模块 ${n}`,
    description: '',
    ownership_mode: 'exclusive',
    path_prefixes: ['src/'],
    keywords: [],
    owner: null,
    reviewer: null,
    is_default: state.matrixModules.length === 0,
  });
  renderModuleMatrix();
});

$('btn-save-modules').addEventListener('click', async () => {
  const pid = $('matrix-project-select').value;
  if (!pid) {
    showToast('请先选择目标项目', true);
    return;
  }
  const modules = collectModulesFromUI();
  if (!modules.length) {
    showToast('请至少保留 1 个模块', true);
    return;
  }
  try {
    const res = await apiPost(`/api/product/projects/${encodeURIComponent(pid)}/modules`, {
      modules,
      reason: '通过管理后台更新模块与负责人责任矩阵',
    });
    showToast(res.message || '模块责任矩阵已保存');
    state.matrixModules = res.modules || modules;
    renderModuleMatrix();
    await loadOverview();
    renderRegisteredProjectsGrid();
  } catch (e) {
    showToast('保存责任矩阵失败: ' + e.message, true);
  }
});

$('btn-run-route-sim').addEventListener('click', async () => {
  const pid = $('matrix-project-select').value;
  if (!pid) {
    showToast('请先选择目标项目', true);
    return;
  }
  const out = $('route-sim-output');
  const aiMode = $('sim-ai-mode')?.value || 'auto';
  out.hidden = false;
  out.innerHTML = `<div class="pill pill-info">${aiMode === 'off' ? '正在计算规则匹配结果...' : '正在计算模块匹配（如未命中关键词将调用已配置 AI 大模型语义判断）...'}</div>`;
  try {
    const rawPaths = ($('sim-changed-paths').value || '').split(/[,，\n]+/).map(s => s.trim()).filter(Boolean);
    const actorVal = $('sim-actor-select')?.value || '';
    let actorObj = null;
    let actorIsReporter = false;
    let reporterLabel = '';
    if (actorVal.startsWith('__REPORTER__|')) {
      actorIsReporter = true;
      reporterLabel = actorVal.split('|')[1] || '测试 / 运营提单人';
    } else if (actorVal) {
      const [uid, uname, name] = actorVal.split('|');
      actorObj = { id: Number(uid), username: uname, name: name || uname, feishu_open_id: '' };
    }
    const res = await apiPost(`/api/product/projects/${encodeURIComponent(pid)}/route-preview`, {
      title: ($('sim-issue-title').value || '').trim(),
      description: '',
      changed_paths: rawPaths,
      actor: actorObj,
      actor_is_reporter: actorIsReporter,
      reporter_label: reporterLabel,
      ai_mode: aiMode,
      modules_override: collectModulesFromUI(),
    });
    const aiMeta = res.ai_routing || {};
    const stageLabels = {
      changed_paths: '改动文件路径精准匹配',
      issue_text: '问题关键词/目录规则匹配',
      ai_semantic: `🤖 AI 大模型语义匹配 (${aiMeta.model || 'LLM'}${aiMeta.latency_ms ? ' · ' + (aiMeta.latency_ms / 1000).toFixed(2) + 's' : ''})`,
      default_module: '默认兜底模块',
      fallback: '全局兜底负责人',
    };
    const aiErrHtml = (!aiMeta.used && aiMeta.attempted && aiMeta.error)
      ? `<div style="margin-bottom:8px;font-size:12px;color:#cf1322;background:#fff1f0;border:1px solid #ffa39e;border-radius:6px;padding:6px 10px;">AI 语义路由调用异常（已安全降级）：${esc(aiMeta.error)}</div>`
      : '';
    const modsHtml = (res.matched_modules || []).map(m => `
      <div style="margin-bottom:6px;">
        <span class="pill pill-info pill-nodot">${esc(m.name)} (${esc(m.key)})</span>
        <span class="pill pill-nodot ${m.ownership_mode === 'shared' ? 'mode-badge-shared' : 'mode-badge-exclusive'}" style="margin-left:4px;">${m.ownership_mode === 'shared' ? '公共模块' : '专属模块'}</span>
        <span style="font-size:12px;color:var(--ink-secondary);margin-left:6px;">${esc((m.reasons || []).join('；'))}</span>
      </div>
    `).join('');
    const reporterHtml = res.actor_is_reporter
      ? `<div style="margin-bottom:8px;font-size:12px;color:#08979c;background:#e6fffb;border:1px solid #87e8de;border-radius:6px;padding:6px 10px;">🙋 非研发岗提单（${esc(res.reporter_label || '测试 / 运营')}）：专属模块指派给专属研发，公共模块自动转派给兜底研发，绝不错派给测试/运营。</div>`
      : '';
    const ownersTxt = (res.owners || []).map(p => `@${esc(p.username || ('UID:' + p.id))}${p.feishu_open_id ? ' (' + esc(p.feishu_open_id) + ')' : ''}`).join('、') || '未配置';
    const revsTxt = (res.reviewers || []).map(p => `@${esc(p.username || ('UID:' + p.id))}`).join('、') || '未配置';
    out.innerHTML = `
      <div class="route-result-box">
        <div style="margin-bottom:8px;display:flex;gap:6px;flex-wrap:wrap;align-items:center;">
          <span class="pill ${res.stage === 'ai_semantic' ? 'pill-info' : 'pill-ok'}">${esc(stageLabels[res.stage] || res.stage)}</span>
          ${aiMeta.used && aiMeta.confidence ? `<span class="pill pill-nodot">置信度: ${esc(aiMeta.confidence)}</span>` : ''}
        </div>
        ${aiErrHtml}
        ${reporterHtml}
        ${modsHtml}
        <div class="proj-meta" style="margin-top:8px;border-top:1px solid #d6e4ff;padding-top:8px;">
          <div>自动指派负责人 (MR Assignee): <strong>${ownersTxt}</strong> <span class="mono">(IDs: ${esc(JSON.stringify(res.assignee_ids))})</span></div>
          <div>自动指派审核人 (MR Reviewer): <strong>${revsTxt}</strong> <span class="mono">(IDs: ${esc(JSON.stringify(res.reviewer_ids))})</span></div>
        </div>
      </div>
    `;
  } catch (e) {
    out.innerHTML = `<div class="pill pill-err">${esc(e.message)}</div>`;
  }
});

// ---------------- Tab 4: Project Registration Wizard (FR-009 One-Click Onboarding) ----------------
state.gitlabDiscoveredLoaded = false;
state.gitlabDiscoveredRepos = [];

function populateRegisterAppGroupSelect() {
  const sel = $('reg-app-group-select');
  if (!sel) return;
  const cur = sel.value;
  sel.innerHTML = '<option value="">暂不绑定业务项目</option>' +
    (state.appGroups || []).map(g =>
      `<option value="${esc(g.id)}">${esc(g.name)} (${esc(g.code)}) · ${esc((g.project_ids || []).length)} 个仓库</option>`
    ).join('');
  if (cur) sel.value = cur;
}

async function discoverGitLabRepos() {
  const sel = $('reg-gitlab-picker');
  const btn = $('btn-reg-discover');
  if (!sel) return;
  if (btn) { btn.disabled = true; btn.textContent = '加载中...'; }
  sel.innerHTML = '<option value="">正在从 GitLab 拉取仓库列表...</option>';
  try {
    const res = await apiGet('/api/product/gitlab/discover');
    const items = res.items || [];
    state.gitlabDiscoveredRepos = items;
    state.gitlabDiscoveredLoaded = true;
    if (!items.length) {
      sel.innerHTML = '<option value="">未发现可访问的 GitLab 仓库（请检查系统设置中的 GitLab Token）</option>';
      return;
    }
    const unregistered = items.filter(x => !x.already_registered);
    const registered = items.filter(x => x.already_registered);
    let html = '<option value="">-- 请选择要接入的 GitLab 仓库 --</option>';
    if (unregistered.length) {
      html += '<optgroup label="可接入的新仓库">' + unregistered.map(r =>
        `<option value="${esc(r.id)}">[#${esc(r.id)}] ${esc(r.path_with_namespace)} (默认分支: ${esc(r.default_branch)})</option>`
      ).join('') + '</optgroup>';
    }
    if (registered.length) {
      html += '<optgroup label="已接入 FDE 的仓库（可用于技术栈预检参考）">' + registered.map(r =>
        `<option value="${esc(r.id)}">[已接入 #${esc(r.id)}] ${esc(r.path_with_namespace)} · ${esc(r.fde_label)}</option>`
      ).join('') + '</optgroup>';
    }
    sel.innerHTML = html;
    showToast(`已发现 ${items.length} 个 GitLab 仓库（其中 ${unregistered.length} 个未接入）`);
  } catch (err) {
    sel.innerHTML = '<option value="">读取 GitLab 仓库失败，请稍后重试或手动填写</option>';
    showToast('读取 GitLab 仓库列表失败: ' + err.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '刷新 GitLab 列表'; }
  }
}

async function inspectSelectedGitLabRepo() {
  const sel = $('reg-gitlab-picker');
  const gpid = Number(sel?.value || 0);
  if (!gpid) {
    showToast('请先在下拉框选择一个 GitLab 仓库', true);
    return;
  }
  const btn = $('btn-reg-inspect');
  const banner = $('reg-detect-banner');
  if (btn) { btn.disabled = true; btn.textContent = '识别中...'; }
  try {
    const d = await apiGet(`/api/product/gitlab/inspect/${encodeURIComponent(gpid)}`);
    const form = $('register-form');
    const det = d.detected || {};
    form.elements.gitlab_project_id.value = d.gitlab_project_id;
    form.elements.repository.value = d.repository || '';
    form.elements.default_branch.value = d.default_branch || 'main';
    form.elements.label.value = d.name || (d.repository || '').split('/').pop() || '';
    const recPaths = det.recommended_allowed_paths || ['src/'];
    state.chipEditors.regPaths.setValues(recPaths.join(','));
    const recCmd = Array.isArray(det.recommended_command) ? det.recommended_command.join(' ') : 'npm run build';
    form.elements.command.value = recCmd;
    if (d.recommended_owner_id) form.elements.owner_id.value = d.recommended_owner_id;
    if (d.recommended_reviewer_id) form.elements.reviewer_id.value = d.recommended_reviewer_id;
    if (form.elements.test_image_digest && d.default_image_digest) {
      form.elements.test_image_digest.value = d.default_image_digest;
    }
    if (form.elements.enabled_skill_ids) {
      form.elements.enabled_skill_ids.value = JSON.stringify(det.recommended_skills || []);
    }

    // Populate member quick-pick dropdowns
    const members = d.members || [];
    const ownerPick = $('reg-owner-pick');
    const revPick = $('reg-reviewer-pick');
    if (ownerPick && members.length) {
      ownerPick.innerHTML = '<option value="">快捷选择仓库成员 (Developer 30+)...</option>' +
        members.map(m => `<option value="${esc(m.id)}">@${esc(m.username)} · ${esc(m.name)} (${esc(m.role_label)} · UID ${esc(m.id)})</option>`).join('');
      ownerPick.value = String(d.recommended_owner_id || '');
      ownerPick.hidden = false;
    }
    const maintainers = members.filter(m => Number(m.access_level || 0) >= 40);
    if (revPick && maintainers.length) {
      revPick.innerHTML = '<option value="">快捷选择审核人 (Maintainer 40+)...</option>' +
        maintainers.map(m => `<option value="${esc(m.id)}">@${esc(m.username)} · ${esc(m.name)} (${esc(m.role_label)} · UID ${esc(m.id)})</option>`).join('');
      revPick.value = String(d.recommended_reviewer_id || '');
      revPick.hidden = false;
    }

    if (banner) {
      const brPill = d.branch_protected
        ? `<span class="pill pill-ok">分支 ${esc(d.default_branch)} 已受保护</span>`
        : `<span class="pill pill-err">⚠️ 分支 ${esc(d.default_branch)} 尚未在 GitLab 开启分支保护</span>`;
      const tokPill = d.has_broker_token
        ? '<span class="pill pill-ok">Broker 已配置写 Token</span>'
        : '<span class="pill pill-warn">建议填写下方写权限 Token 以便自动创建 MR</span>';
      const regPill = d.already_registered
        ? `<span class="pill pill-warn">该仓库已接入 (FDE #${esc(d.fde_project_id)})</span>`
        : '<span class="pill pill-info">新仓库 · 可一键登记</span>';
      banner.hidden = false;
      banner.innerHTML = `
        <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
          <span class="pill pill-ok">识别技术栈：${esc(det.stack || '通用仓库')}</span>
          ${brPill}
          ${tokPill}
          ${regPill}
          <span style="font-size:12px;color:var(--ink-secondary);">已自动装配 ${esc((det.recommended_skills || []).length)} 个推荐 Skill 与默认沙盒镜像摘要</span>
        </div>
      `;
    }
    showToast(`已识别为「${det.stack || '通用仓库'}」并自动填充表单，可直接预检或一键登记`);
  } catch (err) {
    showToast('自动识别仓库失败: ' + err.message, true);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = '✨ 自动识别填充'; }
  }
}

$('btn-reg-discover')?.addEventListener('click', discoverGitLabRepos);
$('btn-reg-inspect')?.addEventListener('click', inspectSelectedGitLabRepo);
$('reg-owner-pick')?.addEventListener('change', e => {
  if (e.target.value) $('register-form').elements.owner_id.value = e.target.value;
});
$('reg-reviewer-pick')?.addEventListener('change', e => {
  if (e.target.value) $('register-form').elements.reviewer_id.value = e.target.value;
});

document.querySelectorAll('[data-cmd-preset]').forEach(btn => {
  btn.addEventListener('click', () => {
    $('register-form').elements.command.value = btn.dataset.cmdPreset;
  });
});

$('register-form').addEventListener('submit', async e => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const paths = state.chipEditors.regPaths.getValues();
  if (!paths.length) {
    showToast('请至少添加一个允许 AI 修改的目录白名单', true);
    return;
  }
  const sum = $('register-summary-wrap');
  const out = $('register-output');
  const isApply = e.submitter?.value === 'apply';
  sum.innerHTML = `<div class="pill pill-info">${isApply ? '正在执行一键正式登记、装配 Skill 与扫描仓库...' : '正在连接 GitLab 核验仓库与受保护分支...'}</div>`;
  let skillIds = [];
  try {
    const rawSkills = String(fd.get('enabled_skill_ids') || '').trim();
    if (rawSkills) skillIds = JSON.parse(rawSkills);
  } catch (_) { skillIds = []; }
  const appGroupRaw = String(fd.get('app_group_id') || '').trim();
  try {
    const res = await apiPost('/api/product/projects/register', {
      gitlab_project_id: Number(fd.get('gitlab_project_id')),
      repository: String(fd.get('repository') || '').trim(),
      default_branch: String(fd.get('default_branch') || '').trim(),
      label: String(fd.get('label') || '').trim(),
      allowed_paths: paths,
      model_paths: paths,
      command: String(fd.get('command') || '').trim().split(/\s+/).filter(Boolean),
      owner_id: Number(fd.get('owner_id')),
      reviewer_id: Number(fd.get('reviewer_id')),
      reason: String(fd.get('reason') || '').trim(),
      test_image_digest: String(fd.get('test_image_digest') || '').trim() || null,
      publication_token: String(fd.get('publication_token') || '').trim(),
      enable_immediately: Boolean(e.target.elements.enable_immediately?.checked),
      app_group_id: appGroupRaw ? Number(appGroupRaw) : null,
      test_jenkins_job: String(fd.get('test_jenkins_job') || '').trim(),
      test_preview_url: String(fd.get('test_preview_url') || '').trim(),
      enabled_skill_ids: Array.isArray(skillIds) ? skillIds : [],
      apply: isApply,
    });
    out.textContent = JSON.stringify(res, null, 2);
    const gl = res.gitlab_verified || {};
    const extraNotes = [];
    if (res.broker_token_note) extraNotes.push(`<div>• <strong>Broker 写权限</strong>：${esc(res.broker_token_note)}</div>`);
    if (res.app_group_bound) extraNotes.push(`<div>• <strong>归属业务项目</strong>：已自动加入「${esc(res.app_group_bound)}」</div>`);
    if (res.catalog_scanned_count > 0) extraNotes.push(`<div>• <strong>公共方法资产库</strong>：已自动扫描并入库 ${esc(res.catalog_scanned_count)} 条可复用方法</div>`);
    sum.innerHTML = `
      <div class="summary-grid">
        <div class="summary-cell"><div class="k">核验状态</div><div class="v"><span class="pill pill-ok">${esc(res.status || 'verified')}</span></div></div>
        <div class="summary-cell"><div class="k">仓库路径</div><div class="v mono">${esc(gl.path_with_namespace || res.repository || fd.get('repository'))}</div></div>
        <div class="summary-cell"><div class="k">分支保护</div><div class="v">${gl.branch_protected === false ? '<span class="pill pill-err">未保护</span>' : '<span class="pill pill-ok">已受保护</span>'}</div></div>
        <div class="summary-cell"><div class="k">分支基线 SHA</div><div class="v mono">${esc((gl.head_sha || res.observed_branch_sha || '已校验').slice(0, 12))}</div></div>
      </div>
      <div class="proj-item">
        <h4>${isApply ? '一键接入完成摘要' : '三角色 SSH / Token 隔离规划'}</h4>
        <div class="proj-meta">
          ${extraNotes.length ? extraNotes.join('') : `
          <div>• <strong>Worker 只读密钥</strong>：仅用于拉取源码与分析修改</div>
          <div>• <strong>Supervisor 独立测试密钥</strong>：用于干净容器复测与加密签名</div>
          <div>• <strong>Broker 发布凭证</strong>：仅限推送 Draft MR 草稿分支，无权直接推送受保护主分支</div>`}
        </div>
      </div>
    `;
    const isRegistered = ['registered-enabled', 'registered-disabled', 'already-registered'].includes(res.status);
    if (isApply && e.target.elements.publication_token) {
      e.target.elements.publication_token.value = '';
    }
    showToast(
      res.status === 'registered-enabled'
        ? '项目已一键接入并启用 FDE v2，可直接接收飞书/看板需求！'
        : (isRegistered ? '项目已登记成功，可直接配置模块分工！' : 'GitLab 项目连通性预检通过')
    );
    await loadOverview();
    if (isRegistered) {
      if (typeof loadAppGroups === 'function') await loadAppGroups();
      state.gitlabDiscoveredLoaded = false;
    }
    if (isRegistered && res.project_id) {
      if ($('matrix-project-select')) $('matrix-project-select').value = String(res.project_id);
      if ($('standards-project-select')) $('standards-project-select').value = String(res.project_id);
      if ($('new-project-panel')) $('new-project-panel').hidden = true;
      renderRegisteredProjectsGrid();
      await loadProjectModules();
      await loadProjectStandards();
    }
  } catch (err) {
    out.textContent = err.message;
    sum.innerHTML = `<div class="pill pill-err">预检未通过: ${esc(err.message)}</div>`;
    showToast(err.message, true);
  }
});

// ---------------- FR-001: Project Engineering Standards, Reusable Catalog & Skill Assembly ----------------
state.standardsSkills = [];
state.standardsCatalog = [];
state.standardsEnabledSkillIds = [];
state.standardsMeta = null;

const SKILL_CAT_LABEL = {
  frontend: '前端工程',
  backend: '后端接口',
  architecture: '架构/复用',
  security: '安全审计',
  testing: '测试规范',
  custom: '自定义',
};

const SOURCE_BADGE_MAP = {
  auto_scanned: { text: '自动扫描', cls: 'pill-info' },
  harvested: { text: '合入沉淀', cls: 'pill-ok' },
  manual: { text: '人工维护', cls: 'pill-nodot' },
};

function renderStandardsCatalog() {
  const wrap = $('std-catalog-list');
  if (!wrap) return;
  const list = state.standardsCatalog || [];
  if (!list.length) {
    wrap.innerHTML = '<div class="card-sub" style="padding:10px;border:1px dashed var(--border-card);border-radius:8px;text-align:center;">暂无已登记的公共方法。点击上方「✨ 扫描仓库提取公共方法」即可自动从代码仓提取，或点击「＋ 手动登记方法」补充。</div>';
    return;
  }
  wrap.innerHTML = list.map((item, idx) => {
    const sb = SOURCE_BADGE_MAP[item.source] || SOURCE_BADGE_MAP.manual;
    return `
      <div class="proj-item" data-cat-idx="${idx}" style="padding:8px 10px;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span class="pill ${sb.cls} pill-nodot">${esc(sb.text)}</span>
            <input type="text" data-cat-field="name" value="${esc(item.name || '')}" placeholder="函数/模块名" class="mono" style="width:160px;padding:3px 7px;font-size:12px;">
            <input type="text" data-cat-field="path" value="${esc(item.path || '')}" placeholder="文件路径 (如 app.js)" class="mono" style="width:160px;padding:3px 7px;font-size:12px;">
          </div>
          <button type="button" class="btn btn-ghost btn-sm" data-cat-del="${idx}" style="color:#c92a2a;padding:2px 6px;">删除</button>
        </div>
        <div style="display:grid;grid-template-columns:1fr 1.3fr;gap:6px;">
          <input type="text" data-cat-field="signature" value="${esc(item.signature || '')}" placeholder="函数签名，如 formatCell(value)" class="mono" style="padding:4px 7px;font-size:12px;">
          <input type="text" data-cat-field="purpose" value="${esc(item.purpose || '')}" placeholder="用途与复用说明（AI 写代码前会按此判断是否复用）" style="padding:4px 7px;font-size:12px;">
        </div>
      </div>`;
  }).join('');

  wrap.querySelectorAll('[data-cat-del]').forEach(btn => {
    btn.onclick = () => {
      state.standardsCatalog = collectCatalogFromUI();
      const idx = Number(btn.dataset.catDel);
      state.standardsCatalog.splice(idx, 1);
      renderStandardsCatalog();
    };
  });
}

function collectCatalogFromUI() {
  const wrap = $('std-catalog-list');
  if (!wrap) return [];
  const rows = [];
  wrap.querySelectorAll('[data-cat-idx]').forEach((card, i) => {
    const prev = (state.standardsCatalog || [])[i] || {};
    const name = (card.querySelector('[data-cat-field="name"]')?.value || '').trim();
    const path = (card.querySelector('[data-cat-field="path"]')?.value || '').trim();
    const signature = (card.querySelector('[data-cat-field="signature"]')?.value || '').trim();
    const purpose = (card.querySelector('[data-cat-field="purpose"]')?.value || '').trim();
    if (!name || !path) return;
    const editedPurpose = purpose !== (prev.purpose || '');
    rows.push({
      name,
      path,
      signature: signature || name,
      purpose,
      source: editedPurpose ? 'manual' : (prev.source || 'manual'),
    });
  });
  return rows;
}

function renderStandardsSkills() {
  const wrap = $('std-skills-list');
  if (!wrap) return;
  const skills = state.standardsSkills || [];
  const enabledSet = new Set(state.standardsEnabledSkillIds || []);
  if (!skills.length) {
    wrap.innerHTML = '<div class="card-sub">暂无可用 Skill</div>';
    return;
  }
  wrap.innerHTML = skills.map(s => {
    const checked = enabledSet.has(s.id) ? 'checked' : '';
    const catLabel = SKILL_CAT_LABEL[s.category] || s.category;
    const roleHint = (s.applies_to || ['all']).join('/');
    return `
      <div class="proj-item" style="padding:9px 11px;${s.enabled ? '' : 'opacity:0.6;'}">
        <div style="display:flex;align-items:flex-start;justify-content:space-between;gap:8px;">
          <label style="display:flex;align-items:flex-start;gap:8px;cursor:pointer;flex:1;">
            <input type="checkbox" class="std-skill-chk" value="${esc(s.id)}" ${checked} ${s.enabled ? '' : 'disabled'} style="width:auto;margin-top:3px;">
            <div>
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <strong>${esc(s.name)}</strong>
                <span class="pill pill-info pill-nodot">${esc(catLabel)}</span>
                <span class="pill pill-nodot mono">${esc(roleHint)}</span>
                ${s.builtin ? '<span class="pill pill-nodot">内置</span>' : '<span class="pill pill-ok pill-nodot">自定义</span>'}
                ${s.enabled ? '' : '<span class="pill pill-warn pill-nodot">已全局停用</span>'}
              </div>
              <div class="card-sub" style="margin:3px 0 0;">${esc(s.description || '')}</div>
            </div>
          </label>
          <div style="display:flex;gap:4px;flex-shrink:0;">
            <button type="button" class="btn btn-outline btn-sm" data-skill-edit="${esc(s.id)}" style="padding:2px 8px;font-size:11.5px;">编辑</button>
            <button type="button" class="btn btn-ghost btn-sm" data-skill-del="${esc(s.id)}" style="padding:2px 6px;font-size:11.5px;color:#c92a2a;" title="${s.builtin ? '恢复内置默认内容' : '删除自定义 Skill'}">${s.builtin ? '重置' : '删除'}</button>
          </div>
        </div>
        <details style="margin-top:6px;">
          <summary class="card-sub" style="cursor:pointer;font-size:11.5px;">查看注入指令（${(s.triggers || []).length ? '自动触发词: ' + esc((s.triggers || []).slice(0, 6).join('、')) : '显式挂载生效'}）</summary>
          <pre class="code-box" style="margin-top:5px;max-height:140px;overflow:auto;white-space:pre-wrap;">${esc(s.instructions || '')}</pre>
        </details>
      </div>`;
  }).join('');

  wrap.querySelectorAll('.std-skill-chk').forEach(chk => {
    chk.onchange = () => {
      state.standardsEnabledSkillIds = Array.from(wrap.querySelectorAll('.std-skill-chk:checked')).map(c => c.value);
    };
  });
  wrap.querySelectorAll('[data-skill-edit]').forEach(btn => {
    btn.onclick = () => {
      const target = (state.standardsSkills || []).find(x => x.id === btn.dataset.skillEdit);
      if (target) openSkillEditorModal(target);
    };
  });
  wrap.querySelectorAll('[data-skill-del]').forEach(btn => {
    btn.onclick = async () => {
      const sid = btn.dataset.skillDel;
      const target = (state.standardsSkills || []).find(x => x.id === sid);
      const ok = await fdeConfirm({
        title: target?.builtin ? '恢复内置 Skill 默认内容' : '删除自定义 Skill',
        icon: target?.builtin ? '↩️' : '🗑️',
        tone: target?.builtin ? 'warn' : 'danger',
        message: target?.builtin
          ? `确认将内置 Skill「**${target.name}**」恢复为平台默认内容吗？`
          : `确认删除自定义 Skill「**${target?.name || sid}**」吗？`,
        note: target?.builtin ? '当前对该内置 Skill 的自定义修改将被还原。' : '删除后该 Skill 将不再被 AI 编码任务引用。',
        noteTone: target?.builtin ? 'warn' : 'danger',
        confirmText: target?.builtin ? '恢复默认' : '确认删除',
      });
      if (!ok) return;
      try {
        const res = await apiDelete(`/api/product/skills/${encodeURIComponent(sid)}`);
        showToast(res.message || '操作已完成');
        state.standardsSkills = res.items || [];
        renderStandardsSkills();
      } catch (err) {
        showToast(err.message, true);
      }
    };
  });
}

async function loadProjectStandards() {
  const sel = $('standards-project-select');
  if (!sel || !state.isAdmin) return;
  if (!sel.value && state.projects.length) {
    sel.value = String($('matrix-project-select')?.value || state.projects[0].id);
  }
  const pid = sel.value;
  if (!pid) return;
  try {
    const res = await apiGet(`/api/product/projects/${encodeURIComponent(pid)}/standards`);
    const std = res.standards || {};
    state.standardsMeta = res.project || null;
    state.standardsSkills = res.skills || [];
    state.standardsCatalog = std.reusable_catalog || [];
    state.standardsEnabledSkillIds = std.enabled_skill_ids || [];

    if ($('std-engineering-rules')) $('std-engineering-rules').value = std.engineering_rules || '';
    if ($('std-business-rules')) $('std-business-rules').value = std.business_rules || '';
    if ($('std-auto-match-skills')) $('std-auto-match-skills').checked = std.auto_match_skills !== false;

    const bar = $('standards-meta-bar');
    if (bar && res.project) {
      bar.hidden = false;
      bar.innerHTML = `
        <span>当前配置仓库：<strong>${esc(res.project.label)}</strong> (<code class="mono">${esc(res.project.path)}</code> · 默认分支 <code class="mono">${esc(res.project.default_branch)}</code>)</span>
        <span>配置版本：<code class="mono">v${esc(res.project.config_version)}</code> · 识别类型：<span class="pill pill-info pill-nodot">${esc(res.project.repo_role)}</span> · 已登记公共方法 <strong>${state.standardsCatalog.length}</strong> 条 · 显式挂载 Skill <strong>${state.standardsEnabledSkillIds.length}</strong> 个</span>
      `;
    }
    renderStandardsCatalog();
    renderStandardsSkills();
  } catch (err) {
    showToast('加载项目工程规范与 Skill 失败: ' + err.message, true);
  }
}

function openSkillEditorModal(skill = null) {
  const dlg = $('modal-skill-editor');
  const form = $('form-skill-editor');
  if (!dlg || !form) return;
  form.reset();
  const isEdit = Boolean(skill);
  $('modal-skill-title').textContent = isEdit ? `编辑平台 Skill：${skill.name}` : '新增平台工程 Skill';
  form.elements.id.value = isEdit ? skill.id : '';
  form.elements.id.readOnly = isEdit;
  form.elements.name.value = isEdit ? skill.name : '';
  form.elements.category.value = isEdit ? (skill.category || 'custom') : 'custom';
  form.elements.applies_to.value = isEdit ? ((skill.applies_to || ['all'])[0] || 'all') : 'all';
  form.elements.description.value = isEdit ? (skill.description || '') : '';
  form.elements.triggers.value = isEdit ? (skill.triggers || []).join(', ') : '';
  form.elements.instructions.value = isEdit ? (skill.instructions || '') : '';
  form.elements.enabled.checked = isEdit ? skill.enabled !== false : true;
  dlg.showModal();
}

if ($('standards-project-select')) {
  $('standards-project-select').addEventListener('change', () => loadProjectStandards());
}
if ($('btn-add-reusable-item')) {
  $('btn-add-reusable-item').addEventListener('click', () => {
    state.standardsCatalog = collectCatalogFromUI();
    state.standardsCatalog.unshift({ name: '', path: '', signature: '', purpose: '', source: 'manual' });
    renderStandardsCatalog();
  });
}
if ($('btn-scan-reusable')) {
  $('btn-scan-reusable').addEventListener('click', async () => {
    const pid = $('standards-project-select')?.value;
    if (!pid) { showToast('请先选择目标项目', true); return; }
    const btn = $('btn-scan-reusable');
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = '⏳ 正在扫描 GitLab 仓库源码...';
    try {
      const res = await apiPost(`/api/product/projects/${encodeURIComponent(pid)}/standards/scan`, {
        auto_save: false,
        prune_stale_auto: true,
      });
      state.standardsCatalog = res.reusable_catalog || [];
      renderStandardsCatalog();
      showToast(res.message || '扫描完成，请核对后点击「💾 保存项目规范与资产」');
    } catch (err) {
      showToast('扫描仓库失败: ' + err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });
}
if ($('btn-save-standards')) {
  $('btn-save-standards').addEventListener('click', async () => {
    const pid = $('standards-project-select')?.value;
    if (!pid) { showToast('请先选择目标项目', true); return; }
    const btn = $('btn-save-standards');
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = '⏳ 正在保存...';
    try {
      const catalog = collectCatalogFromUI();
      const enabledIds = Array.from(document.querySelectorAll('#std-skills-list .std-skill-chk:checked')).map(c => c.value);
      const res = await apiPost(`/api/product/projects/${encodeURIComponent(pid)}/standards`, {
        engineering_rules: ($('std-engineering-rules')?.value || '').trim(),
        business_rules: ($('std-business-rules')?.value || '').trim(),
        enabled_skill_ids: enabledIds,
        auto_match_skills: Boolean($('std-auto-match-skills')?.checked),
        reusable_catalog: catalog,
        reason: '通过总控台更新项目工程规范、Skill 装配与公共方法资产库',
      });
      showToast(res.message || '已保存项目规范与资产');
      await loadProjectStandards();
    } catch (err) {
      showToast('保存失败: ' + err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  });
}
if ($('btn-open-skill-modal')) {
  $('btn-open-skill-modal').addEventListener('click', () => openSkillEditorModal(null));
}
if ($('btn-close-skill-modal')) {
  $('btn-close-skill-modal').addEventListener('click', () => $('modal-skill-editor')?.close());
}
if ($('btn-cancel-skill-modal')) {
  $('btn-cancel-skill-modal').addEventListener('click', () => $('modal-skill-editor')?.close());
}
if ($('form-skill-editor')) {
  $('form-skill-editor').addEventListener('submit', async ev => {
    ev.preventDefault();
    const f = ev.target;
    const triggers = (f.elements.triggers.value || '').split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
    try {
      const res = await apiPost('/api/product/skills', {
        id: f.elements.id.value.trim(),
        name: f.elements.name.value.trim(),
        category: f.elements.category.value,
        applies_to: [f.elements.applies_to.value || 'all'],
        description: f.elements.description.value.trim(),
        triggers,
        instructions: f.elements.instructions.value.trim(),
        enabled: Boolean(f.elements.enabled.checked),
      });
      showToast(res.message || '平台 Skill 已保存');
      $('modal-skill-editor')?.close();
      state.standardsSkills = res.items || [];
      renderStandardsSkills();
    } catch (err) {
      showToast('保存 Skill 失败: ' + err.message, true);
    }
  });
}

// ---------------- Tab 5: Feishu Bindings & Knowledge ----------------
async function loadKnowledgeAndBindings() {
  try {
    const [kb, bd] = await Promise.all([
      apiGet('/api/product/knowledge'),
      state.isAdmin ? apiGet('/api/product/feishu-bindings') : Promise.resolve({ bindings: [] }),
    ]);

    // Feishu bindings table
    state.feishuBindingMeta = {
      allowed_chats: bd.allowed_chats || [],
      allow_all_chat_members: Boolean(bd.allow_all_chat_members),
      known_bot_open_id: bd.known_bot_open_id || '',
    };
    const bindings = bd.bindings || [];
    const bWrap = $('feishu-bindings-wrap');
    if (!bindings.length) {
      bWrap.innerHTML = '<div class="empty-state" style="padding:28px 12px;"><h4>尚未配置飞书群与成员绑定</h4><p>点击右上角「＋ 新增身份绑定」，可一键开启「群内测试/运营/产品全员提单（免配 GitLab 账号）」或绑定研发成员。</p></div>';
    } else {
      const roleBadges = {
        group_reporter: '<span class="pill pill-nodot mode-badge-shared">群内全员提单 (测试/运营)</span>',
        reporter: '<span class="pill pill-nodot mode-badge-shared">非研发提单人</span>',
        developer: '<span class="pill pill-nodot mode-badge-exclusive">研发人员</span>',
      };
      let html = '<table><thead><tr><th>状态</th><th>提单角色</th><th>目标默认项目</th><th>挂靠/映射 GitLab 研发</th><th>版本</th><th>说明</th><th>更新时间</th></tr></thead><tbody>';
      for (const b of bindings) {
        const rKey = b.binding_role || 'developer';
        const lblTag = b.reporter_label ? ` <span class="kv-chip">${esc(b.reporter_label)}</span>` : '';
        html += `<tr>
          <td>${b.enabled ? '<span class="pill pill-ok">启用</span>' : '<span class="pill pill-warn">停用</span>'}</td>
          <td>${roleBadges[rKey] || roleBadges.developer}${lblTag}</td>
          <td><strong>${esc(b.project_label || '项目 #' + b.project_id)}</strong> <code class="mono">${esc(b.project_path || '')}</code></td>
          <td>${esc(b.gitlab_username)} <span class="mono" style="color:var(--ink-muted);">(UID: ${esc(b.gitlab_user_id)})</span></td>
          <td class="mono">v${esc(b.version)}</td>
          <td>${esc(b.display_reason || b.reason || '—')}</td>
          <td class="mono">${esc(fmtBjTime(b.updated_at))}</td>
        </tr>`;
      }
      html += '</tbody></table>';
      bWrap.innerHTML = html;
    }

    // Knowledge summary
    const sync = kb.feishu_context_sync || {};
    const p7Ok = Boolean(kb.p7_healthy ?? kb.p7_service?.ok);
    $('knowledge-sync-meta').innerHTML = `
      <div class="summary-grid" style="margin-bottom:0;">
        <div class="summary-cell"><div class="k">P7 知识检索服务</div><div class="v">${p7Ok ? '<span class="pill pill-ok">在线 (HTTP 200)</span>' : '<span class="pill pill-warn">未连接</span>'}</div></div>
        <div class="summary-cell"><div class="k">上下文同步状态</div><div class="v"><span class="pill pill-info">${esc(sync.status || '待同步')}</span></div></div>
        <div class="summary-cell"><div class="k">最近同步时间</div><div class="v mono">${esc(fmtBjTime(sync.synced_at || sync.observed_at))}</div></div>
      </div>
    `;
    $('agents-md-preview').textContent = kb.agents_md_preview || kb.agents_md_content || '当前部署尚未加载本地 AGENTS.md 预览；P7 知识库就绪后即可提供文档检索。';
  } catch (e) {
    showToast('加载飞书协同与知识库失败: ' + e.message, true);
  }
}

$('btn-sync-knowledge').addEventListener('click', async () => {
  const btn = $('btn-sync-knowledge');
  btn.disabled = true;
  try {
    await apiPost('/api/product/knowledge/sync', {});
    showToast('代码上下文已同步');
    await loadKnowledgeAndBindings();
  } catch (e) {
    showToast(e.message, true);
  } finally {
    btn.disabled = false;
  }
});

// Binding modal
function syncBindingModalMode() {
  const form = $('form-feishu-binding');
  const role = $('binding-role-select')?.value || 'group_reporter';
  const senderWrap = $('binding-sender-wrap');
  const labelWrap = $('binding-reporter-label-wrap');
  const uidWrap = $('binding-gitlab-uid-wrap');
  const autoAllowWrap = $('binding-auto-allow-all-wrap');
  const hint = $('binding-role-hint');

  if (role === 'group_reporter') {
    if (senderWrap) senderWrap.hidden = true;
    form.elements.sender_open_id.required = false;
    if (labelWrap) labelWrap.hidden = false;
    if (uidWrap) uidWrap.hidden = false;
    form.elements.gitlab_user_id.required = false;
    if (autoAllowWrap) autoAllowWrap.hidden = false;
    if (hint) hint.textContent = '推荐：该授权群内任何测试/运营/产品同学无需 GitLab 账号，直接在群里 @机器人 提问题；系统按模块矩阵自动路由给专属研发，公共模块自动指派给兜底研发，且非研发无法取消他人任务。';
    if (!form.elements.reporter_label.value) form.elements.reporter_label.value = '测试与运营团队';
    form.elements.reason.value = '授权群内测试与运营全员提单（自动路由至研发负责人）';
  } else if (role === 'reporter') {
    if (senderWrap) senderWrap.hidden = false;
    form.elements.sender_open_id.required = true;
    if (labelWrap) labelWrap.hidden = false;
    if (uidWrap) uidWrap.hidden = false;
    form.elements.gitlab_user_id.required = false;
    if (autoAllowWrap) autoAllowWrap.hidden = false;
    if (hint) hint.textContent = '为单个测试/运营/产品同事绑定飞书 Open ID（无需 GitLab 账号），任务卡片与 MR 说明将显示其岗位称呼，公共模块自动转派给兜底研发。';
    if (form.elements.reporter_label.value === '测试与运营团队') form.elements.reporter_label.value = '';
    form.elements.reason.value = '绑定非研发提单人（测试/运营/产品）';
  } else {
    if (senderWrap) senderWrap.hidden = false;
    form.elements.sender_open_id.required = true;
    if (labelWrap) labelWrap.hidden = true;
    if (uidWrap) uidWrap.hidden = false;
    form.elements.gitlab_user_id.required = true;
    if (autoAllowWrap) autoAllowWrap.hidden = true;
    if (hint) hint.textContent = '绑定研发成员本人的 GitLab Developer (30+) 账号；其在群里发起公共模块修改时，MR 将直接指派给该研发本人跟进。';
    form.elements.reason.value = '绑定研发成员个人 GitLab 身份';
  }
}

$('binding-role-select')?.addEventListener('change', syncBindingModalMode);

$('btn-open-binding-modal').addEventListener('click', () => {
  const form = $('form-feishu-binding');
  form.reset();
  const meta = state.feishuBindingMeta || {};
  if (meta.allowed_chats?.length) form.elements.chat_id.value = meta.allowed_chats[0];
  if (meta.known_bot_open_id) form.elements.bot_open_id.value = meta.known_bot_open_id;
  form.elements.binding_role.value = 'group_reporter';
  form.elements.enable_group_allow_all.checked = true;
  syncBindingModalMode();
  $('modal-feishu-binding').showModal();
});
$('btn-close-binding').addEventListener('click', () => $('modal-feishu-binding').close());
$('btn-cancel-binding').addEventListener('click', () => $('modal-feishu-binding').close());
$('form-feishu-binding').addEventListener('submit', async e => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const role = String(fd.get('binding_role') || 'developer');
  const uidRaw = String(fd.get('gitlab_user_id') || '').trim();
  try {
    const res = await apiPost('/api/product/settings/feishu-binding', {
      binding_role: role,
      chat_id: String(fd.get('chat_id') || '').trim(),
      sender_open_id: role === 'group_reporter' ? '' : String(fd.get('sender_open_id') || '').trim(),
      bot_open_id: String(fd.get('bot_open_id') || '').trim(),
      project_id: Number(fd.get('project_id')),
      gitlab_user_id: uidRaw ? Number(uidRaw) : null,
      reporter_label: String(fd.get('reporter_label') || '').trim(),
      enable_group_allow_all: Boolean(e.target.elements.enable_group_allow_all?.checked && role !== 'developer'),
      enabled: true,
      reason: String(fd.get('reason') || '').trim(),
    });
    showToast(role === 'group_reporter'
      ? `群内全员提单已开启（兜底挂靠研发 @${res.mapped_gitlab_user || ''}，飞书桥接 3 秒生效）`
      : '飞书身份绑定已验证并保存');
    $('modal-feishu-binding').close();
    loadKnowledgeAndBindings();
    loadOnboarding();
    loadSettings();
  } catch (err) {
    showToast(err.message, true);
  }
});

// Copy command templates
document.querySelectorAll('[data-copy-target]').forEach(btn => {
  btn.addEventListener('click', () => {
    const el = $(btn.dataset.copyTarget);
    if (el) copyText(el.textContent.trim(), '飞书指令模板已复制');
  });
});

// ---------------- Tab 6: Audit Ledger ----------------
function renderAuditTable() {
  const kw = ($('audit-keyword-filter').value || '').trim().toLowerCase();
  const items = state.auditItems.filter(r => {
    if (!kw) return true;
    return `${r.actor_name} ${r.action} ${JSON.stringify(r.data)}`.toLowerCase().includes(kw);
  });
  const wrap = $('audit-table-wrap');
  if (!items.length) {
    wrap.innerHTML = '<div class="empty-state" style="padding:36px 12px;"><h4>暂无匹配的审计记录</h4></div>';
    return;
  }
  let html = '<table><thead><tr><th>ID</th><th>时间</th><th>操作人</th><th>项目</th><th>动作</th><th>结果</th><th>摘要详情</th></tr></thead><tbody>';
  for (const r of items) {
    const badge = r.result === 'ok' ? '<span class="pill pill-ok">ok</span>' : '<span class="pill pill-err">denied</span>';
    const dataObj = r.data && typeof r.data === 'object' ? r.data : {};
    const chips = Object.entries(dataObj).slice(0, 4).map(([k, v]) => `<span class="kv-chip mono">${esc(k)}: ${esc(typeof v === 'object' ? JSON.stringify(v) : v)}</span>`).join('');
    html += `<tr>
      <td class="mono">#${esc(r.id)}</td>
      <td class="mono">${esc(fmtBjTime(r.created_at))}</td>
      <td><strong>${esc(r.actor_name)}</strong></td>
      <td class="mono">#${esc(r.project_id)}</td>
      <td class="mono">${esc(r.action)}</td>
      <td>${badge}</td>
      <td>${chips || '<span style="color:var(--ink-muted);">—</span>'}</td>
    </tr>`;
  }
  html += '</tbody></table>';
  wrap.innerHTML = html;
}

async function loadAudit() {
  try {
    const params = new URLSearchParams();
    if ($('audit-project-filter').value) params.set('project_id', $('audit-project-filter').value);
    if ($('audit-result-filter').value) params.set('result', $('audit-result-filter').value);
    const d = await apiGet('/api/product/audit?' + params.toString());
    state.auditItems = d.items || [];
    renderAuditTable();
  } catch (e) {
    showToast('加载审计日志失败: ' + e.message, true);
  }
}

$('btn-reload-audit').addEventListener('click', loadAudit);
$('audit-keyword-filter').addEventListener('input', renderAuditTable);
$('btn-export-audit').addEventListener('click', () => {
  const blob = new Blob([JSON.stringify(state.auditItems, null, 2)], { type: 'application/json' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `fde-audit-logs-${new Date().toISOString().slice(0, 10)}.json`;
  a.click();
  URL.revokeObjectURL(a.href);
  showToast('审计日志 JSON 已导出');
});

// ---------------- Tab 7: Visual Settings Center ----------------
function renderSshKeyCards(keys) {
  const specs = [
    { key: 'worker_git_identity', title: '1. Worker 只读部署公钥', badge: '只读', desc: '用于隔离执行容器拉取源码与分析修改，请勿勾选写权限。' },
    { key: 'supervisor_git_identity', title: '2. Supervisor 独立测试公钥', badge: '只读', desc: '用于干净容器独立复测与加密签名，请勿勾选写权限。' },
    { key: 'broker_git_identity', title: '3. Broker 草稿分支推送公钥', badge: '允许推送草稿分支', desc: '仅对允许自动提 Draft MR 的仓库勾选写权限，主分支仍受分支保护。' },
  ];
  const wrap = $('ssh-keys-cards');
  wrap.innerHTML = '';
  for (const s of specs) {
    const val = keys?.[s.key] || '';
    const card = document.createElement('div');
    card.className = 'ssh-card';
    card.innerHTML = `
      <div class="ssh-card-head">
        <div>
          <strong style="font-size:13.5px;">${esc(s.title)}</strong>
          <span class="pill ${s.badge === '只读' ? 'pill-info' : 'pill-warn'} pill-nodot" style="margin-left:6px;">${esc(s.badge)}</span>
        </div>
        <button type="button" class="btn btn-outline btn-sm" ${val ? '' : 'disabled'}>复制公钥</button>
      </div>
      <div class="card-sub" style="margin-bottom:8px;">${esc(s.desc)}</div>
      <div class="ssh-key-val">${esc(val || '点击左侧「保存全部配置」后自动生成 Ed25519 公钥')}</div>
    `;
    const btn = card.querySelector('button');
    if (val) btn.onclick = () => copyText(val, `${s.title} 已复制`);
    wrap.appendChild(card);
  }
  $('settings-ssh-keys').textContent = specs.map(s => keys?.[s.key] || '').join('\n');
}

async function loadSettings() {
  try {
    const d = await apiGet('/api/product/settings');
    state.managedProduct = Boolean(d.managed_product);
    $('settings-managed-visual').hidden = !state.managedProduct;
    $('managed-feishu-toggle-row').hidden = !state.managedProduct;
    $('settings-check').hidden = false;

    const form = $('settings-form');
    for (const [k, v] of Object.entries(d.settings || {})) {
      if (form.elements[k]) form.elements[k].value = v ?? '';
    }
    state.chipEditors.chats.setValues(d.settings?.feishu_allowed_chats || '');
    state.chipEditors.users.setValues(d.settings?.feishu_allowed_users || '');
    if ($('toggle-feishu-allow-all')) {
      $('toggle-feishu-allow-all').checked = Boolean(d.settings?.feishu_allow_all_chat_members);
    }
    if ($('toggle-ai-semantic-routing')) {
      $('toggle-ai-semantic-routing').checked = d.settings?.ai_semantic_routing_enabled !== false;
    }
    if ($('toggle-require-contract-approval')) {
      $('toggle-require-contract-approval').checked = Boolean(d.settings?.require_contract_approval);
    }
    if ($('toggle-auto-rework-mismatch')) {
      $('toggle-auto-rework-mismatch').checked = Boolean(d.settings?.auto_rework_on_cross_repo_mismatch);
    }
    if ($('toggle-zentao-enabled')) {
      $('toggle-zentao-enabled').checked = Boolean(d.settings?.zentao_enabled);
    }

    const sr = d.structured_runtime || {};
    $('toggle-feishu-intake').checked = Boolean(sr.feishu_intake_enabled);
    $('toggle-resident-enabled').checked = Boolean(sr.resident_enabled);
    if ($('toggle-resident-any-member')) {
      $('toggle-resident-any-member').checked = Boolean(sr.resident_allow_any_bound_member);
    }
    $('input-resident-creator-id').value = sr.resident_creator_id || '';
    $('input-resident-creator-name').value = sr.resident_creator_name || '';

    renderSshKeyCards(d.ssh_public_keys || {});
    loadLlmUsage();
  } catch (e) {
    showToast('加载系统配置失败: ' + e.message, true);
  }
}

function formatTokenCount(n) {
  const num = Number(n || 0);
  if (num >= 1000000) return (num / 1000000).toFixed(2) + 'M';
  if (num >= 1000) return (num / 1000).toFixed(1) + 'K';
  return String(num);
}

async function loadLlmUsage() {
  const kpiWrap = $('llm-usage-kpis');
  const stageWrap = $('llm-usage-stages');
  const recentWrap = $('llm-usage-recent');
  const subEl = $('llm-usage-sub');
  if (!kpiWrap || !stageWrap || !recentWrap) return;
  const days = Number($('llm-usage-days')?.value || 7);
  try {
    const d = await apiGet(`/api/product/llm-usage?days=${days}`);
    const t = d.totals || {};
    if (subEl) {
      const fastText = d.fast_tier_enabled
        ? `双模型分流已开启（主模型 ${d.active_primary_model || '-'} · 轻量模型 ${d.active_fast_model}）`
        : `当前单模型模式（主模型 ${d.active_primary_model || '-'} · 可在左侧配置轻量模型分流）`;
      subEl.textContent = fastText;
    }
    kpiWrap.innerHTML = `
      <div style="padding:10px;border-radius:8px;background:var(--bg-subtle);border:1px solid var(--border-card);">
        <div style="font-size:11px;color:var(--text-muted);">总消耗 Token</div>
        <div class="num" style="font-size:18px;font-weight:700;margin-top:2px;">${formatTokenCount(t.total_tokens)}</div>
        <div style="font-size:11px;color:var(--text-muted);">入 ${formatTokenCount(t.prompt_tokens)} · 出 ${formatTokenCount(t.completion_tokens)}</div>
      </div>
      <div style="padding:10px;border-radius:8px;background:var(--bg-subtle);border:1px solid var(--border-card);">
        <div style="font-size:11px;color:var(--text-muted);">缓存命中率</div>
        <div class="num" style="font-size:18px;font-weight:700;margin-top:2px;color:#16a34a;">${Number(t.cache_hit_rate || 0).toFixed(1)}%</div>
        <div style="font-size:11px;color:var(--text-muted);">命中 ${formatTokenCount(t.cache_hit_tokens)}</div>
      </div>
      <div style="padding:10px;border-radius:8px;background:var(--bg-subtle);border:1px solid var(--border-card);">
        <div style="font-size:11px;color:var(--text-muted);">总调用次数</div>
        <div class="num" style="font-size:18px;font-weight:700;margin-top:2px;">${Number(t.calls || 0)}</div>
        <div style="font-size:11px;color:var(--text-muted);">主 ${Number(t.primary_tier_calls || 0)} · 轻 ${Number(t.fast_tier_calls || 0)}</div>
      </div>
      <div style="padding:10px;border-radius:8px;background:var(--bg-subtle);border:1px solid var(--border-card);">
        <div style="font-size:11px;color:var(--text-muted);">累计耗时</div>
        <div class="num" style="font-size:18px;font-weight:700;margin-top:2px;">${((Number(t.total_duration_ms || 0)) / 1000).toFixed(1)}s</div>
        <div style="font-size:11px;color:var(--text-muted);">成功 ${Number(t.success_calls || 0)} / ${Number(t.calls || 0)}</div>
      </div>
    `;
    const stages = d.by_stage || [];
    if (!stages.length) {
      stageWrap.innerHTML = '<div class="card-sub">当前时间范围内暂无 AI 调用记录，触发任意需求拆解、编码或群问答后将自动统计。</div>';
    } else {
      stageWrap.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead><tr><th>调用阶段</th><th>次数</th><th>输入</th><th>输出</th><th>缓存命中</th><th>合计</th></tr></thead>
            <tbody>
              ${stages.map(s => `
                <tr>
                  <td>${esc(s.label || s.stage)}</td>
                  <td class="num">${Number(s.calls || 0)}</td>
                  <td class="num">${formatTokenCount(s.prompt_tokens)}</td>
                  <td class="num">${formatTokenCount(s.completion_tokens)}</td>
                  <td class="num" style="color:#16a34a;">${formatTokenCount(s.cache_hit_tokens)}</td>
                  <td class="num"><strong>${formatTokenCount(s.total_tokens)}</strong></td>
                </tr>
              `).join('')}
            </tbody>
          </table>
        </div>
      `;
    }
    const recent = d.recent || [];
    if (!recent.length) {
      recentWrap.innerHTML = '<div class="card-sub">暂无明细记录</div>';
    } else {
      recentWrap.innerHTML = `
        <table style="font-size:12px;">
          <thead><tr><th>阶段</th><th>模型/档位</th><th>需求</th><th>Token（入/出）</th><th>耗时</th><th>结果</th></tr></thead>
          <tbody>
            ${recent.slice(0, 20).map(item => `
              <tr>
                <td>${esc(item.stage_label || item.stage)}</td>
                <td><span class="pill ${item.model_tier === 'fast' ? 'pill-info' : 'pill-muted'} pill-nodot">${item.model_tier === 'fast' ? '轻' : '主'}</span> ${esc(item.model_name)}</td>
                <td class="mono">${esc(item.requirement_code || '-')}</td>
                <td class="num">${formatTokenCount(item.prompt_tokens)} / ${formatTokenCount(item.completion_tokens)}${item.estimated ? ' <span title="接口未返回 usage，按字符估算">~</span>' : ''}</td>
                <td class="num">${((Number(item.duration_ms || 0)) / 1000).toFixed(1)}s</td>
                <td>${item.success ? '<span style="color:#16a34a;">✓</span>' : `<span style="color:#dc2626;" title="${esc(item.error_brief || '')}">✗</span>`}</td>
              </tr>
            `).join('')}
          </tbody>
        </table>
      `;
    }
  } catch (e) {
    kpiWrap.innerHTML = `<div class="card-sub">加载 Token 统计失败：${esc(e.message)}</div>`;
  }
}

$('btn-reload-llm-usage')?.addEventListener('click', () => loadLlmUsage());
$('llm-usage-days')?.addEventListener('change', () => loadLlmUsage());

$('settings-form').addEventListener('submit', async e => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const payload = Object.fromEntries(fd.entries());
  payload.context_sync_interval_seconds = Number(payload.context_sync_interval_seconds || 60);
  payload.feishu_allowed_chats = state.chipEditors.chats.getValues().join(',');
  payload.feishu_allowed_users = state.chipEditors.users.getValues().join(',');
  if ($('toggle-feishu-allow-all')) {
    payload.feishu_allow_all_chat_members = $('toggle-feishu-allow-all').checked;
  }
  if ($('toggle-ai-semantic-routing')) {
    payload.ai_semantic_routing_enabled = $('toggle-ai-semantic-routing').checked;
  }
  if ($('toggle-require-contract-approval')) {
    payload.require_contract_approval = $('toggle-require-contract-approval').checked;
  }
  if ($('toggle-auto-rework-mismatch')) {
    payload.auto_rework_on_cross_repo_mismatch = $('toggle-auto-rework-mismatch').checked;
  }
  if ($('toggle-zentao-enabled')) {
    payload.zentao_enabled = $('toggle-zentao-enabled').checked;
  }
  if (payload.max_ai_iterations !== undefined) {
    payload.max_ai_iterations = Number(payload.max_ai_iterations || 5);
  }

  if (state.managedProduct) {
    payload.feishu_intake_enabled = $('toggle-feishu-intake').checked;
    payload.resident_enabled = $('toggle-resident-enabled').checked;
    if ($('toggle-resident-any-member')) {
      payload.resident_allow_any_bound_member = $('toggle-resident-any-member').checked;
    }
    const cid = Number($('input-resident-creator-id').value);
    if (cid > 0) payload.resident_creator_id = cid;
    const cname = $('input-resident-creator-name').value.trim();
    if (cname) payload.resident_creator_name = cname;
  }

  try {
    const res = await apiPost('/api/product/settings', payload);
    showToast(res.message || '系统配置已保存并实时生效');
    await loadSettings();
    loadOnboarding();
    loadGitlabOAuthStatus();
  } catch (err) {
    showToast('保存失败: ' + err.message, true);
  }
});

$('settings-check').addEventListener('click', async () => {
  const status = $('settings-check-status');
  const banner = $('settings-check-banner');
  status.textContent = '正在检测 GitLab、Jenkins 与 AI 模型连通性...';
  try {
    const result = await apiPost('/api/product/settings/check', {});
    const renderCode = code => {
      if (code >= 200 && code < 400) return `<span class="pill pill-ok">连通正常 (HTTP ${code})</span>`;
      if (code === 401 || code === 403) return `<span class="pill pill-warn">可达但鉴权失败 (HTTP ${code})</span>`;
      return `<span class="pill pill-err">${code ? 'HTTP ' + code : '无法连接'}</span>`;
    };
    banner.hidden = false;
    banner.innerHTML = `
      <div class="summary-cell"><div class="k">GitLab 连通性</div><div class="v">${renderCode(result.gitlab)}</div></div>
      <div class="summary-cell"><div class="k">Jenkins 连通性</div><div class="v">${renderCode(result.jenkins)}</div></div>
      <div class="summary-cell"><div class="k">AI 大模型接口 (/models)</div><div class="v">${renderCode(result.model)}</div></div>
    `;
    status.textContent = '三方平台与模型连通性检测已完成';
  } catch (err) {
    status.textContent = err.message;
    showToast(err.message, true);
  }
});

// ---------------- New Task Modal ----------------
function openNewTaskModal() {
  $('generated-cmd-box').hidden = true;
  $('modal-new-task').showModal();
}
$('btn-open-new-task').addEventListener('click', openNewTaskModal);
$('btn-topbar-new-task').addEventListener('click', openNewTaskModal);
$('btn-close-modal').addEventListener('click', () => $('modal-new-task').close());
$('btn-cancel-new-task').addEventListener('click', () => $('modal-new-task').close());
$('btn-copy-gen-cmd').addEventListener('click', () => copyText($('generated-cmd-text').textContent, '派单指令已复制'));
$('form-new-task').addEventListener('submit', async e => {
  e.preventDefault();
  const fd = new FormData(e.target);
  try {
    const res = await apiPost('/api/product/tasks/create', {
      project_id: Number(fd.get('project_id')),
      title: String(fd.get('title') || ''),
      description: String(fd.get('description') || ''),
      auto_repair: true,
    });
    $('generated-cmd-box').hidden = false;
    $('generated-cmd-text').textContent = res.feishu_command;
    showToast('标准飞书派单指令已生成');
  } catch (err) {
    showToast(err.message, true);
  }
});

$('btn-refresh-all').addEventListener('click', loadOverview);

// ---------------- Boot ----------------
state.chipEditors.regPaths = createChipEditor('reg-paths-editor', $('register-form').elements.allowed_paths, '输入目录或文件名如 src/、server.py 回车添加');
state.chipEditors.regPaths.setValues('src/');
state.chipEditors.editProjPaths = createChipEditor('edit-proj-paths-editor', $('form-edit-project').elements.allowed_paths, '输入目录或文件名如 src/、server.py 回车添加');
state.chipEditors.chats = createChipEditor('chats-chip-editor', $('settings-form').elements.feishu_allowed_chats, '输入群 ID (oc_...) 回车添加');
state.chipEditors.users = createChipEditor('users-chip-editor', $('settings-form').elements.feishu_allowed_users, '输入成员 Open ID (ou_...) 回车添加');

(async function boot() {
  await loadAuthStatus();
  if (!state.isQa) {
    await loadGitlabOAuthStatus();
  }
  const params = new URLSearchParams(window.location.search);
  const deepReq = (params.get('req') || '').trim();
  if (deepReq) {
    state.pendingDeepLinkReq = deepReq;
  }
  if (params.get('gitlab_connected') === '1') {
    const who = state.gitlabOAuth.user ? `@${state.gitlabOAuth.user.username}` : '';
    showToast(
      state.isAdmin
        ? (who ? `已关联 GitLab 真实审核身份：${who}` : 'GitLab 审核身份关联成功')
        : (who ? `已使用 GitLab 账号 ${who} 登录研发协同工作台` : 'GitLab 登录成功')
    );
    const keepQ = deepReq ? `?req=${encodeURIComponent(deepReq)}` : '';
    window.history.replaceState({}, '', window.location.pathname + keepQ + window.location.hash);
  } else if (params.get('gitlab_error')) {
    showToast('GitLab 授权已取消或失败: ' + params.get('gitlab_error'), true);
    const keepQ = deepReq ? `?req=${encodeURIComponent(deepReq)}` : '';
    window.history.replaceState({}, '', window.location.pathname + keepQ + window.location.hash);
  }
  const hashTab = window.location.hash.replace(/^#/, '');
  if (deepReq) {
    loadOverview();
    switchTab('tab-requirements');
  } else if (hashTab && $(hashTab)?.classList.contains('tab-panel') && (state.isAdmin || !ADMIN_ONLY_TABS.has(hashTab))) {
    loadOverview();
    switchTab(hashTab);
  } else {
    loadOverview();
    loadRequirementsCountBadge();
  }
})();


// ======================== FDE v2: Multi-Repo Requirement Board & Independent QA Users ========================
const REQ_STATUS_META = {
  draft: { label: '草稿', cls: 'pill-info', step: 0 },
  planning: { label: 'AI 跨仓规划中', cls: 'pill-info', step: 0 },
  contract_review: { label: '待确认接口契约', cls: 'pill-warn', step: 1 },
  in_dev: { label: 'AI 开发 / 负责人初审', cls: 'pill-info', step: 2 },
  ready_for_test_deploy: { label: '已齐合 dev · 待发测试', cls: 'pill-warn', step: 3 },
  testing: { label: '整平台人工测试中', cls: 'pill-warn', step: 3 },
  qa_passed: { label: 'QA 已验收', cls: 'pill-ok', step: 4 },
  release_pending: { label: '待 Maintainer 终审合 main', cls: 'pill-warn', step: 4 },
  released: { label: '已合入 main 完成', cls: 'pill-ok', step: 5 },
  cancelled: { label: '已取消', cls: 'pill-err', step: 0 },
};

const SUBTASK_STATUS_META = {
  queued: { label: '等待契约确认', cls: 'pill-info' },
  waiting_upstream: { label: '⏳ 等待后端落地接口后自动启动', cls: 'pill-info' },
  ai_working: { label: '🤖 AI 编码与单测中...', cls: 'pill-info' },
  owner_review: { label: '待负责人初审合 dev', cls: 'pill-warn' },
  manual_takeover: { label: '🧑‍💻 人工接管修改中', cls: 'pill-warn' },
  merged_to_dev: { label: '✅ 已合入 dev (分支保留)', cls: 'pill-ok' },
  main_mr_open: { label: '待 Maintainer 终审合 main', cls: 'pill-warn' },
  merged_to_main: { label: '🏁 已合入 main', cls: 'pill-ok' },
  failed: { label: '执行异常 / 需介入', cls: 'pill-err' },
  cancelled: { label: '已取消', cls: 'pill-err' },
};

function renderPill(meta, fallback) {
  const m = meta || { label: fallback || '-', cls: 'pill-info' };
  return `<span class="pill ${m.cls} pill-nodot">${esc(m.label)}</span>`;
}

async function loadRequirementsCountBadge() {
  try {
    const d = await apiGet('/api/product/requirements?limit=1&hide_cancelled=true');
    const total = typeof d.total === 'number' ? d.total : (d.items || []).length;
    if ($('nav-reqs-count')) $('nav-reqs-count').textContent = String(total);
  } catch (_) { }
}

async function loadRequirements(skipAutoSelect = false, append = false) {
  try {
    const st = $('req-status-filter') ? $('req-status-filter').value : '';
    const gid = $('req-group-filter') ? $('req-group-filter').value : '';
    const searchQ = $('req-search-input') ? $('req-search-input').value.trim() : '';
    const hideEl = $('req-hide-cancelled');
    const hideWrap = $('req-hide-cancelled-wrap');
    if (hideEl) hideEl.disabled = st === 'cancelled';
    if (hideWrap) hideWrap.style.opacity = st === 'cancelled' ? '0.45' : '1';
    const hideCancelled = hideEl ? Boolean(hideEl.checked) : true;
    const pageLimit = 30;
    const offset = append ? state.reqsItems.length : 0;
    const qs = new URLSearchParams();
    qs.set('limit', String(pageLimit));
    if (offset > 0) qs.set('offset', String(offset));
    if (st) qs.set('status', st);
    else if (hideCancelled) qs.set('hide_cancelled', 'true');
    if (gid) qs.set('app_group_id', gid);
    if (searchQ) qs.set('q', searchQ);
    const d = await apiGet('/api/product/requirements?' + qs.toString());
    const fetched = d.items || [];
    if (append) {
      const seen = new Set(state.reqsItems.map(x => x.id));
      state.reqsItems = state.reqsItems.concat(fetched.filter(x => !seen.has(x.id)));
    } else {
      state.reqsItems = fetched;
    }
    state.reqsTotal = typeof d.total === 'number' ? d.total : state.reqsItems.length;
    state.reqsHasMore = Boolean(d.has_more);
    if ($('nav-reqs-count') && !searchQ && !st && !gid) {
      $('nav-reqs-count').textContent = String(state.reqsTotal);
    }
    if ($('reqs-total-badge')) {
      $('reqs-total-badge').textContent = state.reqsItems.length < state.reqsTotal
        ? `已载 ${state.reqsItems.length} / ${state.reqsTotal} 个`
        : `${state.reqsTotal} 个需求`;
    }

    const list = $('v2-req-list');
    if (!state.reqsItems.length) {
      const hasFilters = Boolean(searchQ || st || gid);
      list.innerHTML = `<div class="empty-state" style="padding:36px 12px;">
        <h4>${hasFilters ? '未找到匹配的需求单' : '暂无业务需求单'}</h4>
        <p>${hasFilters ? '请尝试清空搜索关键词、放宽状态筛选或取消勾选「隐藏已取消」。' : '点击右上角「＋ 发起多仓业务需求」，体验 AI 跨仓拆单、接口契约锁定与人机接力全流程。'}</p>
      </div>`;
      if (state.pendingDeepLinkReq) {
        const ref = state.pendingDeepLinkReq;
        state.pendingDeepLinkReq = null;
        selectRequirement(ref);
      }
      return;
    }

    list.innerHTML = '';
    for (const r of state.reqsItems) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'task-item' + (state.selectedReqId === r.id ? ' active' : '');
      const bugTag = Number(r.open_defect_count || 0) > 0
        ? `<span class="pill pill-err pill-nodot">🐞 ${esc(r.open_defect_count)} Bug</span>`
        : '';
      const groupBadge = r.app_group_code
        ? `<span class="pill pill-nodot mono" style="font-size:10.5px;padding:1px 6px;background:#eef2ff;color:#3730a3;" title="${esc(r.app_group_name || r.app_group_code)}">${esc(r.app_group_code)}</span>`
        : '';
      btn.innerHTML = `
        <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:6px;">
          <div style="display:flex;align-items:center;gap:5px;flex-wrap:wrap;">
            ${groupBadge}
            <span class="mono" style="font-size:12px;font-weight:700;color:var(--lark-blue);">${esc(r.code)}</span>
          </div>
          ${renderPill(REQ_STATUS_META[r.status], r.status)}
        </div>
        <h4>${esc(r.title)}</h4>
        <div class="task-item-sub">
          <span>dev ${esc(r.dev_merged_count || 0)}/${esc(r.subtask_count || 0)} · main ${esc(r.main_merged_count || 0)}/${esc(r.subtask_count || 0)}</span>
          ${bugTag || `<span>${esc(fmtBjTime(r.updated_at, true))}</span>`}
        </div>
      `;
      btn.onclick = () => selectRequirement(r.id);
      list.appendChild(btn);
    }

    if (state.reqsHasMore) {
      const remain = Math.max(0, state.reqsTotal - state.reqsItems.length);
      const moreBtn = document.createElement('button');
      moreBtn.type = 'button';
      moreBtn.className = 'btn btn-outline btn-sm';
      moreBtn.style.cssText = 'width:100%;margin-top:8px;justify-content:center;';
      moreBtn.textContent = `加载更多需求（剩余 ${remain} 个）`;
      moreBtn.onclick = () => {
        moreBtn.disabled = true;
        moreBtn.textContent = '加载中...';
        loadRequirements(true, true);
      };
      list.appendChild(moreBtn);
    }

    if (state.pendingDeepLinkReq) {
      const ref = state.pendingDeepLinkReq;
      state.pendingDeepLinkReq = null;
      selectRequirement(ref);
      return;
    }
    if (!skipAutoSelect && !append) {
      if (state.selectedReqId && state.reqsItems.some(x => x.id === state.selectedReqId)) {
        selectRequirement(state.selectedReqId, true);
      } else if (!state.selectedReqId && state.reqsItems.length) {
        selectRequirement(state.reqsItems[0].id);
      }
    }
  } catch (e) {
    showToast('加载需求列表失败: ' + e.message, true);
  }
}

function detailHasWorking(detail) {
  if (!detail) return false;
  return (detail.subtasks || []).some(s => s.status === 'ai_working' || s.status === 'waiting_upstream' || Boolean(s.dev_merge_running?.active) || Boolean(s.sync_human_running?.active))
    || (detail.defects || []).some(d => d.status === 'fixing' && String(d.triage_reason || '').includes('正在后台'))
    || (detail.requirement?.cross_repo_audit?.status === 'running')
    || Boolean(detail.requirement?.replan_running?.active)
    || ((detail.verification_runs || [])[0]?.status === 'running')
    || (detail.requirement?.status === 'planning');
}

function scheduleReqHeartbeat(reqId) {
  if (state.reqPollTimer) {
    clearTimeout(state.reqPollTimer);
    state.reqPollTimer = null;
  }
  if ($('tab-requirements')?.hidden || state.selectedReqId !== reqId) return;
  state.reqPollTimer = setTimeout(async () => {
    if ($('tab-requirements')?.hidden || state.selectedReqId !== reqId) return;
    try {
      const st = await apiGet(`/api/product/requirements/${encodeURIComponent(reqId)}/status`);
      if (state.selectedReqId !== reqId) return;
      if (state.lastReqFingerprint && st.fingerprint !== state.lastReqFingerprint) {
        state.lastReqFingerprint = st.fingerprint;
        await selectRequirement(reqId, true);
        loadRequirements(true);
      } else {
        state.lastReqFingerprint = st.fingerprint;
        if (st.has_working) {
          scheduleReqHeartbeat(reqId);
        }
      }
    } catch (_) {
      if (state.selectedReqId === reqId && !$('tab-requirements')?.hidden) {
        scheduleReqHeartbeat(reqId);
      }
    }
  }, 5000);
}

async function syncPollingFromDetail(detail) {
  const reqId = detail?.requirement?.id;
  if (!reqId) return;
  if (state.reqPollTimer) {
    clearTimeout(state.reqPollTimer);
    state.reqPollTimer = null;
  }
  if (detailHasWorking(detail) && !$('tab-requirements')?.hidden && state.selectedReqId === reqId) {
    try {
      const st = await apiGet(`/api/product/requirements/${encodeURIComponent(reqId)}/status`);
      state.lastReqFingerprint = st.fingerprint;
    } catch (_) { }
    scheduleReqHeartbeat(reqId);
  }
}

const JENKINS_TERMINAL_STATUSES = new Set(['SUCCESS', 'FAILURE', 'ABORTED', 'UNSTABLE']);

function deployJobsNeedPolling(deployInfo) {
  if (!deployInfo || !Array.isArray(deployInfo.jobs) || !deployInfo.jobs.length) return false;
  const depTs = deployInfo.deployed_at ? Date.parse(deployInfo.deployed_at) : 0;
  if (depTs && (Date.now() - depTs) > 45 * 60 * 1000) return false;
  return deployInfo.jobs.some(j => j && j.triggered && !JENKINS_TERMINAL_STATUSES.has(String(j.build_status || '').toUpperCase()));
}

async function pollDeployBuildStatus(reqId, manual = false) {
  if (!reqId || state.selectedReqId !== reqId) return;
  try {
    const res = await apiGet(`/api/product/requirements/${encodeURIComponent(reqId)}/deploy-status`);
    if (state.selectedReqId !== reqId) return;
    if (state.currentReqDetail && state.currentReqDetail.requirement && state.currentReqDetail.requirement.id === reqId) {
      const prevStr = JSON.stringify(state.currentReqDetail.requirement.test_deploy_info || {});
      const nextStr = JSON.stringify(res.test_deploy_info || {});
      state.currentReqDetail.requirement.test_deploy_info = res.test_deploy_info || {};
      state.currentReqDetail.requirement.prod_deploy_info = res.prod_deploy_info || {};
      if (prevStr !== nextStr || manual) {
        renderRequirementDetail(state.currentReqDetail);
      }
    }
    if (res.has_running_builds && !$('tab-requirements')?.hidden && state.selectedReqId === reqId) {
      state.deployPollTimer = setTimeout(() => pollDeployBuildStatus(reqId, false), 5000);
    }
  } catch (_) {
    if (manual) showToast('查询 Jenkins 构建状态失败，请稍后重试', true);
  }
}

function syncDeployBuildPolling(detail) {
  if (state.deployPollTimer) {
    clearTimeout(state.deployPollTimer);
    state.deployPollTimer = null;
  }
  const req = detail?.requirement;
  if (!req || !req.id || $('tab-requirements')?.hidden || state.selectedReqId !== req.id) return;
  const testInfo = req.test_deploy_info || {};
  const prodInfo = req.prod_deploy_info || testInfo.prod_deploy || {};
  if (deployJobsNeedPolling(testInfo) || deployJobsNeedPolling(prodInfo)) {
    state.deployPollTimer = setTimeout(() => pollDeployBuildStatus(req.id, false), 1800);
  }
}

async function selectRequirement(reqId, silent = false) {
  const switchedReq = state.selectedReqId !== reqId;
  state.selectedReqId = reqId;
  if (switchedReq) state.lastReqFingerprint = null;
  if (state.reqPollTimer) {
    clearTimeout(state.reqPollTimer);
    state.reqPollTimer = null;
  }
  if (state.deployPollTimer) {
    clearTimeout(state.deployPollTimer);
    state.deployPollTimer = null;
  }
  document.querySelectorAll('#v2-req-list .task-item').forEach((el, idx) => {
    const item = state.reqsItems[idx];
    if (item) el.classList.toggle('active', item.id === reqId || item.code === reqId);
  });
  const panel = $('v2-req-detail');
  if (!silent) {
    panel.innerHTML = '<div class="empty-state"><h4>正在加载需求详情与实时分支 Diff...</h4></div>';
  }
  try {
    const detail = await apiGet(`/api/product/requirements/${encodeURIComponent(reqId)}`);
    const realId = detail?.requirement?.id;
    if (!realId || (state.selectedReqId !== reqId && state.selectedReqId !== realId)) return;
    state.selectedReqId = realId;
    state.currentReqDetail = detail;
    document.querySelectorAll('#v2-req-list .task-item').forEach((el, idx) => {
      const item = state.reqsItems[idx];
      if (item) el.classList.toggle('active', item.id === realId);
    });
    if (!$('tab-requirements')?.hidden && detail.requirement.code) {
      const targetUrl = `${window.location.pathname}?req=${encodeURIComponent(detail.requirement.code)}#tab-requirements`;
      window.history.replaceState({}, '', targetUrl);
    }
    renderRequirementDetail(detail);
    syncPollingFromDetail(detail);
    syncDeployBuildPolling(detail);
  } catch (e) {
    panel.innerHTML = `<div class="empty-state"><h4>加载失败</h4><p>${esc(e.message)}</p></div>`;
  }
}

/* ---------------- Universal Fullscreen Code & Diff Viewer ---------------- */
let _fsModalState = { fontSize: 13, wrap: true, rawText: '' };

function _ensureCodeFullscreenModal() {
  let backdrop = document.getElementById('fde-code-modal-backdrop');
  if (backdrop) return backdrop;
  backdrop = document.createElement('div');
  backdrop.id = 'fde-code-modal-backdrop';
  backdrop.className = 'fde-code-modal-backdrop';
  backdrop.hidden = true;
  backdrop.innerHTML = `
    <div class="fde-code-modal" role="dialog" aria-modal="true" aria-label="代码全屏查看器">
      <div class="fde-code-modal-head">
        <div id="fde-fs-title" class="fde-code-modal-title">代码块查看</div>
        <div class="fde-code-modal-tools">
          <button type="button" id="btn-fs-font-dec" class="btn btn-outline btn-sm" title="缩小字号">A-</button>
          <button type="button" id="btn-fs-font-inc" class="btn btn-outline btn-sm" title="放大字号">A+</button>
          <button type="button" id="btn-fs-wrap" class="btn btn-outline btn-sm" title="切换自动折行">自动折行：开</button>
          <button type="button" id="btn-fs-copy" class="btn btn-secondary btn-sm">📋 复制全部</button>
          <button type="button" id="btn-fs-close" class="btn btn-primary btn-sm">✕ 关闭 (ESC)</button>
        </div>
      </div>
      <div id="fde-fs-body" class="fde-code-modal-body"></div>
    </div>
  `;
  document.body.appendChild(backdrop);

  const closeModal = () => {
    backdrop.hidden = true;
    document.body.style.overflow = '';
  };
  backdrop.addEventListener('click', e => {
    if (e.target === backdrop) closeModal();
  });
  backdrop.querySelector('#btn-fs-close').onclick = closeModal;
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !backdrop.hidden) closeModal();
  });
  const applyViewPrefs = () => {
    const body = backdrop.querySelector('#fde-fs-body');
    body.style.setProperty('--fs-code-size', `${_fsModalState.fontSize}px`);
    body.classList.toggle('no-wrap', !_fsModalState.wrap);
    backdrop.querySelector('#btn-fs-wrap').textContent = `自动折行：${_fsModalState.wrap ? '开' : '关'}`;
  };
  backdrop.querySelector('#btn-fs-font-dec').onclick = () => {
    _fsModalState.fontSize = Math.max(10, _fsModalState.fontSize - 1);
    applyViewPrefs();
  };
  backdrop.querySelector('#btn-fs-font-inc').onclick = () => {
    _fsModalState.fontSize = Math.min(22, _fsModalState.fontSize + 1);
    applyViewPrefs();
  };
  backdrop.querySelector('#btn-fs-wrap').onclick = () => {
    _fsModalState.wrap = !_fsModalState.wrap;
    applyViewPrefs();
  };
  backdrop.querySelector('#btn-fs-copy').onclick = () => {
    copyText(_fsModalState.rawText || '', '代码内容已复制到剪贴板');
  };
  return backdrop;
}

function openCodeFullscreenModal({ title = '代码块全屏查看', rawText = '', htmlContent = '', isDiff = false }) {
  const backdrop = _ensureCodeFullscreenModal();
  const titleEl = backdrop.querySelector('#fde-fs-title');
  const bodyEl = backdrop.querySelector('#fde-fs-body');
  titleEl.textContent = title;
  _fsModalState.rawText = rawText;
  bodyEl.classList.toggle('is-diff', Boolean(isDiff));
  bodyEl.classList.toggle('no-wrap', !_fsModalState.wrap);
  bodyEl.style.setProperty('--fs-code-size', `${_fsModalState.fontSize}px`);
  if (isDiff && htmlContent) {
    bodyEl.innerHTML = htmlContent;
  } else {
    bodyEl.innerHTML = `<pre class="fde-fs-pre">${esc(rawText)}</pre>`;
  }
  backdrop.hidden = false;
  document.body.style.overflow = 'hidden';
}

function enhanceCodeBlocks(rootEl) {
  if (!rootEl) return;
  rootEl.querySelectorAll('pre.code-box').forEach(pre => {
    if (pre.dataset.zoomEnhanced === '1') return;
    pre.dataset.zoomEnhanced = '1';
    pre.title = '双击或点击右上角「全屏」放大查看';
    const wrap = document.createElement('div');
    wrap.className = 'code-box-wrap';
    pre.parentNode.insertBefore(wrap, pre);
    wrap.appendChild(pre);
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'code-zoom-btn';
    btn.textContent = '⛶ 全屏';
    const resolveTitle = () => {
      const det = wrap.closest('details');
      if (det) {
        const sum = det.querySelector('summary');
        const txt = (sum?.textContent || '').replace(/[▸▾]/g, '').trim();
        if (txt) return txt.slice(0, 60);
      }
      const panel = wrap.closest('.v2-panel, .card');
      const strong = panel?.querySelector('strong, h4, h3');
      return (strong?.textContent || '代码块全屏查看').trim().slice(0, 60);
    };
    const openThis = () => openCodeFullscreenModal({ title: resolveTitle(), rawText: pre.textContent || '' });
    btn.onclick = e => { e.stopPropagation(); openThis(); };
    pre.addEventListener('dblclick', openThis);
    wrap.appendChild(btn);
  });

  // Wire single-file Diff fullscreen buttons
  rootEl.querySelectorAll('.btn-diff-zoom-one').forEach(btn => {
    if (btn.dataset.bound === '1') return;
    btn.dataset.bound = '1';
    btn.onclick = e => {
      e.stopPropagation();
      const fileCard = btn.closest('.diff-file');
      if (!fileCard) return;
      const clone = fileCard.cloneNode(true);
      clone.querySelectorAll('.btn-diff-zoom-one').forEach(el => el.remove());
      const fpath = fileCard.dataset.diffPath || fileCard.querySelector('.diff-file-path')?.textContent || '文件 Diff';
      const rawLines = Array.from(fileCard.querySelectorAll('.diff-line')).map(row => {
        const g = row.querySelector('.diff-gutter')?.textContent || '';
        const txt = row.querySelector('span:last-child')?.textContent || '';
        return g === '@@' ? txt : (g === '+' || g === '-' ? g + txt : ' ' + txt);
      }).join('\n');
      openCodeFullscreenModal({ title: `Git Diff · ${fpath}`, htmlContent: clone.outerHTML, rawText: rawLines, isDiff: true });
    };
  });

  // Wire all-files Diff fullscreen button
  rootEl.querySelectorAll('.btn-diff-zoom-all').forEach(btn => {
    if (btn.dataset.bound === '1') return;
    btn.dataset.bound = '1';
    btn.onclick = e => {
      e.stopPropagation();
      const group = btn.closest('.fde-diff-group');
      if (!group) return;
      const cards = Array.from(group.querySelectorAll('.diff-file'));
      const htmlParts = cards.map(c => {
        const cl = c.cloneNode(true);
        cl.querySelectorAll('.btn-diff-zoom-one').forEach(el => el.remove());
        return cl.outerHTML;
      });
      const rawAll = cards.map(c => {
        const p = c.dataset.diffPath || 'file';
        const ls = Array.from(c.querySelectorAll('.diff-line')).map(row => {
          const g = row.querySelector('.diff-gutter')?.textContent || '';
          const txt = row.querySelector('span:last-child')?.textContent || '';
          return g === '@@' ? txt : (g === '+' || g === '-' ? g + txt : ' ' + txt);
        }).join('\n');
        return `=== ${p} ===\n${ls}`;
      }).join('\n\n');
      openCodeFullscreenModal({ title: `完整代码变更对比 (${cards.length} 个文件)`, htmlContent: htmlParts.join(''), rawText: rawAll, isDiff: true });
    };
  });
}

// Auto-enhance dynamically rendered code blocks across the entire console
const _fdeCodeObserver = new MutationObserver(muts => {
  for (const m of muts) {
    for (const node of m.addedNodes) {
      if (node.nodeType === 1 && (node.matches?.('pre.code-box, .diff-file, .fde-diff-group') || node.querySelector?.('pre.code-box, .btn-diff-zoom-one, .btn-diff-zoom-all'))) {
        enhanceCodeBlocks(node.parentElement || document.body);
        return;
      }
    }
  }
});
document.addEventListener('DOMContentLoaded', () => {
  enhanceCodeBlocks(document.body);
  _fdeCodeObserver.observe(document.body, { childList: true, subtree: true });
});

function openImageLightbox(url, caption = '截图预览') {
  if (!url) return;
  let box = document.getElementById('fde-img-lightbox');
  if (!box) {
    box = document.createElement('div');
    box.id = 'fde-img-lightbox';
    box.style.cssText = 'position:fixed;inset:0;z-index:10050;background:rgba(15,23,42,0.82);backdrop-filter:blur(3px);display:none;align-items:center;justify-content:center;padding:24px;flex-direction:column;gap:12px;';
    box.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;width:min(92vw,1100px);color:#fff;font-size:13px;">
        <span id="fde-img-lb-caption" style="font-weight:600;">截图预览</span>
        <div style="display:flex;gap:8px;align-items:center;">
          <a id="fde-img-lb-open" href="#" target="_blank" rel="noopener" class="btn btn-outline btn-sm" style="background:rgba(255,255,255,0.12);color:#fff;border-color:rgba(255,255,255,0.3);">在新标签页打开 ↗</a>
          <button type="button" id="fde-img-lb-close" class="btn btn-primary btn-sm">✕ 关闭 (ESC)</button>
        </div>
      </div>
      <img id="fde-img-lb-img" src="" alt="" style="max-width:min(92vw,1100px);max-height:82vh;border-radius:8px;box-shadow:0 20px 50px rgba(0,0,0,0.45);background:#fff;object-fit:contain;">
    `;
    box.addEventListener('click', ev => {
      if (ev.target === box || ev.target.id === 'fde-img-lb-close') {
        box.style.display = 'none';
      }
    });
    document.addEventListener('keydown', ev => {
      if (ev.key === 'Escape' && box.style.display === 'flex') {
        box.style.display = 'none';
      }
    });
    document.body.appendChild(box);
  }
  box.querySelector('#fde-img-lb-caption').textContent = caption || '截图预览';
  box.querySelector('#fde-img-lb-open').href = url;
  box.querySelector('#fde-img-lb-img').src = url;
  box.style.display = 'flex';
}

document.addEventListener('click', ev => {
  const img = ev.target && ev.target.closest ? ev.target.closest('.fde-img-thumb') : null;
  if (img && img.dataset.fullSrc) {
    ev.preventDefault();
    openImageLightbox(img.dataset.fullSrc, img.alt || '截图预览');
  }
});

function attachImagePasteUploader({ textarea, stripEl, fileInputEl, triggerBtnEl }) {
  const uploaded = [];
  const renderStrip = () => {
    if (!stripEl) return;
    if (!uploaded.length) {
      stripEl.innerHTML = '';
      return;
    }
    stripEl.innerHTML = uploaded.map((item, idx) => `
      <div style="position:relative;display:inline-flex;align-items:center;border:1px solid var(--border-card);border-radius:6px;padding:3px;background:#fff;">
        <img src="${esc(item.url)}" alt="${esc(item.name || '截图')}" class="fde-img-thumb" data-full-src="${esc(item.url)}" style="width:72px;height:52px;object-fit:cover;border-radius:4px;cursor:zoom-in;" title="点击查看大图">
        <button type="button" data-att-rm="${idx}" title="移除该截图" style="position:absolute;top:-6px;right:-6px;width:18px;height:18px;border-radius:50%;border:none;background:#e03131;color:#fff;font-size:11px;line-height:18px;cursor:pointer;padding:0;">×</button>
      </div>
    `).join('');
    stripEl.querySelectorAll('[data-att-rm]').forEach(btn => {
      btn.onclick = () => {
        const i = Number(btn.dataset.attRm);
        if (!Number.isNaN(i)) {
          uploaded.splice(i, 1);
          renderStrip();
        }
      };
    });
  };
  const uploadFile = async file => {
    if (!file) return;
    if (!/^image\/(png|jpeg|webp|gif)$/i.test(file.type || '')) {
      showToast('仅支持 PNG、JPG、WEBP 或 GIF 图片', true);
      return;
    }
    if (file.size > 5 * 1024 * 1024) {
      showToast('单张截图不能超过 5 MB', true);
      return;
    }
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ''));
      reader.onerror = () => reject(new Error('读取本地图片失败'));
      reader.readAsDataURL(file);
    });
    const res = await apiPost('/api/product/attachments', {
      data_base64: dataUrl,
      filename: file.name || 'screenshot.png',
    });
    uploaded.push({ url: res.url, name: file.name || '截图' });
    renderStrip();
    showToast('截图已上传并附到表单');
  };
  const handleFiles = async files => {
    for (const f of Array.from(files || [])) {
      try {
        await uploadFile(f);
      } catch (err) {
        showToast('上传截图失败: ' + err.message, true);
      }
    }
  };
  if (textarea && !textarea.dataset.pasteImgBound) {
    textarea.dataset.pasteImgBound = '1';
    textarea.addEventListener('paste', ev => {
      const items = ev.clipboardData && ev.clipboardData.items ? Array.from(ev.clipboardData.items) : [];
      const imgFiles = items.filter(it => it.kind === 'file' && /^image\//i.test(it.type)).map(it => it.getAsFile()).filter(Boolean);
      if (imgFiles.length) {
        ev.preventDefault();
        handleFiles(imgFiles);
      }
    });
  }
  if (triggerBtnEl && fileInputEl) {
    triggerBtnEl.onclick = () => fileInputEl.click();
    fileInputEl.onchange = () => {
      handleFiles(fileInputEl.files);
      fileInputEl.value = '';
    };
  }
  return {
    getMarkdown: () => uploaded.map((u, i) => `![截图${i + 1}](${u.url})`).join('\n'),
    clear: () => { uploaded.length = 0; renderStrip(); },
    count: () => uploaded.length,
  };
}

function formatFriendlyInline(text) {
  let out = esc(String(text || ''));
  // Render safe uploaded attachment screenshots as clickable thumbnails before inline-code highlighting
  out = out.replace(/!\[([^\]]{0,60})\]\((\/api\/product\/attachments\/[a-f0-9]{32}\.(?:png|jpg|webp|gif))\)/g, (_, alt, url) =>
    `<span style="display:inline-block;margin:6px 6px 2px 0;vertical-align:top;"><img src="${url}" alt="${alt || '截图'}" class="fde-img-thumb" data-full-src="${url}" style="max-width:220px;max-height:140px;border-radius:6px;border:1px solid var(--border-card);cursor:zoom-in;display:block;object-fit:cover;" title="点击放大查看截图"></span>`
  );
  // Highlight inline backticks first
  out = out.replace(/`([^`]{1,80})`/g, (_, code) => `<code class="fde-inline-code">${code}</code>`);
  // Highlight common file paths & API paths outside existing HTML tags
  out = out.replace(/(<[^>]+>)|(\b(?:tests\/)?[a-zA-Z0-9_.-]+\.(?:js|ts|vue|py|html|css|json|yaml|yml)\b|\/api\/[a-zA-Z0-9_/-]+)/g, (m, tag, tok) => {
    if (tag) return tag;
    return `<code class="fde-inline-code">${tok}</code>`;
  });
  return out;
}

function splitSpecToPoints(rawSpec) {
  const txt = String(rawSpec || '').trim();
  if (!txt) return [];
  // Normalize newlines & numbered separators like "1)" / "2)" / "1、" / "；"
  const rawParts = txt
    .replace(/\r\n/g, '\n')
    .replace(/(?:^|\s)[（(]?(\d{1,2})[)）\.、]\s+/g, '\n')
    .split(/\n|；|。(?=\s*(?:新增|修改|保留|支持|覆盖|严禁|不修改|状态|进入|点击|提交|成功|失败|取消|编辑|渲染|前端|后端|测试))/)
    .map(s => s.replace(/^[•·\-–—\s]+/, '').replace(/[；;。\s]+$/, '').trim())
    .filter(Boolean);
  const merged = [];
  for (const part of rawParts) {
    if (merged.length && part.length < 14) {
      merged[merged.length - 1] += '；' + part;
    } else {
      merged.push(part);
    }
  }
  return merged.length ? merged : [txt];
}

function stripNestedParens(text) {
  let s = String(text || '');
  for (let i = 0; i < 6; i += 1) {
    const next = s.replace(/（[^（）]*）/g, '').replace(/\([^()]*\)/g, '');
    if (next === s) break;
    s = next;
  }
  return s.replace(/\s*·\s*/g, ' · ').replace(/\s{2,}/g, ' ').trim();
}

function renderFriendlyFeedback(rawText) {
  let txt = String(rawText || '').trim();
  if (!txt) return '';
  // Replace leaked internal prompt jargon with plain Chinese
  txt = txt
    .replace(/\bpeer_repos_implemented_snapshot\b/g, '上游已落地的后端真实代码快照')
    .replace(/\bapi_contract\b/g, '锁定接口契约')
    .replace(/\[blocker\]/gi, '【阻塞】')
    .replace(/\[high\]/gi, '【高优】')
    .replace(/\[normal\]/gi, '【一般】')
    .replace(/\[low\]/gi, '【低优】');

  // Split markdown headings & inline sections cleanly into structured lines
  const normalized = txt
    .replace(/\r\n/g, '\n')
    .replace(/\s*#{1,6}\s+/g, '\n▸ ')
    .replace(/\s*(现象与复现|归因说明|修改建议|复现步骤|期望结果)[：:]\s*/g, '\n$1：')
    .replace(/\*\*([^*]+)\*\*/g, '$1');

  const lines = normalized.split('\n').map(l => l.trim()).filter(Boolean);
  if (!lines.length) return '';

  const renderLine = l => {
    if (l.startsWith('▸ ')) {
      return `<div style="font-weight:600;color:var(--ink-primary);margin-top:3px;">${formatFriendlyInline(l.slice(2))}</div>`;
    }
    const mKey = l.match(/^(现象与复现|归因说明|修改建议|复现步骤|期望结果)：([\s\S]*)$/);
    if (mKey) {
      return `<div style="margin-top:2px;"><span style="color:var(--ink-muted);font-weight:600;">${esc(mKey[1])}：</span>${formatFriendlyInline(mKey[2])}</div>`;
    }
    return `<div>${formatFriendlyInline(l)}</div>`;
  };

  const headLines = lines.slice(0, 2);
  const moreLines = lines.slice(2);
  const headHtml = headLines.map(renderLine).join('');
  const extraHtml = moreLines.length ? moreLines.map(renderLine).join('') : '';
  return `<div class="card-sub" style="margin:3px 0 0;line-height:1.6;">
    <strong style="color:var(--ink-secondary);">本轮意见：</strong>
    ${renderCollapsibleTail(headHtml, extraHtml, `展开完整本轮意见（其余 ${moreLines.length} 段）`, '收起本轮意见')}
  </div>`;
}

function renderCollapsibleTail(headHtml, extraHtml, closedLabel, openLabel) {
  if (!extraHtml) return headHtml;
  return `
    <div class="fde-collapsible">
      <div class="fde-collapsible-head">${headHtml}</div>
      <div class="fde-collapsible-extra" hidden>${extraHtml}</div>
      <button type="button" class="fde-more-toggle" data-open="0" data-label-closed="${esc(closedLabel)}" data-label-open="${esc(openLabel)}">▾ ${esc(closedLabel)}</button>
    </div>`;
}

function renderFriendlySpecCard(rawSpec) {
  const points = splitSpecToPoints(rawSpec);
  if (!points.length) return '';
  const visibleCount = 3;
  const headPts = points.slice(0, visibleCount);
  const morePts = points.slice(visibleCount);
  const renderItems = (arr, offset) => `<ul class="fde-spec-list">${arr.map((pt, i) => `
    <li class="fde-spec-item">
      <span class="fde-spec-num">${offset + i + 1}</span>
      <span>${formatFriendlyInline(pt)}</span>
    </li>`).join('')}</ul>`;
  return `
    <div class="fde-spec-card">
      <div class="fde-spec-head">
        <strong>📋 子仓改造要点</strong>
        <span class="pill pill-info pill-nodot">共 ${points.length} 条</span>
      </div>
      ${renderCollapsibleTail(
    renderItems(headPts, 0),
    morePts.length ? renderItems(morePts, visibleCount) : '',
    `展开其余 ${morePts.length} 条开发与测试细则`,
    `收起其余 ${morePts.length} 条`,
  )}
    </div>`;
}

function parseSandboxReceipt(rawText, passedHint = null) {
  const raw = String(rawText || '');
  const info = {
    isNetworklessSandbox: /supervisor_networkless_container|无网只读容器沙盒/.test(raw),
    fr001Asset: '',
    totalTests: null,
    durationSec: '',
    failures: 0,
    errors: 0,
    passedTests: null,
    failedItems: [],
    hasRaw: Boolean(raw.trim()),
  };
  const mAsset = raw.match(/\[FR-001\s*生效资产[：:]\s*([^\]]+)\]/);
  if (mAsset) info.fr001Asset = mAsset[1].trim();
  const mRan = raw.match(/Ran\s+(\d+)\s+tests?\s+in\s+([0-9.]+)s/i);
  if (mRan) {
    info.totalTests = Number(mRan[1]);
    info.durationSec = mRan[2];
  }
  const mFail = raw.match(/failures=(\d+)/i);
  const mErr = raw.match(/errors=(\d+)/i);
  if (mFail) info.failures = Number(mFail[1]);
  if (mErr) info.errors = Number(mErr[1]);
  if (info.totalTests !== null) {
    const bad = info.failures + info.errors;
    info.passedTests = Math.max(0, info.totalTests - bad);
  }
  // Extract per-failure human-friendly items from unittest blocks
  const blockRe = /(FAIL|ERROR):\s+([a-zA-Z0-9_]+)\s*\(([^)]+)\)([\s\S]*?)(?=\n={10,}|\n-{10,}\nRan\s+\d+|$)/g;
  let m;
  while ((m = blockRe.exec(raw)) !== null && info.failedItems.length < 6) {
    const testFn = m[2];
    const testPath = m[3];
    const body = m[4] || '';
    const mFile = body.match(/File\s+"[^"]*?([^/\\"]+\.py)",\s+line\s+(\d+)/);
    const fileLabel = mFile ? `${mFile[1]} 第 ${mFile[2]} 行` : testPath.split('.')[0];
    let reason = '断言结果与预期不符';
    if (/Regex didn't match/i.test(body)) {
      reason = '页面/代码结构正则校验未命中（通常是并行需求改动了同一区域的 HTML 或代码写法，触发旧单测冲突）';
    } else if (/not found in/i.test(body)) {
      const mLit = body.match(/AssertionError:\s*(['"][^'"]{1,50}['"])\s+not found/i);
      reason = mLit ? `代码中未找到预期片段 ${mLit[1]}（可能被新改动替换或重命名）` : '预期文案或代码片段未命中';
    } else if (/SyntaxError/i.test(body)) {
      reason = '代码存在语法错误';
    } else if (/ModuleNotFoundError|ImportError/i.test(body)) {
      reason = '缺少依赖模块或导入路径错误';
    } else if (/AttributeError|KeyError|TypeError|NameError/i.test(body)) {
      const mEx = body.match(/((?:Attribute|Key|Type|Name)Error[^\n]{0,90})/);
      reason = mEx ? `运行时对象/字段错误：${mEx[1]}` : '运行时对象或字段不匹配';
    } else if (/AssertionError:/i.test(body)) {
      const mAe = body.match(/AssertionError:\s*([^\n]{1,100})/);
      if (mAe) reason = `断言未通过：${mAe[1].replace(/\.\.\.\[truncated\].*/, '...')}`;
    }
    info.failedItems.push({ testFn, fileLabel, reason });
  }
  return info;
}

function renderFriendlyErrorBox(rawError, kind, branchName = '') {
  const raw = String(rawError || '').trim();
  if (!raw) return '';
  const parsed = parseSandboxReceipt(raw, false);
  let headline = '本轮执行未通过';
  let tip = '可展开下方原始日志核对细节，或重试 / 人工接管处理。';
  const bullets = [];

  if (/HTTP\s*402|余额或配额不足|Payment Required/i.test(raw)) {
    headline = '外部大模型接口额度或余额不足（HTTP 402）';
    tip = '请前往「系统与集成设置 → 4. AI 大模型接口」检查余额或切换可用模型后重试。';
  } else if (/HTTP\s*429|限流|Too Many Requests/i.test(raw)) {
    headline = '大模型接口触发频控限流（HTTP 429）';
    tip = '稍等片刻后点击重试，或在模型设置中切换更高配额的模型。';
  } else if (/超时|TimeoutError/i.test(raw)) {
    headline = '大模型响应或沙盒执行超时（未扣减迭代额度）';
    tip = '已自动中止写入以保护分支干净，可直接点击重试。';
  } else if (/语义合并检查未通过|存在重复的/.test(raw)) {
    headline = '语义安全护栏拦截了重复代码块（防止静默覆盖功能）';
    raw.split('\n').filter(l => l.includes('重复')).slice(0, 4).forEach(l => bullets.push(l.trim()));
    tip = '可再次点击「AI 在 dev 侧无污染融合」重试，或点「我来接管修改」人工合并重复块。';
  } else if (parsed.totalTests !== null && (parsed.failures + parsed.errors) > 0) {
    const bad = parsed.failures + parsed.errors;
    const scopeNote = kind === 'dev_merge'
      ? `（已拦截写入 dev，源分支 ${branchName || '功能分支'} 保持干净未动）`
      : '（本轮未通过沙盒单测门禁）';
    headline = `沙盒单测 ${parsed.passedTests}/${parsed.totalTests} 通过，${bad} 项未通过${scopeNote}`;
    for (const fi of parsed.failedItems) {
      bullets.push(`<code>${esc(fi.fileLabel)}</code>（<code>${esc(fi.testFn)}</code>）：${esc(fi.reason)}`);
    }
    tip = kind === 'dev_merge'
      ? '建议：可再次点击「AI 在 dev 侧无污染融合」重试；若 dev 上积压了多个已验完但未合入 main 的前置需求，建议先将前置需求终审合入 main 清理基线，或点「我来接管修改」人工定夺。'
      : '建议：可点「重试 AI 执行」，或填写具体修改建议后点「附带修改意见重跑 AI」。';
  } else {
    const firstLine = raw.split('\n')[0].slice(0, 160);
    headline = firstLine || '本轮执行出现异常';
    if (kind === 'dev_merge') {
      tip = '已中止写入 dev，源分支保持干净未动。可展开原始日志确认原因后重试。';
    }
  }

  return `
    <div class="fde-friendly-err">
      <div class="fde-friendly-err-title">⚠️ ${esc(headline)}</div>
      ${bullets.length ? `<ul class="fde-friendly-err-list">${bullets.map(b => `<li>${b}</li>`).join('')}</ul>` : ''}
      <div class="fde-friendly-err-tip">💡 ${esc(tip)}</div>
      <details class="fde-raw-details">
        <summary><span class="lbl-closed">▸ 展开原始技术堆栈（Traceback / 报错详情）</span><span class="lbl-open">▾ 收起原始技术堆栈</span></summary>
        <pre class="code-box" style="margin-top:6px;max-height:220px;overflow:auto;font-size:11.5px;">${esc(raw)}</pre>
      </details>
    </div>`;
}

function renderFriendlyReqDescription(desc) {
  const txt = String(desc || '').trim();
  if (!txt) return '';
  const lines = txt.split('\n');
  if (txt.length <= 150 && lines.length <= 3) {
    return `<div class="fde-desc-box" style="white-space:pre-wrap;">${formatFriendlyInline(txt)}</div>`;
  }
  const preview = txt.slice(0, 140).replace(/\s+$/, '') + '…';
  return `
    <div class="fde-desc-box fde-collapsible">
      <div class="fde-collapsible-head" data-hide-when-open="1">${formatFriendlyInline(preview)}</div>
      <div class="fde-collapsible-extra" hidden style="margin-top:0;white-space:pre-wrap;">${formatFriendlyInline(txt)}</div>
      <button type="button" class="fde-more-toggle" data-open="0" data-label-closed="展开完整需求描述（共 ${txt.length} 字）" data-label-open="收起需求描述">▾ 展开完整需求描述（共 ${txt.length} 字）</button>
    </div>`;
}

function renderRequirementDetail(detail) {
  const req = detail.requirement;
  const subs = detail.subtasks || [];
  const defects = detail.defects || [];
  const panel = $('v2-req-detail');
  const meta = REQ_STATUS_META[req.status] || { label: req.status, cls: 'pill-info', step: 0 };

  // Snapshot scroll position & unsaved comment draft to eliminate visual jitter on re-render
  const prevReqId = panel.dataset.renderedReqId || '';
  const prevSubId = panel.dataset.renderedSubId || '';
  const prevScrollY = window.scrollY;
  const prevCommentDraft = $('v2-subtask-comment') ? $('v2-subtask-comment').value : '';

  if (!state.selectedSubtaskId || !subs.some(s => s.id === state.selectedSubtaskId)) {
    state.selectedSubtaskId = subs[0]?.id || null;
  }
  const activeSub = subs.find(s => s.id === state.selectedSubtaskId) || subs[0] || null;

  const steps = ['1. 跨仓规划', '2. 接口契约确认', '3. AI开发与初审合dev', '4. 测试部署与QA验收', '5. 终审合main', '6. 正式完成'];
  const stepperHtml = `<div class="v2-stepper">${steps.map((s, idx) => {
    const cls = idx < meta.step ? 'done' : (idx === meta.step ? 'active' : '');
    return `<div class="v2-step ${cls}">${esc(s)}</div>`;
  }).join('')}</div>`;

  // Acceptance Criteria & AI Default Assumptions Card (compact progressive disclosure)
  const acList = Array.isArray(req.acceptance_criteria) ? req.acceptance_criteria : [];
  const assumpList = Array.isArray(req.assumptions) ? req.assumptions : [];
  let criteriaAssumpHtml = '';
  if (acList.length || assumpList.length) {
    const renderAcItem = ac => `
      <div style="display:flex;align-items:flex-start;gap:7px;font-size:12.5px;line-height:1.6;margin-bottom:6px;">
        <span class="pill pill-info pill-nodot" style="flex-shrink:0;margin-top:1px;">${esc(ac.id || 'AC')}</span>
        <span>${formatFriendlyInline(ac.text || '')}</span>
      </div>`;
    const renderAssumpItem = a => `
      <div style="padding:7px 10px;border-radius:6px;background:#fffbe6;border:1px solid #ffe58f;font-size:12.5px;line-height:1.55;margin-bottom:6px;">
        <strong>${esc(a.topic || '默认约定')}：</strong>
        <span style="color:#ad4e00;font-weight:600;">${formatFriendlyInline(a.choice || '')}</span>
        ${a.reason ? `<div class="card-sub" style="margin:3px 0 0;font-size:11.5px;">依据：${esc(a.reason)}</div>` : ''}
      </div>`;
    const acLimit = 3;
    const assumpLimit = 3;
    const acBlock = acList.length ? `<div>
      <strong style="display:block;margin-bottom:8px;font-size:13px;">📋 业务验收条件清单（共 ${esc(acList.length)} 项）</strong>
      ${renderCollapsibleTail(
      acList.slice(0, acLimit).map(renderAcItem).join(''),
      acList.length > acLimit ? acList.slice(acLimit).map(renderAcItem).join('') : '',
      `展开其余 ${acList.length - acLimit} 项验收条件`,
      `收起其余 ${acList.length - acLimit} 项`,
    )}
    </div>` : '';
    const assumpBlock = assumpList.length ? `<div>
      <strong style="display:block;margin-bottom:8px;font-size:13px;">💡 AI 自动拍板的默认假设（初审请顺手核对）</strong>
      ${renderCollapsibleTail(
      assumpList.slice(0, assumpLimit).map(renderAssumpItem).join(''),
      assumpList.length > assumpLimit ? assumpList.slice(assumpLimit).map(renderAssumpItem).join('') : '',
      `展开其余 ${assumpList.length - assumpLimit} 项默认假设`,
      `收起其余 ${assumpList.length - assumpLimit} 项`,
    )}
    </div>` : '';
    const collapseWholeCard = ['qa_passed', 'release_pending', 'released', 'cancelled'].includes(req.status);
    const innerGrid = `<div class="${acList.length && assumpList.length ? 'panel-grid-2' : ''}" style="gap:14px;">${acBlock}${assumpBlock}</div>`;
    criteriaAssumpHtml = collapseWholeCard
      ? `<details class="v2-panel" style="padding:10px 14px;background:#fcfdff;border-color:#d6e4ff;">
           <summary style="cursor:pointer;font-weight:600;font-size:13px;">📋 业务验收条件（${esc(acList.length)} 项）· 💡 AI 默认假设（${esc(assumpList.length)} 项）<span class="card-sub" style="margin-left:8px;font-weight:400;">点击展开核对</span></summary>
           <div style="margin-top:10px;">${innerGrid}</div>
         </details>`
      : `<div class="v2-panel" style="background:#fcfdff;border-color:#d6e4ff;">${innerGrid}</div>`;
  }

  // Immutable Integration Candidate (C1 / C2...) Locking Strip
  const activeCand = detail.active_candidate || null;
  const signedCand = detail.qa_signed_candidate || null;
  const candHistory = Array.isArray(detail.candidates) ? detail.candidates : [];
  const hasSuperseded = candHistory.some(c => c.qa_status === 'superseded');
  let candidateHtml = '';
  if (activeCand) {
    const shaEntries = Object.entries(activeCand.repo_shas || {}).map(([pid, sha]) => {
      const subMatch = subs.find(x => String(x.project_id) === String(pid));
      const lbl = subMatch ? subMatch.project_label : `项目#${pid}`;
      return `<span class="kv-chip"><strong>${esc(lbl)}</strong> <code class="mono">${esc(String(sha).slice(0, 8))}</code></span>`;
    }).join('');
    const isSignedMatch = signedCand && String(signedCand.id) === String(activeCand.id);
    const qaBadge = isSignedMatch
      ? `<span class="pill pill-ok pill-nodot">✅ QA 已签收 C${esc(activeCand.candidate_no)}（可终审合 main）</span>`
      : (hasSuperseded
        ? `<span class="pill pill-err pill-nodot">⚠️ 代码已更新为 C${esc(activeCand.candidate_no)}，早期 QA 签收已作废</span>`
        : `<span class="pill pill-info pill-nodot">📦 候选版本 C${esc(activeCand.candidate_no)}（契约 v${esc(activeCand.contract_version || req.contract_version || 1)}）</span>`);
    candidateHtml = `
      <div class="v2-panel" style="padding:10px 14px;background:${isSignedMatch ? '#f6ffed' : (hasSuperseded ? '#fff7f6' : '#f8faff')};border-color:${isSignedMatch ? '#b7eb8f' : (hasSuperseded ? '#ffa39e' : '#d6e4ff')};">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <strong>📦 锁定集成候选版本 C${esc(activeCand.candidate_no)}</strong>
            ${qaBadge}
          </div>
          <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;">${shaEntries}</div>
        </div>
        ${hasSuperseded && !isSignedMatch ? `<div class="card-sub" style="margin-top:6px;color:#cf1322;">检测到新提交生成了候选版本 C${esc(activeCand.candidate_no)}，旧版本验收结论已自动失效；需重新部署验证并完成 QA 签收后才允许合入 main。</div>` : ''}
      </div>`;
  }

  // API Contract card
  const contractObj = req.api_contract || {};
  const contractJson = JSON.stringify(contractObj, null, 2);
  let contractHtml = '';
  if (req.status === 'contract_review') {
    const canApproveContract = !state.isQa;
    const planFailed = Boolean(contractObj.planning_failed);
    contractHtml = `
      <div class="v2-panel" style="border-color:${planFailed ? '#ffa39e' : '#ffd591'};background:${planFailed ? '#fff7f6' : '#fffdf5'};">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
          <strong>📜 ${planFailed ? '跨仓强契约规划暂停（防止前后端盲写）' : `待确认：前后端锁定接口契约 (api_contract v${esc(req.contract_version || 1)})`}</strong>
          <span class="pill ${planFailed ? 'pill-err' : 'pill-warn'} pill-nodot">${planFailed ? '规划暂时超时 · 请重新生成强契约' : '契约确认开关已开启 · 等待研发确认开工'}</span>
        </div>
        <p class="card-sub" style="margin-bottom:8px;">${planFailed ? '跨仓强契约生成暂时超时，系统已自动暂停避免两端拿着空契约各写各的。点击下方「重新生成强契约并开工」即可按后端先行模式自动执行。' : '请核对或微调下方 JSON 接口契约，确认后系统将按「后端先行 → 前端对齐」顺序启动 AI 开发。'}</p>
        <textarea id="v2-contract-editor" rows="10" style="font-family:monospace;font-size:12px;">${esc(contractJson)}</textarea>
        ${canApproveContract ? (() => {
        const rpRun = req.replan_running && req.replan_running.active ? req.replan_running : null;
        const rpDis = rpRun ? 'disabled' : '';
        const rpLabel = rpRun ? `⏳ AI 正在后台生成强契约（${Number(rpRun.elapsed_sec || 0)}s）...` : '🔁 重新生成强契约';
        return `
          <div style="display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-top:10px;">
            <button id="btn-v2-replan-only" type="button" class="btn btn-outline btn-sm" ${rpDis}>${rpLabel}</button>
            ${planFailed ? `<button id="btn-v2-replan-start" type="button" class="btn btn-primary btn-sm" ${rpDis}>${rpRun ? rpLabel : '🚀 重新生成强契约并开工'}</button>` : `<button id="btn-v2-approve-contract" type="button" class="btn btn-primary btn-sm" ${rpDis}>✓ 锁定接口契约并启动 AI 开发</button>`}
          </div>`;
      })() : `<div class="card-sub" style="margin-top:8px;">请由研发负责人或管理员确认接口契约。</div>`}
      </div>`;
  } else {
    contractHtml = `
      <details class="v2-panel" style="padding:10px 14px;">
        <summary style="cursor:pointer;font-weight:600;font-size:13px;">
          📜 锁定版接口契约 (api_contract v${esc(req.contract_version || 1)}) — ${esc(contractObj.summary || '已锁定')}
          <span style="font-weight:400;color:var(--ink-muted);margin-left:8px;">确认人：${esc(req.contract_approved_by || 'auto')}</span>
        </summary>
        <pre class="code-box" style="margin-top:10px;max-height:240px;overflow:auto;">${esc(contractJson)}</pre>
      </details>`;
  }

  // Cross-Repo Diff Reconciliation Audit Card (clean severity-layered view)
  const totalReposCount = Number((detail.hidden_subtask_summary || {}).total || subs.length || 0);
  const audit = req.cross_repo_audit && typeof req.cross_repo_audit === 'object' ? req.cross_repo_audit : {};
  let crossAuditHtml = '';
  if (totalReposCount >= 2) {
    const aStatus = audit.status || '';
    const aIssues = Array.isArray(audit.issues) ? audit.issues : [];
    const statusMap = {
      passed: { cls: 'ok', pillCls: 'pill-ok', label: '✅ 对账通过（前后端口径一致）' },
      warning: { cls: '', pillCls: 'pill-warn', label: '⚠️ 发现轻微口径提醒' },
      mismatch: { cls: 'err', pillCls: 'pill-err', label: '🚨 发现严重不一致（需对齐）' },
      running: { cls: '', pillCls: 'pill-info', label: '⏳ AI 正在交叉对账前后端 Diff...' },
    };
    const catLabelMap = {
      route_path: '接口路径',
      endpoint: '接口路径',
      field_name: '字段定义',
      schema: '数据结构',
      field_order: '顺序约定',
      data_type: '数据类型',
      value_range: '边界校验',
      validation: '校验规则',
      error_code: '错误码',
      status_code: '状态码',
      auth: '鉴权口径',
      other: '交互口径',
      check: '口径检查',
    };
    const sm = statusMap[aStatus] || { cls: '', pillCls: 'pill-info', label: '🔍 尚未执行交叉对账' };
    const blockerCount = aIssues.filter(i => i.severity === 'blocker').length;
    const warnCount = aIssues.length - blockerCount;
    // Sort blockers first so critical items always stay on top
    const sortedIssues = [...aIssues].sort((a, b) => (a.severity === 'blocker' ? 0 : 1) - (b.severity === 'blocker' ? 0 : 1));
    const renderAuditIssue = iss => {
      const isB = iss.severity === 'blocker';
      const catZh = catLabelMap[String(iss.category || '').toLowerCase()] || (iss.category || '口径检查');
      return `<details class="fde-audit-item ${isB ? 'is-blocker' : ''}" ${isB ? 'open' : ''}>
        <summary>
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;min-width:0;">
            <span class="pill ${isB ? 'pill-err' : 'pill-warn'} pill-nodot">${isB ? '🚨 阻塞项' : '⚠️ 口径提醒'}</span>
            <span class="pill pill-nodot">${esc(catZh)}</span>
            <strong style="color:var(--ink-primary);word-break:break-word;">${esc(iss.title)}</strong>
          </div>
          <span style="flex-shrink:0;font-size:11.5px;color:var(--lark-blue);font-weight:500;">
            <span class="lbl-closed">▸ 查看详情</span>
            <span class="lbl-open">▾ 收起</span>
          </span>
        </summary>
        <div class="fde-audit-body">
          ${iss.detail ? `<div style="color:var(--ink-secondary);"><strong>差异说明：</strong>${formatFriendlyInline(iss.detail)}</div>` : ''}
          ${iss.suggested_fix ? `<div class="fde-audit-fix"><strong>💡 统一对齐建议：</strong>${formatFriendlyInline(iss.suggested_fix)}</div>` : ''}
        </div>
      </details>`;
    };
    const auditLimit = Math.max(3, blockerCount);
    const issueRows = sortedIssues.length
      ? renderCollapsibleTail(
        sortedIssues.slice(0, auditLimit).map(renderAuditIssue).join(''),
        sortedIssues.length > auditLimit ? sortedIssues.slice(auditLimit).map(renderAuditIssue).join('') : '',
        `展开其余 ${sortedIssues.length - auditLimit} 条口径提醒`,
        `收起其余 ${sortedIssues.length - auditLimit} 条`,
      )
      : '';
    const countPills = aIssues.length
      ? `${blockerCount ? `<span class="pill pill-err pill-nodot">阻塞 ${blockerCount}</span>` : ''}${warnCount ? `<span class="pill pill-warn pill-nodot">提醒 ${warnCount} 项（点击单条查看详情）</span>` : ''}`
      : '';
    const autoReworkNote = audit.auto_reworked
      ? `<div class="card-sub" style="margin-top:6px;color:#137333;font-weight:600;">🤖 已自动打回「${esc((audit.reworked_repos || []).join('、'))}」触发 AI 对齐修复（第 ${esc(audit.auto_rework_count || 1)}/2 次自动对齐）</div>`
      : '';
    const allSubsHaveCode = !['planning', 'contract_review', 'cancelled'].includes(req.status)
      && subs.length > 0
      && !subs.some(s => ['pending', 'waiting_upstream', 'ai_working'].includes(s.status));
    const isTerminalReq = ['released', 'cancelled'].includes(req.status);
    const canRunCrossAudit = allSubsHaveCode && !isTerminalReq && aStatus !== 'running';
    const crossAuditRunTip = aStatus === 'running'
      ? '交叉对账正在执行中'
      : (isTerminalReq
        ? '需求已结束，无需重新对账'
        : (!allSubsHaveCode ? '等待全部仓库完成本轮 AI 出码后才可执行交叉对账' : '对比前后端 Diff 与锁定接口契约'));
    const canFixBtn = !state.isQa && !isTerminalReq && allSubsHaveCode && aStatus === 'mismatch' && !audit.auto_reworked;
    const safetyFactHtml = audit.safety_fact
      ? `<div style="margin-top:6px;padding:6px 10px;border-radius:6px;background:rgba(255,255,255,0.85);border:1px solid #d6e4ff;font-size:12.5px;line-height:1.55;"><strong>🛡️ 安全核心依据：</strong>${formatFriendlyInline(audit.safety_fact)}</div>`
      : '';
    const blastNotes = Array.isArray(audit.blast_radius_notes) ? audit.blast_radius_notes.filter(Boolean) : [];
    const blastRadiusHtml = blastNotes.length
      ? `<div style="margin-top:6px;padding:6px 10px;border-radius:6px;background:#fffdf5;border:1px solid #ffe066;font-size:12.5px;line-height:1.55;"><strong>🎯 初审重点盯防影响面：</strong><ul style="margin:4px 0 0 18px;padding:0;">${blastNotes.map(n => `<li>${formatFriendlyInline(n)}</li>`).join('')}</ul></div>`
      : '';
    crossAuditHtml = `
      <div class="v2-panel" style="border-color:${aStatus === 'mismatch' ? '#ffa39e' : (aStatus === 'passed' ? '#b7eb8f' : '#d6e4ff')};background:${aStatus === 'mismatch' ? '#fff9f9' : (aStatus === 'passed' ? '#f6ffed' : '#f8faff')};">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <strong>🔗 前后端 Diff 自动交叉对账</strong>
            <span class="pill ${sm.pillCls} pill-nodot">${esc(sm.label)}</span>
            ${countPills}
            ${audit.checked_at ? `<span class="card-sub mono">${esc(fmtBjTime(audit.checked_at))}</span>` : ''}
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${canFixBtn ? `<button id="btn-v2-cross-audit-fix" type="button" class="btn btn-primary btn-sm">🤖 按对账建议一键自动对齐</button>` : ''}
            ${!isTerminalReq ? `<button id="btn-v2-cross-audit-run" type="button" class="btn btn-outline btn-sm" ${canRunCrossAudit ? '' : 'disabled'} title="${esc(crossAuditRunTip)}">${aStatus ? '🔍 重新对账' : '🔍 立即执行交叉对账'}</button>` : ''}
          </div>
        </div>
        ${audit.summary ? `<div class="card-sub" style="margin-top:6px;line-height:1.6;">${formatFriendlyInline(audit.summary)}</div>` : ''}
        ${safetyFactHtml}
        ${blastRadiusHtml}
        ${autoReworkNote}
        ${issueRows}
      </div>`;
  }

  // Multi-repo Subtask Tabs (backend already strips unauthorized repos for GitLab members!)
  const hiddenSummary = detail.hidden_subtask_summary || {};
  const otherRepoNote = Number(hiddenSummary.other_count || 0) > 0
    ? `<span class="pill pill-info pill-nodot" style="margin-left:auto;">全需求汇合进度：dev ${esc(hiddenSummary.dev_merged || 0)}/${esc(hiddenSummary.total || 0)}（另有 ${esc(hiddenSummary.other_count)} 个非您负责的协同仓独立审批）</span>`
    : '';
  const subtabsHtml = subs.map(s => {
    const sm = SUBTASK_STATUS_META[s.status] || { label: s.status, cls: 'pill-info' };
    const driftDot = s.human_drift ? ' 🔔' : '';
    return `<button type="button" class="v2-subtab ${activeSub && activeSub.id === s.id ? 'active' : ''}" data-subtask-id="${esc(s.id)}">
      <span>${esc(s.project_label)}</span>
      <span class="mono" style="font-size:11px;opacity:0.75;">顺位${esc(s.deploy_order)}</span>
      ${renderPill(sm, s.status)}${driftDot}
    </button>`;
  }).join('') + otherRepoNote;

  // Active Subtask Body
  let subtaskHtml = '';
  if (activeSub) {
    const perms = activeSub.user_permissions || {};
    const ownerTag = activeSub.execution_owner === 'human'
      ? `<span class="pill pill-warn pill-nodot">🧑‍💻 人工接管 (${esc(activeSub.takeover_by || '研发')})</span>`
      : `<span class="pill pill-info pill-nodot">🤖 AI 已迭代 ${esc(activeSub.iteration_count)} 轮（上限 ${esc(activeSub.max_iterations)} 轮）</span>`;

    const driftHtml = activeSub.human_drift ? `
      <div class="v2-alert-banner">
        <div>
          <strong>🔔 检测到人工新提交（自动漂移保护已触发）</strong><br>
          分支 <code class="mono">${esc(activeSub.branch_name)}</code> 上存在 <strong>${esc(activeSub.human_drift.author_name)}</strong> 推送的新提交
          <code class="mono">${esc(activeSub.human_drift.live_sha.slice(0, 8))}</code>：「${esc(activeSub.human_drift.commit_title)}」
        </div>
        ${!state.isQa ? (() => {
        const shRun = activeSub.sync_human_running && activeSub.sync_human_running.active ? activeSub.sync_human_running : null;
        const shLbl = shRun ? `⏳ 后台同步并跑沙盒单测中（${Number(shRun.elapsed_sec || 0)}s）...` : '🔄 同步提交并重跑沙盒测试';
        return `<button id="btn-v2-sync-drift" type="button" class="btn btn-primary btn-sm" ${shRun ? 'disabled' : ''}>${shLbl}</button>`;
      })() : ''}
      </div>` : '';

    const devConf = activeSub.dev_conflict && activeSub.dev_conflict.has_conflicts ? activeSub.dev_conflict : null;
    const isDevMergeErr = activeSub.last_failure_kind === 'dev_merge';
    const isAtLimit = activeSub.last_failure_kind === 'limit' || Number(activeSub.iteration_count || 0) >= Number(activeSub.max_iterations || 5);
    const failBadgeMap = {
      infra: '<span class="pill pill-warn pill-nodot" style="margin-right:6px;">⚡ 环境/模型超时（未扣迭代额度）</span>',
      limit: '<span class="pill pill-warn pill-nodot" style="margin-right:6px;">🛑 已达迭代轮次上限</span>',
      code: '<span class="pill pill-err pill-nodot" style="margin-right:6px;">🐞 代码/单测未通过</span>',
      dev_merge: '<span class="pill pill-err pill-nodot" style="margin-right:6px;">🔀 dev 融合未通过</span>',
    };
    const failBadge = failBadgeMap[activeSub.last_failure_kind] || '';
    const errHtml = (activeSub.last_error && !(isDevMergeErr && devConf && !state.isQa)) ? `
      <div class="v2-alert-banner ${activeSub.last_failure_kind === 'limit' ? '' : 'err'}" style="flex-direction:column;align-items:stretch;">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
          <div>${failBadge}<strong>最近一次执行未通过</strong></div>
          ${(!state.isQa && !isDevMergeErr) ? `<div style="display:flex;gap:6px;flex-wrap:wrap;">
            ${isAtLimit ? `<button id="btn-v2-extend-iters" type="button" class="btn btn-primary btn-sm">➕ 追加 3 轮额度并继续</button>` : `<button id="btn-v2-retry-ai" type="button" class="btn btn-outline btn-sm">🔁 重试 AI 执行</button>`}
          </div>` : ''}
        </div>
        ${renderFriendlyErrorBox(activeSub.last_error, activeSub.last_failure_kind || 'code', activeSub.branch_name)}
      </div>` : '';

    const waitingUpHtml = activeSub.status === 'waiting_upstream' ? `
      <div class="v2-alert-banner">
        <div><strong>⏳ 后端先行模式（自动编排中）</strong> — 正在等待上游后端仓落地真实接口并通过单测，完成后本仓将自动携带后端真实代码与契约启动对齐开发，无需人工操作。</div>
      </div>` : '';

    const workingHtml = activeSub.status === 'ai_working' ? `
      <div class="v2-alert-banner ok">
        <div><strong>🤖 AI 正在基于最新分支代码生成本轮补丁并执行隔离单元测试...</strong>（后台轻量心跳自动监测状态变更，完成后无抖动刷新）</div>
        ${!state.isQa ? `<button id="btn-v2-pause-ai" type="button" class="btn btn-outline btn-sm" style="white-space:nowrap;">⏸ 暂停 AI（转为人工接管）</button>` : ''}
      </div>` : '';

    const testModHtml = activeSub.modified_existing_tests_alert ? `
      <div class="v2-alert-banner">
        <div><strong>⚠️ 本轮改动了前期自动测试断言</strong> — AI 在本轮修改了分支内已有的 <code>tests/</code> 自动测试文件，请代码负责人重点核对下方测试 Diff，确认是合理更新业务断言而非放宽测试标准。</div>
      </div>` : '';

    const devMergeErrBox = (isDevMergeErr && activeSub.last_error)
      ? renderFriendlyErrorBox(activeSub.last_error, 'dev_merge', activeSub.branch_name)
      : '';
    const hasDrift = Boolean(activeSub.human_drift);
    const devMergeRunning = activeSub.dev_merge_running && activeSub.dev_merge_running.active ? activeSub.dev_merge_running : null;
    const devMergeDisabled = hasDrift || Boolean(devMergeRunning);
    const devMergeBtnLabel = devMergeRunning
      ? `⏳ AI 正在 dev 侧融合并跑单测（${Number(devMergeRunning.elapsed_sec || 0)}s）...`
      : '🤖 AI 在 dev 侧无污染融合（保持源分支干净）';
    const devMergeBtnTip = devMergeRunning
      ? `后台正在执行三方融合与沙盒全量单测（操作人 ${devMergeRunning.actor_name || '研发'}），刷新页面不会中断，完成后自动更新`
      : (hasDrift ? '检测到人工新提交未复测，请先点击「同步提交并重跑沙盒测试」' : '仅在 dev 侧三方融合并跑通全量沙盒单测，源分支保持干净');
    const devConflictHtml = (devConf && !state.isQa) ? `
      <div class="v2-alert-banner ${devMergeRunning ? 'ok' : 'err'}" style="align-items:flex-start;flex-direction:column;gap:8px;">
        <div>
          <strong>${devMergeRunning ? '⏳ AI 正在后台执行 dev 侧无污染三方融合...' : `⚠️ 与共享联调分支 <code>dev</code> 存在代码冲突（MR !${esc(devConf.mr_iid)}）`}</strong>
          <div class="card-sub" style="margin-top:4px;color:${devMergeRunning ? '#137333' : '#7f1d1d'};">
            冲突文件：${(devConf.conflicting_files || []).map(f => `<code class="mono" style="background:${devMergeRunning ? '#dcfce7' : '#fee2e2'};padding:1px 5px;border-radius:4px;margin-right:4px;">${esc(f)}</code>`).join('') || '待确认'}
            ${(devConf.dev_commits || []).length ? `<br>dev 上未上线提交：${devConf.dev_commits.slice(0, 3).map(c => `<code class="mono">${esc(c)}</code>`).join(' · ')}` : ''}
          </div>
          <div class="card-sub" style="margin-top:4px;color:${devMergeRunning ? '#166534' : '#991b1b'};">
            ${devMergeRunning
        ? `✅ <strong>后端已加锁异步执行中</strong>（操作人 ${esc(devMergeRunning.actor_name || '研发')}）— 刷新页面、切换标签不会中断，跑通无网沙盒全量单测后将自动更新看板。`
        : `🛑 <strong>切勿在 GitLab 把 <code>dev</code> 反向合并回当前分支</strong>（否则会把未验收需求污染进 <code>main</code>）。请点击下方按钮让 AI 仅在 <code>dev</code> 侧完成三方融合并跑通沙盒单测，当前功能分支保持 100% 干净。`}
          </div>
          ${devMergeErrBox}
        </div>
        ${(perms.can_owner_review || !state.gitlabOAuth?.connected) ? `
          <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
            <button id="btn-v2-resolve-dev-conflict" type="button" class="btn btn-primary btn-sm" ${devMergeDisabled ? 'disabled' : ''} title="${esc(devMergeBtnTip)}">${esc(devMergeBtnLabel)}</button>
          </div>` : ''}
      </div>` : '';

    // Takeover CLI guide when human takeover is active
    const takeoverGuide = activeSub.execution_owner === 'human' ? `
      <div class="v2-panel" style="background:#f8faff;border-color:#d6e4ff;">
        <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:6px;">
          <strong>🧑‍💻 本地接管修改指南（同一分支 ${esc(activeSub.branch_name)}，AI 已暂停锁定）</strong>
          <button id="btn-v2-copy-cli" type="button" class="btn btn-secondary btn-sm">复制 Git 命令</button>
        </div>
        <pre id="v2-takeover-cli" class="code-box" style="margin:0 0 10px;">${esc(activeSub.takeover_commands)}</pre>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          ${(() => {
        const shRun = activeSub.sync_human_running && activeSub.sync_human_running.active ? activeSub.sync_human_running : null;
        const shLbl = shRun ? `⏳ 后台同步并跑沙盒单测中（${Number(shRun.elapsed_sec || 0)}s）...` : '🔄 同步我的最新提交并重跑沙盒测试';
        return `<button id="btn-v2-sync-human" type="button" class="btn btn-primary btn-sm" ${shRun ? 'disabled' : ''}>${shLbl}</button>`;
      })()}
          <button id="btn-v2-handback-ai" type="button" class="btn btn-outline btn-sm">🤖 交回 AI 基于我的提交继续修</button>
        </div>
      </div>` : '';

    // Role-tailored action bar for this subtask
    let actionBarHtml = '';
    if (!state.isQa) {
      const needGlTip = !state.gitlabOAuth?.connected
        ? `<div class="card-sub" style="margin-bottom:8px;color:#b45309;">提示：执行代码初审合入 dev / 终审合入 main 需要您的真实 GitLab OAuth 身份。<a href="/api/product/gitlab/oauth/login" style="color:var(--lark-blue);font-weight:600;">点击此处关联 GitLab 账号</a></div>`
        : '';
      const canDevActions = ['owner_review', 'manual_takeover', 'failed'].includes(activeSub.status);
      const canMainActions = activeSub.status === 'main_mr_open';
      if (canDevActions && (perms.can_owner_review || !state.gitlabOAuth?.connected)) {
        const approveBlockedByConflict = Boolean(devConf);
        const approveDisabled = approveBlockedByConflict || hasDrift || Boolean(devMergeRunning);
        const approveTip = devMergeRunning
          ? '后台正在执行 dev 侧无污染融合，请等待本轮完成'
          : (hasDrift
            ? '检测到人工新提交未复测，请先点击上方「同步提交并重跑沙盒测试」'
            : (approveBlockedByConflict ? '与 dev 存在代码冲突，请点击上方红框中的「🤖 AI 在 dev 侧无污染融合」' : '初审通过并合入 dev 联调，保留源分支干净'));
        const busyActionTip = devMergeRunning ? '后台正在执行 dev 侧无污染融合，请等待本轮完成' : '';
        actionBarHtml = `
          <div class="v2-panel" style="background:#fafbff;">
            <div style="font-weight:600;margin-bottom:8px;">👨‍💻 代码负责人初审与人机接力操作（合入 dev 联调，保留干净分支）</div>
            ${needGlTip}
            <textarea id="v2-subtask-comment" rows="2" placeholder="填写审核意见（驳回给 AI 重改或交回 AI 时必填修改建议）" style="margin-bottom:10px;"></textarea>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              ${activeSub.status === 'owner_review' ? `<button id="btn-v2-owner-approve" type="button" class="btn ${approveDisabled ? 'btn-outline' : 'btn-primary'} btn-sm" ${approveDisabled ? 'disabled' : ''} title="${esc(approveTip)}">${approveBlockedByConflict ? '⚠️ 存在 dev 冲突（请用上方无污染融合）' : '✓ 初审通过并合入 dev (保留分支)'}</button>` : ''}
              <button id="btn-v2-owner-reject" type="button" class="btn btn-outline btn-sm" ${devMergeRunning ? 'disabled' : ''} title="${esc(busyActionTip)}">${activeSub.status === 'failed' ? '↩ 附带修改意见重跑 AI' : '↩ 驳回给 AI 自动重改'}</button>
              ${activeSub.execution_owner !== 'human' ? `<button id="btn-v2-takeover" type="button" class="btn btn-secondary btn-sm" ${devMergeRunning ? 'disabled' : ''} title="${esc(busyActionTip)}">🧑‍💻 我来接管修改</button>` : ''}
            </div>
          </div>`;
      } else if (canMainActions && (perms.can_maintainer_merge || !state.gitlabOAuth?.connected)) {
        const mainMergeTip = hasDrift
          ? '检测到人工新提交未复测，请先点击上方「同步提交并重跑沙盒测试」'
          : '终审通过并将干净功能分支合入 main（若 main 已前进将自动先模拟合并并跑沙盒复测）';
        const devCompatBiz = Array.isArray(activeSub.owner_approval?.dev_compat_business_files)
          ? activeSub.owner_approval.dev_compat_business_files
          : [];
        const devCompatWarn = devCompatBiz.length
          ? `<div style="margin-bottom:8px;padding:7px 10px;border-radius:7px;background:#fffbeb;border:1px solid #fde68a;color:#92400e;font-size:12px;line-height:1.55;">
              ⚠️ 提示：该仓在 <code>dev</code> 融合阶段曾对业务文件做过跨需求兼容调整（${devCompatBiz.map(f => `<code>${esc(f)}</code>`).join('、')}）。合入 <code>main</code> 时系统会自动针对最新主干执行模拟合并 + 沙盒复测安检。
            </div>`
          : '';
        actionBarHtml = `
          <div class="v2-panel" style="background:#f6ffed;border-color:#b7eb8f;">
            <div style="font-weight:600;margin-bottom:8px;">🏁 Maintainer 终审发布操作（干净分支 ${esc(activeSub.branch_name)} → main）</div>
            ${needGlTip}
            ${devCompatWarn}
            <textarea id="v2-subtask-comment" rows="2" placeholder="填写终审发布备注或驳回原因" style="margin-bottom:8px;"></textarea>
            <label style="display:flex;align-items:center;gap:6px;font-size:12.5px;margin-bottom:10px;">
              <input id="chk-v2-prod-jenkins" type="checkbox" style="width:auto;">
              <span>合入 main 后顺带触发该项目已配置的生产 Jenkins 构建（若已配置）</span>
            </label>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <button id="btn-v2-main-merge" type="button" class="btn btn-primary btn-sm" ${hasDrift ? 'disabled' : ''} title="${esc(mainMergeTip)}">🏁 终审批准并合入 main</button>
              <button id="btn-v2-main-reject" type="button" class="btn btn-outline btn-sm">↩ 终审驳回打回 AI 重改</button>
            </div>
          </div>`;
      } else if (canMainActions) {
        actionBarHtml = `
          <div class="v2-panel" style="background:#f8faff;border-color:#d6e4ff;">
            <div class="card-sub">🏁 当前已进入 <strong>Maintainer 终审合入 main</strong> 阶段，请由本项目的代码审核人（Maintainer 40+）完成终审与合入。</div>
          </div>`;
      }
    }

    // Commits timeline (clean two-line cards; never squished by sibling column)
    const commitsHtml = (activeSub.commits || []).length
      ? activeSub.commits.map(c => `
          <div class="fde-commit-card">
            <div class="fde-commit-meta">
              <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                <span class="pill ${c.is_ai ? 'pill-info' : 'pill-ok'} pill-nodot">${c.is_ai ? '🤖 AI' : '👤 人工'}</span>
                <strong>${esc(c.author_name)}</strong>
              </div>
              <div style="display:flex;align-items:center;gap:8px;flex-shrink:0;">
                ${c.committed_date ? `<span class="mono" style="font-size:11.5px;color:var(--ink-muted);">${esc(fmtBjTime(c.committed_date, true))}</span>` : ''}
                <code class="fde-inline-code">${esc(c.short_id)}</code>
              </div>
            </div>
            <div class="fde-commit-title">${esc(c.title)}</div>
          </div>`).join('')
      : '<div class="card-sub">尚未产生分支提交</div>';

    // Iteration history receipts (structured pills + collapsible raw output)
    const triggerLabelMap = {
      initial: '首次出码',
      qa_bug: 'QA 缺陷修复',
      owner_reject: '初审驳回重改',
      main_reject: '终审驳回重改',
      cross_audit: '跨仓对账对齐',
      human_sync: '人工提交复测',
      handback: '交回 AI 继续修',
      verify_remediate: '集成验证自愈',
    };
    const itersHtml = (activeSub.iterations || []).length
      ? activeSub.iterations.map(it => {
        const parsed = parseSandboxReceipt(it.sandbox_summary || '', it.sandbox_passed);
        const trigLabel = triggerLabelMap[it.trigger_type] || it.trigger_type || '迭代';
        const testPill = parsed.totalTests !== null
          ? `<span class="pill ${it.sandbox_passed ? 'pill-ok' : 'pill-err'} pill-nodot">🧪 ${parsed.passedTests}/${parsed.totalTests} 通过${parsed.durationSec ? ` (${parsed.durationSec}s)` : ''}</span>`
          : '';
        const sandboxPill = parsed.isNetworklessSandbox
          ? '<span class="pill pill-info pill-nodot">🛡️ 无网容器沙盒</span>'
          : '';
        const shortAsset = parsed.fr001Asset ? stripNestedParens(parsed.fr001Asset) : '';
        const assetPill = parsed.fr001Asset
          ? `<span class="pill pill-nodot" title="${esc(parsed.fr001Asset)}">📦 ${esc(shortAsset || parsed.fr001Asset)}</span>`
          : '';
        const failSummaryLine = (!it.sandbox_passed && parsed.failedItems.length)
          ? `<div class="card-sub" style="margin:4px 0 0;color:#b91c1c;">失败项：${parsed.failedItems.map(fi => `<code>${esc(fi.fileLabel)}</code> ${esc(fi.reason)}`).join('；')}</div>`
          : '';
        return `
          <div class="v2-commit-row" style="flex-direction:column;align-items:stretch;gap:5px;padding:9px 11px;">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
              <span><strong>第 ${esc(it.round_no)} 轮</strong> · <span class="pill pill-nodot">${esc(trigLabel)}</span> · ${esc(it.actor_name)}</span>
              <div style="display:flex;align-items:center;gap:8px;">
                ${it.created_at ? `<span class="mono" style="font-size:11.5px;color:var(--ink-muted);">${esc(fmtBjTime(it.created_at))}</span>` : ''}
                <span class="pill ${it.sandbox_passed ? 'pill-ok' : 'pill-err'} pill-nodot">${it.sandbox_passed ? '✅ 沙盒通过' : '❌ 沙盒未通过'}</span>
              </div>
            </div>
            ${(testPill || sandboxPill || assetPill) ? `<div class="fde-iter-pills">${testPill}${sandboxPill}${assetPill}</div>` : ''}
            ${it.feedback_text ? renderFriendlyFeedback(it.feedback_text) : ''}
            ${failSummaryLine}
            ${it.sandbox_summary ? `<details class="fde-raw-details"><summary><span class="lbl-closed">▸ 查看原始沙盒终端输出 (${esc(String(it.head_sha || '').slice(0, 8))})</span><span class="lbl-open">▾ 收起原始沙盒终端输出</span></summary><pre class="code-box" style="margin-top:6px;max-height:180px;overflow:auto;font-size:11.5px;">${esc(it.sandbox_summary)}</pre></details>` : ''}
          </div>`;
      }).join('')
      : '<div class="card-sub">暂无迭代记录</div>';

    const mrLinks = [
      activeSub.dev_mr_iid ? `<a href="${esc(activeSub.dev_mr_url)}" target="_blank" class="btn btn-outline btn-sm">dev 联调 MR !${esc(activeSub.dev_mr_iid)} ↗</a>` : '',
      activeSub.main_mr_iid ? `<a href="${esc(activeSub.main_mr_url)}" target="_blank" class="btn btn-secondary btn-sm">main 发布 MR !${esc(activeSub.main_mr_iid)} ↗</a>` : '',
    ].filter(Boolean).join('');

    subtaskHtml = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px;">
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
          <strong>${esc(activeSub.project_label)}</strong>
          <code class="mono" style="background:#f2f3f5;padding:2px 7px;border-radius:4px;font-size:12px;">${esc(activeSub.branch_name)}</code>
          ${ownerTag}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">${mrLinks}</div>
      </div>
      ${renderFriendlySpecCard(activeSub.subtask_spec)}
      ${waitingUpHtml}
      ${workingHtml}
      ${testModHtml}
      ${devConflictHtml}
      ${driftHtml}
      ${errHtml}
      ${takeoverGuide}
      ${actionBarHtml}
      <div class="panel-grid-2" style="margin-bottom:14px;">
        <div class="v2-panel" style="margin-bottom:0;">
          <strong style="display:block;margin-bottom:8px;font-size:13px;">📌 分支提交溯源（AI 与人工提交区分）</strong>
          ${commitsHtml}
        </div>
        <div class="v2-panel" style="margin-bottom:0;">
          <strong style="display:block;margin-bottom:8px;font-size:13px;">🧪 迭代轮次与隔离沙盒复测回执</strong>
          ${itersHtml}
        </div>
      </div>
      ${state.isQa ? '' : `<div class="v2-panel">
        <strong style="display:block;margin-bottom:10px;font-size:13px;">🔍 相对 main 的完整累计代码 Diff（${esc((activeSub.diffs || []).length)} 个文件）</strong>
        ${(activeSub.diffs || []).length ? renderColoredDiff(activeSub.diffs) : '<div class="card-sub">当前分支暂无相对 main 的代码差异</div>'}
      </div>`}
    `;
  }

  // Whole-platform Testing & Defect Panel (strict stage-ordered button gating)
  const deployInfo = req.test_deploy_info || {};
  const hasTestDeployed = Boolean(deployInfo.deployed_at);
  const activeCandNo = activeCand ? Number(activeCand.candidate_no || 0) : 0;
  const deployedCandNo = Number(deployInfo.candidate_no || 0);
  const needRedeployCand = Boolean(activeCandNo && deployedCandNo && activeCandNo > deployedCandNo);
  const openDefectsCount = defects.filter(d => d.status === 'open').length;
  const unresolvedDefectsCount = defects.filter(d => ['open', 'fixing'].includes(d.status)).length;
  const canDeployTest = ['ready_for_test_deploy', 'testing'].includes(req.status);
  const testReadyForQa = req.status === 'testing' && hasTestDeployed && !needRedeployCand;
  const canQaPass = testReadyForQa && unresolvedDefectsCount === 0;
  const canLogBugs = testReadyForQa;
  const deployTestPrimary = req.status === 'ready_for_test_deploy' || (req.status === 'testing' && (!hasTestDeployed || needRedeployCand));
  const deployTestTip = canDeployTest
    ? (needRedeployCand ? `代码已更新为候选版本 C${activeCandNo}，请重新部署测试环境` : '触发全部相关仓库的测试环境部署 (dev)')
    : (['qa_passed', 'release_pending', 'released', 'cancelled'].includes(req.status) ? '当前需求已退出测试阶段' : '须等待全部仓库初审合入 dev 后才可部署测试环境');
  const qaPassTip = canQaPass
    ? '测试环境验证通过且无遗留 Bug，生成全部仓库的 main 发布 MR'
    : (!['ready_for_test_deploy', 'testing'].includes(req.status)
      ? '当前阶段不可执行 QA 签收'
      : (!hasTestDeployed || req.status === 'ready_for_test_deploy'
        ? '请先点击「🚀 部署测试环境 (dev)」完成部署验证'
        : (needRedeployCand
          ? `代码已更新为候选版本 C${activeCandNo}，请先重新部署测试环境后再签收`
          : `尚有 ${unresolvedDefectsCount} 个未修复/未关闭的测试 Bug，请全部关闭后再申请合入 main`)));
  const deployJobs = Array.isArray(deployInfo.jobs) ? deployInfo.jobs : [];
  const previewUrls = [];
  for (const j of deployJobs) {
    const u = String(j.preview_url || '').trim();
    if (u && !previewUrls.includes(u)) previewUrls.push(u);
  }
  for (const s of subs) {
    const u = String(s.test_preview_url || '').trim();
    if (u && !previewUrls.includes(u)) previewUrls.push(u);
  }
  const previewBtnsHtml = previewUrls.map((u, idx) =>
    `<a href="${esc(u)}" target="_blank" rel="noopener" class="btn btn-outline btn-sm" title="${esc(u)}">🌐 打开测试环境${previewUrls.length > 1 ? ` ${idx + 1}` : ''} ↗</a>`
  ).join('');
  const fmtBuildDur = ms => {
    const n = Number(ms || 0);
    if (!n || n <= 0) return '';
    const sec = n / 1000;
    if (sec < 60) return `${sec.toFixed(sec < 10 ? 1 : 0)}s`;
    const m = Math.floor(sec / 60);
    return `${m}分${Math.round(sec - m * 60)}秒`;
  };
  const renderJenkinsJobCard = (j, isProd = false) => {
    const borderCol = isProd ? '#d3f9d8' : 'var(--border-card)';
    const linkCol = isProd ? '#087f5b' : 'var(--lark-blue)';
    let badge = isProd ? '<span class="pill pill-nodot">⚪ 未配置正式 Job</span>' : '<span class="pill pill-nodot">⚪ 未配置 Job</span>';
    let detailTxt = esc(j.message || (isProd ? '未配置正式环境 Jenkins Job' : '未配置测试环境 Jenkins Job'));
    if (j.triggered) {
      const bStatus = String(j.build_status || '').toUpperCase();
      const bNum = j.build_number ? (j.is_last_build_fallback ? `最新构建 #${j.build_number}` : `#${j.build_number}`) : '';
      const dur = fmtBuildDur(j.duration_ms);
      const bUrl = j.build_url || j.job_url || j.queue_url || '';
      const consoleUrl = j.build_url ? (String(j.build_url).replace(/\/+$/, '') + '/console') : bUrl;
      if (bStatus === 'SUCCESS') {
        badge = `<span class="pill pill-ok pill-nodot">✅ 构建成功 ${esc(bNum)}</span>`;
        detailTxt = `${bUrl ? `<a href="${esc(bUrl)}" target="_blank" rel="noopener" class="mono" style="color:${linkCol};">${esc(j.job || '查看构建')} ${esc(bNum)} ↗</a>` : `<code class="mono">${esc(j.job || '')}</code>`}${dur ? ` · 耗时 ${esc(dur)}` : ''}`;
      } else if (bStatus === 'FAILURE' || bStatus === 'ABORTED' || bStatus === 'UNSTABLE') {
        const failLabel = bStatus === 'FAILURE' ? `❌ 构建失败 ${bNum}` : (bStatus === 'ABORTED' ? `🛑 构建中止 ${bNum}` : `⚠️ 构建不稳定 ${bNum}`);
        badge = `<span class="pill pill-err pill-nodot">${esc(failLabel)}</span>`;
        detailTxt = `${consoleUrl ? `<a href="${esc(consoleUrl)}" target="_blank" rel="noopener" class="mono" style="color:#c92a2a;font-weight:600;">查看 Jenkins 控制台日志 ${esc(bNum)} ↗</a>` : `<code class="mono">${esc(j.job || '')}</code>`}${dur ? ` · 耗时 ${esc(dur)}` : ''}`;
      } else if (bStatus === 'BUILDING') {
        badge = `<span class="pill pill-info pill-nodot">🔨 构建中 ${esc(bNum)}...</span>`;
        detailTxt = `${consoleUrl ? `<a href="${esc(consoleUrl)}" target="_blank" rel="noopener" class="mono" style="color:${linkCol};">${esc(j.job || '实时日志')} ${esc(bNum)} ↗</a>` : `<code class="mono">${esc(j.job || '')}</code>`} · 自动刷新中`;
      } else if (bStatus === 'QUEUED') {
        badge = '<span class="pill pill-warn pill-nodot">⏳ Jenkins 排队中...</span>';
        detailTxt = `${bUrl ? `<a href="${esc(bUrl)}" target="_blank" rel="noopener" class="mono" style="color:${linkCol};">${esc(j.job || '查看队列')} ↗</a>` : `<code class="mono">${esc(j.job || '')}</code>`}${j.queue_why ? ` · ${esc(j.queue_why)}` : ''}`;
      } else {
        badge = isProd ? '<span class="pill pill-info pill-nodot">⏳ 已触发正式构建</span>' : '<span class="pill pill-info pill-nodot">⏳ 已触发 · 查询状态中</span>';
        detailTxt = bUrl
          ? `<a href="${esc(bUrl)}" target="_blank" rel="noopener" class="mono" style="color:${linkCol};">${esc(j.job || '查看任务')} ↗</a> (HTTP ${esc(j.http_status || 201)})${j.probe_error ? ` · <span style="color:#d97706;">${esc(j.probe_error)}</span>` : ''}`
          : `<code class="mono">${esc(j.job || '')}</code> (HTTP ${esc(j.http_status || 201)})`;
      }
    } else if (j.mode === 'jenkins_error') {
      badge = '<span class="pill pill-err pill-nodot">❌ 触发失败</span>';
      const jLink = j.job_url ? `<a href="${esc(j.job_url)}" target="_blank" rel="noopener" class="mono" style="color:var(--lark-blue);">${esc(j.job || '')}</a> · ` : (j.job ? `<code class="mono">${esc(j.job)}</code> · ` : '');
      detailTxt = `${jLink}<span style="color:#c92a2a;">${esc(j.message || 'Jenkins 触发异常')}</span>`;
    }
    return `<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12.5px;padding:6px 10px;border:1px solid ${borderCol};border-radius:6px;background:#fff;">
      <strong>${esc(j.project_label || `项目#${j.project_id}`)}</strong>
      ${badge}
      <span class="card-sub" style="margin:0;">${detailTxt}</span>
    </div>`;
  };
  const triggeredTestJobs = deployJobs.filter(j => j && j.triggered);
  const allTestBuildsSuccess = triggeredTestJobs.length > 0 && triggeredTestJobs.every(j => String(j.build_status || '').toUpperCase() === 'SUCCESS');
  const anyTestBuildFailed = triggeredTestJobs.some(j => ['FAILURE', 'ABORTED'].includes(String(j.build_status || '').toUpperCase()));
  const anyTestBuildRunning = triggeredTestJobs.some(j => !JENKINS_TERMINAL_STATUSES.has(String(j.build_status || '').toUpperCase()));
  const testBuildVerdictHtml = needRedeployCand
    ? `<div style="margin-top:6px;padding:6px 10px;border-radius:6px;background:#fff9eb;border:1px solid #ffe066;color:#92400e;font-size:12.5px;">⚠️ <strong>以上为历史候选版本 C${esc(deployedCandNo)} 的构建记录</strong>；代码已更新为 <strong>C${esc(activeCandNo)}</strong>，请先重新部署测试环境后再验收最新代码。</div>`
    : (allTestBuildsSuccess
      ? `<div style="margin-top:6px;padding:6px 10px;border-radius:6px;background:#ebfbee;border:1px solid #b2f2bb;color:#2b8a3e;font-size:12.5px;">✅ <strong>本轮测试环境构建已全部成功</strong>，现在点击「打开测试环境」即可验收最新代码。</div>`
      : (anyTestBuildFailed
        ? `<div style="margin-top:6px;padding:6px 10px;border-radius:6px;background:#fff5f5;border:1px solid #ffc9c9;color:#c92a2a;font-size:12.5px;">🚨 <strong>部分测试环境 Jenkins 构建失败</strong>，请点击上方日志链接排查编译/部署异常后再验收。</div>`
        : (anyTestBuildRunning && deployJobsNeedPolling(deployInfo)
          ? `<div style="margin-top:6px;padding:6px 10px;border-radius:6px;background:#e7f5ff;border:1px solid #a5d8ff;color:#1864ab;font-size:12.5px;">🔨 <strong>Jenkins 正在构建部署测试环境</strong>，系统每 5 秒自动回查结果，请等待绿色「构建成功」后再开始测试。</div>`
          : '')));
  const deployJobsHtml = deployJobs.length
    ? `<div style="display:flex;flex-direction:column;gap:5px;margin-top:6px;">${deployJobs.map(j => renderJenkinsJobCard(j, false)).join('')}</div>${testBuildVerdictHtml}`
    : '';
  const deploySummary = deployInfo.deployed_at
    ? `<div style="margin-bottom:10px;padding:8px 10px;border:1px solid var(--border-card);border-radius:8px;background:#f7f8fa;">
         <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
           <div class="card-sub" style="margin:0;">最近测试环境部署：<strong>${esc(deployInfo.deployed_by)}</strong> (${esc(deployInfo.deployed_role)}) · <span class="mono">${esc(fmtBjTime(deployInfo.deployed_at))}</span>${deployInfo.candidate_no ? ` · 候选版本 <strong class="mono">C${esc(deployInfo.candidate_no)}</strong>` : ''}</div>
           ${triggeredTestJobs.length ? `<button id="btn-v2-refresh-deploy-status" type="button" class="btn btn-ghost btn-sm" style="padding:2px 8px;font-size:11.5px;">🔄 刷新构建状态</button>` : ''}
         </div>
         ${deployJobsHtml}
       </div>`
    : '';
  const qaSignoffSummary = (req.qa_signoff || {}).signed_at
    ? `<div class="v2-alert-banner ok"><div>✅ <strong>整平台测试已签收通过</strong>：${esc(req.qa_signoff.actor_name)} (<span class="mono">${esc(fmtBjTime(req.qa_signoff.signed_at))}</span>) · ${esc(req.qa_signoff.comment || '无遗留 Bug')}</div></div>`
    : '';

  const batchDispatchBanner = (openDefectsCount > 0 && req.status === 'testing') ? `
    <div class="v2-alert-banner">
      <div><strong>📦 已有 ${esc(openDefectsCount)} 个待修复 Bug 已暂存</strong> — 您可以继续登记更多 Bug，测完本轮后一键打包交由 AI 一次性修复（只占 1 轮迭代）。</div>
      <button id="btn-v2-dispatch-defects" type="button" class="btn btn-primary btn-sm">🤖 打包全部 ${esc(openDefectsCount)} 个 Bug 一次性修复</button>
    </div>` : '';

  const sevLabelMap = { blocker: '阻塞', high: '高优', normal: '一般', low: '低优' };
  const defectsHtml = defects.length
    ? defects.map(d => {
      const targetIds = Array.isArray(d.target_subtask_ids) ? d.target_subtask_ids.map(String) : [];
      const targetSubs = targetIds.length
        ? subs.filter(s => targetIds.includes(String(s.id)))
        : [];
      const targetLabels = targetSubs.map(s => s.project_label);
      let stCls = 'pill-info';
      let stTxt = d.status;
      let stepIdx = 0; // 0: 待派发, 1: AI修复, 2: 初审合dev, 3: 部署测试, 4: QA复测, 5: 已关闭
      let stepErr = false;
      let jumpSub = null;

      if (d.status === 'closed') {
        stCls = 'pill-ok';
        stTxt = '🟢 已验收关闭';
        stepIdx = 5;
      } else if (d.status === 'resolved') {
        stCls = 'pill-ok';
        stTxt = '✅ 已发测试环境 · 待 QA 复测';
        stepIdx = 4;
      } else if (d.status === 'open') {
        stCls = 'pill-warn';
        stTxt = '📦 待打包派发给 AI';
        stepIdx = 0;
      } else if (d.status === 'fixing') {
        const triaging = String(d.triage_reason || '').includes('正在后台');
        const anyWorking = targetSubs.some(s => ['ai_working', 'waiting_upstream'].includes(s.status));
        const anyMerging = targetSubs.some(s => Boolean(s.dev_merge_running?.active));
        const anyFailed = targetSubs.some(s => s.status === 'failed');
        const reviewSub = targetSubs.find(s => ['owner_review', 'manual_takeover'].includes(s.status));
        const allDevMerged = targetSubs.length > 0 && targetSubs.every(s => ['merged_to_dev', 'main_mr_open', 'merged_to_main'].includes(s.status));

        if (triaging) {
          stCls = 'pill-info';
          stTxt = '⏳ AI 判责分派中';
          stepIdx = 1;
        } else if (anyWorking) {
          stCls = 'pill-info';
          stTxt = '🤖 AI 正在修复代码';
          stepIdx = 1;
        } else if (anyMerging) {
          stCls = 'pill-info';
          stTxt = '🔀 正在 dev 侧无污染融合';
          stepIdx = 2;
        } else if (anyFailed) {
          stCls = 'pill-err';
          stTxt = '❌ AI 修复异常 · 需介入重试';
          stepIdx = 1;
          stepErr = true;
          jumpSub = targetSubs.find(s => s.status === 'failed') || targetSubs[0] || null;
        } else if (reviewSub) {
          stCls = 'pill-warn';
          stTxt = '👀 AI 已改完 · 待初审合 dev';
          stepIdx = 2;
          jumpSub = reviewSub;
        } else if (allDevMerged) {
          stCls = 'pill-info';
          stTxt = '🚀 已合入 dev · 待部署测试环境';
          stepIdx = 3;
        } else {
          stCls = 'pill-warn';
          stTxt = '🔄 修复处理中';
          stepIdx = 1;
        }
      }

      const miniSteps = [
        { idx: 1, label: '1. AI 修复出码' },
        { idx: 2, label: '2. 初审合 dev' },
        { idx: 3, label: '3. 部署测试环境' },
        { idx: 4, label: '4. QA 复测关闭' },
      ];
      const stepsStripHtml = d.status !== 'open' ? `
          <div class="fde-bug-steps">
            ${miniSteps.map((ms, i) => {
        const cls = stepIdx > ms.idx ? 'done' : (stepIdx === ms.idx ? (stepErr ? 'err' : 'active') : '');
        const icon = stepIdx > ms.idx ? '✓' : (stepIdx === ms.idx ? (stepErr ? '✕' : '●') : '○');
        return `${i > 0 ? '<span class="fde-bug-arrow">→</span>' : ''}<span class="fde-bug-step ${cls}">${icon} ${ms.label}</span>`;
      }).join('')}
            ${targetLabels.length ? `<span style="margin-left:auto;color:var(--ink-muted);">归属：<strong>${esc(targetLabels.join('、'))}</strong></span>` : ''}
          </div>` : '';

      const sevZh = sevLabelMap[d.severity] || d.severity || '一般';
      const closeTip = d.status === 'fixing' ? '修复尚未重新部署到测试环境；仅在确认无需再修或已验证通过时关闭' : '确认该缺陷已解决并关闭';
      return `<div class="v2-defect-item">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
              <span class="pill ${stCls} pill-nodot">${esc(stTxt)}</span>
              <strong>${esc(d.title)}</strong>
              <span class="pill pill-nodot">${esc(sevZh)}</span>
              <span class="card-sub" style="margin:0;">by ${esc(d.reporter_name)}${d.created_at ? ` · <span class="mono">${esc(fmtBjTime(d.created_at))}</span>` : ''}</span>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;">
              ${jumpSub && !state.isQa ? `<button type="button" class="btn btn-primary btn-sm btn-v2-jump-subtask" data-subtask-id="${esc(jumpSub.id)}">${stepErr ? '去处理异常' : '去初审合 dev'} ↗</button>` : ''}
              ${d.status !== 'closed' ? `<button type="button" class="btn btn-outline btn-sm btn-v2-close-defect" data-defect-id="${esc(d.id)}" title="${esc(closeTip)}">确认关闭</button>` : ''}
              <button type="button" class="btn btn-ghost btn-sm btn-v2-del-defect" data-defect-id="${esc(d.id)}" style="color:var(--ink-muted);">删除</button>
            </div>
          </div>
          ${stepsStripHtml}
          ${d.description && d.description.trim() !== d.title.trim() ? `<div class="card-sub" style="margin-top:6px;line-height:1.6;">${formatFriendlyInline(d.description)}</div>` : ''}
          ${d.triage_reason ? `<div class="card-sub" style="margin-top:5px;color:var(--lark-blue);line-height:1.6;"><strong>AI 判责归因：</strong>${formatFriendlyInline(d.triage_reason)}</div>` : ''}
        </div>`;
    }).join('')
    : '<div class="card-sub">当前暂无测试 Bug 记录。</div>';

  const bugGateHint = (!canLogBugs && ['in_dev', 'ready_for_test_deploy', 'testing'].includes(req.status))
    ? `<div class="card-sub" style="margin-bottom:10px;padding:7px 10px;border-radius:6px;background:#f8fafc;border:1px dashed #cbd5e1;">💡 ${req.status === 'in_dev'
      ? '当前处于开发/初审阶段：如发现代码问题请使用上方「驳回给 AI 自动重改」；全部仓库合入 <code>dev</code> 并部署测试环境后，此处将自动开放测试 Bug 登记与 QA 签收。'
      : (needRedeployCand
        ? `代码已更新为候选版本 <strong>C${esc(activeCandNo)}</strong>，请先点击右上角「🚀 重新部署测试环境 (dev)」后再继续验证与登记 Bug。`
        : '全部仓库已合入 <code>dev</code>，请先点击右上角「🚀 部署测试环境 (dev)」，部署完成后自动开放 Bug 登记、独立验证与 QA 签收。')
    }</div>`
    : '';

  const testPanelHtml = `
    <div id="v2-test-panel" class="v2-panel" style="background:#fcfcfd;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px;">
        <div>
          <strong>🧪 整平台测试环境部署与 QA 缺陷验收闭环</strong>
          <span class="pill pill-info pill-nodot" style="margin-left:6px;">${detail.zentao_enabled ? '禅道同步已启用' : '内置缺陷流（已预留禅道接口）'}</span>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          ${previewBtnsHtml}
          <button id="btn-v2-deploy-test" type="button" class="btn ${deployTestPrimary ? 'btn-primary' : 'btn-secondary'} btn-sm" ${canDeployTest ? '' : 'disabled'} title="${esc(deployTestTip)}">🚀 ${hasTestDeployed ? '重新部署测试环境 (dev)' : '部署测试环境 (dev)'}</button>
          <button id="btn-v2-qa-pass" type="button" class="btn ${canQaPass ? 'btn-primary' : 'btn-outline'} btn-sm" ${canQaPass ? '' : 'disabled'} title="${esc(qaPassTip)}">✅ 整平台测试通过，申请合入 main</button>
        </div>
      </div>
      ${deploySummary}
      ${qaSignoffSummary}
      ${bugGateHint}
      ${canLogBugs ? `
        <details style="margin-bottom:10px;" ${openDefectsCount > 0 ? 'open' : ''}>
          <summary class="btn btn-outline btn-sm" style="display:inline-flex;cursor:pointer;">🐞 登记测试 Bug（支持连续添加多条，再一键打包交由 AI 统一修复）</summary>
          <form id="form-v2-defect" class="stack-form" style="margin-top:10px;padding:12px;border:1px solid var(--border-card);border-radius:8px;background:#fff;">
            <div class="form-row-2">
              <label class="field-label">Bug 简述标题
                <input type="text" name="title" required placeholder="例如：搜索中文关键词时返回 500 错误">
              </label>
              <label class="field-label">严重程度
                <select name="severity">
                  <option value="high">高 (high)</option>
                  <option value="normal" selected>一般 (normal)</option>
                  <option value="blocker">阻塞 (blocker)</option>
                  <option value="low">低 (low)</option>
                </select>
              </label>
            </div>
            <label class="field-label">现象、复现步骤与期望结果（无需猜测前后端归属，AI 自动判责路由；支持 Ctrl+V 粘贴截图）
              <textarea id="v2-defect-desc" name="description" rows="3" required placeholder="描述在测试环境看到的现象、接口报错或页面行为...（可直接 Ctrl+V 粘贴报错/页面截图）"></textarea>
            </label>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:-4px;">
              <button type="button" id="btn-v2-defect-attach" class="btn btn-outline btn-sm">📎 上传 Bug 截图</button>
              <input type="file" id="v2-defect-attach-input" accept="image/png,image/jpeg,image/webp,image/gif" multiple hidden>
              <span class="hint">支持 PNG/JPG/WEBP，单张 ≤5MB</span>
            </div>
            <div id="v2-defect-attach-strip" style="display:flex;gap:8px;flex-wrap:wrap;"></div>
            <div style="display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;">
              <button id="btn-v2-bug-stage" type="submit" data-trigger-ai="false" class="btn btn-primary btn-sm">＋ 保存到待修复清单（可继续登记多条）</button>
              <button id="btn-v2-bug-now" type="button" data-trigger-ai="true" class="btn btn-outline btn-sm">保存并立即驱动 AI 修复</button>
            </div>
          </form>
        </details>` : ''}
      ${batchDispatchBanner}
      ${defectsHtml}
    </div>
  `;

  // Production environment deployment panel (shown once at least one subtask is merged to main)
  const mergedMainSubs = subs.filter(s => s.status === 'merged_to_main');
  const prodDeployInfo = req.prod_deploy_info || (req.test_deploy_info || {}).prod_deploy || {};
  const prodJobs = Array.isArray(prodDeployInfo.jobs) ? prodDeployInfo.jobs : [];
  const prodPreviewUrls = [];
  for (const j of prodJobs) {
    const u = String(j.preview_url || '').trim();
    if (u && !prodPreviewUrls.includes(u)) prodPreviewUrls.push(u);
  }
  for (const s of mergedMainSubs) {
    const u = String(s.prod_preview_url || '').trim();
    if (u && !prodPreviewUrls.includes(u)) prodPreviewUrls.push(u);
  }
  const prodPreviewBtnsHtml = prodPreviewUrls.map((u, idx) =>
    `<a href="${esc(u)}" target="_blank" rel="noopener" class="btn btn-outline btn-sm" title="${esc(u)}">🚀 打开正式环境${prodPreviewUrls.length > 1 ? ` ${idx + 1}` : ''} ↗</a>`
  ).join('');
  const triggeredProdJobs = prodJobs.filter(j => j && j.triggered);
  const prodJobsHtml = prodJobs.length
    ? `<div style="display:flex;flex-direction:column;gap:5px;margin-top:6px;">${prodJobs.map(j => renderJenkinsJobCard(j, true)).join('')}</div>`
    : '';
  const totalSubCount = Number((detail.hidden_subtask_summary || {}).total || subs.length || 0);
  const allMergedMain = totalSubCount > 0 && (req.status === 'released' || mergedMainSubs.length >= totalSubCount);
  const hasProdJob = mergedMainSubs.some(s => Boolean(String(s.prod_jenkins_job || '').trim()));
  const canDeployProd = allMergedMain && hasProdJob && !state.isQa && (state.isAdmin || mergedMainSubs.some(s => s.user_permissions?.can_maintainer_merge));
  const prodDeployTip = !allMergedMain
    ? `尚有协同仓未终审合入 main（当前 ${mergedMainSubs.length}/${totalSubCount}），须全部仓库合入 main 后才可发布正式环境`
    : (hasProdJob ? '触发全部仓库的正式环境 Jenkins Job 部署 main 主干代码' : '请先在项目管理中配置生产环境 Jenkins Job');
  const prodDeployBtnLabel = !allMergedMain
    ? `⏳ 等待全部仓库合入 main (${mergedMainSubs.length}/${totalSubCount})`
    : (prodDeployInfo.deployed_at ? '🚀 重新发布正式环境 (main)' : '🚀 一键发布到正式环境 (main)');
  const prodPanelHtml = mergedMainSubs.length > 0 ? `
    <div id="v2-prod-panel" class="v2-panel" style="background:#f3faf5;border-color:#b2f2bb;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px;">
        <div>
          <strong>🚀 正式环境发布与交付回执（<code>main</code> 主干）</strong>
          <span class="pill ${allMergedMain ? 'pill-ok' : 'pill-warn'} pill-nodot" style="margin-left:6px;">已合入 main ${mergedMainSubs.length}/${totalSubCount}</span>
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          ${prodPreviewBtnsHtml}
          ${!state.isQa ? `<button id="btn-v2-deploy-prod" type="button" class="btn ${canDeployProd ? 'btn-primary' : 'btn-outline'} btn-sm" ${canDeployProd ? '' : 'disabled'} title="${esc(prodDeployTip)}">${esc(prodDeployBtnLabel)}</button>` : ''}
        </div>
      </div>
      ${prodDeployInfo.deployed_at
      ? `<div style="padding:8px 10px;border:1px solid #b2f2bb;border-radius:8px;background:#fff;">
             <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
               <div class="card-sub" style="margin:0;">最近正式环境发布：<strong>${esc(prodDeployInfo.deployed_by)}</strong> (${esc(prodDeployInfo.deployed_role || 'maintainer')}) · <span class="mono">${esc(fmtBjTime(prodDeployInfo.deployed_at))}</span></div>
               ${triggeredProdJobs.length ? `<button id="btn-v2-refresh-prod-status" type="button" class="btn btn-ghost btn-sm" style="padding:2px 8px;font-size:11.5px;">🔄 刷新构建状态</button>` : ''}
             </div>
             ${prodJobsHtml}
           </div>`
      : `<div class="card-sub" style="margin:0;">${!allMergedMain ? `已有 ${mergedMainSubs.length}/${totalSubCount} 个仓库合入 <code>main</code>，待全部协同仓完成终审合入后自动解锁正式环境发布。` : `全部仓库已合入 <code>main</code>，尚未触发正式环境发布。${hasProdJob ? '可点击右上角按钮立即触发 Jenkins 部署至正式环境。' : '请先在「项目管理 → 编辑配置」中绑定生产环境 Jenkins Job。'}`}</div>`}
    </div>
  ` : '';

  // FR-003 (Phase B): Independent Verification Runner & AC Coverage Panel
  const verifyRuns = Array.isArray(detail.verification_runs) ? detail.verification_runs : [];
  const latestVRun = verifyRuns[0] || null;
  const vStatusBadge = st => {
    if (st === 'passed') return '<span class="pill pill-ok pill-nodot">✅ 集成验证通过</span>';
    if (st === 'failed') return '<span class="pill pill-err pill-nodot">❌ 验证发现异常</span>';
    if (st === 'running') return '<span class="pill pill-info pill-nodot">⏳ 排队/执行中</span>';
    if (st === 'warning') return '<span class="pill pill-warn pill-nodot">⚠️ 未配置探针</span>';
    return '<span class="pill pill-nodot">未运行</span>';
  };
  let verifyBodyHtml = '<div class="card-sub" style="margin:0;">尚未运行 Phase B 独立集成验证。部署测试环境后点击右上角按钮，系统将按 <code>.fde/verify.yaml</code>（或锁定接口契约自动推导）执行服务就绪探针、真实接口联调与 AC 覆盖率核验。</div>';
  if (latestVRun) {
    const probesHtml = (latestVRun.probes || []).map(p => `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:5px 8px;border:1px solid ${p.passed ? '#d3f9d8' : '#ffc9c9'};border-radius:6px;background:#fff;font-size:12px;">
        <div><strong>${esc(p.name)}</strong> <code class="mono" style="color:var(--ink-muted);">${esc(p.url)}</code></div>
        <div style="display:flex;align-items:center;gap:6px;">
          <span class="mono">HTTP ${esc(p.http_status || 0)} · ${esc(p.latency_ms || 0)}ms</span>
          <span class="pill ${p.passed ? 'pill-ok' : 'pill-err'} pill-nodot">${p.passed ? '通过' : esc(p.error || '失败')}</span>
        </div>
      </div>`).join('');
    const apisHtml = (latestVRun.api_checks || []).map(a => `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;padding:5px 8px;border:1px solid ${a.passed ? '#d3f9d8' : '#ffc9c9'};border-radius:6px;background:#fff;font-size:12px;">
        <div>${a.ac_id ? `<span class="pill pill-info pill-nodot mono">${esc(a.ac_id)}</span> ` : ''}<strong>${esc(a.name)}</strong> <code class="mono" style="color:var(--ink-muted);">${esc(a.method)} ${esc(a.url)}</code></div>
        <div style="display:flex;align-items:center;gap:6px;">
          <span class="mono">HTTP ${esc(a.http_status || 0)} · ${esc(a.latency_ms || 0)}ms</span>
          <span class="pill ${a.passed ? 'pill-ok' : 'pill-err'} pill-nodot">${a.passed ? '通过' : esc(a.error || '失败')}</span>
        </div>
      </div>`).join('');
    const browserUiHtml = (latestVRun.browser_ui_checks || []).map(b => {
      const bBorder = b.skipped ? '#e2e8f0' : (b.passed ? '#b2f2bb' : '#ffa8a8');
      const bPill = b.skipped ? 'pill-muted' : (b.passed ? 'pill-ok' : 'pill-err');
      const bLabel = b.skipped ? '已跳过' : (b.passed ? '渲染与零报错通过' : esc(b.error || '异常'));
      const shotHtml = b.screenshot_url
        ? `<div style="margin-top:8px;"><a href="${esc(b.screenshot_url)}" target="_blank" rel="noopener" title="点击放大查看完整运行态截图"><img src="${esc(b.screenshot_url)}" alt="浏览器巡检截图" style="max-width:100%;max-height:220px;border-radius:6px;border:1px solid #cbd5e1;display:block;object-fit:contain;background:#f8fafc;"></a></div>`
        : '';
      const errLines = [...(b.page_errors || []), ...(b.console_errors || []), ...(b.failed_requests || [])].slice(0, 4);
      const errBox = errLines.length
        ? `<div style="margin-top:6px;padding:6px 8px;border-radius:6px;background:#fff5f5;border:1px solid #ffc9c9;font-family:monospace;font-size:11.5px;color:#c92a2a;white-space:pre-wrap;overflow-wrap:anywhere;">${errLines.map(e => esc(e)).join('\n')}</div>`
        : '';
      return `
        <div style="padding:8px 10px;border:1px solid ${bBorder};border-radius:8px;background:#fff;font-size:12px;">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
            <div>🖥️ <strong>${esc(b.name)}</strong> ${b.page_title ? `<span class="pill pill-info pill-nodot">${esc(b.page_title)}</span>` : ''} <code class="mono" style="color:var(--ink-muted);">${esc(b.url)}</code></div>
            <div style="display:flex;align-items:center;gap:6px;">
              ${b.latency_ms ? `<span class="mono">${esc(b.latency_ms)}ms</span>` : ''}
              <span class="pill ${bPill} pill-nodot">${bLabel}</span>
            </div>
          </div>
          ${errBox}${shotHtml}
        </div>`;
    }).join('');
    const acRowsHtml = (latestVRun.ac_matrix || []).map(ac => {
      const acPill = ac.status === 'passed' ? 'pill-ok' : (ac.status === 'failed' || ac.status === 'blocked' ? 'pill-err' : 'pill-warn');
      const acLbl = ac.status === 'passed' ? '自动通过' : (ac.status === 'failed' ? '自动失败' : (ac.status === 'blocked' ? '探针阻塞' : '待 QA 复核'));
      return `<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:4px 8px;border-bottom:1px solid #f1f5f9;font-size:12px;">
        <div><strong class="mono">${esc(ac.ac_id)}</strong>：${esc(ac.text)}</div>
        <span class="pill ${acPill} pill-nodot" title="${esc(ac.evidence || '')}">${acLbl}</span>
      </div>`;
    }).join('');
    const manifest = latestVRun.delivery_manifest || {};
    const rollbackHtml = (manifest.rollback_sequence || []).map(rb => `<li>第 ${esc(rb.step)} 步 · <strong>${esc(rb.project_label)}</strong>：${esc(rb.action)}</li>`).join('');
    verifyBodyHtml = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px;">
        <div class="card-sub" style="margin:0;">${esc(latestVRun.summary || '')} · 操作人：<strong>${esc(latestVRun.actor_name || '')}</strong> · <span class="mono">${esc(fmtBjTime(latestVRun.ended_at || latestVRun.started_at))}</span></div>
        <div class="card-sub" style="margin:0;">配置来源：${esc((latestVRun.config_sources || []).join(' / '))}</div>
      </div>
      ${probesHtml || apisHtml || browserUiHtml ? `<div style="display:flex;flex-direction:column;gap:6px;margin-bottom:8px;">${probesHtml}${apisHtml}${browserUiHtml}</div>` : ''}
      ${acRowsHtml ? `<details style="margin-top:6px;"><summary class="card-sub" style="cursor:pointer;font-weight:600;">📋 验收条件（AC）绑定核验矩阵（${(latestVRun.ac_matrix || []).length} 项）</summary><div style="margin-top:6px;background:#fff;border:1px solid #e2e8f0;border-radius:6px;">${acRowsHtml}</div></details>` : ''}
      ${rollbackHtml ? `<details style="margin-top:6px;"><summary class="card-sub" style="cursor:pointer;font-weight:600;">📦 候选版本交付与回退编排清单${manifest.candidate_no ? ` (C${esc(manifest.candidate_no)})` : ''}</summary><ol style="margin:6px 0 0 18px;font-size:12px;color:var(--ink-secondary);">${rollbackHtml}</ol></details>` : ''}
    `;
  }
  const showVerifyPanel = ['ready_for_test_deploy', 'testing', 'qa_passed', 'release_pending', 'released'].includes(req.status) || verifyRuns.length > 0;
  const verifyArchived = ['qa_passed', 'release_pending', 'released', 'cancelled'].includes(req.status);
  const canRunVerify = testReadyForQa && (!latestVRun || latestVRun.status !== 'running');
  const canRemediateVerify = !state.isQa && testReadyForQa && latestVRun && latestVRun.status === 'failed';
  const runVerifyTip = (latestVRun && latestVRun.status === 'running')
    ? '独立集成验证正在排队/执行中'
    : (!testReadyForQa
      ? (needRedeployCand ? `代码已更新为候选版本 C${activeCandNo}，请先重新部署测试环境后再运行验证` : '请先点击上方「🚀 部署测试环境 (dev)」后再运行独立集成验证')
      : '执行 Phase B 服务就绪探针、接口联调与 AC 覆盖率核验');
  const verifyPanelHtml = showVerifyPanel ? `
    <div class="v2-panel" style="background:#f5f9ff;border-color:#c5dcff;margin-top:12px;">
      <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:8px;">
        <div>
          <strong>🧪 Phase B 独立集成与接口验证 Runner（FR-003）</strong>
          ${latestVRun ? `<span style="margin-left:6px;">${vStatusBadge(latestVRun.status)}</span>` : ''}
        </div>
        ${!verifyArchived ? `<div style="display:flex;gap:8px;flex-wrap:wrap;">
          ${canRemediateVerify ? `<button id="btn-v2-verify-remediate" type="button" class="btn btn-outline btn-sm" style="color:#c92a2a;border-color:#ffa8a8;">🤖 带运行态证据打回 AI 自愈</button>` : ''}
          <button id="btn-v2-run-verify" type="button" class="btn ${canRunVerify ? 'btn-primary' : 'btn-outline'} btn-sm" ${canRunVerify ? '' : 'disabled'} title="${esc(runVerifyTip)}">▶ 运行独立集成验证</button>
        </div>` : '<span class="card-sub" style="margin:0;">已归档历史验证回执</span>'}
      </div>
      ${verifyBodyHtml}
    </div>
  ` : '';

  // Pipeline step timing breakdown panel
  const fmtDurationMs = ms => {
    const n = Math.max(0, Number(ms) || 0);
    if (n < 1000) return `${Math.round(n)}ms`;
    const sec = n / 1000;
    if (sec < 60) return `${sec.toFixed(sec < 10 ? 2 : 1)}s`;
    const m = Math.floor(sec / 60);
    const rem = sec - m * 60;
    return `${m}分 ${rem.toFixed(1)}秒`;
  };
  const stepTimings = Array.isArray(detail.step_timings) ? detail.step_timings : [];
  const tSum = detail.timing_summary || {};
  const maxStepMs = Math.max(1, ...stepTimings.map(s => Number(s.duration_ms) || 0));
  const stepColorOf = key => {
    if (['feishu_classify', 'plan_contract', 'subtask_llm_gen', 'cross_repo_audit', 'dev_clean_merge'].includes(key)) return '#3370ff';
    if (key === 'subtask_sandbox_test') return '#0ca678';
    if (['subtask_git_fetch', 'subtask_git_commit'].includes(key)) return '#7950f2';
    if (['deploy_test', 'deploy_prod', 'verify_candidate'].includes(key)) return '#f59f00';
    return '#64748b';
  };
  const stepTimingsHtml = stepTimings.length
    ? `
      <details class="v2-panel" style="background:#f8fafc;border-color:#e2e8f0;margin-top:12px;">
        <summary style="cursor:pointer;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;font-weight:600;list-style:none;">
          <span>⏱ 全链路步骤耗时拆解（共 ${stepTimings.length} 步 · 累计 ${esc(fmtDurationMs(tSum.total_recorded_ms || 0))}）</span>
          <span style="display:flex;gap:6px;flex-wrap:wrap;font-weight:400;">
            <span class="pill pill-info pill-nodot">AI 思考/编码 ${esc(fmtDurationMs(tSum.ai_ms || 0))}</span>
            <span class="pill pill-ok pill-nodot">沙盒单测 ${esc(fmtDurationMs(tSum.sandbox_ms || 0))}</span>
            <span class="pill pill-nodot">GitLab ${esc(fmtDurationMs(tSum.git_ms || 0))}</span>
            ${(tSum.deploy_ms || 0) > 0 ? `<span class="pill pill-warn pill-nodot">Jenkins 部署 ${esc(fmtDurationMs(tSum.deploy_ms))}</span>` : ''}
          </span>
        </summary>
        <div style="margin-top:10px;display:flex;flex-direction:column;gap:6px;">
          ${stepTimings.map((st, idx) => {
      const pct = Math.max(3, Math.round(((Number(st.duration_ms) || 0) / maxStepMs) * 100));
      const color = st.status === 'failed' ? '#fa5252' : stepColorOf(st.step_key);
      return `
              <div style="padding:7px 10px;border:1px solid #e5e7eb;border-radius:6px;background:#fff;font-size:12.5px;">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
                  <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                    <span class="mono" style="color:var(--ink-muted);">#${idx + 1}</span>
                    <strong>${esc(st.label)}</strong>
                    ${st.repo_label ? `<span class="pill pill-nodot">${esc(st.repo_label)}</span>` : ''}
                    ${st.round_no ? `<span class="pill pill-nodot">R${esc(st.round_no)}</span>` : ''}
                    ${st.status === 'failed' ? '<span class="pill pill-err pill-nodot">失败</span>' : ''}
                  </div>
                  <div style="display:flex;align-items:center;gap:10px;">
                    ${st.started_at ? `<span class="mono" style="font-size:11.5px;color:var(--ink-muted);">${esc(fmtBjTime(st.started_at, true))}</span>` : ''}
                    <strong class="mono" style="color:${color};min-width:64px;text-align:right;">${esc(fmtDurationMs(st.duration_ms))}</strong>
                  </div>
                </div>
                <div style="height:5px;background:#f1f5f9;border-radius:99px;overflow:hidden;margin:6px 0 4px;">
                  <div style="width:${pct}%;height:100%;background:${color};border-radius:99px;"></div>
                </div>
                ${st.detail ? `<div class="card-sub" style="margin:0;font-size:11.5px;">${esc(st.detail)}</div>` : ''}
              </div>`;
    }).join('')}
        </div>
      </details>
    `
    : `
      <div class="v2-panel" style="background:#f8fafc;border-color:#e2e8f0;margin-top:12px;padding:8px 12px;">
        <div class="card-sub" style="margin:0;">⏱ 全链路步骤耗时追踪：暂无细粒度记录（本需求创建于耗时埋点上线前；新发起需求、AI 重试、对账或部署时将自动记录各步骤精确耗时）。</div>
      </div>
    `;

  // Top contextual "Current Next Action" shortcut strip (reduces scrolling for both Dev & QA)
  let nextActionHtml = '';
  const conflictSubs = subs.filter(s => s.status === 'owner_review' && s.dev_conflict && s.dev_conflict.has_conflicts);
  const reviewSubs = subs.filter(s => s.status === 'owner_review');
  const mainOpenSubs = subs.filter(s => s.status === 'main_mr_open');
  const workingSubs = subs.filter(s => ['ai_working', 'waiting_upstream'].includes(s.status));
  const failedSubs = subs.filter(s => s.status === 'failed');
  let naTone = 'info', naTitle = '', naDesc = '', naBtns = '';
  if (req.status === 'contract_review') {
    naTone = 'warn';
    naTitle = '当前待办：确认前后端接口契约';
    naDesc = state.isQa ? '等待研发负责人或管理员确认接口契约后自动开工。' : '核对接口契约后一键启动 AI 后端先行开发。';
    if (!state.isQa) naBtns = `<button type="button" class="btn btn-primary btn-sm" data-v2-scroll-to="#v2-contract-anchor">去确认契约 ↓</button>`;
  } else if (req.status === 'in_dev') {
    if (failedSubs.length) {
      naTone = 'err';
      naTitle = `当前待办：${failedSubs.map(s => s.project_label).join('、')} 执行异常需介入`;
      naDesc = state.isQa ? '研发正在处理异常，完成后将合入 dev 并开放测试。' : '可点击右侧跳转至异常子仓查看报错或重试 AI / 人工接管。';
      naBtns = `<button type="button" class="btn btn-primary btn-sm" data-v2-jump-sub="${esc(failedSubs[0].id)}">定位异常子仓 ↓</button>`;
    } else if (conflictSubs.length) {
      naTone = 'warn';
      naTitle = `当前待办：${conflictSubs.map(s => s.project_label).join('、')} 与 dev 存在代码冲突`;
      naDesc = state.isQa ? '等待研发在 dev 侧无污染融合后进入测试。' : '请直接执行「AI 在 dev 侧无污染融合」，源分支保持 100% 干净。';
      naBtns = `<button type="button" class="btn btn-primary btn-sm" data-v2-jump-sub="${esc(conflictSubs[0].id)}">去处理冲突 ↓</button>`;
    } else if (reviewSubs.length) {
      naTone = 'warn';
      naTitle = `当前待办：${reviewSubs.map(s => s.project_label).join('、')} 待负责人初审合入 dev`;
      naDesc = state.isQa ? '研发初审合入 dev 后即可部署测试环境。' : '核对累计 Diff 与沙盒单测回执，通过后合入 dev 联调。';
      naBtns = `<button type="button" class="btn btn-primary btn-sm" data-v2-jump-sub="${esc(reviewSubs[0].id)}">去初审代码 ↓</button>`;
    } else if (workingSubs.length) {
      naTone = 'info';
      naTitle = `AI 正在自动编码与沙盒单测（${workingSubs.map(s => s.project_label).join('、')}）`;
      naDesc = '页面每 5 秒自动静默刷新，无需手动刷新浏览器。';
    }
  } else if (req.status === 'ready_for_test_deploy' || (req.status === 'testing' && (!hasTestDeployed || needRedeployCand))) {
    naTone = 'warn';
    naTitle = needRedeployCand ? `当前待办：代码已更新为 C${activeCandNo}，需重新部署测试环境` : '当前待办：全部仓库已合入 dev，立即部署测试环境';
    naDesc = '点击右侧按钮即可触发测试环境 Jenkins 部署并开放 QA 验收。';
    naBtns = `<button type="button" id="btn-v2-top-deploy-test" class="btn btn-primary btn-sm">🚀 ${hasTestDeployed ? '重新部署测试环境' : '部署测试环境 (dev)'}</button>`;
  } else if (req.status === 'testing') {
    naTone = openDefectsCount > 0 ? 'warn' : (anyTestBuildFailed ? 'err' : 'ok');
    if (anyTestBuildFailed) {
      naTitle = '注意：测试环境 Jenkins 构建失败';
      naDesc = '请先查看下方 Jenkins 构建日志并排查后再继续测试。';
      naBtns = `<button type="button" class="btn btn-outline btn-sm" data-v2-scroll-to="#v2-test-panel">查看构建日志 ↓</button>`;
    } else if (anyTestBuildRunning && deployJobsNeedPolling(deployInfo)) {
      naTitle = '测试环境正在 Jenkins 构建部署中...';
      naDesc = '构建完成后自动提示就绪，建议等绿色「构建成功」后再点开测试环境。';
      naBtns = `<button type="button" class="btn btn-outline btn-sm" data-v2-scroll-to="#v2-test-panel">查看构建进度 ↓</button>`;
    } else if (openDefectsCount > 0) {
      naTitle = `当前待办：已暂存 ${openDefectsCount} 个待修复 Bug`;
      naDesc = '测完本轮后可直接一键打包交由 AI 一次性修复（只占 1 轮迭代）。';
      naBtns = `<button type="button" class="btn btn-primary btn-sm" data-v2-scroll-to="#v2-test-panel">去打包修复 / 继续报 Bug ↓</button>`;
    } else if (unresolvedDefectsCount > 0) {
      naTitle = `当前进度：${unresolvedDefectsCount} 个 Bug 正在修复/待复测`;
      naDesc = '修复合入并重新部署后，在测试区验证关闭即可签收。';
      naBtns = `<button type="button" class="btn btn-outline btn-sm" data-v2-scroll-to="#v2-test-panel">查看缺陷进度 ↓</button>`;
    } else {
      naTitle = '当前待办：整平台测试环境验收中';
      naDesc = '打开测试环境验证功能，发现问题登记 Bug，全部通过即可一键签收申请合 main。';
      naBtns = `${previewUrls[0] ? `<a href="${esc(previewUrls[0])}" target="_blank" rel="noopener" class="btn btn-outline btn-sm">🌐 打开测试环境 ↗</a>` : ''}<button type="button" class="btn btn-primary btn-sm" data-v2-scroll-to="#v2-test-panel">去报 Bug / 测试签收 ↓</button>`;
    }
  } else if (req.status === 'release_pending' || mainOpenSubs.length > 0) {
    naTone = 'warn';
    naTitle = `当前待办：${mainOpenSubs.map(s => s.project_label).join('、') || '协同仓'} 待 Maintainer 终审合入 main`;
    naDesc = state.isQa ? '您已完成测试签收，等待研发 Maintainer 终审合入 main 主干。' : '系统将在合入前自动跑一遍模拟合并与无网沙盒复测门禁。';
    if (!state.isQa && mainOpenSubs[0]) naBtns = `<button type="button" class="btn btn-primary btn-sm" data-v2-jump-sub="${esc(mainOpenSubs[0].id)}">去终审合 main ↓</button>`;
  } else if (req.status === 'released') {
    naTone = 'ok';
    naTitle = prodDeployInfo.deployed_at ? '已完成主干合入并触发正式环境发布' : '全部仓库已干净合入 main，可发布正式环境';
    naDesc = prodDeployInfo.deployed_at ? '可在下方查看正式环境构建状态与访问链接。' : (hasProdJob && !state.isQa ? '点击下方按钮即可一键发布至正式环境。' : '主干合入已完成交付。');
    if (mergedMainSubs.length > 0) naBtns = `<button type="button" class="btn btn-outline btn-sm" data-v2-scroll-to="#v2-prod-panel">查看正式发布区 ↓</button>`;
  }
  if (naTitle) {
    const toneBg = naTone === 'ok' ? '#f3faf5' : (naTone === 'err' ? '#fff5f5' : (naTone === 'warn' ? '#fff9eb' : '#f0f6ff'));
    const toneBd = naTone === 'ok' ? '#b2f2bb' : (naTone === 'err' ? '#ffc9c9' : (naTone === 'warn' ? '#ffe066' : '#bfdbfe'));
    nextActionHtml = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:10px 14px;margin-bottom:12px;border-radius:8px;background:${toneBg};border:1px solid ${toneBd};">
        <div style="min-width:220px;flex:1;">
          <div style="font-size:13.5px;font-weight:700;color:var(--ink-primary);">⚡ ${esc(naTitle)}</div>
          <div class="card-sub" style="margin:2px 0 0;">${esc(naDesc)}</div>
        </div>
        ${naBtns ? `<div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">${naBtns}</div>` : ''}
      </div>`;
  }

  panel.innerHTML = `
    <div class="card-header" style="margin-bottom:12px;">
      <div>
        <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:4px;">
          <span class="mono" style="font-size:13px;font-weight:700;color:var(--lark-blue);">${esc(req.code)}</span>
          ${renderPill(meta, req.status)}
          <span class="card-sub">提单人：${esc(req.reporter_name || 'admin')}</span>
        </div>
        <h3 style="margin:0;">${esc(req.title)}</h3>
        ${renderFriendlyReqDescription(req.description)}
      </div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
        <button id="btn-v2-copy-link" type="button" class="btn btn-outline btn-sm" title="复制本需求单直达链接发给同事">🔗 复制链接</button>
        ${(!state.isQa && req.status !== 'released' && req.status !== 'cancelled') ? `<button id="btn-v2-cancel-req" type="button" class="btn btn-outline btn-sm" style="color:#c92a2a;border-color:#ffa8a8;">🛑 取消需求</button>` : ''}
        <button id="btn-v2-refresh-one" type="button" class="btn btn-outline btn-sm">刷新详情</button>
      </div>
    </div>
    ${stepperHtml}
    ${nextActionHtml}
    ${state.isQa ? `${testPanelHtml}${verifyPanelHtml}${criteriaAssumpHtml}${candidateHtml}<div id="v2-contract-anchor">${contractHtml}</div>${crossAuditHtml}<div id="v2-subtask-panel"><div class="v2-subtabs">${subtabsHtml}</div>${subtaskHtml}</div>${prodPanelHtml}` : `${criteriaAssumpHtml}${candidateHtml}<div id="v2-contract-anchor">${contractHtml}</div>${crossAuditHtml}<div id="v2-subtask-panel"><div class="v2-subtabs">${subtabsHtml}</div>${subtaskHtml}</div>${testPanelHtml}${verifyPanelHtml}${prodPanelHtml}`}
    ${stepTimingsHtml}
  `;

  panel.dataset.renderedReqId = req.id;
  panel.dataset.renderedSubId = activeSub ? activeSub.id : '';

  // Bind seamless expand/collapse toggles (button stays at bottom and flips label cleanly)
  panel.querySelectorAll('.fde-more-toggle').forEach(btn => {
    btn.onclick = () => {
      const box = btn.closest('.fde-collapsible');
      if (!box) return;
      const extra = box.querySelector('.fde-collapsible-extra');
      const head = box.querySelector('.fde-collapsible-head');
      const isOpen = btn.dataset.open === '1';
      const nextOpen = !isOpen;
      btn.dataset.open = nextOpen ? '1' : '0';
      if (extra) extra.hidden = !nextOpen;
      if (head && head.dataset.hideWhenOpen === '1') head.hidden = nextOpen;
      btn.textContent = nextOpen
        ? `▴ ${btn.dataset.labelOpen || '收起'}`
        : `▾ ${btn.dataset.labelClosed || '展开更多'}`;
    };
  });
  if (prevReqId === req.id && prevSubId === (activeSub ? activeSub.id : '')) {
    if (prevCommentDraft && $('v2-subtask-comment')) {
      $('v2-subtask-comment').value = prevCommentDraft;
    }
    window.scrollTo({ top: prevScrollY, behavior: 'instant' });
  }

  async function withBtnLoading(btn, loadingText, fn) {
    if (!btn || btn.disabled) return;
    const orig = btn.textContent;
    btn.disabled = true;
    btn.textContent = loadingText;
    try {
      await fn();
    } finally {
      if (btn.isConnected) {
        btn.disabled = false;
        btn.textContent = orig;
      }
    }
  }

  // Bind dynamic handlers
  if ($('btn-v2-run-verify')) {
    $('btn-v2-run-verify').onclick = () => withBtnLoading($('btn-v2-run-verify'), '⏳ 正在执行集成验证探针...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/verify`, { sync: true });
        showToast(res.message, res.run?.status === 'failed');
        renderRequirementDetail(res.detail);
        loadRequirements(true);
      } catch (err) { showToast(err.message, true); }
    });
  }
  if ($('btn-v2-verify-remediate')) {
    $('btn-v2-verify-remediate').onclick = async () => {
      const ok = await fdeConfirm({
        title: '回传验证失败证据并启动 AI 修复',
        icon: '🩺',
        tone: 'info',
        message: '确认将本次 Phase B 集成验证捕获的运行态失败证据自动回传给 AI 进行修复吗？',
        note: 'AI 将基于失败日志与断言上下文自动定位问题并在隔离沙盒复测。',
        noteTone: 'safe',
        confirmText: '回传并修复',
      });
      if (!ok) return;
      withBtnLoading($('btn-v2-verify-remediate'), '⏳ 正在回传证据并启动 AI...', async () => {
        try {
          const res = await apiPost(`/api/product/requirements/${req.id}/verify/remediate`, {});
          showToast(res.message);
          renderRequirementDetail(res.detail);
          syncPollingFromDetail(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    };
  }
  if ($('btn-v2-copy-link')) {
    $('btn-v2-copy-link').onclick = async () => {
      const shareUrl = `${window.location.origin}${window.location.pathname}?req=${encodeURIComponent(req.code)}#tab-requirements`;
      let copied = false;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(shareUrl);
          copied = true;
        }
      } catch (_) { }
      if (!copied) {
        try {
          const ta = document.createElement('textarea');
          ta.value = shareUrl;
          ta.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0;';
          document.body.appendChild(ta);
          ta.select();
          copied = document.execCommand('copy');
          document.body.removeChild(ta);
        } catch (_) { }
      }
      if (copied) {
        showToast(`已复制需求直达链接（${req.code}）`);
      } else {
        await fdePrompt({
          title: `复制需求直达链接（${req.code}）`,
          icon: '🔗',
          tone: 'info',
          message: '当前浏览器禁止自动写入剪贴板，请直接全选复制下方链接：',
          defaultValue: shareUrl,
          confirmText: '完成',
        });
      }
    };
  }
  if ($('btn-v2-refresh-deploy-status')) {
    $('btn-v2-refresh-deploy-status').onclick = () => withBtnLoading($('btn-v2-refresh-deploy-status'), '查询中...', () => pollDeployBuildStatus(req.id, true));
  }
  if ($('btn-v2-refresh-prod-status')) {
    $('btn-v2-refresh-prod-status').onclick = () => withBtnLoading($('btn-v2-refresh-prod-status'), '查询中...', () => pollDeployBuildStatus(req.id, true));
  }
  if ($('btn-v2-top-deploy-test')) {
    $('btn-v2-top-deploy-test').onclick = () => {
      const targetBtn = $('btn-v2-deploy-test');
      if (targetBtn && !targetBtn.disabled) {
        targetBtn.click();
      } else {
        $('v2-test-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
    };
  }
  panel.querySelectorAll('[data-v2-scroll-to]').forEach(btn => {
    btn.onclick = () => {
      const target = panel.querySelector(btn.dataset.v2ScrollTo);
      if (target) target.scrollIntoView({ behavior: 'smooth', block: 'start' });
    };
  });
  panel.querySelectorAll('[data-v2-jump-sub]').forEach(btn => {
    btn.onclick = () => {
      const sid = btn.dataset.v2JumpSub;
      if (sid) {
        state.selectedSubtaskId = sid;
        renderRequirementDetail(detail);
        setTimeout(() => $('v2-subtask-panel')?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 40);
      }
    };
  });
  if ($('btn-v2-refresh-one')) {
    $('btn-v2-refresh-one').onclick = () => withBtnLoading($('btn-v2-refresh-one'), '刷新中...', () => selectRequirement(req.id, true));
  }
  if ($('btn-v2-cancel-req')) {
    $('btn-v2-cancel-req').onclick = async () => {
      const reason = await fdePrompt({
        title: `取消并作废需求 ${req.code}`,
        icon: '🛑',
        tone: 'danger',
        message: `确认取消并作废需求 \`${req.code}\` 吗？`,
        note: '进行中的 AI 规划与编码将立即中止，未合入的 GitLab MR 也会自动关闭。',
        noteTone: 'danger',
        defaultValue: '需求调整或暂缓',
        placeholder: '可选填写取消原因',
        confirmText: '确认取消需求',
      });
      if (reason === null) return;
      withBtnLoading($('btn-v2-cancel-req'), '⏳ 正在取消...', async () => {
        try {
          const res = await apiPost(`/api/product/requirements/${req.id}/cancel`, { reason: String(reason || '').trim() });
          showToast(res.message);
          renderRequirementDetail(res.detail);
          syncPollingFromDetail(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    };
  }
  if ($('btn-v2-pause-ai') && activeSub) {
    $('btn-v2-pause-ai').onclick = async () => {
      const ok = await fdeConfirm({
        title: '暂停 AI 并切换为人工接管',
        subtitle: activeSub.project_label || '',
        icon: '⏸️',
        tone: 'warn',
        message: `确认中途暂停「**${activeSub.project_label}**」当前正在运行的 AI 编码并切换为人工接管吗？`,
        note: '进行中的本轮 AI 补丁将被中止，不会推送到 GitLab。',
        noteTone: 'warn',
        confirmText: '暂停并接管',
      });
      if (!ok) return;
      withBtnLoading($('btn-v2-pause-ai'), '⏳ 正在暂停 AI...', async () => {
        try {
          const res = await apiPost(`/api/product/requirements/${req.id}/subtasks/${activeSub.id}/takeover`, { comment: '中途暂停 AI 并接管' });
          showToast(res.message);
          renderRequirementDetail(res.detail);
          syncPollingFromDetail(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    };
  }
  panel.querySelectorAll('.v2-subtab').forEach(btn => {
    btn.onclick = () => {
      state.selectedSubtaskId = btn.dataset.subtaskId;
      renderRequirementDetail(detail);
    };
  });

  if (state.replanTimer) {
    window.clearInterval(state.replanTimer);
    state.replanTimer = null;
  }
  const rpInfo = req.replan_running && req.replan_running.active ? req.replan_running : null;
  if (rpInfo) {
    let rpSec = Number(rpInfo.elapsed_sec || 0);
    state.replanTimer = window.setInterval(() => {
      rpSec += 1;
      const b1 = $('btn-v2-replan-only');
      const b2 = $('btn-v2-replan-start');
      if ((!b1 || !b1.disabled) && (!b2 || !b2.disabled)) {
        if (state.replanTimer) { window.clearInterval(state.replanTimer); state.replanTimer = null; }
        return;
      }
      const txt = `⏳ AI 正在后台生成强契约（${rpSec}s）...`;
      if (b1 && b1.disabled) b1.textContent = txt;
      if (b2 && b2.disabled) b2.textContent = txt;
    }, 1000);
  }
  if ($('btn-v2-replan-only') && !rpInfo) {
    $('btn-v2-replan-only').onclick = () => withBtnLoading($('btn-v2-replan-only'), '⏳ 正在启动后台规划...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/replan`, { auto_start: false });
        showToast(res.message);
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
        loadRequirements(true);
      } catch (err) { showToast(err.message, true); }
    });
  }
  if ($('btn-v2-replan-start') && !rpInfo) {
    $('btn-v2-replan-start').onclick = () => withBtnLoading($('btn-v2-replan-start'), '⏳ 正在启动后台规划...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/replan`, { auto_start: true });
        showToast(res.message);
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
        loadRequirements(true);
      } catch (err) { showToast(err.message, true); }
    });
  }
  if ($('btn-v2-approve-contract')) {
    $('btn-v2-approve-contract').onclick = () => withBtnLoading($('btn-v2-approve-contract'), '⏳ 正在锁定契约并启动 AI...', async () => {
      try {
        const parsed = JSON.parse($('v2-contract-editor').value || '{}');
        const res = await apiPost(`/api/product/requirements/${req.id}/approve-contract`, { api_contract: parsed });
        showToast(res.message || '接口契约已确认，AI 开始编码');
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
        loadRequirements(true);
      } catch (err) {
        showToast('契约 JSON 格式错误或启动失败: ' + err.message, true);
      }
    });
  }

  if (activeSub) {
    const subPrefix = `/api/product/requirements/${req.id}/subtasks/${activeSub.id}`;
    const getComment = () => ($('v2-subtask-comment') ? $('v2-subtask-comment').value.trim() : '');

    if ($('btn-v2-copy-cli')) {
      $('btn-v2-copy-cli').onclick = () => copyText(activeSub.takeover_commands, 'Git 接管命令已复制');
    }
    if ($('btn-v2-takeover')) {
      $('btn-v2-takeover').onclick = () => withBtnLoading($('btn-v2-takeover'), '⏳ 切换接管中...', async () => {
        try {
          const res = await apiPost(`${subPrefix}/takeover`, {});
          showToast(res.message);
          renderRequirementDetail(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    }
    if (state.syncHumanTimer) {
      window.clearInterval(state.syncHumanTimer);
      state.syncHumanTimer = null;
    }
    const shInfo = activeSub.sync_human_running && activeSub.sync_human_running.active ? activeSub.sync_human_running : null;
    if (shInfo) {
      let shSec = Number(shInfo.elapsed_sec || 0);
      state.syncHumanTimer = window.setInterval(() => {
        shSec += 1;
        const b1 = $('btn-v2-sync-human');
        const b2 = $('btn-v2-sync-drift');
        if ((!b1 || !b1.disabled) && (!b2 || !b2.disabled)) {
          if (state.syncHumanTimer) { window.clearInterval(state.syncHumanTimer); state.syncHumanTimer = null; }
          return;
        }
        const txt = `⏳ 后台同步并跑沙盒单测中（${shSec}s）...`;
        if (b1 && b1.disabled) b1.textContent = txt;
        if (b2 && b2.disabled) b2.textContent = txt;
      }, 1000);
    }
    const doSyncHuman = btn => withBtnLoading(btn, '⏳ 正在启动后台同步...', async () => {
      try {
        const res = await apiPost(`${subPrefix}/sync-human`, { comment: getComment() });
        showToast(res.message);
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
        loadRequirements(true);
      } catch (err) { showToast(err.message, true); }
    });
    if ($('btn-v2-sync-human') && !shInfo) $('btn-v2-sync-human').onclick = () => doSyncHuman($('btn-v2-sync-human'));
    if ($('btn-v2-sync-drift') && !shInfo) $('btn-v2-sync-drift').onclick = () => doSyncHuman($('btn-v2-sync-drift'));

    if ($('btn-v2-handback-ai')) {
      $('btn-v2-handback-ai').onclick = async () => {
        let tip = getComment();
        if (!tip) {
          const input = await fdePrompt({
            title: '交回 AI 继续开发',
            subtitle: activeSub.project_label || '',
            icon: '🤖',
            tone: 'info',
            message: '可补充希望 AI 基于您当前人工提交继续修改的说明（留空则直接交回）：',
            placeholder: '例如：已调整表单结构，请补充对应单测与校验逻辑',
            multiline: true,
            hint: '按 Ctrl+Enter 可快速提交，点击取消将放弃交回。',
            confirmText: '确认交回 AI',
          });
          if (input === null) return;
          tip = String(input || '').trim();
        }
        withBtnLoading($('btn-v2-handback-ai'), '⏳ 正在交回 AI...', async () => {
          try {
            const res = await apiPost(`${subPrefix}/handback-ai`, { comment: tip });
            showToast(res.message);
            renderRequirementDetail(res.detail);
            syncPollingFromDetail(res.detail);
            loadRequirements(true);
          } catch (err) { showToast(err.message, true); }
        });
      };
    }
    if ($('btn-v2-retry-ai')) {
      $('btn-v2-retry-ai').onclick = () => withBtnLoading($('btn-v2-retry-ai'), '⏳ 正在重启 AI...', async () => {
        try {
          const res = await apiPost(`${subPrefix}/retry-ai`, { comment: getComment() });
          showToast(res.message);
          renderRequirementDetail(res.detail);
          syncPollingFromDetail(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    }
    if ($('btn-v2-extend-iters')) {
      $('btn-v2-extend-iters').onclick = () => withBtnLoading($('btn-v2-extend-iters'), '⏳ 正在追加额度并启动 AI...', async () => {
        try {
          const res = await apiPost(`${subPrefix}/extend-iterations`, { extra_rounds: 3, auto_retry: true, comment: getComment() });
          showToast(res.message);
          renderRequirementDetail(res.detail);
          syncPollingFromDetail(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    }
    if ($('btn-v2-owner-approve')) {
      $('btn-v2-owner-approve').onclick = () => withBtnLoading($('btn-v2-owner-approve'), '⏳ 正在审核并合入 dev...', async () => {
        try {
          const res = await apiPost(`${subPrefix}/owner-approve-dev`, { comment: getComment() });
          showToast(res.message);
          renderRequirementDetail(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    }
    if (state.devMergeTimer) {
      window.clearInterval(state.devMergeTimer);
      state.devMergeTimer = null;
    }
    if ($('btn-v2-resolve-dev-conflict')) {
      const dmInfo = activeSub.dev_merge_running && activeSub.dev_merge_running.active ? activeSub.dev_merge_running : null;
      if (dmInfo) {
        let sec = Number(dmInfo.elapsed_sec || 0);
        const btn = $('btn-v2-resolve-dev-conflict');
        state.devMergeTimer = window.setInterval(() => {
          sec += 1;
          const liveBtn = $('btn-v2-resolve-dev-conflict');
          if (!liveBtn || !liveBtn.disabled) {
            if (state.devMergeTimer) { window.clearInterval(state.devMergeTimer); state.devMergeTimer = null; }
            return;
          }
          liveBtn.textContent = `⏳ AI 正在 dev 侧融合并跑单测（${sec}s）...`;
        }, 1000);
        if (btn) btn.textContent = `⏳ AI 正在 dev 侧融合并跑单测（${sec}s）...`;
      } else {
        $('btn-v2-resolve-dev-conflict').onclick = async () => {
          const ok = await fdeConfirm({
            title: 'AI 在 dev 侧执行无污染三方融合',
            subtitle: activeSub.project_label || '',
            icon: '🧬',
            tone: 'info',
            message: '确认让 AI 仅在共享联调分支 `dev` 侧执行三方融合，并自动运行隔离沙盒全量单测吗？',
            note: `🛡️ 源功能分支 \`${activeSub.branch_name}\` 将保持 100% 干净不动，单测全部通过后才会写入 \`dev\`。`,
            noteTone: 'safe',
            confirmText: '开始无污染融合',
          });
          if (!ok) return;
          const btn = $('btn-v2-resolve-dev-conflict');
          withBtnLoading(btn, '⏳ 正在启动后台融合...', async () => {
            try {
              const res = await apiPost(`${subPrefix}/resolve-dev-conflict`, { comment: getComment() });
              showToast(res.message);
              renderRequirementDetail(res.detail);
              syncPollingFromDetail(res.detail);
              loadRequirements(true);
            } catch (err) {
              showToast(err.message, true);
              selectRequirement(req.id, true);
            }
          });
        };
      }
    }
    if ($('btn-v2-owner-reject')) {
      $('btn-v2-owner-reject').onclick = () => {
        const c = getComment();
        if (!c) { showToast('请在输入框填写具体的驳回修改意见，AI 将自动按意见重改', true); return; }
        withBtnLoading($('btn-v2-owner-reject'), '⏳ 正在驳回给 AI...', async () => {
          try {
            const res = await apiPost(`${subPrefix}/owner-reject`, { comment: c });
            showToast(res.message);
            if ($('v2-subtask-comment')) $('v2-subtask-comment').value = '';
            renderRequirementDetail(res.detail);
            syncPollingFromDetail(res.detail);
            loadRequirements(true);
          } catch (err) { showToast(err.message, true); }
        });
      };
    }
    if ($('btn-v2-main-merge')) {
      $('btn-v2-main-merge').onclick = async () => {
        const ok = await fdeConfirm({
          title: '终审合并干净分支至 main',
          subtitle: activeSub.project_label || '',
          icon: '🚀',
          tone: 'success',
          message: `确认以 Maintainer 身份将干净功能分支 \`${activeSub.branch_name}\` 终审合并至 \`main\` 主干吗？`,
          note: Boolean($('chk-v2-prod-jenkins')?.checked)
            ? '已勾选自动触发正式环境构建，合入 `main` 后将触发对应发布任务。'
            : '合并完成后可在上方「正式环境发布」按钮统一发布生产。',
          noteTone: 'safe',
          confirmText: '确认合入 main',
        });
        if (!ok) return;
        withBtnLoading($('btn-v2-main-merge'), '⏳ 正在终审合入 main...', async () => {
          try {
            const res = await apiPost(`${subPrefix}/maintainer-merge-main`, {
              comment: getComment(),
              trigger_prod_jenkins: Boolean($('chk-v2-prod-jenkins')?.checked),
            });
            showToast(res.message);
            renderRequirementDetail(res.detail);
            loadRequirements(true);
          } catch (err) { showToast(err.message, true); }
        });
      };
    }
    if ($('btn-v2-main-reject')) {
      $('btn-v2-main-reject').onclick = () => {
        const c = getComment();
        if (!c) { showToast('终审驳回请填写具体原因', true); return; }
        withBtnLoading($('btn-v2-main-reject'), '⏳ 正在终审驳回...', async () => {
          try {
            const res = await apiPost(`${subPrefix}/maintainer-reject-main`, { comment: c });
            showToast(res.message);
            if ($('v2-subtask-comment')) $('v2-subtask-comment').value = '';
            renderRequirementDetail(res.detail);
            syncPollingFromDetail(res.detail);
            loadRequirements(true);
          } catch (err) { showToast(err.message, true); }
        });
      };
    }
  }

  if ($('btn-v2-cross-audit-run')) {
    $('btn-v2-cross-audit-run').onclick = () => withBtnLoading($('btn-v2-cross-audit-run'), '⏳ 正在启动对账...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/cross-repo-audit`, { auto_rework: false });
        showToast(res.message);
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
      } catch (err) { showToast(err.message, true); }
    });
  }
  if ($('btn-v2-cross-audit-fix')) {
    $('btn-v2-cross-audit-fix').onclick = () => withBtnLoading($('btn-v2-cross-audit-fix'), '⏳ 正在对账并打回对齐...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/cross-repo-audit`, { auto_rework: true });
        showToast(res.message);
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
      } catch (err) { showToast(err.message, true); }
    });
  }

  if ($('btn-v2-deploy-test')) {
    $('btn-v2-deploy-test').onclick = () => withBtnLoading($('btn-v2-deploy-test'), '⏳ 正在触发部署...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/deploy-test`, { note: '通过 FDE 需求协同看板部署测试环境' });
        showToast(res.message);
        state.currentReqDetail = res.detail;
        renderRequirementDetail(res.detail);
        syncDeployBuildPolling(res.detail);
        loadRequirements(true);
      } catch (err) { showToast(err.message, true); }
    });
  }
  if ($('btn-v2-deploy-prod')) {
    $('btn-v2-deploy-prod').onclick = async () => {
      const ok = await fdeConfirm({
        title: `发布 ${req.code} 至正式环境`,
        icon: '🌐',
        tone: 'warn',
        message: `确认将需求 \`${req.code}\` 已合入 \`main\` 主干的代码触发正式环境部署吗？`,
        note: '请确认相关仓库均已完成主干合入并核对发布窗口。',
        noteTone: 'warn',
        confirmText: '确认发布正式环境',
      });
      if (!ok) return;
      withBtnLoading($('btn-v2-deploy-prod'), '⏳ 正在触发正式环境发布...', async () => {
        try {
          const res = await apiPost(`/api/product/requirements/${req.id}/deploy-prod`, { note: '通过 FDE 需求协同看板发布正式环境' });
          showToast(res.message);
          state.currentReqDetail = res.detail;
          renderRequirementDetail(res.detail);
          syncDeployBuildPolling(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    };
  }
  if ($('btn-v2-qa-pass')) {
    $('btn-v2-qa-pass').onclick = async () => {
      const note = await fdePrompt({
        title: '整平台 QA 验收签收通过',
        subtitle: req.code || '',
        icon: '✅',
        tone: 'success',
        message: '验收签收通过后，系统将为各子仓干净功能分支自动创建合入 `main` 的正式发布 MR。',
        defaultValue: '整平台测试通过，申请生成干净分支合入 main 的正式发布 MR',
        placeholder: '填写整平台验收签收备注（可选）',
        multiline: true,
        hint: '按 Ctrl+Enter 可快速提交。',
        confirmText: '确认签收并生成 MR',
      });
      if (note === null) return;
      withBtnLoading($('btn-v2-qa-pass'), '⏳ 正在生成 main 发布 MR...', async () => {
        try {
          const res = await apiPost(`/api/product/requirements/${req.id}/qa-pass`, { comment: note });
          showToast(res.message);
          renderRequirementDetail(res.detail);
          loadRequirements(true);
        } catch (err) { showToast(err.message, true); }
      });
    };
  }
  let defectUploader = null;
  if ($('form-v2-defect')) {
    defectUploader = attachImagePasteUploader({
      textarea: $('v2-defect-desc'),
      stripEl: $('v2-defect-attach-strip'),
      fileInputEl: $('v2-defect-attach-input'),
      triggerBtnEl: $('btn-v2-defect-attach'),
    });
  }
  async function submitDefectForm(autoTriggerAi, btn) {
    const form = $('form-v2-defect');
    if (!form) return;
    const fd = new FormData(form);
    const title = String(fd.get('title') || '').trim();
    const rawDesc = String(fd.get('description') || '').trim();
    const imgMd = defectUploader ? defectUploader.getMarkdown() : '';
    const desc = [rawDesc, imgMd].filter(Boolean).join('\n\n');
    if (!title || !desc) {
      showToast('请填写 Bug 标题和详细现象', true);
      return;
    }
    await withBtnLoading(btn, autoTriggerAi ? '⏳ 正在提交并通知 AI...' : '⏳ 正在保存 Bug...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/defects`, {
          title,
          description: desc,
          severity: String(fd.get('severity') || 'normal'),
          auto_trigger_ai: autoTriggerAi,
        });
        showToast(res.message);
        form.reset();
        if (defectUploader) defectUploader.clear();
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
        loadRequirements(true);
      } catch (err) { showToast(err.message, true); }
    });
  }
  if ($('form-v2-defect')) {
    $('form-v2-defect').addEventListener('submit', e => {
      e.preventDefault();
      submitDefectForm(false, $('btn-v2-bug-stage'));
    });
  }
  if ($('btn-v2-bug-now')) {
    $('btn-v2-bug-now').onclick = () => submitDefectForm(true, $('btn-v2-bug-now'));
  }
  if ($('btn-v2-dispatch-defects')) {
    $('btn-v2-dispatch-defects').onclick = () => withBtnLoading($('btn-v2-dispatch-defects'), '⏳ 正在打包下发给 AI...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/defects/dispatch-ai`, {});
        showToast(res.message);
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
        loadRequirements(true);
      } catch (err) { showToast(err.message, true); }
    });
  }
  panel.querySelectorAll('.btn-v2-jump-subtask').forEach(btn => {
    btn.onclick = () => {
      const sid = btn.dataset.subtaskId;
      if (!sid) return;
      state.selectedSubtaskId = sid;
      renderRequirementDetail(detail);
      const subTabsEl = panel.querySelector('.v2-subtabs');
      if (subTabsEl) subTabsEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
    };
  });
  panel.querySelectorAll('.btn-v2-close-defect').forEach(btn => {
    btn.onclick = () => withBtnLoading(btn, '处理中...', async () => {
      try {
        const res = await apiPost(`/api/product/requirements/${req.id}/defects/${btn.dataset.defectId}/close`, {});
        showToast(res.message);
        renderRequirementDetail(res.detail);
      } catch (err) { showToast(err.message, true); }
    });
  });
  panel.querySelectorAll('.btn-v2-del-defect').forEach(btn => {
    btn.onclick = async () => {
      const ok = await fdeConfirm({
        title: '删除测试 Bug 记录',
        icon: '🗑️',
        tone: 'danger',
        message: '确认删除这条测试 Bug 记录吗？删除后无法恢复。',
        confirmText: '确认删除',
      });
      if (!ok) return;
      withBtnLoading(btn, '删除中...', async () => {
        try {
          const res = await apiPost(`/api/product/requirements/${req.id}/defects/${btn.dataset.defectId}/delete`, {});
          showToast(res.message);
          renderRequirementDetail(res.detail);
        } catch (err) { showToast(err.message, true); }
      });
    };
  });
}

// Create New Requirement Modal
function renderNewReqProjectCheckboxes(groupId) {
  const box = $('req-project-checkboxes');
  if (!box) return;
  let candidates = state.projects || [];
  if (groupId) {
    const g = (state.appGroups || []).find(x => String(x.id) === String(groupId));
    if (g && Array.isArray(g.project_ids) && g.project_ids.length) {
      const allowed = new Set(g.project_ids.map(Number));
      candidates = candidates.filter(p => allowed.has(Number(p.id)));
    }
  }
  if (!candidates.length) {
    box.innerHTML = '<span class="card-sub">尚未加载到匹配仓库（提交后 AI 将自动读取项目下属仓库）</span>';
    return;
  }
  box.innerHTML = candidates.map(p => `
    <label style="display:inline-flex;align-items:center;gap:6px;font-size:13px;cursor:pointer;padding:4px 8px;background:#fff;border:1px solid var(--border-line);border-radius:6px;">
      <input type="checkbox" name="project_ids" value="${esc(p.id)}" style="width:auto;">
      <span>${esc(p.label)} <span class="mono" style="font-size:11px;color:var(--ink-muted);">(${esc(p.path)})</span></span>
    </label>
  `).join('');
}

async function openNewReqModal() {
  if (!state.appGroups.length) {
    await loadAppGroups();
  }
  const gSel = $('req-new-app-group');
  if (gSel) {
    const enabledGroups = (state.appGroups || []).filter(g => g.enabled);
    const curFilter = $('req-group-filter')?.value || '';
    gSel.innerHTML = '<option value="">自动 / 不限定业务项目</option>' +
      enabledGroups.map(g => `<option value="${esc(g.id)}">[${esc(g.code)}] ${esc(g.name)}</option>`).join('');
    if (curFilter) {
      gSel.value = curFilter;
    } else if (enabledGroups.length === 1) {
      gSel.value = String(enabledGroups[0].id);
    }
    renderNewReqProjectCheckboxes(gSel.value);
  } else {
    renderNewReqProjectCheckboxes('');
  }
  $('modal-new-req').showModal();
}

if ($('req-new-app-group')) {
  $('req-new-app-group').addEventListener('change', e => renderNewReqProjectCheckboxes(e.target.value));
}
if ($('btn-open-new-req')) $('btn-open-new-req').addEventListener('click', openNewReqModal);
if ($('btn-topbar-new-req')) $('btn-topbar-new-req').addEventListener('click', openNewReqModal);
if ($('btn-close-new-req')) $('btn-close-new-req').addEventListener('click', () => $('modal-new-req').close());
if ($('btn-cancel-new-req')) $('btn-cancel-new-req').addEventListener('click', () => $('modal-new-req').close());
if ($('btn-reload-reqs')) $('btn-reload-reqs').addEventListener('click', () => loadRequirements(false));
if ($('req-status-filter')) $('req-status-filter').addEventListener('change', () => loadRequirements(false));
if ($('req-group-filter')) $('req-group-filter').addEventListener('change', () => loadRequirements(false));
if ($('req-hide-cancelled')) $('req-hide-cancelled').addEventListener('change', () => loadRequirements(false));
if ($('req-search-input')) {
  let _reqSearchTimer = null;
  $('req-search-input').addEventListener('input', () => {
    clearTimeout(_reqSearchTimer);
    _reqSearchTimer = setTimeout(() => loadRequirements(false), 260);
  });
}

let newReqUploader = null;
if ($('form-new-req')) {
  newReqUploader = attachImagePasteUploader({
    textarea: $('req-new-desc'),
    stripEl: $('req-new-attach-strip'),
    fileInputEl: $('req-new-attach-input'),
    triggerBtnEl: $('btn-req-new-attach'),
  });
  $('btn-req-preview-feishu-doc')?.addEventListener('click', async () => {
    const txt = String($('req-new-desc')?.value || '').trim();
    const box = $('req-feishu-doc-preview');
    if (!box) return;
    if (!txt) {
      showToast('请先在需求说明中粘贴飞书云文档或知识库链接', true);
      return;
    }
    box.style.display = 'block';
    box.textContent = '正在调用飞书开放接口预检文档...';
    try {
      const res = await apiPost('/api/product/feishu-doc/preview', { text: txt });
      const docs = res.docs || [];
      if (!docs.length) {
        box.innerHTML = `<span style="color:var(--text-muted);">${esc(res.message || '未检测到飞书文档链接')}</span>`;
        return;
      }
      box.innerHTML = docs.map(d => d.ok
        ? `<div style="margin-bottom:4px;"><span style="color:#16a34a;font-weight:600;">✅ 已读取：${esc(d.title || '飞书文档')}</span>（${Number(d.chars || 0)} 字）<div style="color:var(--text-muted);margin-top:2px;">${esc((d.preview || '').slice(0, 140))}...</div></div>`
        : `<div style="color:#dc2626;">⚠️ ${esc(d.url || '')}：${esc(d.error || '读取失败')}</div>`
      ).join('');
    } catch (err) {
      box.innerHTML = `<span style="color:#dc2626;">预检失败：${esc(err.message)}</span>`;
    }
  });
  $('form-new-req').addEventListener('submit', async e => {
    e.preventDefault();
    const btn = $('btn-submit-new-req');
    btn.disabled = true;
    btn.textContent = 'AI 正在跨仓规划并生成契约...';
    const fd = new FormData(e.target);
    const pids = fd.getAll('project_ids').map(Number).filter(n => n > 0);
    const agRaw = String(fd.get('app_group_id') || '').trim();
    const rawDesc = String(fd.get('description') || '').trim();
    const imgMd = newReqUploader ? newReqUploader.getMarkdown() : '';
    const fullDesc = [rawDesc, imgMd].filter(Boolean).join('\n\n');
    try {
      const res = await apiPost('/api/product/requirements', {
        title: String(fd.get('title') || ''),
        description: fullDesc,
        project_ids: pids,
        app_group_id: agRaw ? Number(agRaw) : null,
      });
      $('modal-new-req').close();
      e.target.reset();
      if (newReqUploader) newReqUploader.clear();
      showToast(res.message || '需求已创建');
      state.selectedReqId = res.detail?.requirement?.id || null;
      switchTab('tab-requirements');
      if (res.detail) {
        renderRequirementDetail(res.detail);
        syncPollingFromDetail(res.detail);
      }
      loadRequirements(true);
    } catch (err) {
      showToast('创建需求失败: ' + err.message, true);
    } finally {
      btn.disabled = false;
      btn.textContent = '创建需求并启动 AI 规划';
    }
  });
}

// Admin: Independent QA Account Management (with FR-006 multi-project scoping)
function renderQaCreateGroupsBox() {
  const box = $('qa-create-groups-box');
  if (!box) return;
  const groups = state.appGroups || [];
  if (!groups.length) {
    box.innerHTML = '<span class="card-sub">尚未创建业务项目（留空代表全局 QA）</span>';
    return;
  }
  box.innerHTML = groups.map(g => `
    <label style="display:inline-flex;align-items:center;gap:5px;font-size:12.5px;cursor:pointer;padding:3px 8px;background:#fff;border:1px solid var(--border-line);border-radius:6px;">
      <input type="checkbox" name="app_group_ids" value="${esc(g.id)}" style="width:auto;">
      <span><strong class="mono">${esc(g.code)}</strong> ${esc(g.name)}</span>
    </label>
  `).join('');
}

async function loadQaUsers() {
  const wrap = $('qa-users-list');
  if (!wrap || !state.isAdmin) return;
  renderQaCreateGroupsBox();
  try {
    const d = await apiGet('/api/product/users');
    const items = d.items || [];
    if (!items.length) {
      wrap.innerHTML = '<div class="card-sub">尚未创建独立测试人员（QA）账号，请在下方表单创建。</div>';
      return;
    }
    const gMap = Object.fromEntries((state.appGroups || []).map(g => [Number(g.id), g]));
    wrap.innerHTML = '';
    const roleLabelMap = { qa: 'QA 测试', pm: 'PM 产品', operator: '运营/支持' };
    for (const u of items) {
      const gids = Array.isArray(u.app_group_ids) ? u.app_group_ids : [];
      const groupTags = gids.length
        ? gids.map(id => `<span class="pill pill-info pill-nodot mono" style="font-size:11px;">${esc(gMap[id]?.code || ('#' + id))}</span>`).join(' ')
        : '<span class="pill pill-nodot" style="font-size:11px;">全局项目可见</span>';
      const roleTag = `<span class="pill pill-nodot" style="margin-left:6px;font-size:11px;background:#f1f5f9;color:#334155;">${esc(roleLabelMap[u.role] || u.role || 'QA')}</span>`;
      const row = document.createElement('div');
      row.className = 'qa-user-row';
      row.innerHTML = `
        <div>
          <strong>${esc(u.display_name)}</strong>
          <span class="mono" style="margin-left:6px;color:var(--ink-secondary);">${esc(u.username)}</span>
          ${roleTag}
          <span class="pill ${u.enabled ? 'pill-ok' : 'pill-err'} pill-nodot" style="margin-left:6px;">${u.enabled ? '已启用' : '已停用'}</span>
          <span style="margin-left:6px;">${groupTags}</span>
          ${u.feishu_open_id ? `<span class="mono" style="margin-left:6px;font-size:11px;color:var(--ink-muted);">${esc(u.feishu_open_id)}</span>` : ''}
        </div>
        <div style="display:flex;gap:6px;flex-wrap:wrap;">
          <button type="button" class="btn btn-outline btn-sm btn-qa-groups">分配项目</button>
          <button type="button" class="btn btn-outline btn-sm btn-qa-reset-pw">重置密码</button>
          <button type="button" class="btn btn-outline btn-sm btn-qa-toggle">${u.enabled ? '停用' : '启用'}</button>
          <button type="button" class="btn btn-ghost btn-sm btn-qa-delete" style="color:#cf1322;">删除</button>
        </div>
      `;
      row.querySelector('.btn-qa-groups').onclick = async () => {
        const hint = (state.appGroups || []).map(g => `\`${g.code}\` (${g.id})`).join('、');
        const curCodes = gids.map(id => gMap[id]?.code || String(id)).join(',');
        const input = await fdePrompt({
          title: `为 ${u.display_name} 分配负责项目`,
          subtitle: `@${u.username}`,
          icon: '🗂️',
          tone: 'info',
          message: '请输入负责的业务项目代号或 ID（多个用逗号分隔；留空表示全局可见）：',
          defaultValue: curCodes,
          placeholder: '例如：FDE, JTB',
          hint: `可选项目：${hint || '暂无'}`,
          confirmText: '保存分配',
        });
        if (input === null) return;
        const tokens = input.split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
        const nextIds = [];
        for (const tk of tokens) {
          const hit = (state.appGroups || []).find(g => g.code.toUpperCase() === tk.toUpperCase() || String(g.id) === tk);
          if (hit && !nextIds.includes(hit.id)) nextIds.push(hit.id);
        }
        try {
          await apiPut(`/api/product/users/${u.id}`, { app_group_ids: nextIds });
          showToast(`已更新 ${u.username} 的归属业务项目`);
          loadQaUsers();
        } catch (err) { showToast(err.message, true); }
      };
      row.querySelector('.btn-qa-toggle').onclick = async () => {
        try {
          await apiPut(`/api/product/users/${u.id}`, { enabled: !u.enabled });
          showToast(`账号 ${u.username} 状态已更新`);
          loadQaUsers();
        } catch (err) { showToast(err.message, true); }
      };
      row.querySelector('.btn-qa-reset-pw').onclick = async () => {
        const pw = await fdePrompt({
          title: `重置账号 ${u.username} 密码`,
          icon: '🔑',
          tone: 'warn',
          message: `请为账号 \`${u.username}\` 设置新的登录密码：`,
          inputType: 'password',
          placeholder: '输入新密码（至少 6 位）',
          validate: v => (!v || v.length < 6 ? '新密码长度至少为 6 位' : ''),
          confirmText: '确认重置密码',
        });
        if (!pw) return;
        try {
          await apiPut(`/api/product/users/${u.id}`, { password: pw });
          showToast(`账号 ${u.username} 密码已重置`);
        } catch (err) { showToast(err.message, true); }
      };
      row.querySelector('.btn-qa-delete').onclick = async () => {
        const ok = await fdeConfirm({
          title: `删除独立账号 ${u.username}`,
          subtitle: u.display_name || '',
          icon: '🗑️',
          tone: 'danger',
          message: `确认永久删除独立账号 \`${u.username}\`（${u.display_name || 'QA'}）吗？`,
          note: '删除后该账号将立即失效且无法恢复；如仅需临时停用，请使用「停用」按钮。',
          noteTone: 'danger',
          confirmText: '确认永久删除',
        });
        if (!ok) return;
        try {
          const res = await apiDelete(`/api/product/users/${u.id}`);
          showToast(res.message || `已删除账号 ${u.username}`);
          loadQaUsers();
        } catch (err) { showToast(err.message, true); }
      };
      wrap.appendChild(row);
    }
  } catch (e) {
    wrap.innerHTML = `<div class="card-sub" style="color:var(--err-text);">加载 QA 账号失败: ${esc(e.message)}</div>`;
  }
}

if ($('btn-reload-qa-users')) $('btn-reload-qa-users').addEventListener('click', () => loadAppGroups().then(() => loadQaUsers()));
if ($('form-create-qa-user')) {
  $('form-create-qa-user').addEventListener('submit', async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const gids = fd.getAll('app_group_ids').map(Number).filter(n => n > 0);
    try {
      const res = await apiPost('/api/product/users', {
        username: String(fd.get('username') || '').trim(),
        display_name: String(fd.get('display_name') || '').trim(),
        password: String(fd.get('password') || ''),
        role: String(fd.get('role') || 'qa'),
        feishu_open_id: String(fd.get('feishu_open_id') || '').trim(),
        app_group_ids: gids,
      });
      showToast(res.message || '独立账号创建成功');
      e.target.reset();
      loadQaUsers();
    } catch (err) {
      showToast('创建 QA 账号失败: ' + err.message, true);
    }
  });
}

// ---------------- FR-006: Business Workspaces (App Groups) & Global Person Directory ----------------
async function loadAppGroups() {
  try {
    const d = await apiGet('/api/product/app-groups');
    state.appGroups = d.items || [];
    const sel = $('req-group-filter');
    if (sel) {
      const prev = sel.value;
      sel.innerHTML = '<option value="">全部业务项目</option>' +
        state.appGroups.map(g => `<option value="${esc(g.id)}">[${esc(g.code)}] ${esc(g.name)}</option>`).join('');
      if (prev && state.appGroups.some(g => String(g.id) === prev)) {
        sel.value = prev;
      }
    }
    renderAppGroupsGrid();
    renderQaCreateGroupsBox();
  } catch (_) { }
}

function renderAppGroupsGrid() {
  const wrap = $('app-groups-grid');
  if (!wrap) return;
  if (!state.appGroups.length) {
    wrap.innerHTML = '<div class="empty-state" style="grid-column:1/-1;padding:20px 12px;"><h4>尚未创建业务项目工作区</h4><p>点击右上角「＋ 新建业务项目」，将前后端仓库与独立飞书群绑定隔离。</p></div>';
    return;
  }
  const projMap = Object.fromEntries((state.projects || []).map(p => [Number(p.id), p]));
  wrap.innerHTML = '';
  for (const g of state.appGroups) {
    const repoTags = (g.project_ids || []).map(pid => {
      const p = projMap[Number(pid)];
      return `<span class="path-tag">${esc(p ? p.label : ('仓库#' + pid))}</span>`;
    }).join('') || '<span class="path-tag">暂未关联仓库</span>';
    const chatTags = (g.feishu_chat_ids || []).map(c => `<code class="mono" style="font-size:11px;background:#eef2ff;padding:1px 5px;border-radius:4px;">${esc(c)}</code>`).join(' ') || '<span style="color:var(--ink-muted);font-size:12px;">未绑定飞书群</span>';
    const card = document.createElement('div');
    card.className = 'managed-proj-card';
    card.innerHTML = `
      <div>
        <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:6px;">
          <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
            <span class="pill pill-info pill-nodot mono">${esc(g.code)}</span>
            <strong style="font-size:14.5px;">${esc(g.name)}</strong>
            ${g.enabled ? '<span class="pill pill-ok">已启用</span>' : '<span class="pill pill-warn">已停用</span>'}
          </div>
          <span class="card-sub" style="margin:0;">前缀 <code class="mono">${esc(g.code)}-YYYYMMDD-001</code></span>
        </div>
        ${g.description ? `<div class="card-sub" style="margin-bottom:6px;">${esc(g.description)}</div>` : ''}
        <div class="proj-meta" style="margin-bottom:6px;">
          <div>飞书群路由：${chatTags}</div>
        </div>
        <div class="managed-proj-tags">
          <span style="font-size:11.5px;color:var(--ink-muted);margin-right:2px;">归属仓库:</span>
          ${repoTags}
        </div>
      </div>
      <div style="display:flex;gap:8px;justify-content:flex-end;border-top:1px solid var(--border-card);padding-top:10px;">
        <button type="button" class="btn btn-outline btn-sm btn-edit-app-group">编辑项目与群绑定</button>
        <button type="button" class="btn btn-ghost btn-sm btn-del-app-group" style="color:var(--ink-muted);">删除</button>
      </div>
    `;
    card.querySelector('.btn-edit-app-group').onclick = () => openAppGroupModal(g);
    card.querySelector('.btn-del-app-group').onclick = async () => {
      const ok = await fdeConfirm({
        title: `删除业务项目「${g.name}」`,
        subtitle: g.code || '',
        icon: '🗑️',
        tone: 'danger',
        message: `确认删除业务项目「**${g.name}** (\`${g.code}\`)」吗？`,
        note: '仅移除业务项目分组配置，不会删除底层的 GitLab 仓库与历史需求单。',
        noteTone: 'warn',
        confirmText: '确认删除',
      });
      if (!ok) return;
      try {
        const res = await apiDelete(`/api/product/app-groups/${g.id}`);
        showToast(res.message || '已删除业务项目');
        await loadAppGroups();
      } catch (err) { showToast('删除失败: ' + err.message, true); }
    };
    wrap.appendChild(card);
  }
}

function openAppGroupModal(group = null) {
  const modal = $('modal-app-group');
  const form = $('form-app-group');
  const box = $('app-group-projects-box');
  if (!modal || !form) return;
  $('modal-app-group-title').textContent = group ? `编辑业务项目 · ${group.name}` : '新建业务项目工作区';
  form.elements.group_id.value = group ? String(group.id) : '';
  form.elements.code.value = group ? group.code : '';
  form.elements.name.value = group ? group.name : '';
  form.elements.description.value = group ? (group.description || '') : '';
  form.elements.feishu_chat_ids.value = group ? (group.feishu_chat_ids || []).join(', ') : '';
  form.elements.enabled.checked = group ? Boolean(group.enabled) : true;
  const selectedPids = new Set((group?.project_ids || []).map(Number));
  if (box) {
    box.innerHTML = (state.projects || []).length
      ? state.projects.map(p => `
          <label style="display:inline-flex;align-items:center;gap:6px;font-size:12.5px;cursor:pointer;padding:4px 8px;background:#fff;border:1px solid var(--border-line);border-radius:6px;">
            <input type="checkbox" name="project_ids" value="${esc(p.id)}" ${selectedPids.has(Number(p.id)) ? 'checked' : ''} style="width:auto;">
            <span>${esc(p.label)} <span class="mono" style="font-size:11px;color:var(--ink-muted);">(${esc(p.path)})</span></span>
          </label>
        `).join('')
      : '<span class="card-sub">尚未接入代码仓库</span>';
  }
  modal.showModal();
}

if ($('btn-new-app-group')) $('btn-new-app-group').addEventListener('click', () => openAppGroupModal(null));
if ($('btn-close-app-group')) $('btn-close-app-group').addEventListener('click', () => $('modal-app-group').close());
if ($('btn-cancel-app-group')) $('btn-cancel-app-group').addEventListener('click', () => $('modal-app-group').close());
if ($('form-app-group')) {
  $('form-app-group').addEventListener('submit', async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const gid = String(fd.get('group_id') || '').trim();
    const chats = String(fd.get('feishu_chat_ids') || '').split(/[,，\s]+/).map(s => s.trim()).filter(Boolean);
    const pids = fd.getAll('project_ids').map(Number).filter(n => n > 0);
    const payload = {
      code: String(fd.get('code') || '').trim().toUpperCase(),
      name: String(fd.get('name') || '').trim(),
      description: String(fd.get('description') || '').trim(),
      feishu_chat_ids: chats,
      project_ids: pids,
      enabled: Boolean(e.target.elements.enabled.checked),
    };
    try {
      const res = gid
        ? await apiPut(`/api/product/app-groups/${encodeURIComponent(gid)}`, payload)
        : await apiPost('/api/product/app-groups', payload);
      showToast(res.message || '业务项目已保存');
      $('modal-app-group').close();
      await loadAppGroups();
    } catch (err) {
      showToast('保存业务项目失败: ' + err.message, true);
    }
  });
}

async function loadPersonDirectory() {
  if (!state.isAdmin) return;
  try {
    const d = await apiGet('/api/product/person-directory');
    state.personDirectory = d.items || [];
    state.personDirGitLabMembers = d.gitlab_members || [];
    state.personDirMap = Object.fromEntries(state.personDirectory.map(x => [Number(x.gitlab_user_id), x]));
    renderPersonDirectory();
  } catch (_) { }
}

function renderPersonDirectory() {
  const wrap = $('person-directory-list');
  const pick = $('person-dir-gitlab-pick');
  if (pick) {
    pick.innerHTML = '<option value="">-- 从已接入仓库成员选择或手动填写 --</option>' +
      (state.personDirGitLabMembers || []).map(m =>
        `<option value="${esc(m.id)}|${esc(m.username)}|${esc(m.name)}">@${esc(m.username)} · ${esc(m.name)} (UID ${esc(m.id)})</option>`
      ).join('');
  }
  if (!wrap) return;
  if (!state.personDirectory.length) {
    wrap.innerHTML = '<div class="card-sub">尚未录入人员映射，可在下方表单一次绑定，全平台模块分工自动复用。</div>';
    return;
  }
  wrap.innerHTML = `<div style="display:flex;flex-wrap:wrap;gap:8px;">${state.personDirectory.map(p => `
    <div style="display:inline-flex;align-items:center;gap:8px;padding:6px 10px;border:1px solid var(--border-card);border-radius:8px;background:#fafbff;font-size:12.5px;">
      <span><strong>${esc(p.display_name || p.gitlab_username)}</strong> <code class="mono" style="color:var(--lark-blue);">@${esc(p.gitlab_username)}</code> <span class="mono" style="color:var(--ink-muted);">(UID ${esc(p.gitlab_user_id)})</span></span>
      ${p.feishu_open_id ? `<code class="mono" style="font-size:11px;background:#e6f4ff;padding:1px 6px;border-radius:4px;">${esc(p.feishu_open_id)}</code>` : '<span style="color:#b45309;font-size:11.5px;">未绑飞书</span>'}
      <button type="button" class="btn btn-ghost btn-sm btn-edit-person" data-uid="${esc(p.gitlab_user_id)}" style="padding:1px 6px;font-size:11.5px;">编辑</button>
      <button type="button" class="btn btn-ghost btn-sm btn-del-person" data-uid="${esc(p.gitlab_user_id)}" style="padding:1px 6px;font-size:11.5px;color:var(--ink-muted);">✕</button>
    </div>
  `).join('')}</div>`;
  wrap.querySelectorAll('.btn-edit-person').forEach(btn => {
    btn.onclick = () => {
      const hit = state.personDirMap[Number(btn.dataset.uid)];
      const form = $('form-person-directory');
      if (!hit || !form) return;
      form.elements.gitlab_user_id.value = hit.gitlab_user_id;
      form.elements.gitlab_username.value = hit.gitlab_username || '';
      form.elements.display_name.value = hit.display_name || '';
      form.elements.feishu_open_id.value = hit.feishu_open_id || '';
      form.elements.feishu_open_id.focus();
    };
  });
  wrap.querySelectorAll('.btn-del-person').forEach(btn => {
    btn.onclick = async () => {
      const uid = Number(btn.dataset.uid);
      const hit = state.personDirMap[uid];
      const who = hit ? `**${hit.display_name || hit.gitlab_username}** (\`@${hit.gitlab_username}\` · UID ${uid})` : `UID ${uid}`;
      const ok = await fdeConfirm({
        title: '移除全局人员映射',
        icon: '👤',
        tone: 'danger',
        message: `确认从全局人员名录移除 ${who} 吗？`,
        confirmText: '确认移除',
      });
      if (!ok) return;
      try {
        await apiDelete(`/api/product/person-directory/${uid}`);
        showToast('已从人员名录移除');
        loadPersonDirectory();
      } catch (err) { showToast('移除失败: ' + err.message, true); }
    };
  });
}

if ($('btn-reload-person-dir')) $('btn-reload-person-dir').addEventListener('click', loadPersonDirectory);
if ($('person-dir-gitlab-pick')) {
  $('person-dir-gitlab-pick').addEventListener('change', e => {
    if (!e.target.value) return;
    const [uid, uname, name] = e.target.value.split('|');
    const form = $('form-person-directory');
    if (!form) return;
    form.elements.gitlab_user_id.value = uid;
    form.elements.gitlab_username.value = uname;
    form.elements.display_name.value = name || uname;
    const hit = state.personDirMap[Number(uid)];
    form.elements.feishu_open_id.value = hit?.feishu_open_id || '';
  });
}
if ($('form-person-directory')) {
  $('form-person-directory').addEventListener('submit', async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const res = await apiPost('/api/product/person-directory', {
        gitlab_user_id: Number(fd.get('gitlab_user_id')),
        gitlab_username: String(fd.get('gitlab_username') || '').trim(),
        display_name: String(fd.get('display_name') || '').trim(),
        feishu_open_id: String(fd.get('feishu_open_id') || '').trim(),
      });
      showToast(res.message || '人员映射已保存');
      e.target.reset();
      await loadPersonDirectory();
    } catch (err) {
      showToast('保存失败: ' + err.message, true);
    }
  });
}
