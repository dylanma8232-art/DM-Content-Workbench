function createOnlineSourceEditor({byId, element, api, handle, notify, historyList, getProjectId, getNavigationVersion, openRun}) {
  const sourceKindNames = {rss: 'RSS / Atom', web: '公开网页', api: 'JSON API', notion: 'Notion 库'};

  const sourceKindSpecs = {
    rss: {
      label: '订阅源 HTTPS 地址',
      placeholder: 'https://example.com/feed.xml',
      guide: '填写公开可访问的 HTTPS RSS 或 Atom 订阅链接，系统会自动解析文章标题、全文/摘要与发布链接，并按内容哈希去重。'
    },
    web: {
      label: '目标网页 HTTPS 地址',
      placeholder: 'https://example.com/articles/post-1',
      guide: '填写公开 HTTPS 文章或公告网页地址，自动剥离脚本、导航栏与页脚，提取干净正文入库；支持定时监测页面内容更新。'
    },
    api: {
      label: 'JSON API 接口 HTTPS 地址',
      placeholder: 'https://api.example.com/v1/articles',
      guide: '填写返回 JSON 记录的 HTTPS 接口。支持嵌套数组路径（如 data.items），最多连续读取 10 页。需要 Bearer 令牌时，先到「配置 → 授权与接口凭据」保存密钥，再在这里填写凭据名称。'
    },
    notion: {
      label: '已授权的 Notion 数据库 ID 或链接',
      placeholder: '粘贴 Notion Database 链接或 32 位 ID',
      guide: '可直接使用「线上资料库」里的 Notion 连接。这里是旧版定时来源入口，授权可在「配置 → 授权与接口凭据」保存，不需要修改配置文件。'
    }
  };

  let editingSource = null;
  const projectSourceDrafts = new Map();
  let sourceChanged = false;

  function selectSourceKind(kind) {
    invalidateSourcePreview();
    const select = byId('source').elements.kind;
    select.value = kind;
    document.querySelectorAll('#sourceKindCards .kindCard').forEach(card => {
      card.classList.toggle('active', card.dataset.kind === kind);
    });
    const spec = sourceKindSpecs[kind] || sourceKindSpecs.rss;
    byId('sourceAddressLabel').textContent = spec.label;
    byId('source').elements.address.placeholder = spec.placeholder;
    byId('sourceKindGuide').textContent = spec.guide;
    byId('notionFields').hidden = !['notion', 'api'].includes(kind);
    byId('apiFields').hidden = kind !== 'api';
    byId('source').elements.title_field.value = kind === 'notion' ? 'Name' : 'title';
    byId('source').elements.body_field.value = kind === 'notion' ? 'Body' : 'body';
  }

  document.querySelectorAll('#sourceKindCards .kindCard').forEach(card => {
    card.onclick = () => { selectSourceKind(card.dataset.kind); sourceChanged = true; };
  });
  byId('source').elements.kind.onchange = event => selectSourceKind(event.target.value);

  function sourceValues() {
    const values = Object.fromEntries(new FormData(byId('source')));
    return {...values, minutes: Number(values.minutes), project_id: getProjectId()};
  }

  let sourcePreviewVersion = 0;
  function invalidateSourcePreview() {
    ++sourcePreviewVersion;
    byId('sourcePreview').textContent = '';
    byId('source').querySelector('[aria-invalid="true"]')?.removeAttribute('aria-invalid');
  }
  for (const eventName of ['input', 'change']) {
    byId('source').addEventListener(eventName, () => { sourceChanged = true; invalidateSourcePreview(); });
  }

  byId('previewSource').onclick = handle(async () => {
    if (!byId('source').reportValidity()) return;
    invalidateSourcePreview();
    const revision = sourcePreviewVersion;
    const values = sourceValues();
    const current = () => revision === sourcePreviewVersion && values.project_id === getProjectId();
    byId('sourcePreview').textContent = '正在试采…';
    let preview;
    try {
      preview = await api('/api/sources/preview', 'POST', values);
    } catch (error) {
      if (!current()) return;
      byId('sourcePreview').textContent = '试采失败：' + error.message;
      const fields = byId('source').elements;
      const fieldErrors = [
        [/下一页/, 'next_path'], [/记录路径/, 'records_path'], [/ID 字段|稳定 ID/, 'id_field'],
        [/正文/, 'body_field'], [/授权变量|凭据名称/, 'token_alias'], [/地址|HTTPS/, 'address']
      ];
      const match = fieldErrors.find(([pattern]) => pattern.test(error.message));
      const field = match && fields[match[1]];
      if (field && field.offsetWidth) {
        field.setAttribute('aria-invalid', 'true');
        field.focus();
      }
      return;
    }
    if (!current()) return;
    byId('sourcePreview').textContent = [
      '试采成功 · 共读取 ' + preview.count + ' 条记录（预览前 ' + preview.sample.length + ' 条）：',
      ...preview.sample.map(row => '• ' + row.title + ' — ' + row.body.slice(0, 120))
    ].join('\n');
  });

  function setEditingSource(id) {
    editingSource = id;
    byId('saveSource').textContent = id == null ? '保存并添加采集源' : '保存来源修改';
    byId('cancelSourceEdit').hidden = id == null;
  }

  function resetSourceEditor() {
    setEditingSource(null);
    sourceChanged = false;
    byId('source').reset();
    selectSourceKind('rss');
  }
  byId('cancelSourceEdit').onclick=resetSourceEditor;
  byId('source').onsubmit = handle(async () => {
    const id=getProjectId();
    await api(editingSource ? '/api/sources/'+editingSource : '/api/sources', editingSource ? 'PUT' : 'POST', sourceValues());
    if (getProjectId()!==id) return;
    resetSourceEditor();
    await showSources();
    notify('在线采集源已保存，可点击「立即刷新」拉取首批数据', 'ok');
  });

  async function showSources() {
    const requestedProject = getProjectId();
    const rows = await api('/api/sources?project_id=' + requestedProject);
    if (requestedProject !== getProjectId()) return;
    const list = byId('sources');
    list.replaceChildren();
    if (!rows.length) {
      list.append(element('p', '当前项目尚未添加在线采集源。在下方选择 RSS、公开网页、JSON API 或 Notion 数据库即可试采接入。', 'cardHint'));
      return;
    }
    for (const row of rows) {
      const section = element('section', '', 'sourceItem');
      section.dataset.sourceId = row.id;
      const head = element('div', '', 'sourceItemHead');
      const titleWrap = element('div', '', 'sourceItemTitle');
      titleWrap.append(
        element('h3', row.name),
        ...(row.platform ? [element('span', row.platform, 'badge')] : []),
        element('span', sourceKindNames[row.kind] || row.kind, 'badge accent')
      );
      head.append(
        titleWrap,
        element('span', row.minutes > 0 ? '每 ' + row.minutes + ' 分钟自动抓取' : '仅手动刷新', 'badge ' + (row.minutes > 0 ? 'ok' : ''))
      );
      section.append(head);
      if (row.address) section.append(element('span', row.address, 'sourceAddress'));
      section.append(element('p', '最近状态：' + row.status, 'sourceStatus'));

      const controls = element('div', '', 'sourceControls');
      const edit = element('button','修改来源连接','ghost'); edit.type='button';
      edit.onclick=()=>{
        sourceChanged=false;
        setEditingSource(row.id);
        selectSourceKind(row.kind);
        for (const key of ['name','kind','address','minutes','platform','title_field','body_field','records_path','id_field','next_path','token_alias']) {
          const field=byId('source').elements[key];if(field)field.value=row[key]??'';
        }
        byId('sourcePreview').textContent='正在修改「'+row.name+'」。历史素材保留，新的配置用于后续采集。';
        byId('source').scrollIntoView({block:'start'});byId('source').elements.name.focus({preventScroll:true});
      };
      const remove=element('button','移除来源','ghost');remove.type='button';
      remove.onclick=handle(async()=>{
        if(!window.confirm('移除「'+row.name+'」的采集配置？已经导入的素材和稿件会保留。'))return;
        await api('/api/sources/'+row.id+'?project_id='+requestedProject,'DELETE');
        if(getProjectId()===requestedProject){if(editingSource===row.id)resetSourceEditor();await showSources();}
      });
      const refreshBtn = element('button', '立即刷新抓取', 'secondary');
      refreshBtn.type = 'button';
      refreshBtn.onclick = handle(async () => {
        const version = getNavigationVersion();
        try {
          const result = await api('/api/sources/' + row.id + '/refresh', 'POST', {});
          if (version !== getNavigationVersion() || getProjectId() !== requestedProject || byId('channels').hidden || byId('sourcesCard').hidden) return;
          if (result.run) await openRun(result.run);
          else notify('刷新完成：' + result.status, 'ok');
        } finally {
          if (getProjectId() === requestedProject) await Promise.all([showSources(), historyList()]);
        }
      });

      controls.append(refreshBtn,edit,remove);
      section.append(controls);
      list.append(section);
    }
  }

  function preserveDraft(projectName) {
    if (sourceChanged && window.confirm('保留「' + projectName + '」未保存的来源配置？切回此项目后可继续编辑。取消将放弃这些修改。')) {
      projectSourceDrafts.set(getProjectId(), {id: editingSource, fields: Object.fromEntries(new FormData(byId('source')))});
    }
  }

  function restoreDraft(id) {
    resetSourceEditor();
    const sourceDraft = projectSourceDrafts.get(id);
    if (sourceDraft) {
      setEditingSource(sourceDraft.id);
      selectSourceKind(sourceDraft.fields.kind);
      for (const [key, value] of Object.entries(sourceDraft.fields)) byId('source').elements[key].value = value;
      projectSourceDrafts.delete(id);
      sourceChanged = true;
    }
  }

  selectSourceKind('rss');
  return {selectKind: selectSourceKind, reset: resetSourceEditor, refresh: showSources, preserveDraft, restoreDraft};
}
