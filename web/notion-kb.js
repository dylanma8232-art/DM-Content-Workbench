/* Optional Notion Database sync for collected works and shortlisted/locked topics. */
(() => {
  'use strict';

  const section = byId('notionKbPanel');
  const form = byId('notionKbForm');
  const statusEl = byId('notionKbStatus');
  const statsEl = byId('notionKbStats');
  if (!section || !form) return;

  let loadRev = 0;

  function endpoint() {
    return '/api/projects/' + projectId + '/notion-kb';
  }

  function renderState(data) {
    const f = form.elements;
    f.materials_database.value = data.materials_database || '';
    f.topics_database.value = data.topics_database || '';
    f.auto_sync_materials.checked = Boolean(data.auto_sync_materials);
    f.auto_sync_topics.checked = Boolean(data.auto_sync_topics);
    f.token.value = '';
    f.token.placeholder = data.token_saved
      ? '已保存集成密钥（留空保持不变，输入新密钥可替换）'
      : '粘贴 Notion Internal Integration Secret（ntn_… 或 secret_…）';

    const configured = Boolean(data.materials_database || data.topics_database);
    for (const id of ['notionKbCheckBtn', 'notionKbSyncMatBtn', 'notionKbSyncTopBtn']) {
      const btn = byId(id);
      if (btn) btn.disabled = !configured;
    }
    if (statsEl) {
      statsEl.textContent = configured
        ? `当前项目累计已写入 Notion：采集记录 ${data.materials_synced || 0} 条 · 选题包 ${data.topics_synced || 0} 个`
        : '可选功能：默认所有数据已保存在本机 SQLite（也可在「本机数据保存」切换任意硬盘文件夹）。若想把 Notion 当数据库，填写下方即可。';
    }
    if (statusEl) {
      statusEl.textContent = data.last_status || (configured ? '配置已保存，可点「检测并初始化字段」验证权限。' : '');
    }
  }

  async function loadNotionKb() {
    const pid = projectId;
    const rev = ++loadRev;
    try {
      const data = await api(endpoint());
      if (pid === projectId && rev === loadRev) renderState(data);
    } catch (err) {
      if (statusEl && pid === projectId) statusEl.textContent = err.message;
    }
  }

  form.onsubmit = handle(async () => {
    const pid = projectId;
    const f = form.elements;
    const payload = {
      materials_database: f.materials_database.value.trim(),
      topics_database: f.topics_database.value.trim(),
      auto_sync_materials: f.auto_sync_materials.checked,
      auto_sync_topics: f.auto_sync_topics.checked,
      token: f.token.value.trim() || null
    };
    const saved = await api(endpoint(), 'PUT', payload);
    if (pid === projectId) {
      renderState(saved);
      notify('Notion 数据库同步设置已保存', 'ok');
    }
  });

  if (byId('notionKbCheckBtn')) {
    byId('notionKbCheckBtn').onclick = handle(async () => {
      const pid = projectId;
      statusEl.textContent = '正在连接 Notion 并核对数据库属性列…';
      const res = await api(endpoint() + '/check', 'POST');
      if (pid === projectId) {
        statusEl.textContent = res.message;
        notify(res.message, 'ok');
      }
    });
  }

  if (byId('notionKbSyncMatBtn')) {
    byId('notionKbSyncMatBtn').onclick = handle(async () => {
      const pid = projectId;
      statusEl.textContent = '正在向 Notion 同步采集素材与评论…';
      const res = await api(endpoint() + '/sync-materials', 'POST');
      if (pid === projectId) {
        await loadNotionKb();
        statusEl.textContent = res.message;
        notify(res.message, 'ok');
      }
    });
  }

  if (byId('notionKbSyncTopBtn')) {
    byId('notionKbSyncTopBtn').onclick = handle(async () => {
      const pid = projectId;
      statusEl.textContent = '正在向 Notion 同步今日选题包…';
      const res = await api(endpoint() + '/sync-topics', 'POST');
      if (pid === projectId) {
        await loadNotionKb();
        statusEl.textContent = res.message;
        notify(res.message, 'ok');
      }
    });
  }

  window.notionKbSettings = {load: loadNotionKb};
})();
