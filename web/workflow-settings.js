/* Loaded after dashboard.js. Project saving and run actions remain with the dashboard. */
(() => {
  'use strict';

  const scope = '新采集或导入的素材会使用这些规则。旧素材要重新处理，请打开原批次，点「按当前项目规则重算」。';
  const sections = [
    {id: 'laneConfig', title: '项目赛道与定位', fields: [
      ['niche_name', '当前项目所属赛道 / 方向', 'text', '', 120, null, '直接输入你做的领域即可（例如：汽车、数码、美食、摄影、AI 等），四个采集维度固定通用。'],
      ['content_pillars', '账号定位栏目', 'text', '实用方法与工具, 热议话题拆解, 痛点加解法', 500, null, '多个栏目用逗号分隔。每日候选选题会自动匹配最贴合的栏目。']
    ]},
    {id: 'cleaningConfig', title: '清洗规则', fields: [
      ['min_length', '最短正文保留长度（字）', 'number', 1, 1, 10000, '例如：30，少于 30 字的正文会被排除。'],
      ['dedup_mode', '正文去重方式', 'select', 'exact', [['exact', '完全相同才去重'], ['similar', '相似正文去重'], ['off', '不去重']], null, '例如：转载内容较多时选择「相似正文去重」。'],
      ['dedup_threshold', '多像才算重复', 'number', 0.85, 0.7, 0.99, '填 0.90，表示正文至少九成相似才算重复。', 0.01],
      ['exclude_official_news', '自动排除纯官方新闻与产品发布通告', 'checkbox', true, null, null, '在热议话题与对标账号维度中，若标题/摘要命中官方发布词且评论区无读者痛点追问，则自动拦截。'],
      ['official_terms', '官方新闻与通告特征词', 'text', '正式宣布, 战略合作, 官方公告, 版本更新日志, 融资消息, 盛大开启', 2000, null, '多个词用逗号分隔，用于识别无痛点追问的纯公关通告或机械搬运。'],
      ['recent_collision_days', '近期已发撞题过滤窗口（天）', 'number', 14, 0, 90, '填 14 表示自动比对近 14 天已发布或已成稿题目，避免重复输出同形选题；填 0 关闭。'],
      ['collision_threshold', '撞题相似度阈值', 'number', 0.55, 0.3, 0.95, '默认 0.55；数值越低越严格拦截相近题目。', 0.05],
      ['exclude_terms', '排除词（选填）', 'text', '', 2000, null, '多个词用逗号或换行分隔。例如：广告, 招聘；正文命中任一词会被排除。'],
      ['remove_links', '移除正文中的链接', 'checkbox', false, null, null, '仅移除正文中的网址，保留原始素材。'],
      ['exclude_title_terms', '标题排除词（选填）', 'text', '', 2000, null, '例如：抽奖, 转发福利。只匹配标题中的文字。'],
      ['require_source_url', '剔除缺少来源链接的批次素材', 'checkbox', false, null, null, '适合外部帖子。单独记录的读者原话仍可用文字注明出处。']
    ]},
    {id: 'analysisConfig', title: '分析规则', fields: [
      ['analysis_engine', '分析方式', 'select', 'evidence', [['evidence', '整理原句证据'], ['model', '使用 AI 分析']], null, '整理原句证据无需模型服务；AI 分析需要先配置内容理解服务。'],
      ['evidence_count', '每条素材最多提取几条证据', 'number', 3, 1, 5, '例如：3，每条素材最多保留三条可追溯表述。'],
      ['signal_cluster_threshold', '同义痛点自动归并阈值', 'number', 0.55, 0, 0.95, '把不同评论区反复出现的同义追问合并进同一选题；填 0 关闭自动归并。', 0.05],
      ['heat_weight', '选题排序权重策略', 'select', 'balanced', [['balanced', '痛点与可见热度均衡（推荐）'], ['pain_first', '读者痛点原话数优先'], ['heat_first', '爆款赞藏评可见数据优先'], ['ai_practical', '领域实用素材与对标账号优先']], null, '决定每日短名单优先把哪类候选排在最前面。'],
      ['min_engagement_likes', '外部作品最低点赞门槛', 'number', 0, 0, 1000000, '填 0 不限制；例如填 50 可过滤尚无验证热度的低赞帖子（本号提问不受影响）。'],
      ['analysis_max_tokens', 'AI 分析报告最长能写多少', 'number', 2000, 256, 8000, '单位是 token，和中文字数不同。拿不准可以保留默认值 2000。'],
      ['focus', '优先关注哪些词（选填）', 'text', '', 200, null, '例如填「成本」。分析时会优先摘出提到成本的句子。']
    ]},
    {id: 'topicConfig', title: '选题规则', fields: [
      ['landing_view', '打开工作台先看什么', 'select', 'overview', [['overview', '账号运营总览'], ['topics', '今天的选题']], null, '从普通首页进入时使用。直接打开某个页面链接时仍进入对应页面。'],
      ['signal_window_days', '每日信号滚动窗口（天）', 'number', 7, 1, 30, '默认聚合近 7 天的四维作品信号与评论原话，锁过的题在窗口期内不重复打扰。'],
      ['preferred_angles', '希望多看的选题短语', 'textarea', '', 1000, null, '每行一个，例如「避坑对比」。标题包含任意一行时提高优先级。'],
      ['avoid_angles', '希望少看的选题短语', 'textarea', '', 1000, null, '每行一个，例如「融资公告」。命中时降低优先级，仍保留候选。'],
      ['topics', '按哪些主题合并素材（选填）', 'text', '', 500, null, '例如填「字幕, 封面」。多份素材提到同一主题时，可以合成一个候选题。'],
      ['topic_limit', '每批最多推荐几个选题', 'number', 10, 1, 20, '默认最多出 10 个。可用素材少时，题目也会少。'],
      ['daily_topic_limit', '每日短名单展示几个选题', 'number', 3, 1, 5, '默认每天精选前 3 个行动选题；点「查看全部候选」也能选其他题。'],
      ['min_topic_sources', '每个批次选题至少要有几个来源', 'number', 1, 1, 10, '填 2，至少需要两组来源。同作者或同网站会合并计算，是否互相转载还需看原文。'],
      ['ai_handoff_rules', '喂给下游 AI 的防扑街创作铁律（防看不懂 · 防没人看）', 'textarea',
        '1. 前5秒/首图禁抛专业术语，必须先说普通人能感知的具体结果或痛点；\n2. 遇到技术概念必须配一句大白话生活比喻，确保零基础观众看懂；\n3. 一期只解决1个核心卡点、最多拆3步操作，砍掉冗长背景科普；\n4. 严格基于交接包内的原帖图文OCR/视频转写事实制作，未提及的细节绝不凭空编造；\n5. 严禁使用“赋能、闭环、颠覆性、总而言之、让我们深入探讨”等AI套话；\n6. 结尾必须给出一页可直接截图保存的步骤/避坑速查卡，拉升收藏率。',
        3000, null, '复制选题包给下游 AI 生成图文或视频时，会自动把这套铁律放在最前面约束 AI 输出。']
    ]},
    {id: 'writingConfig', title: '生产规则', fields: [
      ['audience', '主要写给谁', 'text', '', 200, null, '例如：刚入门手机摄影的普通用户、想做快手晚餐的上班族、关注效率工具的创作者。'],
      ['style', '默认成稿文体', 'text', '文章', 100, null, '仅在使用工作流起草功能时用到，例如：文章、研究简报。'],
      ['target_words', '目标成稿字数', 'number', 1200, 100, 10000, '例如：1200；字数是写作目标，材料不足时需要补充证据。'],
      ['writing_requirements', '补充写作要求（选填）', 'textarea', '', 4000, null, '例如：先给结论，再列证据；保留来源编号，不补造数据。'],
      ['outline', '写作提纲（选填）', 'textarea', '', 4000, null, '例如：背景、主要发现、不同观点、仍需核实的问题。每行一项。'],
      ['generation_max_tokens', '单次生成长度上限', 'number', 2000, 256, 8000, '例如：2000，限制一次 AI 输出的文本单位数，与中文字数并不相等。']
    ]},
    {id: 'archiveConfig', title: '归档规则', fields: [
      ['archive_library_id', '审核后手动归档到线上资料库（选填）', 'select', '', [['', '不归档到线上资料库']], null, '审核通过后，可手动将稿件归档到已连接的 Notion 或飞书资料库。例如：飞书 · 团队成稿库。'],
      ['notion_database', 'Notion 自动快照数据库 ID（选填）', 'text', '', 100, null, '填写已授权给集成的 Notion 数据库 ID 或链接；留空仅保存在本机。']
    ]}
  ];

  function help(text) {
    return element('p', text, 'configHelp');
  }

  function localJump(id) {
    let target = byId(id);
    if (!target) return;
    if (target.classList.contains('advancedCollapsed')) {
      target.classList.remove('advancedCollapsed');
      target.dataset.explicitOpen = '1';
    }
    if (target.hidden || window.matchMedia('(max-width: 700px)').matches) {
      window.configurationCenter?.open(id);
      target = byId(id);
    }
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    target.scrollIntoView({block: 'start', behavior: reduced ? 'auto' : 'smooth'});
    target.querySelector('input, select, textarea')?.focus({preventScroll: true});
  }

  function updateHelp() {
    const form = byId('rules');
    if (!form) return;
    const modelHelp = byId('workflowModelHelp');
    if (modelHelp) {
      const configured = typeof connectionCache !== 'undefined' && Boolean(connectionCache.model);
      modelHelp.textContent = configured
        ? '内容理解服务已配置，使用 AI 分析前可在「内容处理能力」检测连接。AI 解析不等于作者原话或已核实事实。'
        : '使用 AI 分析需先在「内容处理能力」配置并检测服务。可以先选择「整理原句证据」；两种方式都保留可追溯依据。';
    }
    const threshold = byId('workflowHelp-dedup_threshold');
    if (threshold) threshold.textContent = form.elements.dedup_mode.value === 'similar'
      ? '填 0.90，表示正文至少九成相似才算重复。数字越高，越容易保留两篇相近的文章。'
      : '只有选了「相似正文去重」才用到这个数。';
  }

  function buildForm() {
    const form = byId('rules');
    if (!form || form.dataset.workflowSettings === 'ready') return;
    const existing = new Map(Array.from(form.elements).filter(node => node.name).map(node => [node.name, node]));
    const oldChildren = Array.from(form.children);
    const save = form.querySelector('button[type="submit"], button:not([type])') || element('button');
    const content = document.createDocumentFragment();
    const scopeHelp = help(scope);
    scopeHelp.id = 'workflowConfigScope';
    content.append(scopeHelp);

    const SCENARIO_PRESETS = [
      {
        label: '📱 短视频 / 小红书爆款',
        desc: '重痛点原话 · 30字过滤 · 14天防撞题 · 口播脚本',
        values: {
          min_length: 30, dedup_mode: 'similar', exclude_official_news: true, recent_collision_days: 14,
          heat_weight: 'pain_first', daily_topic_limit: 3, style: '短视频口播脚本', target_words: 600,
        },
      },
      {
        label: '📝 公众号 / 深度专栏',
        desc: '重证据长文 · 100字过滤 · 1800字深度稿',
        values: {
          min_length: 100, dedup_mode: 'similar', exclude_official_news: true, recent_collision_days: 14,
          heat_weight: 'balanced', daily_topic_limit: 3, style: '深度专栏文章', target_words: 1800,
        },
      },
      {
        label: '🔍 行业竞品与情报追踪',
        desc: '全保留 · 热度+实用优先 · 研究简报',
        values: {
          min_length: 1, dedup_mode: 'exact', exclude_official_news: false, recent_collision_days: 7,
          heat_weight: 'ai_practical', daily_topic_limit: 5, style: '行业研究简报', target_words: 1200,
        },
      },
    ];
    const scenarioBox = element('div', '', 'scenarioPresetBar');
    scenarioBox.append(element('span', '一键套用内容场景预设（免手动调几十项参数）：', 'presetLabel'));
    const scenarioBtns = element('div', '', 'scenarioPresetRow');
    for (const sc of SCENARIO_PRESETS) {
      const btn = element('button', sc.label, 'presetChip');
      btn.type = 'button';
      btn.title = sc.desc;
      btn.onclick = () => {
        for (const [k, v] of Object.entries(sc.values)) {
          const ctrl = form.elements[k];
          if (!ctrl) continue;
          if (ctrl.type === 'checkbox') ctrl.checked = Boolean(v);
          else ctrl.value = String(v);
          window.DMSelect?.refresh?.(ctrl);
        }
        updateHelp();
        if (typeof notify === 'function') notify(`已套用「${sc.label}」参数，点下方「保存项目默认规则」生效。`, 'ok');
      };
      scenarioBtns.append(btn);
    }
    scenarioBox.append(scenarioBtns);
    content.append(scenarioBox);

    const advancedRulesToggle = element('button', '展开进阶微调规则（清洗 / 分析 / 选题 / 归档，默认已调优）', 'ghost advancedRulesToggle');
    advancedRulesToggle.type = 'button';
    advancedRulesToggle.id = 'toggleAdvancedRules';
    advancedRulesToggle.setAttribute('aria-expanded', 'false');
    const advancedStages = new Set(['cleaningConfig', 'analysisConfig', 'topicConfig', 'archiveConfig']);
    let advancedExpanded = false;
    function syncAdvancedRulesVisibility() {
      advancedRulesToggle.setAttribute('aria-expanded', String(advancedExpanded));
      advancedRulesToggle.textContent = advancedExpanded
        ? '收起进阶微调规则（仅保留常用赛道与写稿项）'
        : '展开进阶微调规则（清洗 / 分析 / 选题 / 归档，默认已调优）';
      for (const id of advancedStages) {
        const fs = byId(id);
        if (fs && !fs.dataset.explicitOpen) fs.classList.toggle('advancedCollapsed', !advancedExpanded);
      }
    }
    advancedRulesToggle.onclick = () => {
      advancedExpanded = !advancedExpanded;
      for (const id of advancedStages) {
        const fs = byId(id);
        if (fs) delete fs.dataset.explicitOpen;
      }
      syncAdvancedRulesVisibility();
    };
    form.setAttribute('aria-describedby', [form.getAttribute('aria-describedby'), scopeHelp.id].filter(Boolean).join(' '));

    for (const section of sections) {
      const group = element('fieldset', '', 'stageSettings');
      group.id = section.id;
      group.append(element('legend', section.title));
      for (const [name, caption, type, fallback, minOrOptions, max, example, step] of section.fields) {
        let control = existing.get(name);
        if (!control) {
          control = element(type === 'textarea' ? 'textarea' : type === 'select' ? 'select' : 'input');
          control.name = name;
          if (type === 'select') {
            for (const [value, label] of minOrOptions) control.add(new Option(label, value));
          }
          if (type === 'checkbox') control.checked = fallback;
          else control.value = String(fallback);
        }
        if (!['select', 'textarea'].includes(type)) control.type = type;
        if (type === 'number') {
          control.min = String(minOrOptions);
          control.max = String(max);
          control.step = String(step || 1);
          control.required = true;
        } else if (type === 'text' || type === 'textarea') {
          control.maxLength = minOrOptions;
          if (type === 'textarea') control.rows = 4;
        }
        if (!control.id) control.id = 'workflowField-' + name;
        const label = element('label', caption);
        label.htmlFor = control.id;
        label.append(control);
        const description = help(example);
        if (type === 'number') label.insertBefore(element('small', '（' + minOrOptions + '–' + max + '）'), control);
        description.id = 'workflowHelp-' + name;
        control.setAttribute('aria-describedby', [control.getAttribute('aria-describedby'), description.id].filter(Boolean).join(' '));
        if (name === 'notion_database') {
          const advanced = element('details');
          advanced.append(element('summary', '高级选项：Notion 自动 JSON 快照'), label, description,
            help('自动快照保存运行数据，与审核后手动归档稿件分别设置。'));
          group.append(advanced);
        } else if (name === 'analysis_max_tokens') {
          const advanced = element('details');
          advanced.append(element('summary', '高级选项：AI 分析输出预算'), label, description);
          group.append(advanced);
        } else {
          const field=element('div','','workflowField');
          if(type==='textarea'||type==='checkbox')field.classList.add('workflowFieldWide');
          field.append(label,description);group.append(field);
        }
      }
      if (section.id === 'laneConfig') {
        const fixedNote = help('采集固定为四个维度：① 同赛道对标账号、② 站内热议话题、③ 本号读者提问、④ 领域实用素材（图文与视频作品内容及评论均完整解析）。只需填写上方你的赛道方向即可直接通用。');
        fixedNote.classList.add('workflowFieldWide');
        group.append(fixedNote);
      }
      if (advancedStages.has(section.id)) {
        group.classList.add('advancedCollapsed');
      }
      if (section.id === 'analysisConfig') {
        const status = help('');
        status.id = 'workflowModelHelp';
        status.setAttribute('aria-live', 'polite');
        const engine = group.querySelector('[name="analysis_engine"]');
        engine.setAttribute('aria-describedby', engine.getAttribute('aria-describedby') + ' ' + status.id);
        group.append(status);
      }
      if (section.id === 'topicConfig') {
        const batch = element('input');
        batch.type = 'number';
        batch.min = '1';
        batch.placeholder = '留空使用最近已分析批次';
        const label = element('label', '用哪个批次试选题偏好');
        label.append(batch);
        const preview = element('button', '预览候选顺序', 'secondary');
        preview.type = 'button';
        const report = element('div');
        report.setAttribute('role', 'status');
        preview.onclick = handle(async () => {
          if (!batch.reportValidity()) return;
          const owner = projectId;
          const result = await api('/api/projects/' + owner + '/angle-preview', 'POST', {
            run_id: batch.value ? Number(batch.value) : null,
            preferred_angles: form.elements.preferred_angles.value, avoid_angles: form.elements.avoid_angles.value
          });
          if (owner !== projectId) return;
          report.dataset.project = String(owner);
          report.replaceChildren(element('p', result.name + ' · 按当前短语重排本批已有候选，共 ' + result.candidates.length + ' 条。'));
          const list = element('ol');
          for (const row of result.candidates) {
            const [yes, no] = row.matches;
            list.append(element('li', [row.title, yes.length && '优先：' + yes.join('、'), no.length && '少看：' + no.join('、')].filter(Boolean).join(' · ')));
          }
          report.append(list);
        });
        report.id = 'anglePreviewResult';
        group.append(label, preview, report);
      }
      content.append(group);
    }
    // Preserve any additional incumbent fields, as well as the form's own submit handler.
    save.remove();
    for (const child of oldChildren) {
      if (child.querySelector('input, select, textarea') || child.matches('input, select, textarea')) content.append(child);
    }
    save.type = 'submit';
    save.textContent = '保存项目默认规则';
    const actions = element('div', '', 'formActions');
    actions.append(save, advancedRulesToggle);
    content.append(actions);
    form.replaceChildren(content);
    form.dataset.workflowSettings = 'ready';
    form.addEventListener('change', updateHelp);

    const nav = element('nav', '', 'stageSettings');
    nav.id = 'workflowSettingsNav';
    nav.setAttribute('aria-label', '阶段规则跳转');
    for (const section of sections) {
      const button = element('button', section.title, 'ghost');
      button.type = 'button';
      button.setAttribute('aria-controls', section.id);
      button.onclick = () => localJump(section.id);
      nav.append(button);
    }
    form.before(nav);
    updateHelp();
    window.collectionTasks?.syncLaneUI?.();
    window.readerSignals?.syncLaneUI?.();
  }

  function sync() {
    buildForm();
    const form = byId('rules');
    if (!form) return;
    const settings = {...currentProject().settings, ...projectRuleDrafts.get(projectId)};
    // applyDefaults assigns .value; checkboxes also need their actual checked state.
    for (const key of ['remove_links', 'require_source_url', 'exclude_official_news']) {
      if (!form.elements[key]) continue;
      const value = settings[key] ?? (key === 'exclude_official_news');
      form.elements[key].checked = value === true || value === 'true' || value === 1;
    }
    const target = form.elements.archive_library_id;
    const selected = settings.archive_library_id == null ? '' : String(settings.archive_library_id);
    if (selected && !Array.from(target.options).some(option => option.value === selected)) {
      target.add(new Option('已保存的资料库 #' + selected + '（打开设置后读取名称）', selected));
    }
    target.value = selected;
    updateHelp();
    window.collectionTasks?.syncLaneUI?.();
    window.readerSignals?.syncLaneUI?.();
  }

  let archiveRequest = 0;
  async function refreshArchiveTargets() {
    const form = byId('rules');
    if (!form) return;
    const requestedProject = projectId;
    const requestNumber = ++archiveRequest;
    const target = form.elements.archive_library_id;
    let status = byId('workflowArchiveStatus');
    if (!status) {
      status = help('');
      status.id = 'workflowArchiveStatus';
      status.setAttribute('role', 'status');
      byId('archiveConfig').append(status);
      target.setAttribute('aria-describedby', target.getAttribute('aria-describedby') + ' ' + status.id);
    }
    status.textContent = '正在读取当前项目的线上资料库…';
    const initialValue = target.value;
    try {
      const result = await api('/api/projects/' + requestedProject + '/online-libraries');
      if (requestedProject !== projectId || requestNumber !== archiveRequest) return;
      const libraries = Array.isArray(result) ? result : result.connections;
      if (!Array.isArray(libraries)) throw Error('资料库列表格式无效');
      const configured = (projectRuleDrafts.get(projectId) || currentProject().settings)?.archive_library_id;
      const selected = target.value !== initialValue ? target.value : configured == null ? target.value : String(configured);
      target.replaceChildren(new Option('不归档到线上资料库', ''));
      for (const library of libraries) {
        if (!['notion', 'feishu'].includes(library.provider) || !Number.isInteger(library.id)) continue;
        target.add(new Option((library.provider === 'notion' ? 'Notion' : '飞书') + ' · ' + library.name, String(library.id)));
      }
      const found = Array.from(target.options).some(option => option.value === selected);
      if (selected && !found) target.add(new Option('已保存的资料库 #' + selected + '（连接不可用，请重新选择）', selected));
      target.value = selected;
      status.textContent = selected && !found ? '已保存的归档连接当前不可用，请检查连接或选择其他资料库。'
        : target.options.length === 1 ? '当前项目尚未连接线上资料库。可先在「连接线上资料库」添加 Notion 或飞书。'
        : '归档目标只用于审核后手动保存稿件；连接是否可写需在实际归档时确认。';
    } catch (error) {
      if (requestedProject !== projectId || requestNumber !== archiveRequest) return;
      status.textContent = '未能读取归档目标，请重新打开设置重试。' + error.message;
    }
  }

  function mountRun(run, container) {
    if (!container || !run?.payload) return null;
    container.querySelector(':scope > [data-workflow-summary]')?.remove();
    const config = run.payload.config || {};
    const stageIds = ['cleaningConfig', 'analysisConfig', 'topicConfig', 'writingConfig', 'archiveConfig'];
    const targetStageId = stageIds[Math.max(0, Math.min(4, Number(run.stage || 1) - 1))];
    const section = sections.find(s => s.id === targetStageId) || sections[0];
    const summary = element('section', '', 'settingsSummary');
    summary.dataset.workflowSummary = '';
    summary.append(element('h3', '本批次' + section.title), help('本批次使用创建时保存的配置。' + scope + '。'));
    const values = element('dl');
    for (const [name, caption, type, , options] of section.fields) {
      let value = config[name];
      if (value === undefined || value === null) value = '未记录（沿用创建时默认值）';
      else if (type === 'checkbox') value = value === true || value === 'true' || value === 1 ? '是' : '否';
      else if (type === 'select') value = options.find(option => option[0] === value)?.[1] || value;
      else if (value === '') value = '未填写';
      values.append(element('dt', caption), element('dd', String(value)));
    }
    const details = element('details');
    details.append(element('summary', '查看本批次配置'), values);
    const configure = element('button', '配置本阶段', 'secondary');
    configure.type = 'button';
    configure.setAttribute('aria-controls', section.id);
    configure.onclick = async () => {
      configure.disabled = true;
      try {
        await openConfigSection(section.id);
      } catch (error) {
        let message = summary.querySelector('[role="alert"]');
        if (!message) {
          message = help('');
          message.setAttribute('role', 'alert');
          summary.append(message);
        }
        message.textContent = '无法打开配置，请重试。' + error.message;
      } finally {
        configure.disabled = false;
      }
    };
    summary.append(details, configure);
    container.append(summary);
    return summary;
  }

  const rows = value => value == null ? [] : Array.isArray(value) ? value : [value];
  const text = value => typeof value === 'string' ? value : value && typeof value === 'object'
    ? String(value.text ?? value.quote ?? value.summary ?? value.title ?? '') : String(value ?? '');

  function renderResearch(run, container) {
    if (!container) return null;
    container.querySelector(':scope > [data-workflow-research]')?.remove();
    const research = run?.payload?.research;
    if (!research || typeof research !== 'object') return null;
    const panel = element('section', '', 'stageCard');
    panel.dataset.workflowResearch = '';
    panel.append(element('h2', '研究结果与原始依据'), help('材料表述尚需核实；AI 解析和画面观察不是作者原话。未发现冲突不代表不存在冲突。'));
    const ledger = research.ledger || research.evidence || {};
    const evidence = Array.isArray(ledger) ? ledger.map((entry, index) => [String(entry?.id ?? index + 1), entry]) : Object.entries(ledger);
    const lookup = new Map(evidence);
    const insights = run.payload.insights || [];
    function appendRefs(parent, value) {
      const refs = rows(value);
      if (!refs.length) return;
      const refsBox = element('details');
      refsBox.append(element('summary', '引用依据 · ' + refs.length + ' 条'));
      for (const ref of refs) {
        const id = typeof ref === 'object' && ref !== null ? String(ref.id ?? ref.ref ?? '') : String(ref);
        const source = lookup.get(id) || (typeof ref === 'object' ? ref : null);
        refsBox.append(element('p', '引用：' + id));
        if (source) {
          refsBox.append(element('p', source.label || '提取内容（请核对原文）', 'configHelp'), element('blockquote', text(source)));
          if (source.material_id != null) refsBox.append(help('素材 #' + source.material_id));
        } else refsBox.append(help('当前结果未附此引用的原文，请回到素材核对。'));
      }
      parent.append(refsBox);
    }
    for (const [caption, value] of [
      ['研究摘要', research.summary], ['素材发现', research.findings ?? research.material_findings],
      ['相互冲突的表述', research.conflicts], ['信息缺口', research.gaps]
    ]) {
      const group = element('section');
      group.append(element('h3', caption));
      const entries = rows(value);
      if (!entries.length) group.append(help('当前结果未提供此项。'));
      for (const entry of entries) {
        const insight = insights.find(item => item.id === entry?.material_id);
        const kind = entry?.source_kind || insight?.source_kind;
        const isAI = research.engine === 'model' || kind === 'analysis' || kind === 'ai';
        const label = isAI ? 'AI 分析（非作者原话）' : kind === 'quote' ? '作者原文摘录（材料表述）' : '材料表述整理（请核对原文）';
        const item = element('div');
        item.append(help(label), element(kind === 'quote' && !isAI ? 'blockquote' : 'p', text(entry)));
        appendRefs(item, entry?.refs ?? entry?.evidence_ids);
        group.append(item);
      }
      panel.append(group);
    }
    const originals = element('details');
    originals.append(element('summary', '查看证据原文 · ' + evidence.length + ' 条'));
    for (const [id, entry] of evidence) {
      originals.append(element('h4', id + (entry?.material_id != null ? ' · 素材 #' + entry.material_id : '')),
        help(entry?.label || '提取内容（请核对原文）'), element('blockquote', text(entry)));
    }
    if (!evidence.length) originals.append(help('当前结果未附证据原文，请回到素材核对引用。'));
    panel.append(originals);
    for (const limitation of rows(research.limitations)) panel.append(help(text(limitation)));
    container.append(panel);
    return panel;
  }

  function renderDraftDiff(run, container, compareVersion) {
    if (!container) return null;
    container.querySelector(':scope > [data-workflow-diff]')?.remove();
    container.querySelector(':scope > [data-review-history]')?.remove();
    const drafts = run?.payload?.drafts;
    if (!Array.isArray(drafts) || !drafts.length) return null;
    const panel = element('details', '', 'draftDiff');
    panel.dataset.workflowDiff = '';
    const reviews = run.payload.reviews || [];
    const lastReview = [...reviews].reverse().find(review => review.version >= 1 && review.version < drafts.length);
    const base = compareVersion || lastReview?.version || drafts.length - 1;
    panel.open = !!compareVersion || (drafts.length > 1 && !reviews.some(review => review.version === drafts.length));
    panel.append(element('summary', drafts.length < 2 ? '版本对比 · 保存新版本后可查看差异' : '版本对比 · 版本 ' + base + ' 与最新版'));
    if (drafts.length < 2) {
      panel.append(help('当前仅有一个已保存版本。编辑并保存新版本后，可在这里查看改动。'));
    } else {
      const previous = String(drafts[base - 1]);
      const latest = String(drafts.at(-1));
      const before = previous.split(/\r?\n/);
      const after = latest.split(/\r?\n/);
      let prefix = 0;
      let suffix = 0;
      while (prefix < before.length && prefix < after.length && before[prefix] === after[prefix]) prefix++;
      while (suffix < before.length - prefix && suffix < after.length - prefix && before[before.length - 1 - suffix] === after[after.length - 1 - suffix]) suffix++;
      panel.append(help('比较已保存版本 ' + base + ' 与版本 ' + drafts.length + '；不包含尚未保存的编辑。共同开头和结尾标为相同，中间改动按行显示。'));
      if (lastReview) panel.append(help('上次审核版本 ' + lastReview.version + ' · ' + lastReview.decision + (lastReview.note ? ' · ' + lastReview.note : '')));
      if (lastReview && lastReview.version !== drafts.length - 1) {
        const alternate = base === lastReview.version ? drafts.length - 1 : lastReview.version;
        const toggle = element('button', '改为对照版本 ' + alternate, 'secondary');
        toggle.type = 'button';
        toggle.onclick = () => renderDraftDiff(run, container, alternate)?.querySelector('button')?.focus();
        panel.append(toggle);
      }
      const diff = element('pre');
      function addLines(lines, label, className, tag) {
        for (const line of lines) {
          const row = element(tag, label + '：' + line + '\n', className);
          row.dataset.change = className;
          diff.append(row);
        }
      }
      addLines(before.slice(0, prefix), '相同', 'same', 'span');
      addLines(before.slice(prefix, before.length - suffix), '删除', 'removed', 'del');
      addLines(after.slice(prefix, after.length - suffix), '新增', 'added', 'ins');
      addLines(before.slice(before.length - suffix), '相同', 'same', 'span');
      if (previous === latest) panel.append(help('两版内容相同。'));
      panel.append(diff);
      for (const [label, value] of [['对照版本 ' + base, previous], ['最新版 · 版本 ' + drafts.length, latest]]) {
        const full = element('details');
        full.append(element('summary', label + '全文'), element('pre', value));
        panel.append(full);
      }
    }
    container.append(panel);
    if (reviews.length) {
      const history = element('details', '', 'workFold');
      history.dataset.reviewHistory = '';
      history.append(element('summary', `审核记录（${reviews.length} 条）`));
      for (const review of [...reviews].reverse()) {
        const entry = element('section');
        entry.append(element('strong', `版本 ${review.version} · ${review.decision}`));
        if (review.at) entry.append(help(review.at + ' UTC'));
        if (review.note) entry.append(element('p', review.note));
        history.append(entry);
      }
      container.append(history);
    }
    return panel;
  }

  window.workflowSettings = {sync, mountRun, renderResearch, renderDraftDiff, refreshArchiveTargets};
  buildForm();
})();
