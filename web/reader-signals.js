(() => {
  const form = byId('readerSignalForm');
  const status = byId('readerSignalStatus');
  const endpoint = project => '/api/projects/' + project + '/signals';
  const lanes = {own: '本号提问', peer: '同赛道', scene: '生活与工作', trend: '站内热议'};
  const decisions = {skip: '跳过', later: '明天再看', await_evidence: '等待新依据'};
  const deferralReasons = {skip: '已手动跳过，可随时放回候选池。', later: '今天暂缓，明天回到候选池。', await_evidence: '当前依据与暂缓时相同，收录不同依据后重新推荐。'};
  const directions = {promote: '优先推荐', demote: '降低优先级'};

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
    row.append(element('q', signal.quote), document.createTextNode(' '));
    const label = [lanes[signal.lane], signal.reader, signal.author, signal.source_label].filter(Boolean).join(' · ');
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
    const dialog = element('dialog');
    dialog.setAttribute('aria-label', '选题盲选');
    const close = element('button', '退出');
    close.onclick = () => dialog.close();
    dialog.onclose = () => dialog.remove();
    dialog.append(close, element('p', '正在准备本轮候选…'));
    document.body.append(dialog);
    dialog.showModal();
    try {
      const trial = await api(endpoint(project) + '/blind', 'POST', {});
      if (!dialog.open) return;
      dialog.replaceChildren(close, element('h2', '盲选已开始计时'), element('p', '按随机顺序展示。选择一个你愿意写的题，或选择今天都不写。'));
      const options = element('fieldset');
      const choose = (label, choice) => {
        const button = element('button', label);
        button.onclick = handle(async () => {
          options.disabled = true;
          try {
            const result = await api(endpoint(project) + '/blind/' + trial.id, 'POST', {choice});
            dialog.replaceChildren(close, element('p', (result.rank ? '所选题原排第 ' + result.rank : '本轮未选题') + '，用时 ' + result.seconds + ' 秒。'));
          } finally { options.disabled = false; }
        });
        return button;
      };
      for (const topic of trial.cards) {
        const evidence = element('ul');
        evidence.append(...topic.evidence.map(quoteRow));
        options.append(element('h3', topic.problem), element('p', topic.hook), element('p', topic.payoff), evidence);
        for (const gap of topic.gaps) options.append(element('small', gap));
        options.append(choose('选这条', topic.problem));
      }
      options.append(choose('今天都不写', null));
      dialog.append(options);
    } catch (error) { dialog.replaceChildren(close, element('p', error.message)); }
  }

  const blindEntry = element('button', '直接盲选并计时', 'ghost');
  blindEntry.onclick = () => blind(projectId);
  byId('readerSignalEntry').after(blindEntry);

  function daily(project) {
    const panel = element('section', '', 'workCard readerDaily');
    const body = element('div');
    const refresh = element('button', '刷新', 'ghost');
    const header = element('div', '', 'sectionTitle');
    header.append(element('h2', '每日选题短名单'), refresh);
    panel.append(header, element('p', '从已分析批次和近七天的读者问题中推荐，也可以从完整候选池直接锁题。', 'fieldHelp'), body);
    async function load() {
      refresh.disabled = true;
      try {
        const data = await api(endpoint(project));
        const reviewsOpen = body.querySelector('.readerReviews')?.open || false;
        body.replaceChildren();
        function candidate(topic, locked) {
          const card = element('article');
          card.append(element('h3', topic.problem));
          for (const [label, value] of [['开头钩子', topic.hook], ['留人点 · 看完能得到什么', topic.payoff], ['推荐理由', topic.reason]]) {
            const line = element('p');
            line.append(element('strong', label + '　'), document.createTextNode(value));
            card.append(line);
          }
          if (topic.evidence_summary) card.append(element('p', topic.evidence_summary, 'fieldHelp'));
          if (topic.rank_reason) {
            card.append(element('p', '排序依据：' + topic.rank_reason), element('p', topic.angle_source + ' · 优先角度：' + (topic.preferred_angles.join('、') || '未命中') + ' · 回避角度：' + (topic.avoided_angles.join('、') || '未命中')));
            card.append(element('p', '待核实：' + (topic.gaps.join('；') || '已具备多处来源，仍需核对原文是否支持题目。')));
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
          if (!locked) {
            const actions = element('div', '', 'stageActionBar');
            const choices = topic.action ? {restore: '放回候选池'} : {lock: '锁定此题', ...decisions};
            for (const [action, label] of Object.entries(choices)) {
              const button = element('button', label, action === 'lock' ? 'secondary' : 'ghost');
              button.onclick = handle(async () => {
                const locking = action === 'lock';
                await api(endpoint(project) + (locking ? '/lock' : '/decision'), 'POST',
                  locking ? {problem: topic.problem} : {problem: topic.problem, action});
                await load();
              });
              actions.append(button);
            }
            card.append(actions);
          }
          return card;
        }
        for (const topic of data.shortlist) body.append(candidate(topic, false));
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
        if (!data.shortlist.length) body.append(element('p', data.deferred?.length ? '当前没有待选题。可从暂存记录放回候选。' : '暂无待选题。可到采集管理记录读者原话，或从平台任务采集可见评论。'));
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

  window.readerSignals = {daily, resetEntry};
})();
