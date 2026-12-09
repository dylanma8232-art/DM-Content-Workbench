/* Automatic & one-click Git repository update controls for local workbench. */
(() => {
  'use strict';

  const card = byId('autoUpdateCard');
  const modeSelect = byId('autoUpdateMode');
  const checkBtn = byId('autoUpdateCheckBtn');
  const applyBtn = byId('autoUpdateApplyBtn');
  const versionText = byId('autoUpdateVersion');
  const statusText = byId('autoUpdateStatus');
  if (!card || !modeSelect || !checkBtn || !applyBtn) return;

  let sidebarBadge = null;

  function ensureSidebarLight() {
    if (sidebarBadge) return sidebarBadge;
    const lights = document.querySelector('.topRight .lights');
    if (!lights) return null;
    sidebarBadge = document.createElement('button');
    sidebarBadge.type = 'button';
    sidebarBadge.id = 'headerUpdateBtn';
    sidebarBadge.className = 'light warn';
    sidebarBadge.hidden = true;
    sidebarBadge.title = '仓库有新版本代码，点击查看并更新';
    sidebarBadge.addEventListener('click', () => {
      if (typeof openConfigSection === 'function') openConfigSection('autoUpdateCard');
    });
    lights.prepend(sidebarBadge);
    return sidebarBadge;
  }

  function render(data) {
    if (!data) return;
    if (data.mode && modeSelect.value !== data.mode) {
      modeSelect.value = data.mode;
    }
    modeSelect.disabled = !data.supported;
    modeSelect.dataset.keepDisabled = modeSelect.disabled ? '1' : '';
    checkBtn.disabled = !data.supported;
    checkBtn.dataset.keepDisabled = checkBtn.disabled ? '1' : '';
    applyBtn.hidden = !data.update_available;
    applyBtn.disabled = !data.supported || !data.update_available || !data.clean_worktree;
    applyBtn.dataset.keepDisabled = applyBtn.disabled ? '1' : '';

    const loc = data.local_commit;
    if (loc) {
      versionText.textContent = `当前本地版本：${loc.short_sha} · ${loc.subject}（${loc.date}）`;
    } else {
      versionText.textContent = data.reason || '当前目录未绑定 Git 仓库';
    }

    const parts = [];
    if (data.last_message) parts.push(data.last_message);
    if (data.last_checked_at) parts.push(`上次检查：${data.last_checked_at}`);
    if (!data.clean_worktree) parts.push('检测到本地代码文件有未提交改动，自动覆盖已暂停保护');
    statusText.textContent = parts.join(' ｜ ');

    const badge = ensureSidebarLight();
    if (badge) {
      if (data.update_available) {
        badge.textContent = `发现更新 (+${data.behind_count})`;
        badge.hidden = false;
      } else {
        badge.hidden = true;
      }
    }
  }

  async function refreshStatus() {
    try {
      const data = await api('/api/system/update');
      render(data);
    } catch {
      /* Ignore silently on non-local restricted viewers */
    }
  }

  modeSelect.addEventListener('change', handle(async () => {
    const data = await api('/api/system/update/settings', 'PUT', {mode: modeSelect.value});
    render(data);
    notify('自动更新策略已保存', 'ok');
  }));

  checkBtn.addEventListener('click', handle(async () => {
    statusText.textContent = '正在连接 GitHub 检查最新提交…';
    const data = await api('/api/system/update/check', 'POST');
    render(data);
    notify(data.update_available ? `发现 ${data.behind_count} 个新提交，可立即更新` : '当前已是最新代码', data.update_available ? 'info' : 'ok');
  }));

  applyBtn.addEventListener('click', handle(async () => {
    statusText.textContent = '正在拉取最新仓库代码并检查运行依赖…';
    const data = await api('/api/system/update/apply', 'POST');
    render(data);
    if (data.restarting) {
      statusText.textContent = '新代码已拉取完成，正在平滑重启本地工作台服务…';
      notify('更新完成，正在自动重启并刷新页面…', 'ok');
      const deadline = Date.now() + 15000;
      const poll = async () => {
        await new Promise(r => setTimeout(r, 1400));
        while (Date.now() < deadline) {
          try {
            const resp = await fetch('/health', {cache: 'no-store'});
            if (resp.ok) {
              location.reload();
              return;
            }
          } catch {}
          await new Promise(r => setTimeout(r, 600));
        }
        statusText.textContent = '代码已更新，请手动刷新页面查看最新版本。';
      };
      poll();
    } else if (data.updated) {
      notify('仓库代码已拉取至最新版本（重启工作台后完全生效）', 'ok');
    } else {
      notify('当前已是最新代码', 'ok');
    }
  }));

  window.workbenchUpdater = {load: refreshStatus};
  setTimeout(refreshStatus, 800);
})();
