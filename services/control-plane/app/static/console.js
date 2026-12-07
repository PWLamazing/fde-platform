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
  el.textContent = msg;
  wrap.appendChild(el);
  setTimeout(() => { el.remove(); }, 4500);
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

async function apiGet(path) {
  const r = await fetch(path, { credentials: 'same-origin' });
  if (r.status === 401) {
    window.location.replace('/login');
    throw new Error('会话已过期，请重新登录');
  }
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || '请求失败');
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
  if (!r.ok) throw new Error(d.detail || '操作失败');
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
  if (!r.ok) throw new Error(d.detail || '保存失败');
  return d;
}

// ---------------- App State ----------------
const state = {
  managedProduct: false,
  role: 'admin',
  isAdmin: true,
  authMode: '',
  projects: [],
  tasksData: null,
  taskView: 'split',
  selectedTaskId: null,
  auditItems: [],
  onboardingCollapsed: false,
  chipEditors: {},
  gitlabOAuth: { oauth_configured: false, connected: false, user: null, callback_url: '' },
  matrixModules: [],
  matrixMembers: [],
};

const ADMIN_ONLY_TABS = new Set(['tab-pipeline', 'tab-register', 'tab-audit', 'tab-settings']);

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
    tabId = 'tab-tasks';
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
  if (tabId === 'tab-overview') loadOverview();
  if (tabId === 'tab-tasks') loadTasks();
  if (tabId === 'tab-pipeline' && state.isAdmin) populatePipelineTaskPicker();
  if (tabId === 'tab-register' && state.isAdmin) loadProjectModules();
  if (tabId === 'tab-knowledge') loadKnowledgeAndBindings();
  if (tabId === 'tab-audit' && state.isAdmin) loadAudit();
  if (tabId === 'tab-settings' && state.isAdmin) loadSettings();
}

document.querySelectorAll('.nav-item').forEach(btn => {
  btn.addEventListener('click', () => switchTab(btn.dataset.tab));
});

$('btn-sidebar-toggle').addEventListener('click', () => {
  $('app-shell').classList.toggle('sidebar-collapsed');
});

$('btn-jump-register').addEventListener('click', () => switchTab('tab-register'));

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
  } catch (_) {}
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
    if (!window.confirm(`当前已关联 GitLab 审核身份 @${state.gitlabOAuth.user.username}，确认解除关联吗？`)) return;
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
  document.querySelectorAll('[data-admin-only="true"]').forEach(el => {
    el.hidden = !state.isAdmin;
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
    state.isAdmin = state.role === 'admin';
    state.authMode = auth.auth_mode || '';
    const displayName = state.isAdmin
      ? (auth.username || 'admin')
      : `@${auth.username || 'member'}`;
    $('user-display-name').textContent = displayName;
    const avatar = document.querySelector('#btn-user-menu .user-avatar');
    if (avatar) {
      avatar.textContent = (auth.username || 'A').charAt(0).toUpperCase();
    }
    const ddName = $('user-dropdown-name');
    if (ddName) {
      ddName.textContent = state.isAdmin
        ? `管理员 (${auth.username || 'admin'})`
        : `${auth.display_name || auth.username} (@${auth.username})`;
    }
    $('user-auth-mode-label').textContent = !auth.managed_product
      ? '本地联调模式'
      : state.isAdmin
        ? (auth.auth_mode === 'cookie' ? '系统管理员 · 完整管理权限' : '系统管理员 · 凭据已验证')
        : 'GitLab 成员 · 代码评审与审批权限';
    $('runtime-mode-chip').textContent = !auth.managed_product
      ? '本地联调模式'
      : state.isAdmin
        ? 'Docker 独立产品模式 · 管理员'
        : '研发 / 审核协同工作台';
    $('btn-logout').hidden = !auth.managed_product;
    applyRoleVisibility();
  } catch (_) {}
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
  const requiredSelects = [$('modal-task-project'), $('binding-project-select'), $('matrix-project-select')];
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
  } catch (_) {}
}

$('btn-toggle-onboarding').addEventListener('click', () => {
  const wrap = $('onboarding-steps');
  wrap.hidden = !wrap.hidden;
  state.onboardingCollapsed = wrap.hidden;
  $('btn-toggle-onboarding').textContent = wrap.hidden ? '展开清单' : '收起';
});

