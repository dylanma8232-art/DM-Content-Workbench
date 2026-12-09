(() => {
  const form = byId('readerSignalForm');
  const status = byId('readerSignalStatus');
  const endpoint = project => '/api/projects/' + project + '/signals';
  const FIXED_LANES = {
    own: '本号读者提问',
    peer: '同赛道对标账号',
    trend: '站内热议话题',
    ai_material: '领域实用素材',
    material: '批次分析素材'
  };
  function getLanes() {
    return FIXED_LANES;
  }
  function syncLaneUI() {}
  const mediaLabels = {video: '视频', image: '图文', text: '文本'};
  const decisions = {skip: '跳过', later: '明天再看', await_evidence: '等待新依据'};
  const deferralReasons = {skip: '已手动跳过，可随时放回候选池。', later: '今天暂缓，明天回到候选池。', await_evidence: '当前依据与暂缓时相同，收录不同依据后重新推荐。'};
  const directions = {promote: '优先推荐', demote: '降低优先级'};

  function formatMetricInline(metrics) {
    if (!metrics || typeof metrics !== 'object') return '';
    const map = [['likes', '赞'], ['collects', '藏'], ['comments', '评'], ['shares', '转'], ['views', '播']];
    return map.filter(([k]) => Number(metrics[k]) > 0)
      .map(([k, l]) => `${l} ${Number(metrics[k]) >= 10000 ? (Number(metrics[k]) / 10000).toFixed(1).replace(/\.0$/, '') + 'w' : Number(metrics[k]).toLocaleString()}`)
      .join(' · ');
  }

  function resetEntry() {
    form.reset();
    status.textContent = '';
    byId('readerSignalEntry').open = false;
  }

  form.onsubmit = handle(async () => {
    const project = projectId;
    const data = Object.fromEntries(new FormData(form));
    status.textContent = '';
    await api(endpoint(project), 'POST', data);
    if (project !== projectId) return;
    form.elements.quote.value = '';
    form.elements.reader.value = '';
    status.textContent = '已收录，可到选题库查看每日候选。';
  });

  function quoteRow(signal) {
    const row = element('li');
    if (signal.media_kind && mediaLabels[signal.media_kind]) {
      row.append(element('span', mediaLabels[signal.media_kind], 'signalMediaTag'), document.createTextNode(' '));
    }
    row.append(element('q', signal.quote), document.createTextNode(' '));
    const lanes = getLanes();
    const metricText = formatMetricInline(signal.metrics);
    const label = [lanes[signal.lane] || signal.lane, signal.reader, signal.author, signal.source_label, metricText].filter(Boolean).join(' · ');
    if (signal.source_url?.startsWith('https://') || signal.source_url?.startsWith('http://')) {
      const link = element('a', label || '原帖');
      link.href = signal.source_url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      row.append(link);
    } else row.append(element('small', label));
    return row;
  }

  async function blind(project) {
    const dialog = element('dialog', '', 'blindDialog');
    dialog.setAttribute('aria-label', '选题盲选');
    const makeHead = titleText => {
      const head = element('div', '', 'ph blindDialogHead');
      const close = element('button', '退出', 'ghost');
      close.type = 'button';
      close.onclick = () => dialog.close();
      head.append(element('h2', titleText), close);
      return head;
    };
    dialog.onclose = () => dialog.remove();
    dialog.append(makeHead('选题盲选'), element('p', '正在准备本轮候选…', 'fieldHelp'));
    document.body.append(dialog);
    dialog.showModal();
    try {
      const trial = await api(endpoint(project) + '/blind', 'POST', {});
      if (!dialog.open) return;
      dialog.replaceChildren(
        makeHead('盲选已开始计时'),
        element('p', '按随机顺序展示。选择一个你愿意写的题，或选择今天都不写。', 'fieldHelp')
      );
      const options = element('fieldset', '', 'blindOptions');
      const choose = (label, choice, cls = 'primary') => {
        const button = element('button', label, cls);
        button.type = 'button';
        button.onclick = handle(async () => {
          options.disabled = true;
          try {
            const result = await api(endpoint(project) + '/blind/' + trial.id, 'POST', {choice});
            dialog.replaceChildren(
              makeHead('盲选结果'),
              element('p', (result.rank ? '所选题原排第 ' + result.rank : '本轮未选题') + '，用时 ' + result.seconds + ' 秒。', 'blindResultNote')
            );
          } finally { options.disabled = false; }
        });
        return button;
      };
      for (const topic of trial.cards) {
        const card = element('article', '', 'blindTopicCard');
        const evidence = element('ul', '', 'evidenceList');
        evidence.append(...topic.evidence.map(quoteRow));
        card.append(element('h3', topic.problem), element('p', topic.hook), element('p', topic.payoff), evidence);
        for (const gap of topic.gaps) card.append(element('small', gap, 'fieldHelp'));
        const actions = element('div', '', 'formActions');
        actions.append(choose('选这条', topic.problem, 'primary'));
        card.append(actions);
        options.append(card);
      }
      const skipBar = element('div', '', 'formActions blindSkipBar');
      skipBar.append(choose('今天都不写', null, 'ghost'));
      options.append(skipBar);
      dialog.append(options);
    } catch (error) {
      dialog.replaceChildren(makeHead('选题盲选'), element('p', error.message, 'fieldHelp'));
    }
  }

  const blindEntry = element('button', '直接盲选并计时', 'secondary blindEntryBtn');
  blindEntry.type = 'button';
  blindEntry.onclick = () => blind(projectId);
  const headerActions = document.querySelector('#collectionHeader .headActions');
  if (headerActions) {
    headerActions.prepend(blindEntry);
  } else {
    const blindToolbar = element('div', '', 'collectionSubActions');
    blindToolbar.append(blindEntry);
    byId('readerSignalEntry').after(blindToolbar);
  }
  const signalDrawer = byId('readerSignalEntry');
  const tasksCard = byId('collectionTasks');
  if (signalDrawer && tasksCard) {
    tasksCard.after(signalDrawer);
  }

  function daily(project) {
    const panel = element('section', '', 'workCard readerDaily');
    const body = element('div');
    const refresh = element('button', '刷新', 'ghost');
    const feishuBtn = element('button', '推送短名单到飞书', 'ghost');
    feishuBtn.type = 'button';
    feishuBtn.onclick = handle(async () => {
      try {
        const res = await api('/api/projects/' + project + '/connectors/feishu/push', 'POST', {kind: 'daily_topics'});
        if (typeof notify === 'function') notify(res.message, 'ok');
      } catch (err) {
        if (String(err.message || '').includes('保存接口配置') && typeof openConfigSection === 'function') {
          if (typeof notify === 'function') notify('请先配置飞书群机器人 Webhook 地址，已为你打开配置项。', 'info');
          await openConfigSection('feishuConnector');
        } else {
          throw err;
        }
      }
    });
    const notionSyncBtn = element('button', '同步选题到 Notion', 'ghost');
    notionSyncBtn.type = 'button';
    notionSyncBtn.onclick = handle(async () => {
      try {
        const res = await api('/api/projects/' + project + '/notion-kb/sync-topics', 'POST');
        if (typeof notify === 'function') notify(res.message, 'ok');
      } catch (err) {
        if (String(err.message || '').includes('数据库链接') || String(err.message || '').includes('Notion 集成密钥')) {
          if (typeof notify === 'function') notify('请先配置 Notion 数据库链接与集成密钥，已为你打开设置面板。', 'info');
          if (typeof openConfigSection === 'function') await openConfigSection('notionKbPanel');
        } else {
          throw err;
        }
      }
    });
    const configBtn = element('button', '配置清洗与选题规则', 'ghost');
    configBtn.type = 'button';
    configBtn.onclick = handle(() => openConfigSection('rulesCard'));
    const headTools = element('div', '', 'formActions');
    headTools.append(notionSyncBtn, feishuBtn, configBtn, refresh);
    const header = element('div', '', 'sectionTitle');
    header.append(element('h2', '每日选题短名单'), headTools);
    panel.append(header, element('p', '深度解析四维采集作品（视频与图文发了什么、表达了什么）及评论区真实原话，经去重、官方通告过滤、撞题筛查与防白做诊断后，输出可直接喂给下游 AI 生成素材的完整选题包。', 'fieldHelp'), body);
    async function load() {
      refresh.disabled = true;
      try {
        syncLaneUI();
        const lanes = getLanes();
        const data = await api(endpoint(project));
        if (!panel.isConnected || (typeof projectId !== 'undefined' && project !== projectId)) return;
        const reviewsOpen = body.querySelector('.readerReviews')?.open || false;
        body.replaceChildren();
        const projSettings = typeof currentProject === 'function' ? (currentProject()?.settings || {}) : {};
        const hud = element('div', '', 'dailySignalHud');
        const nicheText = (projSettings.niche_name || '').trim();
        const pillarsText = projSettings.content_pillars || '实用方法与工具, 热议话题拆解, 痛点加解法';
        const windowDays = projSettings.signal_window_days || 7;
        const workCount = (data.work_signals || []).length;
        const filteredCount = (data.filtered_signals || []).length;
        hud.append(
          element('span', `${nicheText ? '赛道：' + nicheText + ' ｜ ' : ''}定位栏目：${pillarsText}`, 'hudPill accent'),
          element('span', `近 ${windowDays} 天四维信号：原话 ${data.signals.length} 条 · 已深读作品 ${workCount} 条${filteredCount ? ` · 自动拦截 ${filteredCount} 条` : ''}`, 'hudPill'),
          element('span', `今日短名单 ${data.shortlist.length} / 候选池 ${data.candidates.length}`, 'hudPill')
        );
        body.append(hud);

        function formatAiHandoffPrompt(topic, chosenTitle, chosenHook) {
          const plan = topic.action_plan || {};
          const rulesText = (plan.ai_handoff_rules || projSettings.ai_handoff_rules || '').trim();
          const lines = [
            '# 选题制作交接单（供下游 AI 直接生成视频脚本 / 图文素材）',
            '',
            ...(rulesText ? ['## 0. 创作硬性铁律（防读者看不懂 · 防没人看 · 防瞎编）', rulesText, ''] : []),
            '## 1. 选题定位与要干嘛（任务定义）',
            `- **选定标题**：${chosenTitle || topic.problem}`,
            `- **原始痛点问题**：${topic.problem}`,
            nicheText ? `- **所属赛道**：${nicheText}` : '',
            plan.pillar ? `- **账号定位栏目**：${plan.pillar}` : '',
            plan.suggested_format ? `- **建议产出形式**：${plan.suggested_format}` : '',
            plan.target_scene ? `- **目标受众与痛点场景**：${plan.target_scene}` : '',
            `- **这期具体要干嘛**：${plan.what_to_make || topic.payoff}`,
            plan.plain_translation ? `- **人话转化要求（禁自嗨术语）**：${plan.plain_translation}` : '',
            '',
            '## 2. 核心表达内容（必须传达清楚的核心主张）',
            `- **核心表达主张**：${plan.core_message || topic.payoff}`,
            `- **开场前3秒/首屏钩子**：${chosenHook || topic.hook}`,
            `- **读者看完能得到什么**：${topic.payoff}`,
            plan.gap_analysis ? `- **差异化切口（避开常规废话）**：${plan.gap_analysis}` : '',
            `- **为什么选这题（需求背书）**：${plan.why_selected || topic.reason}`,
          ];
          if (plan.title_hooks?.length) {
            lines.push('', '## 3. 备选标题与钩子参考');
            for (const h of plan.title_hooks) {
              lines.push(`- 【${h.style}】标题：${h.title} ｜ 开场钩子：${h.hook}`);
            }
          }
          lines.push('', '## 4. 内容展开结构建议');
          if (plan.video_plan?.length) {
            lines.push('### 若制作视频（口播/实操分镜）：');
            plan.video_plan.forEach((step, i) => lines.push(`${i + 1}. ${step}`));
          }
          if (plan.carousel_plan?.length) {
            lines.push('', '### 若制作图文（多页图卡结构）：');
            plan.carousel_plan.forEach(pageLine => lines.push(`- ${pageLine}`));
          }
          if (plan.asset_checklist?.length) {
            lines.push('', '### 画面与素材要素清单：');
            plan.asset_checklist.forEach(item => lines.push(`- ${item}`));
          }
          lines.push('', '## 5. 选题内的真实信息与原帖提取干货（请严格基于以下事实生成素材，切勿凭空编造）');
          if (plan.source_excerpts?.length) {
            plan.source_excerpts.forEach((ex, idx) => {
              const meta = [mediaLabels[ex.media_kind] || '原文', ex.author, ex.metrics, ex.url].filter(Boolean).join(' · ');
              lines.push(`### 原始材料 ${idx + 1}：${ex.label}${meta ? '（' + meta + '）' : ''}`);
              lines.push(ex.text);
              lines.push('');
            });
          } else {
            lines.push('（当前仅收录评论痛点原话，若需具体工具参数请结合实测补充）');
          }
          if (topic.evidence?.length) {
            lines.push('## 6. 评论区真实读者痛点原话与出处');
            for (const ev of topic.evidence) {
              const urlPart = ev.source_url ? ` ｜ 原帖：${ev.source_url}` : '';
              lines.push(`- 读者原话：「${ev.quote}」 — ${[lanes[ev.lane] || ev.lane, ev.reader, ev.author, ev.source_label].filter(Boolean).join(' / ')}${urlPart}`);
            }
          }
          lines.push(
            '',
            '## 7. 多平台配套发布文案输出规范（完成后可直接粘贴回工作台「发布台」一键解析预检）',
            '请在脚本或图文分页完成后，附带按以下二级标题格式输出各平台差异化配套文案：',
            '- `## 小红书`（标题 ≤ 20 字，正文禁放外链及「私信/微信号」等导流词，封面建议 3:4 竖版）',
            '- `## 抖音`（标题 ≤ 30 字，#话题标签不超过 5 个，禁放不可点外链）',
            '- `## B站`（标题 ≤ 80 字，干货时间轴简介，可放带 utm_source=bilibili 的参考链接，封面 4:3 或 16:9 横版）',
            '- `## X`（精炼观点串推或单帖权重 ≤ 280，支持附带 utm_source=x 链接）'
          );
          return lines.filter((line, idx, arr) => line !== '' || arr[idx - 1] !== '').join('\n');
        }

        function formatAiHandoffJson(topic, chosenTitle, chosenHook) {
          const plan = topic.action_plan || {};
          return JSON.stringify({
            niche: nicheText,
            ai_guardrails: plan.ai_handoff_rules || projSettings.ai_handoff_rules || '',
            viability: plan.viability || null,
            topic_title: chosenTitle || topic.problem,
            original_problem: topic.problem,
            pillar: plan.pillar || '',
            suggested_format: plan.suggested_format || '',
            target_scene: plan.target_scene || '',
            what_to_do: plan.what_to_make || '',
            core_message: plan.core_message || '',
            plain_language_guide: plan.plain_translation || '',
            differentiation_gap: plan.gap_analysis || '',
            why_selected: plan.why_selected || topic.reason,
            opening_hook: chosenHook || topic.hook,
            reader_payoff: topic.payoff,
            title_hook_options: plan.title_hooks || [],
            video_storyboard: plan.video_plan || [],
            carousel_slides: plan.carousel_plan || [],
            asset_checklist: plan.asset_checklist || [],
            extracted_source_facts: plan.source_excerpts || [],
            reader_quotes_and_links: (topic.evidence || []).map(ev => ({
              lane: ev.lane,
              media_kind: ev.media_kind || 'text',
              quote: ev.quote,
              reader: ev.reader || '',
              author: ev.author || '',
              source_label: ev.source_label || '',
              source_url: ev.source_url || '',
              metrics: ev.metrics || null
            }))
          }, null, 2);
        }

        function candidate(topic, locked, isShortlist = false) {
          const card = element('article', '', isShortlist ? 'topicActionCard isShortlist' : 'topicActionCard');
          const plan = topic.action_plan || {};
          let chosenTitle = topic.problem;
          let chosenHook = topic.hook;

          if (plan.pillar || plan.suggested_format || plan.metrics_summary || plan.viability) {
            const metaRow = element('div', '', 'topicMetaPills');
            if (plan.viability?.grade) {
              metaRow.append(element('span', plan.viability.grade, 'topicTag viability-' + (plan.viability.tone || 'info')));
            }
            if (plan.pillar) metaRow.append(element('span', plan.pillar, 'topicTag pillar'));
            if (plan.suggested_format) metaRow.append(element('span', plan.suggested_format, 'topicTag format'));
            if (plan.metrics_summary) metaRow.append(element('span', '可见热度 · ' + plan.metrics_summary, 'topicTag metrics'));
            if (plan.lanes?.length) metaRow.append(element('span', plan.lanes.join(' / '), 'topicTag lane'));
            card.append(metaRow);
          }

          card.append(element('h3', topic.problem));

          if (plan.viability?.checks?.length) {
            const checkStrip = element('div', '', 'viabilityCheckStrip');
            for (const chk of plan.viability.checks) {
              const item = element('span', `${chk.ok ? '✓' : '!'} ${chk.label}：${chk.detail}`, chk.ok ? 'vCheck ok' : 'vCheck warn');
              checkStrip.append(item);
            }
            card.append(checkStrip);
          }

          if (plan.why_selected || plan.what_to_make || plan.core_message) {
            const briefBox = element('div', '', 'actionBriefBox');
            if (plan.why_selected) {
              const whyLine = element('p', '', 'whySelectedLine');
              whyLine.append(element('strong', '为什么选这题：'), document.createTextNode(plan.why_selected));
              briefBox.append(whyLine);
            }
            if (plan.what_to_make) {
              const makeLine = element('p', '', 'whatToMakeLine');
              makeLine.append(element('strong', '这题具体要干嘛：'), document.createTextNode(plan.what_to_make));
              briefBox.append(makeLine);
            }
            if (plan.core_message) {
              const coreLine = element('p', '', 'coreMessageLine');
              coreLine.append(element('strong', '核心表达什么主张：'), document.createTextNode(plan.core_message));
              briefBox.append(coreLine);
            }
            if (plan.plain_translation) {
              const plainLine = element('p', '', 'plainGuideLine');
              plainLine.append(element('strong', '防看不懂（人话转化）：'), document.createTextNode(plan.plain_translation));
              briefBox.append(plainLine);
            }
            if (plan.target_scene || plan.gap_analysis) {
              const gapLine = element('p', '', 'gapAnalysisLine');
              const parts = [];
              if (plan.target_scene) parts.push('受众场景：' + plan.target_scene);
              if (plan.gap_analysis) parts.push('差异化切口：' + plan.gap_analysis);
              gapLine.append(element('strong', '场景与切口：'), document.createTextNode(parts.join(' ｜ ')));
              briefBox.append(gapLine);
            }
            card.append(briefBox);
          }

          for (const [label, value] of [['开头钩子', topic.hook], ['留人点 · 看完能得到什么', topic.payoff], ['推荐理由', topic.reason]]) {
            const line = element('p');
            line.append(element('strong', label + '　'), document.createTextNode(value));
            card.append(line);
          }

          let aiPromptPreview = null;
          const syncPromptPreview = () => {
            if (aiPromptPreview) aiPromptPreview.textContent = formatAiHandoffPrompt(topic, chosenTitle, chosenHook);
          };

          if (plan.title_hooks?.length && !topic.action) {
            const hookBox = element('div', '', 'hookChoiceGroup');
            hookBox.append(element('small', '参考标题与开场切入角度（点选后自动同步到下方 AI 交接单）：', 'hookChoiceLabel'));
            const hookList = element('div', '', 'hookChoiceList');
            plan.title_hooks.forEach((opt, idx) => {
              const chip = element('button', '', idx === 0 ? 'hookOption active' : 'hookOption');
              chip.type = 'button';
              chip.append(element('span', opt.style, 'hookStyleBadge'), element('strong', opt.title), element('small', '切入：' + opt.hook));
              chip.onclick = () => {
                chosenTitle = opt.title;
                chosenHook = opt.hook;
                for (const sibling of hookList.querySelectorAll('.hookOption')) sibling.classList.remove('active');
                chip.classList.add('active');
                syncPromptPreview();
              };
              hookList.append(chip);
            });
            hookBox.append(hookList);
            card.append(hookBox);
          }

          if (plan.video_plan?.length || plan.carousel_plan?.length || plan.asset_checklist?.length) {
            const blueprint = element('details', '', 'actionBlueprintFold');
            if (isShortlist || locked) blueprint.open = true;
            blueprint.append(element('summary', '具体制作方案（视频分镜拍法 · 图文分页排版 · 素材准备清单）'));

            if (plan.video_plan?.length || plan.carousel_plan?.length) {
              const dualGrid = element('div', '', 'executionDualGrid');
              if (plan.video_plan?.length) {
                const vCol = element('div', '', 'executionPlanBox');
                vCol.append(element('h4', '拍短视频 / 口播怎么拍（分镜节奏）'));
                const vList = element('ol', '', 'actionStepList');
                for (const step of plan.video_plan) vList.append(element('li', step));
                vCol.append(vList);
                dualGrid.append(vCol);
              }
              if (plan.carousel_plan?.length) {
                const cCol = element('div', '', 'executionPlanBox');
                cCol.append(element('h4', '发图文笔记怎么做（多页图卡结构）'));
                const cList = element('ul', '', 'assetCheckList');
                for (const p of plan.carousel_plan) cList.append(element('li', p));
                cCol.append(cList);
                dualGrid.append(cCol);
              }
              blueprint.append(dualGrid);
            }

            if (plan.asset_checklist?.length) {
              const assetList = element('ul', '', 'assetCheckList');
              for (const item of plan.asset_checklist) assetList.append(element('li', item));
              blueprint.append(element('h4', '需要准备的画面与素材清单'), assetList);
            }

            if (plan.source_excerpts?.length) {
              blueprint.append(element('h4', '原帖/原视频提取的核心内容参考'));
              const exList = element('div', '', 'sourceExcerptList');
              for (const ex of plan.source_excerpts) {
                const exItem = element('div', '', 'sourceExcerptItem');
                const exHead = element('div', '', 'workSignalHead');
                exHead.append(
                  element('span', mediaLabels[ex.media_kind] || '原文', 'signalMediaTag'),
                  element('strong', ex.label)
                );
                if (ex.url?.startsWith('http')) {
                  const link = element('a', '打开原帖');
                  link.href = ex.url; link.target = '_blank'; link.rel = 'noopener noreferrer';
                  exHead.append(link);
                }
                exItem.append(exHead, element('p', ex.text));
                exList.append(exItem);
              }
              blueprint.append(exList);
            }
            card.append(blueprint);
          }

          if (topic.evidence_summary) card.append(element('p', topic.evidence_summary, 'fieldHelp'));
          if (topic.rank_reason) {
            const rankFold = element('details', '', 'rankMetaFold');
            rankFold.append(
              element('summary', '查看排序分值与待核实项'),
              element('p', '排序依据：' + topic.rank_reason),
              element('p', topic.angle_source + ' · 优先角度：' + (topic.preferred_angles.join('、') || '未命中') + ' · 回避角度：' + (topic.avoided_angles.join('、') || '未命中')),
              element('p', '待核实：' + (topic.gaps.join('；') || '已具备多处来源，仍需核对原文是否支持题目。'))
            );
            card.append(rankFold);
          }
          if (topic.previous_lock_day) {
            const previous = element('details');
            const list = element('ul');
            list.append(...topic.previous_evidence.map(quoteRow));
            previous.append(element('summary', '上次锁题 ' + topic.previous_lock_day + ' · 查看当时依据'), list);
            for (const work of topic.previous_works || []) {
              if (!work.url.startsWith('https://') && !work.url.startsWith('http://')) continue;
              const link = element('a', '关联作品 · ' + work.title + ' · ' + work.account);
              link.href = work.url;
              link.target = '_blank';
              link.rel = 'noopener noreferrer';
              previous.append(link);
            }
            card.append(previous);
          }
          if (topic.rule_version !== undefined) card.append(element('small', '批次 #' + topic.run_id + ' · 推荐规则 v' + topic.rule_version));
          for (const rule of topic.matched_rules || []) {
            card.append(element('p', '命中 v' + rule.version + '「' + rule.keyword + '」：' + directions[rule.direction]));
          }
          if (topic.return_reason) card.append(element('p', topic.return_reason));
          if (topic.new_evidence?.length) {
            const additions = element('ul');
            additions.append(...topic.new_evidence.map(quoteRow));
            card.append(additions);
          }
          const details = element('details');
          const evidence = element('ul');
          evidence.append(...topic.evidence.map(quoteRow));
          details.append(element('summary', topic.evidence.some(item => item.lane === 'material') ? '查看选题依据' : '查看读者原话'), evidence);
          card.append(details);

          const handoffFold = element('details', '', 'aiHandoffFold');
          aiPromptPreview = element('pre', '', 'aiHandoffPre');
          handoffFold.ontoggle = () => {
            if (handoffFold.open) syncPromptPreview();
          };
          handoffFold.append(
            element('summary', '查看直接喂给 AI 的完整选题交接包（含任务目标 · 核心表达 · 展开结构 · 真实原帖干货）'),
            aiPromptPreview
          );
          card.append(handoffFold);

          const copyBtn = element('button', '复制给 AI 的完整选题包', 'secondary');
          copyBtn.type = 'button';
          copyBtn.onclick = async () => {
            const text = formatAiHandoffPrompt(topic, chosenTitle, chosenHook);
            try {
              await navigator.clipboard.writeText(text);
              if (typeof notify === 'function') notify('已复制完整 AI 选题交接包（含要干嘛、表达主张、结构与真实提取干货），可直接发给 AI 做素材', 'ok');
            } catch {
              handoffFold.open = true;
              syncPromptPreview();
            }
          };

          const copyJsonBtn = element('button', '复制 JSON 包', 'ghost');
          copyJsonBtn.type = 'button';
          copyJsonBtn.onclick = async () => {
            const text = formatAiHandoffJson(topic, chosenTitle, chosenHook);
            try {
              await navigator.clipboard.writeText(text);
              if (typeof notify === 'function') notify('已复制结构化 JSON 选题包，可直接传给自动化脚本或 Agent 工作流', 'ok');
            } catch {
              handoffFold.open = true;
              aiPromptPreview.textContent = text;
            }
          };

          const makeDraftBtn = isPrimary => {
            const btn = element('button', isPrimary ? '一键生成初稿（进成稿库）→' : '锁定并生成初稿 →', isPrimary ? 'primary' : 'secondary');
            btn.type = 'button';
            btn.onclick = handle(async () => {
              const oldText = btn.textContent;
              btn.disabled = true;
              btn.textContent = '正在生成初稿…';
              try {
                const created = await api(endpoint(project) + '/create-draft', 'POST', {
                  problem: topic.problem,
                  title: chosenTitle || topic.problem,
                  hook: chosenHook || '',
                });
                if (typeof refreshNavigationCounts === 'function') refreshNavigationCounts(project);
                if (typeof notify === 'function') {
                  notify(`已生成初稿《${created.title}》（${created.engine === 'model' ? 'AI 大模型撰写' : '证据原句拼装'}），已为你打开成稿库！`, 'ok');
                }
                if (typeof window.openLibrary === 'function') {
                  await window.openLibrary('drafts', {run_id: created.run_id});
                } else {
                  await load();
                }
              } finally {
                btn.disabled = false;
                btn.textContent = oldText;
              }
            });
            return btn;
          };

          if (!locked) {
            const actions = element('div', '', 'stageActionBar');
            const choices = topic.action ? {restore: '放回候选池'} : {lock: '锁定此题', ...decisions};
            for (const [action, label] of Object.entries(choices)) {
              const button = element('button', label, action === 'lock' ? 'primary' : 'ghost');
              button.onclick = handle(async () => {
                const locking = action === 'lock';
                await api(endpoint(project) + (locking ? '/lock' : '/decision'), 'POST',
                  locking ? {problem: topic.problem} : {problem: topic.problem, action});
                await load();
              });
              actions.append(button);
              if (action === 'lock') actions.append(makeDraftBtn(false), copyBtn, copyJsonBtn);
            }
            card.append(actions);
          } else {
            const actions = element('div', '', 'stageActionBar');
            actions.append(makeDraftBtn(true), copyBtn, copyJsonBtn);
            card.append(actions);
          }
          return card;
        }
        for (const topic of data.shortlist) body.append(candidate(topic, false, true));
        if (data.work_signals?.length) {
          const worksFold = element('details', '', 'workSignalsFold');
          worksFold.append(element('summary', `四维已解析作品信号库（${data.work_signals.length} 条视频/图文 · 含发了什么与评论原话）`));
          const worksList = element('ul', '', 'workSignalList');
          for (const w of data.work_signals) {
            const li = element('li', '', 'workSignalItem');
            const topRow = element('div', '', 'workSignalHead');
            topRow.append(
              element('span', mediaLabels[w.media_kind] || '作品', 'signalMediaTag'),
              element('span', w.lane_label || lanes[w.lane] || w.lane, 'topicTag lane'),
              element('strong', w.title)
            );
            if (w.metrics_summary) topRow.append(element('small', w.metrics_summary, 'workMetricText'));
            if (w.url?.startsWith('http')) {
              const a = element('a', '查看原帖');
              a.href = w.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
              topRow.append(a);
            }
            li.append(topRow, element('p', '核心表达：' + w.one_liner, 'fieldHelp'));
            if (w.body_excerpt && w.body_excerpt !== w.one_liner) {
              const bodyFold = element('details');
              bodyFold.append(element('summary', '查看解析出的作品正文 / OCR / 视频转写详情'), element('p', w.body_excerpt, 'fieldHelp'));
              li.append(bodyFold);
            }
            if (w.top_comments?.length) {
              const cList = element('ul', '', 'workTopComments');
              for (const c of w.top_comments) {
                const ci = element('li');
                ci.append(element('q', c.quote));
                if (c.reader) ci.append(element('small', ' — ' + c.reader));
                cList.append(ci);
              }
              li.append(cList);
            }
            worksList.append(li);
          }
          worksFold.append(worksList);
          body.append(worksFold);
        }
        if (data.filtered_signals?.length) {
          const filteredFold = element('details', '', 'filteredSignalsFold');
          filteredFold.append(element('summary', `自动清洗已拦截信号（${data.filtered_signals.length} 条）`));
          const fList = element('ul', '', 'workSignalList');
          for (const f of data.filtered_signals) {
            const li = element('li', '', 'workSignalItem isFiltered');
            li.append(element('strong', f.title), document.createTextNode(' · '), element('span', f.filter_reason, 'filterReasonBadge'));
            fList.append(li);
          }
          filteredFold.append(fList);
          body.append(filteredFold);
        }
        const trials = element('details');
        trials.append(element('summary', '盲选计时记录'), element('p', '请从采集管理的「直接盲选并计时」开始，以免先看到今日排名。'));
        for (const trial of data.blind_trials || []) {
          const result = trial.rank ? trial.choice + ' · 原排第 ' + trial.rank : '今天都不写';
          trials.append(element('p', trial.started.slice(0, 10) + ' · ' + result + ' · 用时 ' + trial.seconds + ' 秒 · 短名单 ' + trial.shortlist_size + ' / 候选 ' + trial.size));
        }
        body.append(trials);
        if (data.candidates.length > data.shortlist.length) {
          const pool = element('details');
          pool.append(element('summary', '查看全部候选（' + data.candidates.length + '）'));
          pool.ontoggle = () => {
            if (pool.open && pool.children.length === 1) {
              for (const topic of data.candidates) pool.append(candidate(topic, false));
            }
          };
          body.append(pool);
        }
        if (!data.shortlist.length) {
          const emptyBox = element('div', '', 'actionBriefBox');
          emptyBox.append(
            element('p', data.deferred?.length ? '当前没有待选题。可从暂存记录放回候选。' : '暂无待选题。可到采集管理记录读者原话，或从平台任务采集可见评论。')
          );
          if (!data.deferred?.length) {
            const quickBar = element('div', '', 'formActions');
            const goLane = element('button', '1. 填写项目赛道方向', 'secondary');
            goLane.type = 'button';
            goLane.onclick = handle(() => openConfigSection('laneConfig'));
            const goCollect = element('button', '2. 去采集管理添加四维任务', 'primary');
            goCollect.type = 'button';
            goCollect.onclick = () => byId('channelNav')?.click();
            quickBar.append(goLane, goCollect);
            emptyBox.append(quickBar);
          }
          body.append(emptyBox);
        }
        if (data.deferred?.length) {
          const deferred = element('details');
          deferred.append(element('summary', '暂存记录（' + data.deferred.length + '）'));
          for (const topic of data.deferred) {
            deferred.append(element('small', deferralReasons[topic.action]), candidate(topic, false));
          }
          body.append(deferred);
        }
        if (data.locked.length) {
          body.append(element('h3', '已锁定'));
          for (const topic of data.locked) body.append(candidate(topic, true));
        }
        if (data.history?.length) {
          const history = element('details');
          history.append(element('summary', '近期锁题记录'));
          for (const entry of data.history) {
            history.append(element('small', entry.day), candidate(entry, true));
          }
          body.append(history);
        }
        if (data.decision_history?.length) {
          const log = element('details');
          log.append(element('summary', '历史处理决定'));
          for (const item of data.decision_history) {
            const detail = element('details');
            detail.append(element('summary', [item.day, decisions[item.action] || '放回候选池', item.topic.problem].join(' · ')), candidate(item.topic, true));
            log.append(detail);
          }
          body.append(log);
        }
        const reviews = element('details', '', 'readerReviews');
        reviews.open = reviewsOpen;
        reviews.append(element('summary', '作品复盘与推荐规则'));
        if (!data.pending_reviews?.length) reviews.append(element('p', '暂无待确认复盘。可在发布管理的作品复盘中保存结论。'));
        for (const review of data.pending_reviews || []) {
          const editor = element('form');
          const term = element('input');
          term.required = true;
          term.maxLength = 120;
          term.value = review.title.slice(0, 120);
          const keyword = element('label', '匹配选题标题的关键词');
          keyword.append(term);
          const effect = element('label', '命中时');
          const select = element('select');
          for (const [value, label] of Object.entries(directions)) select.add(new Option(label, value));
          select.value = review.decision === '继续做' ? 'promote' : 'demote';
          effect.append(select);
          editor.append(element('h3', review.title), element('p', [review.platform, review.account, review.decision, review.note].join(' · ')),
            keyword, effect, element('button', '确认规则并用于新批次', 'secondary'));
          editor.onsubmit = handle(async () => {
            await api(endpoint(project) + '/rules/confirm', 'POST', {target_id: review.target_id,
              reviewed_at: review.reviewed_at, keyword: term.value, direction: select.value});
            await load();
          });
          reviews.append(editor);
        }
        for (const rule of [...(data.rules || [])].reverse()) {
          reviews.append(element('p', 'v' + rule.version + ' · ' + directions[rule.direction] + '「' + rule.keyword + '」'),
            element('small', [rule.confirmed, rule.review.title, rule.review.decision, rule.review.note].join(' · ')));
        }
        if (data.batches?.length) {
          const label = element('label', '按批次重算');
          const select = element('select');
          for (const batch of data.batches) select.add(new Option('#' + batch.id + ' ' + batch.name + ' · v' + batch.version, batch.id));
          label.append(select);
          const open = element('button', '打开批次重算', 'secondary');
          open.onclick = handle(() => openRun(Number(select.value))());
          reviews.append(label, open, element('p', '打开批次后，在「批次重算与 Notion 远端归档」中确认创建重算副本。', 'fieldHelp'));
        }
        body.append(reviews);
        if (data.signals.length) {
          const log = element('details');
          const list = element('ul');
          const names = [...new Set(data.signals.map(signal => signal.problem).filter(Boolean))];
          const groups = element('datalist');
          groups.id = 'readerProblemNames';
          groups.append(...names.map(name => new Option(name, name)));
          for (const signal of data.signals) {
            const row = quoteRow(signal);
            const edit = element('details');
            const editor = element('form');
            const label = element('label', '归并到问题');
            const input = element('input');
            input.value = signal.problem || '';
            input.required = true;
            input.maxLength = 120;
            input.setAttribute('list', groups.id);
            label.append(input);
            editor.append(label, element('button', '保存归并', 'secondary'));
            editor.onsubmit = handle(async () => {
              await api(endpoint(project) + '/' + signal.id, 'PATCH', {problem: input.value.trim()});
              await load();
            });
            edit.append(element('summary', signal.problem || '整理问题'), editor);
            row.append(edit);
            list.append(row);
          }
          log.append(element('summary', '近期收录的原话'), groups, list);
          body.append(log);
        }
      } catch (error) {
        body.replaceChildren(element('p', error.message));
      } finally {
        refresh.disabled = false;
      }
    }
    refresh.onclick = load;
    load();
    return panel;
  }

  syncLaneUI();
  window.readerSignals = {daily, resetEntry, syncLaneUI};
})();
