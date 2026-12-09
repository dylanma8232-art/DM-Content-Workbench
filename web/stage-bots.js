(() => {
  const stages = {
    collection: ['采集', '读取采集目标，交回真实作品的标题、链接和原文。'],
    cleaning: ['清洗', '逐条读取本批原始素材，交回整理后的文字和保留或剔除的原因。'],
    analysis: ['分析', '竞品看开头和遗漏的问题，场景看读者卡在哪一步，热点核对时间和出处，自有账号区分作品表达与反馈，订阅资料区分事实与判断。每个发现须引用保留素材的原文。'],
    topic: ['选题', '读取分析结论和证据，交回一批候选题，写明开头钩子、读者收获、推荐理由和来源。'],
  };
  const labels = {queued:'等助手领取', running:'处理中', succeeded:'已完成', failed:'失败'};
  const board = byId('stageBotBoard');
  const tokenBox = byId('stageBotToken');
  let current = null;

  function button(title, action) {
    const node = element('button', title, 'secondary');
    node.type = 'button';
    node.addEventListener('click', handle(action));
    return node;
  }

  function field(title, control) {
    const label = element('label', title);
    label.append(control);
    return label;
  }

  function close() {
    clearTimeout(current?.timer);
    current = null;
    board.replaceChildren();
    tokenBox.replaceChildren();
    byId('stageBotCreate').reset();
  }

  async function displayJobs(session, list) {
    const {jobs} = await api(session.path + '/jobs');
    if (session !== current) return;
    list.replaceChildren();
    if (!jobs.length) list.append(element('p', '还没有派给助手的任务。'));
    for (const job of jobs) {
      const stage = stages[job.stage_id]?.[0] || job.stage_id;
      const status = job.lease_expired ? '租约已过期，等待助手重新领取' : labels[job.status] || job.status;
      const line = element('p', (job.trial_id ? '样本试跑（批次 ' + job.sample_run + '，素材 ' + job.sample_material + '） · ' : '') + stage + ' · ' + status);
      if (job.bot_name) line.append(' · ' + job.bot_name);
      if (job.run_id) line.append(' ', button('打开批次 ' + job.run_id, async () => {
        const run = await request('/' + job.run_id);
        if (session === current) await show(run);
      }));
      if (job.error?.message) line.append(' · ' + job.error.message);
      if (job.trial_result) {
        const result = job.trial_result;
        line.append(element('span',' · 清洗决定：' + result.decision));
        if (job.stage_id === 'analysis') {
          for (const insight of result.insights) line.append(element('span',' · ' + insight.pain_point + '（原话：' + insight.quote + '）'));
          if (job.activated) line.append(' · 此模板曾启用');
          else if (!result.insights.length) line.append(' · 没有可核对的发现，请换一条样本试跑。');
          else line.append(' ',button('启用这组分工', async () => {
            await api(session.path + '/trials/' + job.trial_id + '/activate','POST',{});
            if (current === session) await render(session);
          }));
        }
      }
      if (job.retry_id) line.append(' · 已重新派发');
      else if (job.status === 'failed') line.append(' ', button('重新派发' + stage, async () => {
        await api(session.path + '/jobs/' + encodeURIComponent(job.job_id) + '/retry', 'POST', {});
        await displayJobs(session, list);
      }));
      list.append(line);
    }
  }

  async function render(session) {
    const data = await api(session.path + '/admin');
    if (session !== current) return;
    board.replaceChildren();
    const guide = element('details');
    guide.append(element('summary', '怎样接入自己的模型或 Bot？'), element('p', '先创建助手，再给它分配环节并保存。工作台会随每个任务提供项目定位、本批输入、你写的任务说明，以及结果要包含的字段。'));
    guide.append(element('p', '兼容 OpenAI 接口的模型可在项目目录启动随附程序。把下面的模型地址和名称换成自己的，按提示输入助手密钥和模型密钥。每个独立助手可以运行一个程序。'), element('pre', '.venv/bin/python tools/model_stage_worker.py --project ' + session.project + ' --model-base https://你的模型服务/v1 --model 你的模型名称'));
    guide.append(element('p', '采集助手需要能读取真实来源。随附程序用 --records 指定已经采到的 JSON 记录。要按目标搜索平台，请接入能访问该平台的采集 Bot。'));
    board.append(guide);
    guide.append(element('p','Grok 模型可通过 xAI 的模型 API 使用。独立云 Agent 支持工作台的 HTTPS 异步任务协议时，用下面的方式连接，按提示输入两份独立密钥。会话分享链接不能直接领取任务。'),element('pre','.venv/bin/python tools/model_stage_worker.py --project '+session.project+' --agent-base https://你的服务/agent'));
    const assistants = element('div');
    function showAssistants(bots) {
      assistants.replaceChildren();
      for (const bot of bots) {
        const assigned = data.bindings.filter(binding => binding.bot_id === bot.id).map(binding => stages[binding.stage_id][0]);
        const status = !bot.enabled ? '已停用' : bot.online ? '在线' : bot.last_seen_at ? '离线' : '尚未连接';
        const seen = bot.last_seen_at ? ' · 最近心跳 ' + new Date(bot.last_seen_at).toLocaleString() : '';
        const line = element('p', [bot.name, assigned.join('、') || '未分配环节', status].join(' · ') + seen + ' ');
        line.append(button(bot.enabled ? '停用助手' : '启用助手', async () => {
          await api(session.path + '/admin/' + encodeURIComponent(bot.id), 'PUT', {name:bot.name, enabled:!bot.enabled});
          await render(session);
        }));
        assistants.append(line);
      }
    }
    showAssistants(data.bots);
    board.append(assistants);
    const jobs = element('div');
    const template = element('section','','narrowCard');
    template.append(element('h3','双助手分工试跑'),element('p','内置采集 → 助手清洗 → 助手分析 → 内置选题。启用后会替换本项目四个阶段的分工，保留已保存的任务说明。'));
    const targets = {};
    for (const stage of ['cleaning','analysis']) {
      const select = element('select');
      select.add(new Option('选择已配置的助手',''));
      for (const bot of data.bots.filter(item => item.enabled && item.token_set)) select.add(new Option(bot.name,bot.id));
      targets[stage] = select;
      template.append(field(stages[stage][0] + '交给',select));
    }
    const run = element('input');
    run.type = 'number'; run.min = '1';
    const sample = element('select');
    let loaded = null;
    run.addEventListener('input', () => { loaded = null; sample.replaceChildren(); });
    template.append(field('真实素材的批次编号',run),button('查看本批素材',async () => {
      const id = Number(run.value);
      if (!(id > 0)) throw Error('请填写批次编号');
      const batch = await request('/' + id);
      if (current !== session || Number(run.value)!==id) return;
      if (String(batch.project_id)!==String(session.project)) throw Error('请选择本项目的批次');
      sample.replaceChildren();
      for (const row of batch.payload.materials.filter(item => item.body?.trim())) sample.add(new Option(row.id + ' · ' + row.title,row.id));
      loaded = id;
    }),field('仅发送这条素材',sample),element('p','试跑会把选中素材和项目画像交给所选助手，使用云模型可能计费。结果只保存在试跑记录中。'),button('发送样本试跑',async () => {
      if (!loaded || !sample.value || !targets.cleaning.value || !targets.analysis.value) throw Error('请先选择两个阶段的助手和一条素材');
      await api(session.path + '/trials','POST',{run_id:loaded,material_id:Number(sample.value),cleaning:targets.cleaning.value,analysis:targets.analysis.value});
      await displayJobs(session,jobs);
    }));
    board.append(template);
    for (const [id, [title, purpose]] of Object.entries(stages)) {
      const binding = data.bindings.find(item => item.stage_id === id) || {};
      const card = element('section', '', 'narrowCard');
      const select = element('select');
      select.add(new Option('工作台内置流程', ''));
      for (const bot of data.bots.filter(item => item.enabled)) select.add(new Option(bot.name, bot.id));
      select.value = binding.bot_id || '';
      const prompt = element('textarea');
      prompt.rows = 4;
      prompt.value = binding.instruction || '';
      const feedback = element('p');
      feedback.setAttribute('role', 'status');
      const input = element('input');
      input.type = id === 'collection' ? 'text' : 'number';
      input.min = '1';
      card.append(element('h3', title), element('p', purpose), field('谁负责', select), field('给助手的任务说明', prompt), button('保存' + title + '设置', async () => {
        await api(session.path + '/admin/bindings/' + id, 'PUT', {bot_id:select.value || null, instruction:prompt.value});
        if (current === session) {
          const item = data.bindings.find(row => row.stage_id === id);
          if (item) item.bot_id = select.value || null;
          showAssistants(data.bots);
          feedback.textContent = '已保存，新任务会使用这份说明。';
        }
      }), field(id === 'collection' ? '这次想采集什么' : '已有素材的批次编号', input), button('派发' + title + '任务', async () => {
        if (!input.value.trim()) throw Error(id === 'collection' ? '请写下本次采集目标。' : '请填写批次编号。');
        const task = id === 'collection' ? {goal:input.value.trim()} : {run_id:Number(input.value)};
        await api(session.path + '/jobs', 'POST', {stage_id:id, ...task});
        if (current === session) feedback.textContent = '已派发，可在任务记录查看进度。';
        await displayJobs(session, jobs);
      }), feedback);
      board.append(card);
    }
    async function refresh() {
      const latest = await api(session.path + '/admin');
      if (current !== session || !board.contains(assistants)) return;
      data.bots = latest.bots;
      data.bindings = latest.bindings;
      showAssistants(data.bots);
      await displayJobs(session, jobs);
    }
    board.append(element('h3', '任务记录'), button('刷新进度', refresh), jobs);
    await displayJobs(session, jobs);
    function scheduleRefresh() {
      if (current !== session || !board.contains(assistants)) return;
      clearTimeout(session.timer);
      session.timer = setTimeout(async () => {
        try {
          if (!document.hidden) await refresh();
        } catch {
          if (current === session && board.contains(assistants)) assistants.replaceChildren(element('p', '暂时无法读取助手状态，可点刷新进度重试。'));
        } finally {
          scheduleRefresh();
        }
      }, 15000);
    }
    scheduleRefresh();
  }

  byId('stageBotCreate').addEventListener('submit', handle(async event => {
    const session = current;
    if (!session) return;
    const name = new FormData(event.target).get('name').trim();
    if (!name) throw Error('请先给助手起个名字。');
    const bytes = crypto.getRandomValues(new Uint8Array(32));
    const token = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
    const id = 'bot-' + Array.from(crypto.getRandomValues(new Uint8Array(12)), value => value.toString(16).padStart(2, '0')).join('');
    await api(session.path + '/admin/' + id, 'PUT', {name, enabled:true, worker_token:token});
    if (session !== current) return;
    tokenBox.replaceChildren(element('p', name + '的接入密钥只在这里显示一次，请交给运行助手的程序。'), element('code', token));
    event.target.reset();
    await render(session);
  }));

  window.stageBotSettings = {close, async open(project) {
    if (!project || current?.project === project) return;
    close();
    const session = {project, path:'/api/projects/' + encodeURIComponent(project) + '/bots'};
    current = session;
    try { await render(session); }
    catch (error) {
      if (session !== current) return;
      board.replaceChildren(element('p', error.message), button('重新加载', () => render(session)));
    }
  }};
})();