async function loadOverview() {
  try {
    const [ov, projs, tasks] = await Promise.all([
      apiGet('/api/product/overview'),
      apiGet('/api/product/projects'),
      apiGet('/api/product/tasks'),
    ]);
    state.managedProduct = Boolean(ov.managed_product);
    state.tasksData = tasks;
    populateProjectSelects(projs.projects || []);
    $('nav-tasks-count').textContent = String((tasks.tasks || []).length);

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
      ? plist.map(p => p.path).slice(0, 2).join(' · ')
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
    $('backup-plat-time').textContent = ov.backups?.platform?.created_utc ? `时间: ${ov.backups.platform.created_utc}` : '未检测到平台备份回执';
    $('backup-p7-name').textContent = ov.backups?.p7?.backup_name || '暂无备份记录';
    $('backup-p7-time').textContent = ov.backups?.p7?.observed_at ? `时间: ${ov.backups.p7.observed_at}` : '未检测到知识库备份回执';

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
        <div class="summary-cell"><div class="k">观测时间</div><div class="v mono">${esc((parsed.observed_at || '').slice(0, 19).replace('T', ' ') || '刚刚')}</div></div>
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
  let html = '<div style="margin-top:16px;"><div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;"><h4 style="margin:0;font-size:14px;">在线代码变更对比 (Git Diff · ' + diffs.length + ' 个文件)</h4><button type="button" id="btn-copy-all-diff" class="btn btn-outline btn-sm">复制完整 Diff</button></div>';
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
    html += `
      <div class="diff-file">
        <div class="diff-file-head">
          <span class="diff-file-path mono">${esc(f.new_path || f.old_path)}</span>
          <span class="diff-stats mono"><span class="diff-add-stat">+${addCnt}</span><span class="diff-del-stat">-${delCnt}</span></span>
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
            <div class="tl-sub">操作者: ${esc(ev.actor_name)} · <span class="mono">${esc(ev.created_at)}</span></div>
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
                <span class="mono">${esc(String(n.created_at || '').slice(0, 19).replace('T', ' '))}</span>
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
        <div class="summary-cell"><div class="k">更新时间</div><div class="v mono">${esc(String(t.updated_at || '').slice(0, 19))}</div></div>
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
          if (!window.confirm(`确认以 @${state.gitlabOAuth.user?.username} 身份将 MR !${mr.iid} (${mr.source_branch} → ${mr.target_branch}) 合入目标分支吗？`)) {
            return;
          }
        }
        if (action === 'close') {
          const mr = d.gitlab_mr || {};
          if (!window.confirm(`确认驳回并关闭 MR !${mr.iid} 吗？`)) return;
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
  } catch (_) {}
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
        </div>
        <div class="managed-proj-tags">
          <span style="font-size:11.5px;color:var(--ink-muted);margin-right:2px;">白名单:</span>
          ${paths.length ? paths.map(x => `<span class="path-tag">${esc(x)}</span>`).join('') : '<span class="path-tag">未设置</span>'}
        </div>
      </div>
      <div style="display:flex;gap:8px;justify-content:space-between;align-items:center;border-top:1px solid var(--border-card);padding-top:10px;flex-wrap:wrap;">
        <button type="button" class="btn ${isEnabled ? 'btn-ghost' : 'btn-primary'} btn-sm" data-toggle-project="${esc(p.id)}" data-next-enabled="${isEnabled ? '0' : '1'}">${isEnabled ? '停用项目' : '✓ 启用收单'}</button>
        <div style="display:flex;gap:8px;">
          <button type="button" class="btn btn-outline btn-sm" data-edit-project="${esc(p.id)}">编辑边界与命令</button>
          <button type="button" class="btn ${isActive ? 'btn-primary' : 'btn-secondary'} btn-sm" data-select-project="${esc(p.id)}">${isActive ? '正在配置模块' : '管理模块分工'}</button>
        </div>
      </div>
    `;
    card.addEventListener('click', ev => {
      if (ev.target.closest('[data-edit-project]') || ev.target.closest('[data-toggle-project]')) return;
      const sel = $('matrix-project-select');
      if (sel) {
        sel.value = String(p.id);
        renderRegisteredProjectsGrid();
        loadProjectModules();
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
  if (!panel.hidden) panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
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

// ---------------- Tab 4: Project Registration Wizard ----------------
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
  sum.innerHTML = '<div class="pill pill-info">正在连接 GitLab 核验仓库与受保护分支...</div>';
  try {
    const res = await apiPost('/api/product/projects/register', {
      gitlab_project_id: Number(fd.get('gitlab_project_id')),
      repository: String(fd.get('repository') || '').trim(),
      default_branch: String(fd.get('default_branch') || '').trim(),
      label: String(fd.get('label') || '').trim(),
      allowed_paths: paths,
      model_paths: paths,
      command: String(fd.get('command') || '').trim().split(/\s+/),
      owner_id: Number(fd.get('owner_id')),
      reviewer_id: Number(fd.get('reviewer_id')),
      reason: String(fd.get('reason') || '').trim(),
      test_image_digest: String(fd.get('test_image_digest') || '').trim() || null,
      apply: e.submitter?.value === 'apply',
    });
    out.textContent = JSON.stringify(res, null, 2);
    const gl = res.gitlab_verified || {};
    sum.innerHTML = `
      <div class="summary-grid">
        <div class="summary-cell"><div class="k">核验状态</div><div class="v"><span class="pill pill-ok">${esc(res.status || 'verified')}</span></div></div>
        <div class="summary-cell"><div class="k">仓库路径</div><div class="v mono">${esc(gl.path_with_namespace || fd.get('repository'))}</div></div>
        <div class="summary-cell"><div class="k">分支保护</div><div class="v">${gl.branch_protected === false ? '<span class="pill pill-err">未保护</span>' : '<span class="pill pill-ok">已受保护</span>'}</div></div>
        <div class="summary-cell"><div class="k">分支基线 SHA</div><div class="v mono">${esc((gl.head_sha || '已校验').slice(0, 12))}</div></div>
      </div>
      <div class="proj-item">
        <h4>三角色 SSH 隔离规划</h4>
        <div class="proj-meta">
          <div>• <strong>Worker 只读密钥</strong>：仅用于拉取源码与分析修改</div>
          <div>• <strong>Supervisor 独立测试密钥</strong>：用于干净容器复测与加密签名</div>
          <div>• <strong>Broker 发布密钥</strong>：仅限推送 Draft MR 草稿分支，无权直接推送受保护主分支</div>
        </div>
      </div>
    `;
    const isRegistered = res.status === 'registered-disabled' || res.status === 'already-registered';
    showToast(isRegistered ? '项目已登记成功，可直接配置模块分工！' : 'GitLab 项目连通性预检通过');
    await loadOverview();
    if (isRegistered && res.project_id) {
      if ($('matrix-project-select')) $('matrix-project-select').value = String(res.project_id);
      if ($('new-project-panel')) $('new-project-panel').hidden = true;
      renderRegisteredProjectsGrid();
      await loadProjectModules();
    }
  } catch (err) {
    out.textContent = err.message;
    sum.innerHTML = `<div class="pill pill-err">预检未通过: ${esc(err.message)}</div>`;
    showToast(err.message, true);
  }
});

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
          <td class="mono">${esc(String(b.updated_at || '').slice(0, 19))}</td>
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
        <div class="summary-cell"><div class="k">最近同步时间</div><div class="v mono">${esc(sync.synced_at || sync.observed_at || '—')}</div></div>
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
      <td class="mono">${esc(String(r.created_at || '').slice(0, 19))}</td>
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

    const sr = d.structured_runtime || {};
    $('toggle-feishu-intake').checked = Boolean(sr.feishu_intake_enabled);
    $('toggle-resident-enabled').checked = Boolean(sr.resident_enabled);
    if ($('toggle-resident-any-member')) {
      $('toggle-resident-any-member').checked = Boolean(sr.resident_allow_any_bound_member);
    }
    $('input-resident-creator-id').value = sr.resident_creator_id || '';
    $('input-resident-creator-name').value = sr.resident_creator_name || '';

    renderSshKeyCards(d.ssh_public_keys || {});
  } catch (e) {
    showToast('加载系统配置失败: ' + e.message, true);
  }
}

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
  await loadGitlabOAuthStatus();
  const params = new URLSearchParams(window.location.search);
  if (params.get('gitlab_connected') === '1') {
    const who = state.gitlabOAuth.user ? `@${state.gitlabOAuth.user.username}` : '';
    showToast(
      state.isAdmin
        ? (who ? `已关联 GitLab 真实审核身份：${who}` : 'GitLab 审核身份关联成功')
        : (who ? `已使用 GitLab 账号 ${who} 登录研发协同工作台` : 'GitLab 登录成功')
    );
    window.history.replaceState({}, '', window.location.pathname + window.location.hash);
  } else if (params.get('gitlab_error')) {
    showToast('GitLab 授权已取消或失败: ' + params.get('gitlab_error'), true);
    window.history.replaceState({}, '', window.location.pathname + window.location.hash);
  }
  const hashTab = window.location.hash.replace(/^#/, '');
  if (hashTab && $(hashTab)?.classList.contains('tab-panel') && (state.isAdmin || !ADMIN_ONLY_TABS.has(hashTab))) {
    await loadOverview();
    switchTab(hashTab);
  } else if (!state.isAdmin) {
    await loadOverview();
    switchTab('tab-tasks');
  } else {
    loadOverview();
  }
})();
