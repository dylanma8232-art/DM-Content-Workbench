/* Keep configuration in one workspace; every control still uses its original API. */
(() => {
  const settings=byId('settings'), nav=settings.querySelector('.sectionJumps');
  const workspace=element('div','','settingsWorkspace');
  const backBtn=byId('backFromSettings');
  const pageHead=settings.querySelector(':scope > .pageHead');
  if (backBtn && pageHead) {
    let headActions = pageHead.querySelector(':scope > .headActions');
    if (!headActions) {
      headActions = element('div', '', 'headActions');
      pageHead.append(headActions);
    }
    headActions.prepend(backBtn);
  }
  const body=element('div','','settingsGroup');
  const panels=['storageAdvanced','autoUpdateCard','notionKbPanel','thirdParty','rulesCard','connectionSettings','projectCard','stageBots','projectRuleSummary'].map(byId).filter(Boolean);
  const coreOrder = ['connectionSettings', 'rulesCard', 'notionKbPanel', 'feishuConnector'];
  const coreMap = new Map();
  const navChildren = Array.from(nav.children);
  const coreWrap = element('div', '', 'settingsTabsCore');
  const advFold = element('details', '', 'advancedSettingsFold');
  const advSummary = element('summary', '进阶与系统设置（一般无需修改）');
  const advList = element('div', '', 'settingsTabsAdvanced');
  advFold.append(advSummary, advList);
  for (const child of navChildren) {
    const hrefTarget = child.tagName === 'A' ? (child.getAttribute('href') || '').replace(/^#/, '') : '';
    if (coreOrder.includes(hrefTarget)) {
      if (hrefTarget === 'rulesCard') child.textContent = '赛道与写稿偏好';
      coreMap.set(hrefTarget, child);
    } else {
      advList.append(child);
    }
  }
  for (const key of coreOrder) {
    if (coreMap.has(key)) coreWrap.append(coreMap.get(key));
  }
  nav.replaceChildren(coreWrap, advFold);

  const quickStrip = element('section', '', 'quickSetupStrip');
  quickStrip.id = 'quickSetupStrip';
  const quickTitle = element('div', '', 'quickSetupHead');
  quickTitle.append(
    element('strong', '3 步极简上手（不配也能用，按需点选）'),
    element('span', '以下常用项配完即可跑通全链路；其余进阶参数已默认调优并收起。', 'fieldHelp')
  );
  const quickCards = element('div', '', 'quickSetupCards');
  quickStrip.append(quickTitle, quickCards);

  function renderQuickStrip() {
    const proj = typeof currentProject === 'function' ? currentProject() : {name: '当前项目', settings: {}};
    const st = proj.settings || {};
    const modelName = (typeof connectionCache !== 'undefined' && connectionCache?.model) || '';
    const hasNiche = Boolean((st.niche_name || '').trim() || (st.audience || '').trim());
    const steps = [
      {
        num: '1',
        title: 'AI 大模型',
        done: Boolean(modelName),
        desc: modelName ? `已接入 ${modelName}` : '支持 DeepSeek / 通义 / Kimi / Ollama 一键填入',
        cta: modelName ? '更换 / 检测' : '10 秒配置',
        target: 'connectionSettings',
      },
      {
        num: '2',
        title: '赛道与写稿风格',
        done: hasNiche,
        desc: hasNiche ? `${st.niche_name || '通用赛道'} · ${st.style || '文章'}` : '选个行业场景预设，免填几十项规则',
        cta: hasNiche ? '调整偏好' : '选场景预设',
        target: 'rulesCard',
      },
      {
        num: '3',
        title: '外部联动（选填）',
        done: false,
        optional: true,
        desc: '把采集与选题同步到 Notion，或推送到飞书群',
        cta: '去连接',
        target: 'notionKbPanel',
      },
    ];
    quickCards.replaceChildren(...steps.map(step => {
      const card = element('button', '', 'quickStepCard' + (step.done ? ' isDone' : ''));
      card.type = 'button';
      const badge = element('span', step.done ? '✓ 已就绪' : step.optional ? '选填' : `第 ${step.num} 步`, 'quickStepBadge');
      const title = element('strong', step.title);
      const desc = element('small', step.desc);
      const action = element('span', step.cta + ' →', 'quickStepAction');
      card.append(badge, title, desc, action);
      card.onclick = () => open(step.target);
      return card;
    }));
  }

  nav.classList.add('settingsTabs');nav.setAttribute('aria-label','配置分类');
  settings.append(workspace);workspace.append(nav,body);
  for(const panel of panels){panel.classList.add('configSection');body.append(panel);}
  let current='rulesCard';
  const stages=['laneConfig','cleaningConfig','analysisConfig','topicConfig','writingConfig','archiveConfig'];
  const narrowRules = matchMedia('(max-width: 700px)');
  let mobileStage = stages[0];
  const scopes=element('p','','configHelp');scopes.setAttribute('role','status');
  body.prepend(quickStrip, scopes);
  function ruleSummary() {
    const project = currentProject();
    const root = byId('savedRuleSummary');
    const saved = project.settings;
    const edit = (label, target) => {
      const button = element('button', label, 'secondary');
      button.type = 'button';
      button.onclick = handle(() => openConfigSection(target));
      return button;
    };
    const collection = element('section');
    const sample = element('p', '正在读取当前任务…');
    collection.append(element('h3', '采集'), sample, element('p', '每轮 1–50 条作品，每条作品 0–20 条评论。平台任务到期后需在扩展确认；修改任务后按新设置开始下一轮。'), edit('查看和修改采集任务', 'collectionTasks'));
    root.replaceChildren(collection);
    api('/api/projects/' + project.id + '/collection-tasks?limit=3').then(result => {
      if (!sample.isConnected) return;
      sample.textContent = result.total ? '已配置 ' + result.total + ' 个平台任务。最近的任务：' : '当前项目尚未添加平台任务。';
      for (const task of result.tasks) sample.append(element('span', task.query + ' · 每轮最多 ' + task.limit + ' 条作品 · 每条最多 ' + task.comment_limit + ' 条评论 · ' + (task.minutes ? '每 ' + task.minutes + ' 分钟' : '手动'), 'summaryTask'));
    }).catch(error => { sample.textContent = error.message; });
    for (const [target, title] of [['laneConfig','项目赛道与定位'], ['cleaningConfig','清洗'], ['analysisConfig','分析'], ['topicConfig','选题'], ['writingConfig','生产']]) {
      const section = element('section');
      section.append(element('h3', title));
      for (const control of byId(target).querySelectorAll('input[name],select[name],textarea[name]')) {
        const value = saved[control.name];
        if (value == null) continue;
        const name = control.labels?.[0]?.firstChild?.textContent.trim() || control.name;
        const shown = control.type === 'checkbox' ? (value ? '开' : '关') : control.options ? Array.from(control.options).find(option => option.value === String(value))?.text || value : value;
        const bounds = control.type === 'number' ? '（范围 ' + control.min + '–' + control.max + '）' : '';
        section.append(element('p', name + '：' + (shown === '' ? '未填写' : shown) + bounds));
      }
      section.append(edit('修改' + title + '规则', target));
      root.append(section);
    }
    root.append(element('p', '项目处理规则保存后用于新批次。要把已有批次按新规则处理，请打开该批次并选择重算。流程助手在领取任务时取得阶段说明。'), edit('查看助手和任务说明', 'stageBots'));
  }
  function open(target=current) {
    const connector=['reportConnector','draftConnector','feishuConnector'].includes(target);
    const node=byId(connector?'thirdParty':target);
    const panel=panels.find(item=>item===node||item.contains(node));
    if(!panel)return false;
    current=target;
    if (target==='projectRuleSummary') ruleSummary();
    if (target==='autoUpdateCard') window.workbenchUpdater?.load();
    if (target==='notionKbPanel') window.notionKbSettings?.load();
    if (target==='stageBots') window.stageBotSettings?.open(projectId);
    else window.stageBotSettings?.close();
    if (route?.panel === 'settings') recordRoute('settings', {section:target});
    for(const item of panels)item.hidden=item!==panel;
    byId('storageSettings').hidden=false;
    if(connector){
      byId('connectorKind').value=target==='draftConnector'?'drafts':target==='feishuConnector'?'feishu':'reports';
      showConnectorForm();
    }
    byId('connectorKind').closest('label').hidden=connector;
    const specificStage = stages.includes(target);
    if (specificStage) mobileStage = target;
    const selectedStage = specificStage ? target : narrowRules.matches ? mobileStage : null;
    for (const id of stages) byId(id).hidden = panel.id === 'rulesCard' && !!selectedStage && id !== selectedStage;
    const stageNav = byId('workflowSettingsNav');
    if (stageNav) {
      stageNav.hidden = false;
      for (const button of stageNav.querySelectorAll('button')) {
        if (selectedStage) button.setAttribute('aria-pressed', String(button.getAttribute('aria-controls') === selectedStage));
        else button.removeAttribute('aria-pressed');
      }
    }
    for(const preset of byId('rulesCard').querySelectorAll(':scope > .presetSection'))preset.hidden=stages.includes(target);
    const credentials=byId('serviceCredentials');
    if(credentials)credentials.hidden=panel.id==='connectionSettings'&&target!=='serviceCredentials';
    for(const id of ['processingConnection','envMatrix','scanSettingsPanel','advancedConnectionCheck'])byId(id).hidden=panel.id==='connectionSettings'&&target==='serviceCredentials';
    for(const link of nav.querySelectorAll('a')) {
      const category = target === 'newProject' || target === 'restorePage' ? 'projectCard' : target === 'storageAdvanced' ? 'storageSettings' : stages.includes(target) ? 'rulesCard' : target;
      const active=link.hash==='#'+category;
      if(active) {
        link.setAttribute('aria-current','page');
        if (advFold.contains(link)) advFold.open = true;
      } else {
        link.removeAttribute('aria-current');
      }
    }
    renderQuickStrip();
    const global=['storageAdvanced','autoUpdateCard','connectionSettings'].includes(panel.id);
    scopes.textContent=global ? '这里的设置对这台电脑上的所有项目生效。' : panel.id==='rulesCard' ? '正在设置「'+currentProject().name+'」。只想改这一次？导入时展开「本批清洗与分析参数」。' : '当前项目：'+currentProject().name;
    return true;
  }
  for(const link of nav.querySelectorAll('a[href^="#"]'))link.onclick=handle(async event=>{
    const target=link.getAttribute('href').slice(1);
    if(['onlineLibraries','collectionTasks','sourcesCard'].includes(target)){await openConfigSection(target);return;}
    open(target);
    const dest = byId(target) || byId('thirdParty');
    if (dest) {
      const rect = dest.getBoundingClientRect();
      if (rect.top < 0 || rect.top > window.innerHeight * 0.65) dest.scrollIntoView({block:'start'});
    }
  });
  narrowRules.addEventListener('change', () => { if (current === 'rulesCard' || stages.includes(current)) open(current); });
  byId('rules').addEventListener('invalid', event => {
    const group = event.target.closest('fieldset.stageSettings');
    if (group?.hidden) open(group.id);
  }, true);
  window.configurationCenter={open,showCurrent:()=>open(current), refreshQuickStrip: renderQuickStrip, get current(){return current;}};
  open();
})();
