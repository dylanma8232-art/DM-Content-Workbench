(() => {
  document.addEventListener('DOMContentLoaded', () => {
    const group = byId('cleaningConfig');
    if (!group) return;
    const preview = element('button','用本项目最近一批素材预览');
    preview.type = 'button';
    const result = element('div');
    result.setAttribute('aria-live','polite');
    group.append(preview,result);
    let revision = 0;
    function reset() {
      revision++;
      preview.disabled = false;
      result.replaceChildren();
    }
    group.addEventListener('input',reset);
    byId('project').addEventListener('change',reset);
    preview.onclick = async () => {
      const project = projectId;
      const request = ++revision;
      const rules = {};
      for (const field of group.querySelectorAll('[name]')) {
        if (!field.reportValidity()) return;
        rules[field.name] = field.type === 'checkbox' ? field.checked : field.type === 'number' ? field.valueAsNumber : field.value;
      }
      preview.disabled = true;
      result.textContent = '正在试算…';
      try {
        const data = await api('/api/projects/'+project+'/cleaning-preview','POST',rules);
        if (request !== revision || project !== projectId) return;
        result.textContent = data.rows.length ? '批次 '+data.run_id+'「'+data.name+'」前 '+data.rows.length+' 条，按当前填写的内置规则试算。文字最多显示 300 字。' : '本项目暂无可预览素材。';
        for (const row of data.rows) {
          const sample = element('details');
          sample.append(element('summary','#'+row.id+' '+row.title+' · '+row.reason+(row.same_as ? '（与 #'+row.same_as+' 重复）' : '')),
            element('p','原文：'+row.before),element('p','处理后：'+row.after));
          result.append(sample);
        }
      } catch (error) { if (request === revision && project === projectId) result.textContent = error.message; }
      finally { if (request === revision) preview.disabled = false; }
    };
  });
  const local=byId('connectLocalProcessing');
  const custom=byId('customProcessing');
  const toggle=byId('showCustomProcessing');
  const status=byId('processingSettingsStatus');
  let busy=false;
  const names=['model_base','model_name','asr_base','asr_name'];
  function fill(settings) {
    delete connectionChecks.model; delete connectionChecks.transcription;
    for (const name of names) custom.elements[name].value=settings[name] || '';
    custom.elements.model_key.value=''; custom.elements.asr_key.value='';
    const savedKeyHint = '当前地址已保存密钥；更换地址时请重填';
    custom.elements.model_key.placeholder=settings.model_key_saved ? savedKeyHint : '没有密钥可留空';
    custom.elements.asr_key.placeholder=settings.asr_key_saved ? savedKeyHint : '没有密钥可留空';
  }
  function controls(value) {
    busy=value;
    local.disabled=value; toggle.disabled=value; custom.querySelector('button[type=submit]').disabled=value;
    status.setAttribute('aria-busy',String(value));
  }
  toggle.onclick=()=>{
    custom.hidden=!custom.hidden;
    toggle.setAttribute('aria-expanded',String(!custom.hidden));
    if (!custom.hidden) custom.elements.model_base.focus();
  };

  const PROVIDER_PRESETS = [
    {id: 'deepseek', label: 'DeepSeek', base: 'https://api.deepseek.com/v1', model: 'deepseek-chat', needsKey: true},
    {id: 'qwen', label: '通义千问', base: 'https://dashscope.aliyuncs.com/compatible-mode/v1', model: 'qwen-plus', needsKey: true},
    {id: 'kimi', label: 'Kimi (Moonshot)', base: 'https://api.moonshot.cn/v1', model: 'moonshot-v1-8k', needsKey: true},
    {id: 'siliconflow', label: '硅基流动', base: 'https://api.siliconflow.cn/v1', model: 'Qwen/Qwen2.5-72B-Instruct', needsKey: true},
    {id: 'openai', label: 'OpenAI', base: 'https://api.openai.com/v1', model: 'gpt-4o-mini', needsKey: true},
    {id: 'ollama', label: '本机 Ollama', base: 'http://127.0.0.1:11434/v1', model: 'qwen2.5:7b', needsKey: false},
  ];
  const presetBar = element('div', '', 'providerPresetBar');
  presetBar.append(element('span', '主流大模型一键填入：', 'presetLabel'));
  for (const preset of PROVIDER_PRESETS) {
    const chip = element('button', preset.label, 'presetChip');
    chip.type = 'button';
    chip.onclick = () => {
      if (busy) return;
      custom.hidden = false;
      toggle.setAttribute('aria-expanded', 'true');
      custom.elements.model_base.value = preset.base;
      custom.elements.model_name.value = preset.model;
      for (const b of presetBar.querySelectorAll('.presetChip')) b.classList.toggle('isActive', b === chip);
      if (preset.needsKey) {
        status.textContent = `已自动填入 ${preset.label} 地址与推荐模型，贴入 API Key 后点击「保存并检测」即可。`;
        custom.elements.model_key.focus();
      } else {
        status.textContent = `已自动填入 ${preset.label} 本机地址（无需密钥），直接点击「保存并检测」即可。`;
        custom.querySelector('button[type=submit]')?.focus();
      }
    };
    presetBar.append(chip);
  }
  const processingBox = byId('processingConnection');
  if (processingBox && custom) processingBox.insertBefore(presetBar, custom);
  local.onclick=async()=>{
    if (busy) return;
    controls(true);
    status.textContent='正在连接这台电脑的本地模型和语音服务…';
    try {
      const result=await api('/api/processing-settings/local','POST',{});
      fill(result);
      renderEnvMatrix(await api('/api/connections'));
      custom.hidden=true; toggle.setAttribute('aria-expanded','false');
      status.textContent='已连接本机内容理解和语音服务。现在可以返回「采集管理」开始采集。';
    } catch (error) {
      status.textContent=error.message;
    } finally {controls(false);}
  };
  custom.onsubmit=async event=>{
    event.preventDefault();
    if (busy) return;
    const body=Object.fromEntries(names.map(name=>[name,custom.elements[name].value.trim()]));
    if (Boolean(body.asr_base)!==Boolean(body.asr_name)) {
      status.textContent='语音服务地址和模型名称需要一起填写，或者一起留空。'; return;
    }
    for (const key of ['model_key','asr_key']) if (custom.elements[key].value) body[key]=custom.elements[key].value;
    controls(true); status.textContent='正在保存并检测内容理解连接…';
    let saved=false;
    try {
      const settings=await api('/api/processing-settings/custom','POST',body);
      saved=true; fill(settings);
      const result=await api('/api/connections/check','POST',{target:'model'});
      connectionChecks.model={ok:true,status:'连接已验证',summary:checkSummary('model','内容理解服务已响应。图片和视频画面的理解效果需另行试用。'),message:result.message};
      renderEnvMatrix(await api('/api/connections'));
      status.textContent='设置已保存，内容理解连接检测通过。可以开始采集；语音效果请用一段短音频验证。';
    } catch (error) {
      status.textContent=(saved ? '设置已保存，但连接检测未通过。' : '设置未保存。')+error.message;
      if (saved) {
        connectionChecks.model={ok:false,status:'检测未通过',summary:checkSummary('model',error.message+'。请核对模型地址、名称及密钥。')};
        try { renderEnvMatrix(await api('/api/connections')); } catch {}
      }
    } finally {controls(false);}
  };
  const scanForm = byId('scanSettings');
  const scanStatus = byId('scanSettingsStatus');
  const scanSave = scanForm.querySelector('button[type=submit]');
  scanForm.onsubmit = async event => {
    event.preventDefault();
    if (scanSave.disabled) return;
    scanSave.disabled = true;
    scanStatus.textContent = '正在保存…';
    try {
      const settings = await api('/api/processing-settings/ocr', 'POST', {
        enabled: scanForm.elements.enabled.checked, language: scanForm.elements.language.value.trim()
      });
      delete connectionChecks.ocr;
      scanStatus.textContent = settings.ocr_enabled ? '已启用。可在「更多连接检测」检查 OCR 工具，然后导入一份扫描件。' : '已停用扫描 PDF 文字识别。';
    } catch (error) {
      scanStatus.textContent = error.message;
      return;
    } finally { scanSave.disabled = false; }
    try { renderEnvMatrix(await api('/api/connections')); }
    catch { scanStatus.textContent += ' 能力状态暂未刷新，请重新打开页面查看。'; }
  };
  api('/api/processing-settings').then(settings=>{
    fill(settings);
    scanForm.elements.enabled.checked = settings.ocr_enabled;
    scanForm.elements.language.value = settings.ocr_language;
    scanSave.disabled = false;
    status.textContent=settings.mode==='local' ? '当前使用这台电脑的本地服务；如连接失效，可点击上方按钮重新连接。' : settings.model_base ? '当前使用自有服务。展开「使用我自己的模型服务」可以修改连接。' : '尚未选择服务。已安装本地模型时，点击上方按钮连接。';
  }).catch(()=>{scanStatus.textContent = status.textContent = '连接设置暂时没有加载成功，请刷新页面重试。';});
})();
