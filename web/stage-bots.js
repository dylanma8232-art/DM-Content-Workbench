(() => {
  const stages = {
    collection: ['采集', '读取采集目标，交回真实作品的标题、链接和原文。'],
    cleaning: ['清洗', '逐条读取本批原始素材，交回整理后的文字和保留或剔除的原因。'],
    analysis: ['分析', '读取清洗后保留的材料，从原话中提炼读者的具体难题，标明出处。'],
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
      const line = element('p', stage + ' · ' + status);
      if (job.bot_name) line.append(' · ' + job.bot_name);
      if (job.run_id) line.append(' ', button('打开批次 ' + job.run_id, async () => {
        const run = await request('/' + job.run_id);
        if (session === current) await show(run);
      }));
      if (job.error?.message) line.append(' · ' + job.error.message);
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
          data.bindings.find(item => item.stage_id === id).bot_id = select.value || null;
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
