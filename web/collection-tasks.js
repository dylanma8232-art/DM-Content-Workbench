(() => {
  const form = byId('collectionTaskForm');
  const fields = form.elements;
  const list = byId('taskList');
  const notice = byId('taskNotice');
  function getLaneDefs() {
    const s = typeof currentProject === 'function' ? (currentProject()?.settings || {}) : {};
    const niche = (s.niche_name || '').trim();
    const hintWord = niche || '你所在赛道';
    return {
      peer: {
        label: '同赛道对标账号',
        mode: 'account', limit: 15, comments: 20,
        desc: '近几天有热度的图文帖和视频帖，看赞藏评转可见数据与评论区读者卡在哪',
        example: `粘贴「${hintWord}」对标博主主页链接或 @账号名`
      },
      trend: {
        label: '站内热议话题',
        mode: 'topic', limit: 20, comments: 20,
        desc: '用户正在讨论追问的话题图文与视频（排除纯官方新闻发布），必看评论区争议与跟帖痛点',
        example: `输入「${hintWord}」近期大家正在讨论或追问的话题关键词`
      },
      own: {
        label: '本号读者提问',
        mode: 'account', limit: 15, comments: 20,
        desc: '本号已发图文与视频下评论区读者已经在追问的问题，优先排入选题',
        example: '粘贴你自己的平台账号主页链接或 @账号名'
      },
      ai_material: {
        label: '领域实用素材',
        mode: 'topic', limit: 20, comments: 20,
        desc: '与你所在赛道相关的实用案例、实物测评、方法拆解等图文与视频素材及评论反馈',
        example: `输入「${hintWord}」相关的实用案例、测评或方法拆解关键词`
      }
    };
  }
  function laneLabels() {
    return {peer: '同赛道对标账号', trend: '站内热议话题', own: '本号读者提问', ai_material: '领域实用素材'};
  }
  function laneField(initial) {
    const label = element('label', '采集维度归类');
    const select = element('select');
    select.name = 'signal_lane';
    if (!initial) select.add(new Option('按任务类型自动匹配（账号归对标账号线，话题归站内热议线）', ''));
    for (const [value, name] of Object.entries(laneLabels())) select.add(new Option(name, value));
    select.value = initial || '';
    label.append(select);
    return label;
  }
  const laneBox = laneField();
  form.querySelector('.taskOptions').before(laneBox);
  const strategyPanel = element('section', '', 'laneStrategyPanel');
  strategyPanel.setAttribute('aria-label', '四维采集策略选择');
  const strategyHead = element('div', '', 'laneStrategyHead');
  const strategyTitleGroup = element('div');
  const strategyTitle = element('strong', '四个固定采集维度');
  const strategySub = element('small', ' · 图文与视频均读标题、正文/识字/转写、可见数据与评论');
  strategyTitleGroup.append(strategyTitle, strategySub);
  const customLaneBtn = element('button', '设置项目赛道', 'ghost');
  customLaneBtn.type = 'button';
  customLaneBtn.onclick = handle(() => openConfigSection('laneConfig'));
  const notionMatBtn = element('button', '同步采集到 Notion', 'ghost');
  notionMatBtn.type = 'button';
  notionMatBtn.onclick = handle(async () => {
    try {
      const res = await api('/api/projects/' + projectId + '/notion-kb/sync-materials', 'POST');
      if (typeof notify === 'function') notify(res.message, 'ok');
    } catch (err) {
      if (String(err.message || '').includes('数据库链接') || String(err.message || '').includes('Notion 集成密钥')) {
        if (typeof notify === 'function') notify('请先配置 Notion 数据库链接与密钥，已为你打开设置页。', 'info');
        await openConfigSection('notionKbPanel');
      } else throw err;
    }
  });
  const headActions = element('div', '', 'formActions');
  headActions.append(notionMatBtn, customLaneBtn);
  strategyHead.append(strategyTitleGroup, headActions);
  const strategyPills = element('div', '', 'laneStrategyPills');
  const strategySpec = element('p', '', 'laneStrategySpec');
  function syncStrategySpec(activeKey) {
    const defs = getLaneDefs();
    const key = activeKey || fields.signal_lane.value || (fields.mode.value === 'account' ? 'peer' : 'trend');
    const spec = defs[key] || defs.trend;
    for (const btn of strategyPills.querySelectorAll('button')) {
      const active = btn.dataset.lane === key;
      btn.setAttribute('aria-pressed', String(active));
      btn.classList.toggle('isActive', active);
    }
    strategySpec.replaceChildren(
      element('strong', spec.label + '：'),
      document.createTextNode(spec.desc + '（无论图文还是视频均完整读取标题、内容与评论）。')
    );
  }
  function syncLaneUI() {
    const s = typeof currentProject === 'function' ? (currentProject()?.settings || {}) : {};
    const niche = (s.niche_name || '').trim();
    strategyTitle.textContent = niche ? `第 2 步 · 勾选采集路线（支持多选 1～4 条）· 赛道「${niche}」` : '第 2 步 · 勾选要开启的采集路线（支持多选 1～4 条）';
    syncStrategySpec();
  }
  const laneChecks = new Map();
  const laneTargets = new Map();
  for (const [key, specInit] of Object.entries(getLaneDefs())) {
    const card = element('div', '', 'laneCard');
    const head = element('label', '', 'laneCardHead');
    const box = element('input'); box.type = 'checkbox'; box.dataset.lane = key;
    const modeBadge = element('small', specInit.mode === 'topic' ? '按关键词搜' : '按账号主页', 'laneModeBadge');
    head.append(box, element('strong', specInit.label), modeBadge);
    const target = element('label', specInit.mode === 'topic' ? '话题关键词（多个用逗号或换行分隔）' : '账号名或主页链接（多个用逗号或换行分隔）', 'laneTargets');
    const area = element('textarea'); area.rows = 2; area.placeholder = specInit.example; area.dataset.laneTarget = key;
    target.append(area); target.hidden = true;
    card.append(head, element('p', specInit.desc, 'laneCardDesc'), target);
    box.onchange = () => { target.hidden = !box.checked; card.classList.toggle('isActive', box.checked); updateBatchMode(); };
    laneChecks.set(key, box); laneTargets.set(key, area);
    strategyPills.append(card);
  }
  const selectAllLanesBtn = element('button', '全选 4 条路线', 'ghost');
  selectAllLanesBtn.type = 'button';
  selectAllLanesBtn.onclick = () => {
    const allChecked = selectedLanes().length === laneChecks.size;
    for (const [, box] of laneChecks) {
      box.checked = !allChecked;
      box.onchange();
    }
    selectAllLanesBtn.textContent = !allChecked ? '清空勾选（切回单条模式）' : '全选 4 条路线';
  };
  headActions.prepend(selectAllLanesBtn);

  const batchBtn = element('button', '批量创建所选路线的采集任务', 'primary');
  batchBtn.type = 'button'; batchBtn.hidden = true; batchBtn.id = 'batchAddTasks';
  const batchHint = element('p', '', 'fieldHelp'); batchHint.hidden = true;
  function selectedLanes() { return [...laneChecks].filter(([, box]) => box.checked).map(([key]) => key); }
  function updateBatchMode() {
    const count = selectedLanes().length;
    const on = count > 0;
    for (const node of [fields.query.closest('label'), fields.mode[0]?.closest('fieldset'), laneBox]) if (node) node.hidden = on;
    const submit = form.querySelector('button[type=submit]');
    submit.hidden = on; batchBtn.hidden = !on; batchHint.hidden = !on;
    selectAllLanesBtn.textContent = count === laneChecks.size ? '清空勾选（切回单条模式）' : '全选 4 条路线';
    batchBtn.textContent = on ? `批量创建所选 ${count} 条路线的采集任务` : '批量创建所选路线的采集任务';
    batchHint.textContent = on ? `已勾选 ${count} 条路线：在每条路线卡片内填好关键词或账号（可填多个），点击上方按钮一次全部创建。` : '';
  }
  fields.signal_lane.addEventListener('change', () => syncStrategySpec(fields.signal_lane.value));
  const platformFieldset = form.querySelector('.platformField');
  const platformLegend = platformFieldset?.querySelector('legend');
  if (platformLegend) platformLegend.textContent = '第 1 步 · 选择内容平台';
  strategyTitle.textContent = '第 2 步 · 勾选要开启的采集路线（支持多选 1～4 条）';
  strategyPanel.append(strategyHead, strategyPills, strategySpec);
  if (platformFieldset) platformFieldset.after(strategyPanel);
  else form.prepend(strategyPanel);
  form.querySelector('button[type=submit]').after(batchBtn, batchHint);
  const platformNames = [['xiaohongshu', '小红书'], ['bilibili', 'B站'], ['douyin', '抖音'], ['instagram', 'Instagram'], ['tiktok', 'TikTok'], ['x', 'X']];
  let session;

  function current(ctx) {
    return session === ctx && ctx.project === projectId && !byId('channels').hidden;
  }

  function updateQueryLabel() {
    const topic = fields.mode.value === 'topic';
    byId('taskQueryLabel').textContent = topic ? '话题关键词' : '来源作者账号或主页链接';
    const examples = {instagram: '账号名，例如 @instagram', tiktok: '账号名，例如 @tiktok', x: '账号名，例如 @nasa', bilibili: 'UP 主 UID 或 space.bilibili.com 主页', douyin: '粘贴 www.douyin.com/user/… 主页', xiaohongshu: '粘贴小红书 user/profile/… 主页'};
    fields.query.placeholder = topic ? '例如 手机摄影教程、家常快手菜、数码横评、实用工具' : examples[fields.platform.value] || '填写账号标识或官方主页';
    fields.query.setCustomValidity('');
  }

  function assistantReady() {
    const local = location.protocol === 'http:' && ['localhost', '127.0.0.1'].includes(location.hostname);
    if (local && document.documentElement.dataset.dmCollectExtension === '1') return true;
    const guide = byId('collectionGuide');
      guide.open = true;
    notice.textContent = local ? '未检测到采集助手。请按安装步骤加载扩展，刷新工作台后再继续。' : '请在运行工作台的电脑上，通过 HTTP localhost 或 127.0.0.1 打开同一工作台，再继续此任务。';
    guide.querySelector('summary').focus();
    return false;
  }

  function button(text, action, className = 'secondary') {
    const control = element('button', text, className);
    control.type = 'button';
    control.onclick = action;
    return control;
  }

  function settingsForm(ctx, task) {
    const draft = ctx.edit;
    const editor = element('form');
    editor.setAttribute('aria-label', `修改「${task.query}」采集设置`);
    const collector = element('label', '采集账号备注（选填）');
    const labelInput = element('input');
    Object.assign(labelInput, {name: 'collector_label', value: draft.collector_label, maxLength: 256, disabled: ctx.busy.has(task.id)});
    labelInput.oninput = () => { draft.collector_label = labelInput.value; };
    collector.append(labelInput);
    editor.append(collector);
    const lane = laneField(draft.signal_lane);
    const select = lane.querySelector('select');
    select.disabled = ctx.busy.has(task.id);
    select.onchange = () => { draft.signal_lane = select.value; };
    editor.append(lane);
    for (const [key, label, min, max] of [['limit', '每次最多采集（条）', 1, 50], ['comment_limit', '每件作品评论上限（0 为关闭）', 0, 20], ['minutes', '更新周期（分钟，0 为手动）', 0, 43200]]) {
      const field = element('label', label);
      const input = element('input');
      Object.assign(input, {name: key, type: 'number', min, max, required: true, value: draft[key]});
      input.disabled = ctx.busy.has(task.id);
      input.oninput = () => { draft[key] = input.value; };
      field.append(input); editor.append(field);
    }
    editor.append(element('p', '修改关键词、账号或平台，请在上方添加新任务；旧任务可改为手动采集，历史素材可继续查看。更改条数或周期后，已打开的浏览器采集需重新发起。', 'fieldHelp'));
    const save = element('button', '保存采集设置', 'primary');
    save.type = 'submit';
    const cancel = button('取消修改', () => { ctx.edit = null; render(ctx); }, 'ghost');
    save.disabled = cancel.disabled = ctx.busy.has(task.id);
    editor.append(save, cancel);
    editor.onsubmit = async event => {
      event.preventDefault();
      if (!current(ctx) || ctx.busy.has(task.id)) return;
      ctx.busy.add(task.id); render(ctx);
      try {
        const updated = await api(`${ctx.path}/${task.id}`, 'PUT', {limit: Number(draft.limit), comment_limit: Number(draft.comment_limit), minutes: Number(draft.minutes), collector_label: draft.collector_label.trim(), signal_lane: draft.signal_lane});
        if (!current(ctx)) return;
        ctx.tasks = ctx.tasks.map(row => row.id === updated.id ? updated : row);
        ctx.edit = null;
        notice.textContent = '采集设置已保存，历史批次可继续查看。';
        await refresh(ctx);
      } catch (error) {
        if (current(ctx)) notice.textContent = error.message;
      } finally {
        ctx.busy.delete(task.id);
        if (current(ctx)) render(ctx);
      }
    };
    return editor;
  }

  function authorDiscovery(ctx, task) {
    const panel = element('details', '', 'taskDiscovery');
    const summary = element('summary', '发现竞品候选作者');
    const results = element('div');
    results.setAttribute('aria-live', 'polite');
    panel.append(summary, element('p', '仅统计本话题已收录的作品，按去重作品数显示前 20 位。只有昵称时，同名作者可能合并，请到原作核对身份。', 'fieldHelp'), results);
    panel.open = ctx.discoveryId === task.id;
    panel.ontoggle = async () => {
      if (!current(ctx) || !panel.isConnected) return;
      if (!panel.open) {
        if (ctx.discoveryId === task.id) ctx.discoveryId = null;
        return;
      }
      ctx.discoveryId = task.id;
      results.textContent = '正在读取已收录作品…';
      try {
        const data = await api(ctx.path + '/' + task.id + '/authors');
        if (!current(ctx) || !panel.isConnected || !panel.open) return;
        results.replaceChildren();
        if (!data.total) results.textContent = '暂无可识别的作者。完成话题采集后，可在这里查看候选。';
        for (const candidate of data.authors) {
          const row = element('div', '', 'taskCandidate');
          const sample = element('a', candidate.title || '查看原作');
          Object.assign(sample, {href: candidate.url, target: '_blank', rel: 'noopener noreferrer'});
          row.append(element('strong', candidate.author + ' · ' + candidate.count + ' 部作品'), sample);
          row.append(element('p', '推荐依据：在话题「' + task.query + '」的已收录样本中出现 ' + candidate.count + ' 部不同作品。按作品数排序，点击原作可核对是否同赛道。'));
          if (candidate.task_id) {
            row.append(button('查看已有账号任务', () => window.collectionTasks.focusTask(candidate.task_id), 'ghost'));
          } else {
            row.append(button('填写账号跟踪任务', () => {
              if (!current(ctx) || ctx.creating) return;
              for (const [, box] of laneChecks) box.checked = false;
              updateBatchMode();
              fields.platform.value = task.platform;
              fields.mode.value = 'account';
              fields.signal_lane.value = 'peer';
              fields.query.value = candidate.query;
              syncPlatformPicker(form);
              updateQueryLabel();
              notice.textContent = candidate.query ? '已从原作链接填入账号标识。核对后点击「添加采集任务」。' :
                '已选好平台。请从「' + candidate.author + '」的原作核对账号标识或复制作者主页，再添加任务。';
              fields.query.focus();
            }, 'secondary'));
          }
          results.append(row);
        }
      } catch (error) {
        results.textContent = '读取失败，请收起后重试。' + error.message;
      }
    };
    return panel;
  }

  function render(ctx) {
    const focused = document.activeElement;
    const taskId = focused.closest('#taskList article')?.dataset.taskId;
    const pagerFocus = focused.closest('#taskList nav') && focused.textContent;
    const lanes = laneLabels();
    syncLaneUI();
    list.replaceChildren();
    if (ctx.laneCounts) list.append(element('p', '项目采集任务 · ' + Object.entries(lanes).map(([id,name]) => name + ' ' + (ctx.laneCounts[id] || 0)).join(' · ')));
    if (!ctx.tasks.length) list.append(element('p', '当前项目还没有平台采集任务。', 'cardHint'));
    for (const task of ctx.tasks) {
      const row = element('article', '', 'sourceItem');
      row.dataset.taskId = task.id;
      const platform = platformNames.find(([id]) => id === task.platform)?.[1] || task.platform;
      const running = task.status === 'reading' && task.lease_until * 1000 > Date.now();
      const statuses = {ready: '等待采集', reading: running ? '正在提取与解析' : '上次执行已超时，可重新采集', browser: '需要平台登录或浏览器继续', completed: '本轮已完成', failed: '采集失败'};
      row.append(element('h3', `${platform} · ${task.mode === 'topic' ? '话题' : '来源作者'}：${task.query}`),
        element('p', task.collector_label ? '采集账号备注：' + task.collector_label : '采集账号：请在「独立采集浏览器」中登录采集小号（勿用发布主号）', 'cardHintInline'),
        element('p', `${task.mode === 'topic' ? '话题' : '账号'} · 每次最多 ${task.limit} 件作品 · 每件最多 ${task.comment_limit ?? 20} 条评论 · ${task.minutes ? (task.minutes % 60 ? `每 ${task.minutes} 分钟` : `每 ${task.minutes / 60} 小时`) : '手动采集'}`, 'cardHintInline'),
        element('p', `最近采集：${statuses[task.status] || '等待采集'}${task.message ? ' · ' + task.message : ''}`, 'sourceStatus'));
      const actions = element('div', '', 'formActions');
      row.append(element('p', '采集方向：' + (lanes[task.signal_lane] || task.signal_lane), 'cardHintInline'));
      const receipt = task.result;
      if (receipt?.received != null) row.append(element('p',
        `读取 ${receipt.received} · 本批收录 ${receipt.imported} · 来源新增 ${receipt.source_added} / 更新 ${receipt.source_updated} / 重复 ${receipt.source_duplicates ?? receipt.duplicates} · 跳过低质量 ${receipt.skipped_quality ?? 0} · 当前缺项 ${task.batch_partial}`, 'cardHintInline'));
      if (receipt?.coverage) {
        const counts = Object.entries(receipt.coverage).map(([part, value]) => part + ' ' + value.available + '/' + value.total + '（缺 ' + (value.total-value.available) + '）');
        if (counts.length) row.append(element('p', '本轮取得 / 适用素材数 · ' + counts.join(' · '), 'cardHintInline'));
      }
      if (receipt?.comment_feedback?.length) {
        const details = element('details');
        details.append(element('summary','查看每件作品的评论采集结果'));
        for (const work of receipt.comment_feedback) {
          details.append(element('p',work.title+' · '+work.count+'/'+work.limit+' 条评论'+(work.reason ? ' · '+work.reason : '')));
          if (work.new != null) details.append(element('p','本方向本轮去重实收 '+work.observed+' 条，其中首次收录 '+work.new+' 条，以前收过 '+work.seen+' 条。'));
        }
        row.append(details);
      }
      const needsBrowser = task.status === 'browser';
      if (task.minutes && task.due) {
        const schedule = needsBrowser ? '本轮等待你在扩展中确认。' : '下次计划采集：' + new Date(task.due * 1000).toLocaleString('zh-CN', {hour12:false}) + '（到期后请用扩展继续）';
        row.append(element('p', schedule, 'cardHintInline'));
      }
      const directRun = button('一键本机采集（免插件）', () => {
        if (current(ctx)) mutate(ctx, task, false, 'direct-collect');
      }, 'primary');
      directRun.dataset.operation = 'direct-collect';
      const run = button(needsBrowser ? '去登录并继续' : '立即采集', () => {
        if (!current(ctx)) return;
        if (needsBrowser) {
          if (!assistantReady()) return;
          window.postMessage({type: 'dm-collect-open', project: ctx.project, source: task.id}, location.origin);
          notice.textContent = '已请求打开平台页面。请核对当前登录账号，在目标页打开 DM 发布助手并确认采集。';
        } else mutate(ctx, task, false);
      }, 'secondary');
      const remove = button('删除任务', () => {
        if (current(ctx) && window.confirm(`删除「${task.query}」采集任务？`)) mutate(ctx, task, true);
      }, 'ghost');
      remove.disabled = run.disabled = directRun.disabled = ctx.busy.has(task.id) || running;
      run.dataset.operation = 'run';
      actions.append(directRun, run);
      if (task.last_run_id) {
        const retry = button('重新解析上一批素材', () => mutate(ctx, task, false, 'reprocess'), 'ghost');
        retry.disabled = ctx.busy.has(task.id) || running;
        retry.dataset.operation = 'reprocess';
        actions.append(retry);
      }
      const batch = task.run_id;
      if (batch) {
        actions.append(button('查看采集结果', () => {
          if (current(ctx)) window.openLibrary('materials', {run_id: batch});
        }, 'ghost'));
        actions.append(button('去选题库定题 →', () => {
          if (current(ctx)) byId('topicsNav')?.click();
        }, 'secondary'));
      }
      if (batch && task.batch_partial > 0) actions.append(button('查看缺项素材（' + task.batch_partial + '）', () => {
        if (current(ctx)) window.openLibrary('materials', {run_id: batch, partial_only: true});
      }, 'ghost'));
      const edit = button('修改采集设置', () => {
        ctx.edit = {id: task.id, limit: task.limit, comment_limit: task.comment_limit ?? 20, minutes: task.minutes, collector_label: task.collector_label || '', signal_lane: task.signal_lane};
        render(ctx);
        list.querySelector('form input')?.focus();
      }, 'ghost');
      edit.disabled = ctx.busy.has(task.id) || !!ctx.edit || task.lease_until * 1000 > Date.now();
      actions.append(edit, remove);
      row.append(actions);
      if (task.mode === 'topic') row.append(authorDiscovery(ctx, task));
      if (ctx.edit?.id === task.id) row.append(settingsForm(ctx, task));
      list.append(row);
      if (row.dataset.taskId === taskId) {
        const next = [...row.querySelectorAll('input,button')].find(control => control.tagName === focused.tagName &&
          (focused.name ? control.name === focused.name : control.textContent === focused.textContent));
        next?.focus({preventScroll:true});
      }
    }
    listPager(list, ctx.offset, ctx.total, offset => refresh(ctx, offset, null));
    if (pagerFocus) [...list.querySelectorAll('nav button:not(:disabled)')].find(control => control.textContent === pagerFocus)?.focus({preventScroll:true});
  }

  async function refresh(ctx, offset = ctx.offset || 0, taskId = ctx.edit?.id || document.activeElement.closest('#taskList article')?.dataset.taskId) {
    const version = ++ctx.version;
    try {
      const params = new URLSearchParams({limit:listPageSize, offset});
      if (taskId) params.set('task_id',taskId);
      const data = await api(ctx.path + '?' + params);
      if (!current(ctx) || ctx.version !== version) return;
      ctx.tasks = data.tasks;
      ctx.laneCounts = data.lane_counts;
      ctx.offset = data.offset;
      ctx.total = data.total;
      byId('refreshTasks').hidden = !ctx.tasks.length;
      if (ctx.edit && !ctx.tasks.some(task => task.id === ctx.edit.id)) ctx.edit = null;
      ctx.platforms = data.platforms;
      renderGuard(ctx, data);
      syncPlatformPicker(form);
      for (const control of form.querySelectorAll('[data-platform]')) {
        control.disabled = !ctx.platforms.some(item => item.id === control.dataset.platform);
      }
      updateQueryLabel();
      form.querySelector('button[type=submit]').disabled = ctx.creating || !ctx.platforms.length;
      render(ctx);
      if (notice.textContent === '正在加载任务…') notice.textContent = '';
    } catch (error) {
      if (current(ctx) && ctx.version === version) {
        byId('refreshTasks').hidden = false;
        notice.textContent = `任务加载失败：${error.message}。请刷新任务重试。`;
      }
    }
  }

  async function mutate(ctx, task, deleting, operation = 'run') {
    if (!current(ctx) || ctx.busy.has(task.id)) return;
    ctx.busy.add(task.id);
    notice.textContent = deleting
      ? '正在删除任务…'
      : operation === 'reprocess'
        ? '正在补齐已采素材的解析，原素材会保留。'
        : operation === 'direct-collect'
          ? '正在本机直接采集并解析作品与评论（约 5～25 秒），请稍候…'
          : '正在准备本轮扩展采集…';
    render(ctx);
    const path = `${ctx.path}/${encodeURIComponent(task.id)}`;
    try {
      const result = await api(deleting ? path : `${path}/${operation}`, deleting ? 'DELETE' : 'POST');
      if (!current(ctx)) return;
      if (deleting) notice.textContent = '任务已删除。';
      else if (result.in_progress || result.login_required) notice.textContent = result.message;
      else if (result.browser) {
        notice.textContent = '请点击本任务的「去登录并继续」，然后在目标页用扩展确认采集；或直接点「一键本机采集（免插件）」。';
      } else {
        task.run_id = result.run_id;
        task.batch_partial = result.batch_partial;
        render(ctx);
        if (typeof refreshNavigationCounts === 'function') refreshNavigationCounts(ctx.project);
        const quality = result.batch_partial == null ? '' : `本批解析有缺项 ${result.batch_partial} 条。`;
        const imported = result.imported ?? (result.added ?? 0) + (result.updated ?? 0);
        const duplicates = result.source_duplicates ?? result.duplicates ?? 0;
        notice.textContent = `采集完成！本批收录 ${imported} 条，跳过重复 ${duplicates} 条${result.skipped_quality != null ? '，跳过低质量 '+result.skipped_quality+' 条' : ''}。${quality}${result.run_id ? ' 已自动生成候选选题，可点「去选题库定题 →」直接写稿！' : ' 本次未生成新批次。'}`;
      }
      await refresh(ctx);
    } catch (error) {
      if (current(ctx)) notice.textContent = error.message;
    } finally {
      ctx.busy.delete(task.id);
      if (current(ctx)) render(ctx);
    }
  }

  form.querySelectorAll('[name=mode]').forEach(input => input.onchange = () => { updateQueryLabel(); syncStrategySpec(); });
  fields.platform.onchange = updateQueryLabel;
  syncStrategySpec();
  fields.query.oninput = () => fields.query.setCustomValidity('');
  form.onsubmit = async event => {
    event.preventDefault();
    const ctx = session;
    if (!ctx || !current(ctx) || ctx.creating) return;
    const query = fields.query.value.trim();
    if (!query) {
      fields.query.setCustomValidity('请输入账号名称或话题关键词。');
      form.reportValidity();
      return;
    }
    ctx.creating = true;
    form.querySelector('button[type=submit]').disabled = true;
    try {
      const collector = fields.collector_label.value.trim();
      await api(ctx.path, 'POST', {platform: fields.platform.value, mode: fields.mode.value, query, limit: fields.limit.valueAsNumber, comment_limit: fields.comment_limit.valueAsNumber, minutes: Number(fields.minutes.value), signal_lane: fields.signal_lane.value || null, ...(collector && {collector_label: collector})});
      if (!current(ctx)) return;
      if (fields.query.value.trim() === query) fields.query.value = '';
      notice.textContent = '采集任务已添加。点击「立即采集」开始，结果会进入素材库。';
      await refresh(ctx);
    } catch (error) {
      if (current(ctx)) notice.textContent = error.message;
    } finally {
      ctx.creating = false;
      if (current(ctx)) form.querySelector('button[type=submit]').disabled = !ctx.platforms.length;
    }
  };

  batchBtn.onclick = async () => {
    const ctx = session;
    if (!ctx || !current(ctx) || ctx.creating) return;
    const tasks = [];
    for (const lane of selectedLanes()) {
      const spec = getLaneDefs()[lane];
      const targets = laneTargets.get(lane).value.split(/[\n,，;；]+/).map(v => v.trim()).filter(Boolean);
      if (!targets.length) { notice.textContent = `请填写「${spec.label}」的目标，或取消勾选该路线。`; laneTargets.get(lane).focus(); return; }
      const collector = fields.collector_label.value.trim();
      for (const query of targets) tasks.push({platform: fields.platform.value, mode: spec.mode, query, limit: fields.limit.valueAsNumber || spec.limit, comment_limit: fields.comment_limit.valueAsNumber, minutes: Number(fields.minutes.value), signal_lane: lane, ...(collector && {collector_label: collector})});
    }
    if (tasks.length > 24) { notice.textContent = '一次最多创建 24 个任务，请分批添加。'; return; }
    ctx.creating = true; batchBtn.disabled = true;
    try {
      const result = await api(ctx.path + '/batch', 'POST', {tasks});
      if (!current(ctx)) return;
      for (const area of laneTargets.values()) area.value = '';
      notice.textContent = `已创建 ${result.created.length} 个采集任务${result.skipped_existing ? `，${result.skipped_existing} 个已存在已跳过` : ''}。逐个点击「立即采集」开始。`;
      await refresh(ctx);
    } catch (error) { if (current(ctx)) notice.textContent = error.message; }
    finally { ctx.creating = false; batchBtn.disabled = false; }
  };

  const guardPanel = element('section', '', 'collectorGuard');
  guardPanel.setAttribute('aria-label', '采集账号安全');
  const guardStatus = element('div', '', 'guardBody');
  guardPanel.append(element('h3', '第 3 步 · 采集账号安全隔离（确保绝不用发布做号主号采集）'),
    element('p', '需要登录才能看的平台（如小红书、抖音、X），请点下方「启动独立采集浏览器」并在弹出的专属小号窗口登录【采集小号】——它的登录状态与你日常发布大号的浏览器 100% 物理隔离；同时下方登记的发布主号一旦被检测到登录会自动熔断拦截。', 'fieldHelp'), guardStatus);
  form.querySelector('.taskOptions').before(guardPanel);
  function renderGuard(ctx, data) {
    const browser = data.collector_browser || {};
    const accounts = data.protected_accounts || [];
    guardStatus.replaceChildren();
    const row = element('div', '', 'guardLaunchRow');
    const launch = button(browser.running ? '独立采集小号浏览器运行中 · 打开当前平台页' : '启动独立采集浏览器（小号隔离沙盒）', async () => {
      launch.disabled = true;
      try {
        const res = await api('/api/collection/collector-browser/launch', 'POST', {origin: location.origin, platform: fields.platform.value});
        notice.textContent = res.message;
        await refresh(ctx);
      } catch (error) { notice.textContent = error.message; } finally { launch.disabled = false; }
    }, 'secondary');
    launch.disabled = !browser.supported;
    const hint = element('span', browser.supported ? `本机 ${browser.browser_name} 独立沙盒 · 与主浏览器 Cookie 彻底隔离` : '未检测到 Chrome / Edge', 'guardBrowserBadge');
    row.append(launch, hint);
    guardStatus.append(row);
    const names = element('div', '', 'guardChips');
    for (const item of accounts) {
      const chip = element('span', `${platformNames.find(([id]) => id === item.platform)?.[1] || item.platform} · ${item.account}（${item.source}）`, 'guardChip');
      if (item.removable) {
        const rm = element('button', '移除', 'ghost'); rm.type = 'button';
        rm.onclick = async () => {
          rm.disabled = true;
          try {
            await api(`/api/projects/${ctx.project}/collection-guard/accounts?platform=${encodeURIComponent(item.platform)}&account=${encodeURIComponent(item.manual_account)}`, 'DELETE');
            refresh(ctx);
          } catch (error) {
            notice.textContent = error.message;
            rm.disabled = false;
          }
        };
        chip.append(rm);
      }
      names.append(chip);
    }
    guardStatus.append(element('p', accounts.length ? '已保护的发布主号（采集时若检测到登录的是它们，会被拦截）：' : '还没有登记发布主号。在「账号总览」添加的运营账号会自动受保护，也可手动补充：', 'fieldHelp'), names);
    const add = element('div', '', 'guardAdd');
    const sel = element('select'); sel.setAttribute('aria-label', '主号所在平台');
    for (const [id, name] of platformNames) sel.add(new Option(name, id));
    sel.value = fields.platform.value || 'xiaohongshu';
    const input = element('input'); input.placeholder = '发布主号的名称或 @账号'; input.maxLength = 120; input.setAttribute('aria-label', '发布主号名称');
    const go = element('button', '登记为受保护主号', 'secondary'); go.type = 'button';
    const submitGuard = async () => {
      const val = input.value.trim();
      if (!val) { input.focus(); return; }
      go.disabled = true;
      try {
        await api(`/api/projects/${ctx.project}/collection-guard/accounts`, 'POST', {platform: sel.value, account: val});
        refresh(ctx);
      } catch (error) {
        notice.textContent = error.message;
        go.disabled = false;
      }
    };
    go.onclick = submitGuard;
    input.onkeydown = event => { if (event.key === 'Enter') { event.preventDefault(); submitGuard(); } };
    add.append(sel, input, go);
    guardStatus.append(add);
  }

  byId('refreshTasks').onclick = () => {
    if (!session || !current(session)) return;
    notice.textContent = '正在加载任务…';
    refresh(session);
  };
  // The extension commits to the local API from its own tab.
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && session && current(session)) {
      refresh(session);
    }
  });
  window.addEventListener('message', event => {
    const ctx = session;
    const data = event.data;
    if (event.source !== window || event.origin !== location.origin || data?.type !== 'dm-collect-finished' || !ctx || !current(ctx) || String(data.project) !== String(ctx.project)) return;
    const task = ctx.tasks.find(item => String(item.id) === String(data.source));
    if (!task) return;
    notice.textContent = '浏览器采集已结束。';
    refresh(ctx);
  });
  const drafts=new Map();
  function remember(){
    if(!session)return;
    drafts.set(String(session.project),Object.fromEntries(['platform','mode','query','collector_label','limit','comment_limit','minutes','signal_lane'].map(name=>[name,form.elements[name].value])));
  }
  window.collectionTasks = {
    syncLaneUI,
    async focusTask(id) {
      const ctx = session;
      if (!ctx || !current(ctx)) return;
      await refresh(ctx, ctx.offset, id);
      if (current(ctx)) list.querySelector('[data-task-id="' + Number(id) + '"] [data-operation="run"]')?.focus();
    },
    close() {remember();session = null;},
    open(project) {
      remember();
      session = {project, path: `/api/projects/${encodeURIComponent(project)}/collection-tasks`, tasks: [], platforms: [], busy: new Set(), version: 0};
      list.replaceChildren();
      form.reset();
      for (const [, box] of laneChecks) box.checked = false;
      updateBatchMode();
      byId('refreshTasks').hidden = true;
      form.querySelector('.taskOptions').open = !matchMedia('(max-width: 700px)').matches;
      const draft=drafts.get(String(project));
      if(draft)for(const [name,value] of Object.entries(draft))form.elements[name].value=value;
      syncPlatformPicker(form);
      updateQueryLabel();
      form.querySelector('button[type=submit]').disabled = true;
      notice.textContent = '正在加载任务…';
      const ctx = session;
      byId('taskReadiness').textContent = '正在检查内容处理能力…';
      api('/api/connections').then(status => {
        if (!current(ctx)) return;
        const ready = [status.image_ocr ? '图片文字识别：本机工具可用' : '图片文字识别：需安装 Tesseract 或 macOS Vision',
          '讲话转文字：' + ([!status.transcription && '需配置 ASR 服务和模型', !status.ffmpeg && '需安装 FFmpeg'].filter(Boolean).join('、') || '参数与工具齐全，待试用'),
          '内容理解：' + (status.model || '需配置模型服务')];
        const link = element('button', '检查内容处理能力', 'ghost'); link.type = 'button'; link.onclick = () => openConfigSection('connectionSettings');
        byId('taskReadiness').replaceChildren(ready.join(' · ') + ' ', link);
      }).catch(() => { if (current(ctx)) byId('taskReadiness').textContent = '暂时未取得处理能力状态，可到「配置」检查连接。'; });
      return refresh(session);
    }
  };
})();
