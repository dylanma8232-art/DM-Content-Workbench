(() => {
  const panel = element('details', '', 'workCard operatorDetails');
  panel.id = 'peerReport';
  panel.append(element('summary', '竞品账号对比'));
  const anchor = byId('readerSignalEntry') || byId('collectionTasks');
  if (anchor) anchor.after(panel);
  else byId('channels').append(panel);
  const form = element('form');
  const choices = element('fieldset');
  const start = element('input');
  const end = element('input');
  const submit = element('button', '生成对比报表', 'primary');
  const status = element('p', '', 'fieldHelp');
  const results = element('div');
  status.setAttribute('role', 'status');
  results.style.overflowWrap = 'anywhere';
  choices.style.minWidth = '0';
  choices.style.overflowWrap = 'anywhere';
  function dateField(title, input, offset) {
    const day = new Date();
    day.setDate(day.getDate() + offset);
    input.type = 'date';
    input.required = true;
    input.value = [day.getFullYear(), String(day.getMonth()+1).padStart(2,'0'), String(day.getDate()).padStart(2,'0')].join('-');
    const label = element('label', title);
    label.append(input);
    return label;
  }
  form.append(dateField('起始入库日期',start,-29), dateField('截止入库日期',end,0), choices, submit);
  panel.append(element('p','按本机入库日期统计本项目的竞品样本。作品按平台作品编号去重，评论按作品、读者和原话去重。','fieldHelp'), form,status,results);
  let revision = 0;
  let loadedProject;
  function filtersChanged() {
    revision++;
    results.replaceChildren();
    const count = choices.querySelectorAll(':checked').length;
    submit.disabled = count < 2 || count > 20 || !start.value || !end.value || start.value > end.value;
    status.textContent = start.value > end.value ? '截止日期须晚于或等于起始日期。' : count > 20 ? '最多可比较 20 个账号。' : count < 2 ? '请至少选择两个账号。' : '';
  }
  async function load() {
    const project = projectId;
    const request = ++revision;
    loadedProject = project;
    choices.replaceChildren(element('legend','选择竞品账号'));
    results.replaceChildren();
    submit.disabled = true;
    status.textContent = '正在读取账号…';
    try {
      const accounts = await api('/api/projects/'+project+'/peer-report/accounts');
      if (request !== revision || project !== projectId) return;
      for (const account of accounts) {
        const label = element('label');
        const box = element('input');
        box.type = 'checkbox'; box.value = account.id;
        label.append(box,document.createTextNode(account.label)); choices.append(label);
      }
      filtersChanged();
      if (accounts.length < 2) status.textContent = '当前项目可回溯的竞品账号不足两个。请先采集竞品作品或保存带作品链接和作者的竞品评论。';
    } catch (error) { if (request === revision) status.textContent = error.message; }
  }
  panel.addEventListener('toggle', () => { if (panel.open) load(); });
  new MutationObserver(() => {
    if (panel.open && !byId('channels').hidden && projectId !== loadedProject) load();
  }).observe(byId('channels'), {attributes:true,attributeFilter:['hidden']});
  byId('project').addEventListener('change', () => { panel.open = false; revision++; results.replaceChildren(); });
  form.addEventListener('change', filtersChanged);
  function sourceLink(url, text) {
    const link = element('a',text);
    link.href = url; link.target = '_blank'; link.rel = 'noopener noreferrer';
    return link;
  }
  function reviewEditor(row) {
    const project = projectId;
    const path = '/api/projects/'+project+'/peer-report/answer-review';
    const ref = {url:row.url,reader:row.reader,quote:row.quote};
    const editor = element('details');
    editor.append(element('summary','核对父帖是否已回答'));
    const content = element('div');
    editor.append(content);
    editor.ontoggle = async () => {
      if (!editor.open) return;
      content.textContent = '正在读取父帖与已保存判断…';
      try {
        const review = await api(path,'POST',ref);
        if (!editor.open || !editor.isConnected || project !== projectId) return;
        content.replaceChildren();
        if (review.stale) content.append(element('p','父帖材料已变化，请重新核对上次判断。'));
        if (review.limitation) content.append(element('p',review.limitation+'。目前只能保存为待核对。'));
        for (const text of review.texts) content.append(element('p',text));
        const label = element('label','正文是否已回答');
        const select = element('select');
        for (const verdict of ['待核对','已答','部分','未找到']) {
          const option = new Option(verdict,verdict);
          option.disabled = !!review.limitation && verdict !== '待核对';
          select.add(option);
        }
        select.value = review.verdict;
        label.append(select);
        const citation = element('label','正文证据（已答或部分须摘录原句）');
        const evidence = element('textarea');
        evidence.maxLength = 2000;
        evidence.value = review.evidence;
        citation.append(evidence);
        const save = element('button','保存判断');
        save.type = 'button';
        const note = element('p','「未找到」仅指本次已采到的父帖文本。');
        note.setAttribute('role','status');
        save.onclick = async () => {
          save.disabled = true;
          try {
            const saved = await api(path,'PUT',{...ref,version:review.version,verdict:select.value,evidence:evidence.value});
            note.textContent = '已保存：'+saved.verdict;
          } catch (error) { note.textContent = error.message; }
          finally { save.disabled = false; }
        };
        content.append(label,citation,save,note);
      } catch (error) { content.textContent = error.message; }
    };
    return editor;
  }
  function quotes(section,title,rows,empty,showProblem=false) {
    const group = element('details');
    group.append(element('summary',title));
    if (!rows.length) group.append(element('p',empty));
    for (const row of rows) {
      const item = element('p');
      if (showProblem && row.problem !== row.quote) item.append(element('strong',row.problem),element('br'));
      item.append(document.createTextNode('“'+row.quote+'” · '+(row.reader || '未署名读者')+' · '+row.day+' '),sourceLink(row.url,'查看评论所在作品'));
      group.append(item);
      group.append(reviewEditor(row));
    }
    section.append(group);
  }
  function draw(report) {
    results.append(element('p',report.start+' 至 '+report.end+' · 每类最多展示 '+report.sample_limit+' 条样本。'));
    const summary = element('ul');
    for (const account of report.accounts) {
      summary.append(element('li',account.label+'：'+account.work_count+' 部入库作品，'+account.comment_count+' 条已收录评论；其中 '+account.missing_openings+' 部作品缺可引用正文。'));
    }
    results.append(summary);
    const recurring = element('details');
    recurring.append(element('summary','哪些问题在多个账号下反复出现？'),element('p','同一日期范围内，至少两个所选账号出现相同问题句。忽略标点、空格及大小写，每个账号展示一条原话；账号数不代表独立读者数。'));
    if (!report.repeated.length) recurring.append(element('p','当前样本没有符合条件的跨账号问题。'));
    for (const group of report.repeated) {
      recurring.append(element('strong',group.length+' 个账号出现相同问题'));
      for (const sample of group) {
        const item = element('p',sample.day+' · “'+sample.quote+'” ');
        item.append(sourceLink(sample.url,sample.account+' 的父帖'));
        recurring.append(item);
      }
    }
    results.append(recurring);
    for (const account of report.accounts) {
      const section = element('section','','narrowCard');
      section.append(element('h3',account.label));
      section.append(element('h4','作品开头'));
      if (!account.works.length) section.append(element('p','所选日期没有作品入库。'));
      for (const work of account.works) {
        const item = element('p');
        item.append(sourceLink(work.url,work.title || '打开作品'),document.createTextNode(' · '+work.day+' · 批次 '+work.run_id+' / 素材 '+work.material_id),element('br'));
        item.append(document.createTextNode(work.opening ? '已采文本开头：“'+work.opening+'”' : '尚无可引用的正文开头。'));
        section.append(item);
      }
      quotes(section,'读者痛点',account.pains,'样本中未识别到具体困难或问题。',true);
      quotes(section,'内容空缺线索（读者请求）',account.gaps,'样本中未发现明确的补充请求。');
      quotes(section,'评论原话',account.comments,'所选日期没有可回溯的评论。');
      results.append(section);
    }
  }
  form.addEventListener('submit',async event => {
    event.preventDefault();
    if (submit.disabled || loadedProject !== projectId) return;
    const project = projectId, request = ++revision;
    const query = new URLSearchParams({start:start.value,end:end.value});
    for (const box of choices.querySelectorAll(':checked')) query.append('account',box.value);
    results.replaceChildren(); status.textContent = '正在生成报表…'; submit.disabled = true;
    try {
      const report = await api('/api/projects/'+project+'/peer-report?'+query);
      if (request !== revision || project !== projectId) return;
      draw(report); status.textContent = '已比较 '+report.accounts.length+' 个账号。';
    } catch(error) { if (request===revision) status.textContent = error.message; }
    finally { if (request===revision) submit.disabled = false; }
  });
})();
