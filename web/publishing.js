(() => {
  const template = byId('publishForm').cloneNode(true);
  const pages = new Map();
  const posts = byId('publishPosts');
  let session;

  // LAN HTTP clients can use getRandomValues even without crypto.randomUUID.
  window.createWorkbenchRequestId = () => {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-');
  };

  function current(page) {
    return session === page && projectId === page.project && !byId('publishing').hidden;
  }

  let fileDatabase;
  function openFileDatabase() {
    if (!fileDatabase) fileDatabase = new Promise((resolve, reject) => {
      const open = indexedDB.open('dm-publishing-drafts', 1);
      open.onupgradeneeded = () => open.result.createObjectStore('files');
      open.onsuccess = () => resolve(open.result);
      open.onerror = () => reject(open.error);
    }).catch(error => { fileDatabase = null; throw error; });
    return fileDatabase;
  }

  async function draftFiles(page, operation, value) {
    const db = await openFileDatabase();
    return new Promise((resolve, reject) => {
      const tx = db.transaction('files', operation === 'get' ? 'readonly' : 'readwrite');
      const store = tx.objectStore('files');
      const request = operation === 'put' ? store.put(value, page.key) : store[operation](page.key);
      tx.oncomplete = () => resolve(request.result);
      tx.onabort = () => reject(tx.error);
    });
  }

  function targetsOf(page) {
    return Array.from(page.accounts.children, row => ({
      platform: row.querySelector('input[type=radio]:checked')?.value || '',
      account: row.querySelector('input[list]').value
    }));
  }

  function saveDraft(page, filesChanged = false) {
    if (pages.get(page.project) !== page) return;
    page.dirty = true;
    const {title, body, files} = page.form.elements;
    if (filesChanged) {
      page.fileId = files.files.length ? window.createWorkbenchRequestId() : null;
      const fileId = page.fileId;
      const operation = fileId ? draftFiles(page, 'put', {fileId, files: Array.from(files.files)}) : draftFiles(page, 'delete');
      page.fileWarning.textContent = fileId ? '正在保存草稿附件…' : '';
      operation.then(() => {
        if (page.fileId === fileId) page.fileWarning.textContent = '';
      }, () => {
        if (fileId && page.fileId === fileId) page.fileWarning.textContent = '附件未能保存到此浏览器。请在刷新前提交，或刷新后重新选择附件。';
      });
    }
    try {
      localStorage.setItem(page.key, JSON.stringify({
        title: title.value, body: page.draft?.body ?? body.value,
        targets: page.accounts.children.length ? targetsOf(page) : page.savedTargets || [],
        draft: page.draft && {run_id: page.draft.run_id, version: page.draft.version},
        requestId: page.requestId, fileId: page.fileId
      }));
      page.textWarning.textContent = '';
    } catch {
      page.textWarning.textContent = '浏览器未能保存本次草稿修改。请在刷新前提交，或先复制标题和正文。';
    }
  }

  function edited(page, filesChanged) {
    page.requestId = null;
    saveDraft(page, filesChanged);
    preparationSummary(page);
    renderPreflight(page, filesChanged);
  }

  const LEAD_TERMS = ['微信号', '加微', '加V', '加v', '+V', '+v', '私信我', '私信领', '私信发', '评论区扣', '评论区领', '去主页看', '主页置顶', '个人简介领', '扫码领'];
  const EXT_URL_RE = /https?:\/\/\S+|(?<![@\w])(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|ai|me|cc|tv)(?:\/\S*)?/i;

  function xWeightedLength(text) {
    const cleaned = String(text || '').replace(/https?:\/\/\S+/g, 'x'.repeat(23));
    let total = 0;
    for (const ch of cleaned) total += ch.codePointAt(0) > 0x10ff ? 2 : 1;
    return total;
  }

  async function inspectMp4File(file) {
    const lower = (file?.name || '').toLowerCase();
    if (!/\.(mp4|mov|m4v)$/.test(lower) || !file.size) return null;
    let offset = 0;
    const atoms = {};
    let guard = 0;
    while (offset + 8 <= file.size && guard++ < 64) {
      const buf = await file.slice(offset, Math.min(file.size, offset + 16)).arrayBuffer();
      if (buf.byteLength < 8) break;
      const dv = new DataView(buf);
      let size = dv.getUint32(0, false);
      const name = String.fromCharCode(dv.getUint8(4), dv.getUint8(5), dv.getUint8(6), dv.getUint8(7));
      let header = 8;
      if (size === 1) {
        if (buf.byteLength < 16) break;
        const hi = dv.getUint32(8, false);
        const lo = dv.getUint32(12, false);
        size = hi * 4294967296 + lo;
        header = 16;
      } else if (size === 0) {
        if (!(name in atoms)) atoms[name] = offset;
        break;
      }
      if (size < header) break;
      if (!(name in atoms)) atoms[name] = offset;
      offset += size;
    }
    if (!('moov' in atoms) && !('mdat' in atoms)) return null;
    const faststart = 'moov' in atoms && (!('mdat' in atoms) || atoms.moov < atoms.mdat);
    return {
      name: file.name,
      faststart,
      warning: faststart
        ? ''
        : '未开启 faststart（mdat 在 moov 前），小红书易报「无视频流信息」、抖音易卡上传；建议执行：ffmpeg -i input.mp4 -c copy -movflags +faststart output.mp4'
    };
  }

  async function renderPreflight(page, filesChanged = false) {
    if (!page.preflightBox) return;
    const title = page.form.elements.title.value.trim();
    const body = (page.draft?.body ?? page.form.elements.body.value).trim();
    const files = Array.from(page.form.elements.files.files || []);
    if (!title && !body && !files.length) {
      page.preflightBox.hidden = true;
      page.preflightBox.replaceChildren();
      return;
    }
    if (filesChanged || !page.mp4Checks) {
      page.mp4Checks = (await Promise.all(files.map(file => inspectMp4File(file).catch(() => null)))).filter(Boolean);
    }
    const selectedPlatforms = [...new Set(targetsOf(page).map(t => t.platform).filter(Boolean))];
    const chosen = selectedPlatforms.length ? selectedPlatforms : ['xiaohongshu', 'bilibili', 'douyin', 'x'];
    const combined = (title + '\n' + body).trim();
    const hasUrl = EXT_URL_RE.test(body);
    const leadHits = LEAD_TERMS.filter(term => combined.toLowerCase().includes(term.toLowerCase()));
    const tagCount = (body.match(/#([^\s#]{1,40})/g) || []).length;

    const checks = chosen.map(pid => {
      const pMeta = page.platforms.find(p => p.id === pid);
      const label = pMeta?.name || {xiaohongshu: '小红书', bilibili: 'B站', douyin: '抖音', instagram: 'Instagram', tiktok: 'TikTok', x: 'X'}[pid] || pid;
      const issues = [];
      let level = 'pass';
      const flag = (lvl, msg) => {
        issues.push(msg);
        if (lvl === 'error' || (lvl === 'warn' && level === 'pass')) level = lvl;
      };
      if (pid === 'xiaohongshu') {
        if (title.length > 20) flag('error', `标题 ${title.length}/20 字超限`);
        if (body.length > 1000) flag('error', `正文 ${body.length}/1000 字超限`);
        if (hasUrl) flag('warn', '含外链（易触发仅自己可见或限流）');
        if (leadHits.length) flag('warn', `含导流词「${leadHits.slice(0, 3).join('、')}」`);
        if (!issues.length) issues.push(`标题 ${title.length}/20 字 · 禁外链合规 · 建议配 3:4 竖版封面`);
      } else if (pid === 'douyin') {
        if (title.length > 30) flag('error', `标题 ${title.length}/30 字超限`);
        if (tagCount > 5) flag('warn', `话题 ${tagCount}/5 个超上限`);
        if (hasUrl || leadHits.length) flag('warn', '含外链或私域导流敏感词');
        if (!issues.length) issues.push(`标题 ${title.length}/30 字 · 话题 ${tagCount}/5 · 建议 3:4 + 4:3 双封面`);
      } else if (pid === 'bilibili') {
        if (title.length > 80) flag('error', `标题 ${title.length}/80 字超限`);
        if (body.length > 2000) flag('error', `简介 ${body.length}/2000 字超限`);
        if (!issues.length) issues.push(`标题 ${title.length}/80 字 · 允许放 UTM 追踪外链 · 建议 4:3/16:9 横版封面`);
      } else if (pid === 'x') {
        const w = xWeightedLength(body.startsWith(title) ? body : combined);
        if (w > 280) flag('warn', `权重 ${w}/280（非蓝标需精简或拆 Thread）`);
        else issues.push(`权重 ${w}/280 · 支持附带 utm_source=x 外链`);
      } else if (pid === 'instagram') {
        if (body.length > 2200) flag('error', `配文 ${body.length}/2200 字超限`);
        if (tagCount > 30) flag('error', `标签 ${tagCount}/30 个超限`);
        if (hasUrl) flag('warn', '贴文内网址不可点击，请引导主页 Bio');
        if (!issues.length) issues.push(`配文 ${body.length}/2200 字 · 标签 ${tagCount}/30`);
      } else if (pid === 'tiktok') {
        if (body.length > 2200) flag('error', `配文 ${body.length}/2200 字超限`);
        if (tagCount > 8) flag('warn', `标签 ${tagCount} 个偏多（建议 3–6 个）`);
        if (!issues.length) issues.push(`配文 ${body.length}/2200 字 · 标签 ${tagCount} 个`);
      }
      return {pid, label, level, summary: issues.join('；')};
    });

    const box = page.preflightBox;
    box.hidden = false;
    box.replaceChildren();
    const head = element('div', '', 'preflightHead');
    head.append(
      element('strong', selectedPlatforms.length ? '所选平台发布合规与防限流预检' : '主流平台合规预检（选择下方发布平台后按目标精准校核）'),
      element('small', '国内平台建议人工核对后手点最终发布')
    );
    const list = element('div', '', 'preflightGrid');
    for (const item of checks) {
      const card = element('div', '', 'preflightItem ' + item.level);
      const badgeText = item.level === 'error' ? '需修改' : item.level === 'warn' ? '防限流预警' : '合规通过';
      const top = element('div', '', 'preflightItemTop');
      top.append(element('strong', item.label), element('span', badgeText, 'preflightBadge ' + item.level));
      card.append(top, element('p', item.summary));
      list.append(card);
    }
    box.append(head, list);

    for (const mp4 of page.mp4Checks || []) {
      const note = element('p', mp4.faststart
        ? `视频检查通过（${mp4.name}）：moov 索引位于文件头，支持流式快速上传。`
        : `视频预检预警（${mp4.name}）：${mp4.warning}`, 'preflightAsset ' + (mp4.faststart ? 'pass' : 'warn'));
      box.append(note);
    }
  }

  function buildSmartTools(page) {
    const drawer = element('details', '', 'publishSmartTools');
    drawer.append(element('summary', '多平台差异化文案一键解析 & 渠道 UTM 追踪链接生成（选填工具）'));
    const wrap = element('div', '', 'publishSmartBody');

    const mdArea = element('textarea');
    mdArea.rows = 5;
    mdArea.dataset.helper = '1';
    mdArea.placeholder = '粘贴下游 AI 生成的多平台文案（含 ## 小红书、## 抖音、## B站、## X 等二级标题段落），一键拆解并校核字数与违禁词…';
    const mdLabel = element('label', '粘贴多平台 Markdown 文案');
    mdLabel.append(mdArea);
    const parseBtn = button('解析各平台文案并校核', async () => {
      const raw = mdArea.value.trim();
      if (!raw) return notify('请先粘贴包含 ## 平台名 的 Markdown 文案');
      parseBtn.disabled = true;
      try {
        const res = await api(page.base + '/parse-markdown', 'POST', {markdown: raw});
        mdResult.replaceChildren();
        if (!res.sections?.length) {
          mdResult.append(element('p', '未识别到 ## 小红书 / ## 抖音 / ## B站 / ## X 等平台分段标题。', 'fieldHelp'));
          return;
        }
        const applyTargetsBtn = button('按已识别平台自动添加目标槽位', () => {
          const supported = res.sections.filter(s => s.supported_target);
          if (!supported.length) return;
          const existing = new Set(targetsOf(page).map(t => t.platform).filter(Boolean));
          for (const sec of supported) {
            if (existing.has(sec.platform)) continue;
            const emptyRow = Array.from(page.accounts.children).find(r => !r.querySelector('input[type=radio]:checked'));
            if (emptyRow) {
              const radio = emptyRow.querySelector(`input[type=radio][value="${sec.platform}"]`);
              if (radio) {
                radio.checked = true;
                radio.closest('fieldset').onchange();
              }
            } else {
              addAccount(page, {platform: sec.platform, account: ''});
            }
            existing.add(sec.platform);
          }
          edited(page);
          notify('已同步添加对应平台目标，请确认或填写各平台账号名。', 'info');
        }, 'secondary');
        mdResult.append(applyTargetsBtn);

        const grid = element('div', '', 'parsedSectionsGrid');
        for (const sec of res.sections) {
          const card = element('div', '', 'parsedPlatformCard');
          const vStatus = sec.validation?.status || 'pass';
          const badge = vStatus === 'error' ? '超限需改' : vStatus === 'warn' ? '限流预警' : '合规';
          const top = element('div', '', 'preflightItemTop');
          top.append(element('strong', sec.name), element('span', badge, 'preflightBadge ' + vStatus));
          const meta = element('p', `标题：${sec.title || '（未单列）'}`, 'parsedMeta');
          const preview = element('pre', sec.body, 'parsedBodyPreview');
          const warnLines = [...(sec.validation?.errors || []), ...(sec.validation?.warnings || [])];
          const bar = element('div', '', 'formActions');
          if (!page.draft) {
            bar.append(button('填入上方主表单', () => {
              page.form.elements.title.value = (sec.title || res.master_title || '').slice(0, 200);
              page.form.elements.body.value = sec.body;
              edited(page);
              notify(`已将 ${sec.name} 版本填入表单`, 'info');
            }, 'secondary'));
          }
          bar.append(copyButton(page, `复制${sec.name}文案`, `${sec.title ? sec.title + '\n\n' : ''}${sec.body}`));
          card.append(top, meta);
          if (warnLines.length) card.append(element('p', warnLines.join('；'), 'preflightInlineWarn'));
          card.append(preview, bar);
          grid.append(card);
        }
        mdResult.append(grid);
      } catch (err) {
        notify(err.message);
      } finally {
        parseBtn.disabled = false;
      }
    }, 'secondary');
    const mdResult = element('div', '', 'smartToolOutput');

    const utmRow = element('div', '', 'pair');
    const utmUrl = element('input');
    utmUrl.type = 'url';
    utmUrl.dataset.helper = '1';
    utmUrl.placeholder = 'https://example.com/你的落地页或开源仓库';
    const utmCamp = element('input');
    utmCamp.type = 'text';
    utmCamp.maxLength = 80;
    utmCamp.dataset.helper = '1';
    utmCamp.placeholder = '选填：本期活动标识（默认取标题）';
    const l1 = element('label', '引流目标网址（仅用于允许外链的平台）');
    l1.append(utmUrl);
    const l2 = element('label', 'utm_campaign 追踪标识');
    l2.append(utmCamp);
    utmRow.append(l1, l2);
    const utmResult = element('div', '', 'smartToolOutput');
    const utmBtn = button('生成分平台 UTM 追踪链接', async () => {
      const rawUrl = utmUrl.value.trim();
      if (!rawUrl) return notify('请先填写需要追踪的 https:// 网址');
      utmBtn.disabled = true;
      try {
        const chosen = [...new Set(targetsOf(page).map(t => t.platform).filter(Boolean))];
        const res = await api(page.base + '/validate', 'POST', {
          title: page.form.elements.title.value,
          body: page.form.elements.body.value,
          platforms: chosen.length ? chosen : ['bilibili', 'x', 'xiaohongshu', 'douyin'],
          utm_base_url: rawUrl,
          utm_campaign: utmCamp.value.trim() || page.form.elements.title.value.trim() || 'episode'
        });
        utmResult.replaceChildren();
        for (const item of res.utm_links || []) {
          const line = element('div', '', 'utmLinkRow');
          if (item.allow_link) {
            line.append(
              element('strong', item.name + '（可放外链）：'),
              element('code', item.url),
              copyButton(page, '复制链接', item.url)
            );
          } else {
            line.append(element('strong', item.name + '：'), element('span', item.tip, 'preflightInlineWarn'));
          }
          utmResult.append(line);
        }
      } catch (err) {
        notify(err.message);
      } finally {
        utmBtn.disabled = false;
      }
    }, 'ghost');

    wrap.append(mdLabel, parseBtn, mdResult, element('hr'), utmRow, utmBtn, utmResult);
    drawer.append(wrap);
    return drawer;
  }

  function ensureWeeklyReviewPanel(page) {
    const queue = byId('publishQueue');
    let fold = byId('publishWeeklyReview');
    if (!fold) {
      fold = element('details', '', 'publishWeeklyFold');
      fold.id = 'publishWeeklyReview';
      fold.append(element('summary', '跨平台复盘洞察 · 第 1 / 3 / 7 天同龄对比与周报'), element('div', '', 'publishWeeklyBody'));
      posts.before(fold);
    }
    const body = fold.querySelector('.publishWeeklyBody');
    if (fold.dataset.project !== String(page.project)) {
      fold.dataset.project = String(page.project);
      fold.dataset.days = '7';
      body.replaceChildren();
    }
    let activeDays = Number(fold.dataset.days) || 7;

    async function loadWeekly(days = activeDays) {
      activeDays = days;
      fold.dataset.days = String(days);
      body.textContent = '正在汇总跨平台复盘数据…';
      try {
        const report = await api(page.base + '/weekly-review?days=' + days);
        if (!current(page)) return;
        body.replaceChildren();
        const toolbar = element('div', '', 'formActions');
        for (const d of [7, 30]) {
          toolbar.append(button(`近 ${d} 天`, () => loadWeekly(d), d === days ? 'secondary' : 'ghost'));
        }
        toolbar.append(button('推送复盘周报到飞书', handle(async () => {
          try {
            const pushed = await api('/api/projects/' + page.project + '/connectors/feishu/push', 'POST', {kind: 'weekly_review', days});
            notify(pushed.message, 'ok');
          } catch (err) {
            if (String(err.message || '').includes('保存接口配置') && typeof openConfigSection === 'function') {
              notify('请先在第三方连接中配置飞书机器人 Webhook 地址。', 'info');
              await openConfigSection('feishuConnector');
            } else throw err;
          }
        }), 'ghost'));
        body.append(toolbar);

        const rateStr = report.overall_engagement_rate != null ? report.overall_engagement_rate + '%' : '—';
        const kpi = element('p', `已确认发布 ${report.published_posts} 期 · 累计播放／阅读 ${report.total_views} · 累计互动 ${report.total_engagements} · 综合互动率 ${rateStr}`, 'weeklyKpiLine');
        const insight = element('p', report.insight, 'weeklyInsightBanner');
        body.append(kpi, insight);

        if (report.due_checkpoints?.length) {
          const dueBox = element('div', '', 'weeklyDueBox');
          dueBox.append(element('strong', '待回填第 1 / 3 / 7 天复盘窗口：'));
          for (const d of report.due_checkpoints) {
            dueBox.append(element('span', `《${d.title}》${d.platform_name}·${d.account}（缺 ${d.missing.join(' / ')}）`, 'weeklyDuePill'));
          }
          body.append(dueBox);
        }

        if (report.by_platform?.length) {
          const pGrid = element('div', '', 'preflightGrid');
          for (const p of report.by_platform) {
            const c = element('div', '', 'preflightItem pass');
            c.append(
              element('strong', `${p.name} · ${p.works} 篇（占播放 ${p.share_pct}%）`),
              element('p', `播放／阅读 ${p.views} · 互动 ${p.engagements} · 互动率 ${p.engagement_rate}%`)
            );
            pGrid.append(c);
          }
          body.append(pGrid);
        }

        if (report.episodes?.length) {
          const epList = element('div', '', 'weeklyEpisodes');
          for (const ep of report.episodes.slice(0, 6)) {
            const row = element('div', '', 'weeklyEpisodeRow');
            const epRate = ep.engagement_rate != null ? ` · 互动率 ${ep.engagement_rate}%` : '';
            row.append(element('strong', `《${ep.title}》 — 总播放 ${ep.total_views} · 总互动 ${ep.total_engagements}${epRate}`));
            for (const t of ep.targets) {
              const parts = [`${t.platform_name}·${t.account}`];
              if (t.latest_views != null) parts.push(`当前 ${t.latest_views} 播 / ${t.latest_engagements} 评赞（互动率 ${t.engagement_rate ?? 0}%）`);
              else parts.push('待录首条数据');
              if (t.day1) parts.push(`D1:${t.day1.views}`);
              if (t.day3) parts.push(`D3:${t.day3.views}`);
              if (t.day7) parts.push(`D7:${t.day7.views}`);
              if (t.vs_prev_views_pct != null) parts.push(`较上期同龄 ${t.vs_prev_views_pct >= 0 ? '+' : ''}${t.vs_prev_views_pct}%`);
              if (t.honest_single_sample) parts.push('仅 1 次快照（不虚构日增）');
              row.append(element('p', parts.join(' ｜ '), 'fieldHelp'));
            }
            epList.append(row);
          }
          body.append(epList);
        }
      } catch (err) {
        if (current(page)) body.textContent = err.message;
      }
    }

    fold.ontoggle = () => {
      if (fold.open) loadWeekly(activeDays);
    };
    if (fold.open) loadWeekly(activeDays);
  }

  function preparationSummary(page) {
    const names = Array.from(page.form.elements.files.files, file => file.name);
    const targets = targetsOf(page).filter(target => target.platform).map(target => {
      const platform = page.platforms.find(item => item.id === target.platform);
      return (platform?.name || target.platform) + ' · ' + (target.account || '待填账号');
    });
    page.summary.textContent = '附件：' + (names.join('、') || '无') + '。目标：' + (targets.join('、') || '待选择');
  }

  function button(text, action, style = '') {
    const control = element('button', text, style);
    control.type = 'button';
    control.onclick = action;
    return control;
  }

  function labelled(text, input) {
    const label = element('label', text);
    label.append(input);
    return label;
  }

  function httpsUrl(value) {
    try {
      const url = new URL(value);
      return url.protocol === 'https:' && !url.username && !url.password ? url.href : '';
    } catch { return ''; }
  }

  function external(text, url) {
    const link = element('a', text, 'download');
    link.href = url;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    return link;
  }

  function addAccount(page, saved) {
    const accounts = page.accounts;
    const row = element('div', '', 'publishAccount');
    const picker = element('fieldset');
    picker.append(element('legend', '发布平台'));
    const options = element('div', '', 'segmentedChoice publishPlatforms');
    const groupName = 'publish-platform-' + (++page.accountIndex);
    for (const item of page.platforms) {
      const radio = element('input');
      radio.type = 'radio';
      radio.name = groupName;
      radio.value = item.id;
      radio.required = true;
      const label = element('label');
      label.append(radio, element('span', item.name));
      options.append(label);
    }
    picker.append(options);
    const account = element('input');
    account.required = true;
    account.maxLength = 100;
    account.placeholder = '选择或填写账号';
    const choices = element('datalist');
    choices.id = 'publishAccounts-' + page.accountIndex;
    account.setAttribute('list', choices.id);
    const accountLabel = labelled('发布账号', account);
    accountLabel.hidden = true;
    account.disabled = true;
    picker.onchange = () => {
      accountLabel.hidden = false;
      account.disabled = false;
      account.value = '';
      populateChoices(page, row);
      if (choices.options.length === 1) account.value = choices.options[0].value;
    };
    row.append(picker, accountLabel, choices);
    if (accounts.children.length) row.append(button('移除', () => {
      row.remove();
      edited(page);
    }));
    accounts.append(row);
    const selected = Array.from(options.querySelectorAll('input')).find(input => input.value === saved?.platform);
    if (selected) {
      selected.checked = true;
      picker.onchange();
      account.value = saved.account;
    }
    return options.querySelector('input');
  }

  function populateChoices(page, row) {
    const platform = page.platforms.find(item => item.id === row.querySelector('input[type=radio]:checked')?.value);
    if (!platform) return;
    const names = new Set(page.accountRows.filter(item => item.platform === platform.id ||
      brandFor(item.platform).name === brandFor(platform.name).name).map(item => item.account));
    row.querySelector('datalist').replaceChildren(...Array.from(names, name => new Option(name)));
  }

  function copyButton(page, label, value) {
    return button(label, async () => {
      try {
        await navigator.clipboard.writeText(value);
        if (current(page)) notify('已' + label, 'info');
      } catch {
        if (current(page)) notify('复制失败，请展开稿件并手动复制。');
      }
    });
  }

  function canAssist(page, target) {
    return target.status === 'pending' && page.platforms.some(p => p.id === target.platform && p.assisted_fill);
  }

  function openAssisted(page, post, target) {
    if (!current(page) || !canAssist(page, target) || document.documentElement.dataset.dmPublishExtension !== '1') return;
    const ids = {project: Number(page.project), post: Number(post.id), target: Number(target.id)};
    if (!Object.values(ids).every(id => Number.isSafeInteger(id) && id > 0)) return;
    rememberTarget(page, target);
    window.postMessage({type: 'dm-publish-open', ...ids}, location.origin);
  }

  function batchControls(page, post, targets) {
    const group = element('fieldset', '', 'publishBatch');
    group.append(element('legend', '批量辅助填写'));
    const selections = targets.map(target => {
      const check = element('input');
      check.type = 'checkbox';
      check.dataset.targetId = target.id;
      check.checked = true;
      const platform = page.platforms.find(item => item.id === target.platform);
      const label = element('label');
      label.append(check, (platform?.name || target.platform) + ' · ' + target.account);
      group.append(label);
      return {check, target};
    });
    const open = button('打开所选发布页', () => {
      for (const {check, target} of selections) {
        if (check.checked) openAssisted(page, post, target);
      }
    }, 'secondary');
    group.onchange = () => { open.disabled = selections.every(({check}) => !check.checked); };
    group.append(open);
    return group;
  }

  function assistantControls(page, post, target) {
    const group = element('div', '', 'publishAssistant');
    group.append(element('p', '准备好正文与附件后使用辅助填写。在平台核对账号、素材并手动发布，再回到此账号填写作品链接。', 'fieldHelp'));
    if (location.protocol !== 'http:' || !['localhost', '127.0.0.1'].includes(location.hostname)) {
      group.append(element('p', '辅助填写需在运行工作台的电脑上使用。请通过 localhost 或 127.0.0.1 的 HTTP 地址打开工作台并安装扩展，或在当前设备手动发布。', 'fieldHelp'));
      return group;
    }
    const assist = button('工作台辅助填写', () => openAssisted(page, post, target), 'secondary');
    assist.classList.add('publishWithExtension');
    const hint = element('details', '', 'publishWithoutExtension');
    hint.append(element('summary', '安装扩展以辅助填写'));
    const download = element('a', '下载扩展 ZIP', 'download');
    download.href = '/api/publishing/extension.zip';
    download.download = '';
    hint.append(download, element('p', '解压后，在浏览器扩展管理页开启开发者模式，加载已解压的目录，再刷新工作台。', 'fieldHelp'));
    group.append(assist, hint);
    return group;
  }

  function rememberTarget(page, target) {
    try { sessionStorage.setItem('dm-publish-target:' + page.project, String(target.id)); } catch {}
  }

  function targetRow(page, post, target) {
    const row = element('div', '', 'publishTarget');
    row.id = 'publish-target-' + target.id;
    row.targetSnapshot = JSON.stringify(target);
    row.addEventListener('focusin', () => rememberTarget(page, target));
    const platform = page.platforms.find(item => item.id === target.platform) || (target.platform === 'weixin'
      ? {name:'微信视频号', url:'https://channels.weixin.qq.com/platform/post/create'} : null);
    const status = {pending: '待发布', published: '已发布', failed: '发布失败'}[target.status] || target.status;
    const heading = element('div', '', 'ph');
    heading.append(element('strong', (platform?.name || target.platform) + ' · ' + target.account), element('small', status));
    row.append(heading);
    if (post.brief?.hypothesis) row.append(element('p','待验证：' + post.brief.hypothesis));
    if (post.brief?.main_metric) row.append(element('p','主要观察指标：' + post.brief.main_metric));
    if (target.status === 'published') {
      if (httpsUrl(target.url)) row.append(external('查看作品', httpsUrl(target.url)));
      const panel = element('details');
      panel.append(element('summary','作品复盘'));
      const records = target.metrics || [];
      const stats = target.same_age;
      if (stats) {
        const metrics = item => '阅读／播放 ' + item.views + '、互动 ' + item.engagements;
        panel.append(element('p', '发布后第 ' + stats.minutes + ' 分钟，同账号同平台历史作品 ' + stats.works + ' 篇。本篇' + metrics(records.at(-1)) + '。'));
        if (stats.median) panel.append(element('p', '历史中位数：' + metrics(stats.median)));
        panel.append(element('p', stats.without_highest ? '去掉一篇最高阅读／播放作品后，剩余 ' + (stats.works - 1) + ' 篇的中位数：' + metrics(stats.without_highest) : '同观察分钟的作品不足两篇，无法去掉最高值比较。'));
      }
      if (target.due_windows?.length) row.append(element('p','待复盘：' + target.due_windows.map(h => h===24?'24 小时':'7 天').join('、') + '窗口尚无采样'));
      if (target.comparison) panel.append(element('p',target.comparison.works ? '同账号、同平台，相近发布时长（±20%）的历史作品 ' + target.comparison.works + ' 篇，平均阅读／播放 ' + target.comparison.views + '、互动 ' + target.comparison.engagements : '同账号相近发布时长暂无历史样本'));
      if (!records.length) panel.append(element('p','暂无作品数据，可按平台后台的作品明细回填。'));
      for (const record of records.slice().reverse()) {
        const rateSuffix = record.views > 0 ? ' · 互动率 ' + (record.engagements / record.views * 100).toFixed(2) + '%' : '';
        panel.append(element('p',new Date(record.sampled).toLocaleString() + ' · 阅读／播放 ' + record.views + ' · 互动 ' + record.engagements + ' · ' + record.source + rateSuffix));
      }
      const form = element('form');
      for (const [name,caption,type] of [['sampled','采样时间','datetime-local'],['views','阅读／播放','number'],['engagements','互动次数','number'],['source','数据来源','text']]) {
        const label = element('label',caption), input = element('input');
        input.name=name; input.type=type; input.required=true;
        if (type==='number') {input.min='0';input.max='1000000000000';}
        if (name==='source') input.maxLength=200;
        if (name==='sampled') {const now=new Date();input.value=new Date(now-now.getTimezoneOffset()*60000).toISOString().slice(0,16);}
        label.append(input);form.append(label);
      }
      const save = element('button','保存作品数据','secondary');save.type='submit';form.append(save);
      form.onsubmit=async event=>{
        event.preventDefault();if (!current(page) || save.disabled) return;
        const values=Object.fromEntries(new FormData(form));values.sampled=new Date(values.sampled).toISOString();
        save.disabled=true;
        try {await api(page.base+'/targets/'+target.id+'/metrics','PUT',values);if(current(page))await refresh(page);}
        catch(error){if(current(page))notify(error.message);} finally {save.disabled=false;}
      };
      const review = element('form');
      const decision = element('select');
      for (const value of ['样本不足','继续做','换角度','暂缓']) decision.add(new Option(value,value));
      decision.value = target.review?.decision || '样本不足';
      const note = element('textarea');note.required=true;note.maxLength=1000;note.value=target.review?.note || '';
      const submit = element('button','保存复盘结论');submit.type='submit';
      review.append(labelled('下一步',decision),labelled('判断依据和影响因素',note),submit);
      review.onsubmit=async event=>{
        event.preventDefault();if(!current(page)||submit.disabled)return;submit.disabled=true;
        try {await api(page.base+'/targets/'+target.id+'/review','PUT',{decision:decision.value,note:note.value});if(current(page))await refresh(page);}
        catch(error){if(current(page))notify(error.message);}finally{submit.disabled=false;}
      };
      panel.append(form,review);row.append(panel);
      return row;
    }
    const controls = element('fieldset');
    row.append(controls);
    async function update(status, url, published_at) {
      if (!current(page) || controls.disabled) return;
      controls.disabled = true;
      try {
        await api(page.base + '/targets/' + encodeURIComponent(target.id), 'POST', {status, url,published_at});
        if (current(page)) await refresh(page);
      } catch (error) {
        if (current(page)) notify(error.message);
      } finally { controls.disabled = false; }
    }
    if (target.status === 'failed') {
      controls.append(button('重新尝试', () => update('pending')));
      return row;
    }
    if (target.status !== 'pending') return row;
    const portal = httpsUrl(platform?.url);
    if (portal) {
      const link = external(target.platform === 'instagram' ? '打开 Instagram 首页' : '打开官方发布后台', portal);
      link.onclick = () => rememberTarget(page, target);
      controls.append(link);
    }
    if (canAssist(page, target)) controls.append(assistantControls(page, post, target));
    const confirmation = element('form');
    const input = element('input');
    input.type = 'url';
    input.required = true;
    input.placeholder = 'https://…';
    input.oninput = () => input.setCustomValidity('');
    const actions = element('div', '', 'formActions');
    actions.append(element('button', '确认已发布', 'primary'), button('标记失败', () => update('failed')));
    confirmation.append(labelled('作品链接', input), actions);
    const timestamp = element('input');timestamp.type='datetime-local';
    const now = new Date();timestamp.value=new Date(now-now.getTimezoneOffset()*60000).toISOString().slice(0,16);
    confirmation.insertBefore(labelled('实际发布时间',timestamp),actions);
    confirmation.onsubmit = event => {
      event.preventDefault();
      const url = httpsUrl(input.value.trim());
      if (url) return update('published', url, timestamp.value ? new Date(timestamp.value).toISOString() : undefined);
      input.setCustomValidity('请输入有效的 HTTPS 作品链接。');
      input.reportValidity();
    };
    controls.append(confirmation);
    return row;
  }

  function postEntry(page, post) {
    const entry = element('article', '', 'publishPost');
    entry.dataset.postId = post.id;
    const published = post.targets.filter(target => target.status === 'published').length;
    entry.append(element('h3', post.title), element('p', '已确认发布 ' + published + '/' + post.targets.length + ' 个目标账号', 'fieldHelp'));
    if (!post.run_id) entry.append(element('p', '独立录入稿', 'fieldHelp'));
    if (post.run_id && post.version) {
      const source = element('div', '', 'formActions');
      const version = element('a', '下载审核原稿 · 版本 ' + post.version, 'download');
      version.href = '/api/runs/' + encodeURIComponent(post.run_id) + '/export?version=' + encodeURIComponent(post.version);
      source.append(button('返回来源稿件', handle(() => openRun(post.run_id)()), 'ghost'), version);
      entry.append(source);
    }
    const text = element('details');
    text.append(element('summary', post.assets.length ? '正文与附件（' + post.assets.length + '）' : '稿件正文'), element('p', post.body, 'publishBody'));
    const actions = element('div', '', 'formActions');
    actions.append(copyButton(page, '复制标题', post.title), copyButton(page, '复制正文', post.body));
    if (published > 0) {
      actions.append(button('推送本期快报到飞书', handle(async () => {
        try {
          const res = await api('/api/projects/' + page.project + '/connectors/feishu/push', 'POST', {kind: 'post_review', post_id: post.id});
          notify(res.message, 'ok');
        } catch (err) {
          if (String(err.message || '').includes('保存接口配置') && typeof openConfigSection === 'function') {
            notify('请先配置飞书机器人 Webhook 地址。', 'info');
            await openConfigSection('feishuConnector');
          } else throw err;
        }
      }), 'ghost'));
    }
    for (const file of post.assets) {
      const link = element('a', '下载 ' + file.name, 'download');
      link.href = page.base + '/assets/' + encodeURIComponent(file.id);
      link.download = file.name;
      actions.append(link);
    }
    text.append(actions);
    entry.append(text);
    const eligible = post.targets.filter(target => canAssist(page, target));
    if (eligible.length >= 2) entry.append(batchControls(page, post, eligible));
    entry.append(...Array.from(post.targets).sort((a, b) => Number(a.status === 'published') - Number(b.status === 'published')).map(target => targetRow(page, post, target)));
    return entry;
  }

  function renderPosts(page, result) {
    const focused = document.activeElement;
    const focusedTarget = focused.closest('.publishTarget')?.id;
    const fieldName = focused.name;
    const visible = new Map([...posts.querySelectorAll('.publishPost')].map(entry => [entry.dataset.postId,entry]));
    const entries = result.posts.map(post => {
      const old = visible.get(String(post.id));
      const snapshot = JSON.stringify(post);
      if (old?.postSnapshot === snapshot) return old;
      const entry = postEntry(page, post);
      entry.postSnapshot = snapshot;
      if (old) {
        for (const target of post.targets) {
          const selector = '#publish-target-' + target.id;
          const previous = old.querySelector(selector);
          const replacement = entry.querySelector(selector);
          if (previous?.targetSnapshot === JSON.stringify(target)) replacement.replaceWith(previous);
          else if (previous && target.status === 'published' && previous.querySelector('form input[name=views]')) {
            replacement.querySelector('details').open = previous.querySelector('details').open;
            for (const input of previous.querySelectorAll('input[name]')) replacement.querySelector('[name="'+input.name+'"]').value = input.value;
          }
        }
        for (const input of old.querySelectorAll('[data-target-id]')) {
          const check = entry.querySelector('[data-target-id="'+input.dataset.targetId+'"]');
          if (check) check.checked = input.checked;
        }
        entry.querySelector('.publishBatch')?.onchange();
        entry.querySelector('details').open = old.querySelector('details').open;
      }
      return entry;
    });
    posts.replaceChildren(...entries);
    const replacement = focused.dataset.targetId ? posts.querySelector('[data-target-id="'+focused.dataset.targetId+'"]')
      : focusedTarget && fieldName ? document.getElementById(focusedTarget)?.querySelector('[name="'+CSS.escape(fieldName)+'"]') : null;
    if (focused !== document.body) (focused.isConnected ? focused : replacement)?.focus({preventScroll:true});
  }

  async function refresh(page, offset = page.offset || 0, resumeTarget = null) {
    const {accounts, fields} = page;
    const revision = ++page.revision;
    if (!resumeTarget && offset === page.offset && current(page)) {
      const focus = document.activeElement;
      resumeTarget = focus.closest('.publishTarget')?.id.slice('publish-target-'.length) || focus.dataset.targetId;
    }
    try {
      const [result, report] = await Promise.all([
        api(page.base + '?' + new URLSearchParams({limit:listPageSize, offset, ...(resumeTarget && {target_id:resumeTarget})})),
        api('/api/projects/' + page.project + '/account-daily?day=' + byId('accountDate').value).catch(() => ({accounts: []}))
      ]);
      if (!current(page) || revision !== page.revision) return;
      const portals = new Map(result.platforms.map(platform => [platform.id, platform]));
      page.platforms = DMPlatforms.filter(platform => portals.has(platform.id)).map(platform => ({
        ...portals.get(platform.id), name: platform.label
      }));
      page.accountRows = [...report.accounts, ...(result.accounts || [])];
      if (!accounts.children.length) {
        for (const target of page.savedTargets?.length ? page.savedTargets : [null]) addAccount(page, target);
        page.savedTargets = null;
      }
      else for (const row of accounts.children) populateChoices(page, row);
      await page.restoringFiles;
      if (!current(page) || revision !== page.revision) return;
      fields.disabled = page.loadingDraft || page.saving || !page.platforms.length;
      page.offset = result.offset;
      renderPosts(page,result);
      listPager(posts,page.offset,result.total,next => refresh(page,next));
      let lastTarget;
      try { lastTarget = sessionStorage.getItem('dm-publish-target:' + page.project); } catch {}
      const resume = document.getElementById('publish-target-' + lastTarget);
      if (lastTarget && result.total) posts.prepend(button('返回上次目标' + (resume ? ' · ' + resume.querySelector('strong').textContent : ''), async () => {
        if (!resume) await refresh(page,page.offset,lastTarget);
        if (!current(page)) return;
        const target = document.getElementById('publish-target-' + lastTarget);
        target?.scrollIntoView({block: 'center'});
        (target?.querySelector('input[type=url]') || target?.querySelector('a, button, summary'))?.focus({preventScroll:true});
      }, 'secondary'));
      if (page.editing == null) page.editing = !result.posts.length;
      showPanel(page);
      preparationSummary(page);
      renderPreflight(page);
      ensureWeeklyReviewPanel(page);
      if (!result.posts.length) posts.textContent = '当前项目还没有发布任务。';
      if (!page.platforms.length) notify('暂无可用发布平台。');
    } catch (error) {
      if (current(page) && revision === page.revision) {
        if (!posts.querySelector('article')) posts.textContent = '读取发布任务失败，请刷新重试。';
        notify(error.message);
      }
    }
  }

  function sourceState(page) {
    const {form} = page;
    const linked = !!page.draft;
    form.elements.title.readOnly = linked;
    form.elements.body.readOnly = linked;
    const source = form.querySelector('#publishSource');
    source.hidden = false;
    source.replaceChildren();
    if (!linked) source.textContent = '独立录入稿';
    if (linked) {
      source.append('已审核成稿 #' + page.draft.run_id + ' · 版本 ' + page.draft.version + '。标题和正文固定为审核原稿；修改请返回成稿库保存新版本并重新审核。', button('取消关联，按独立内容编辑', () => {
        if (!current(page) || page.loadingDraft || page.saving) return;
        page.draft = null;
        edited(page);
        sourceState(page);
        form.elements.title.focus();
      }));
      source.append(button('返回来源稿件',handle(async()=>{
        if(!current(page)||!page.draft)return;
        await openRun(page.draft.run_id)();
      }),'ghost'));
    }
  }

  function fillDraft(page, body) {
    page.draft = {...page.draft, body};
    const {form} = page;
    form.elements.title.value = body.trim().split('\n')[0].replace(/^#+/, '').trim();
    form.elements.body.value = body;
    saveDraft(page);
  }

  function showPanel(page) {
    page.form.hidden = !page.editing;
    byId('publishQueue').hidden = !!page.editing;
    const compose = byId('publishCompose');
    compose.hidden = !!page.editing;
    compose.textContent = page.draft || page.dirty ? '继续编辑发布任务' : '新建发布任务';
  }

  function createPage(draft) {
    const form = template.cloneNode(true);
    const fields = form.querySelector('#publishFields');
    const accounts = form.querySelector('#publishAccounts');
    const page = {project: projectId, base: '/api/projects/' + projectId + '/publishing', form, fields, accounts, draft, revision: 0, accountIndex: 0, platforms: [], accountRows: [], editing: draft ? true : null};
    fields.disabled = true;
    page.key = 'dm-publishing-draft:' + projectId;
    page.summary = element('p', '', 'fieldHelp');
    page.preflightBox = element('div', '', 'publishPreflight');
    page.preflightBox.hidden = true;
    page.smartTools = buildSmartTools(page);
    accounts.before(page.smartTools);
    accounts.after(page.summary, page.preflightBox);
    page.textWarning = element('p', '', 'fieldHelp');
    page.fileWarning = element('p', '', 'fieldHelp');
    for (const warning of [page.textWarning, page.fileWarning]) {
      warning.setAttribute('role', 'status');
      fields.before(warning);
    }
    try {
      const saved = JSON.parse(localStorage.getItem(page.key));
      if (saved && (!draft || (draft.run_id === saved.draft?.run_id && draft.version === saved.draft?.version))) {
        form.elements.title.value = saved.title;
        form.elements.body.value = saved.body;
        Object.assign(page, {
          draft: saved.draft && {...saved.draft, body: saved.body}, savedTargets: saved.targets,
          fileId: saved.fileId, requestId: saved.requestId, dirty: true, editing: true
        });
        if (saved.fileId) page.restoringFiles = draftFiles(page, 'get').then(record => {
          if (record?.fileId !== saved.fileId) throw Error();
          const transfer = new DataTransfer();
          for (const file of record.files) transfer.items.add(file);
          form.elements.files.files = transfer.files;
        }).catch(() => { page.fileWarning.textContent = '草稿附件未能恢复，请重新选择附件。'; });
      }
    } catch { page.textWarning.textContent = '未能读取此浏览器保存的发布草稿。'; }
    form.oninput = event => {
      if (event.target.dataset?.helper) return;
      if (!['file', 'radio'].includes(event.target.type)) edited(page);
    };
    form.onchange = event => {
      if (event.target.dataset?.helper) return;
      if (['file', 'radio'].includes(event.target.type)) edited(page, event.target.type === 'file');
    };
    form.onsubmit = event => submit(page, event);
    form.querySelector('#publishAdd').onclick = () => {
      addAccount(page)?.focus();
      edited(page);
    };
    form.querySelector('#publishShowTasks').onclick = () => {
      page.editing = false;
      showPanel(page);
      byId('publishQueue').querySelector('h2').focus();
    };
    pages.set(projectId, page);
    sourceState(page);
    return page;
  }

  async function openPublishing(draft) {
    let page = pages.get(projectId);
    const newDraft = draft && (!page?.draft || draft.run_id !== page.draft.run_id || draft.version !== page.draft.version);
    if (!page || newDraft) page = createPage(draft);
    const {form, fields} = page;
    if (draft) page.editing = true;
    if (session !== page) byId('publishForm').replaceWith(form);
    session = page;
    view('publishing');
    notify('', 'info');
    byId('publishScope').textContent = currentProject().name;
    showPanel(page);
    if (newDraft && !page.dirty && draft.body !== undefined) fillDraft(page, draft.body);
    posts.textContent = '正在读取发布任务…';
    page.loadingDraft ||= newDraft && !page.dirty && draft.body === undefined;
    const loading = refresh(page);
    if (newDraft && page.loadingDraft) {
      try {
        const run = await request('/' + encodeURIComponent(draft.run_id));
        const decision = run.payload.reviews?.filter(item => item.version === draft.version).at(-1);
        if (run.project_id !== page.project || run.payload.drafts.length !== draft.version || decision?.decision !== '通过') throw Error('稿件已更新，请在成稿库重新选择已审核版本。');
        fillDraft(page, run.payload.drafts[draft.version - 1]);
        page.loadingDraft = false;
        fields.disabled = !page.platforms.length;
      } catch (error) {
        page.loadingDraft = false;
        page.draft = null;
        sourceState(page);
        fields.disabled = !page.platforms.length;
        if (current(page)) notify(error.message + '。可返回成稿库重新选择，或填写独立发布内容。');
      }
    }
    await loading;
  }

  async function createPost(page, data) {
    if (!page.draft) return fetch(page.base, {method: 'POST', body: data});
    // FormData converts text newlines to CRLF. Keep the reviewed Markdown byte-for-byte
    // while letting the browser encode file names and all other multipart fields.
    data.delete('body');
    const parts = new Response(data);
    const type = parts.headers.get('Content-Type');
    const boundary = type.split('boundary=')[1];
    const body = new Blob([
      '--' + boundary + '\r\nContent-Disposition: form-data; name="body"\r\n\r\n',
      page.draft.body, '\r\n', await parts.blob()
    ], {type});
    return fetch(page.base, {method: 'POST', headers: {'Content-Type': type}, body});
  }

  async function submit(page, event) {
    event.preventDefault();
    const {form, fields, accounts} = page;
    if (!current(page) || fields.disabled) return;
    const totalSize = Array.from(form.elements.files.files).reduce((sum, file) => sum + file.size, 0);
    if (totalSize > 64 * 1024 * 1024) return notify('素材总大小超过 64 MiB，请减少文件后重试。');
    const data = new FormData(form);
    const targets = targetsOf(page).map(target => ({...target, account: target.account.trim()}));
    if (!data.get('title').trim() || !data.get('body').trim() || targets.some(target => !target.account)) return notify('请填写标题、正文和账号名称。');
    if (new Set(targets.map(target => JSON.stringify(target))).size !== targets.length) return notify('目标账号重复，请移除重复项。');
    data.set('targets', JSON.stringify(targets));
    if (!form.elements.files.files.length) data.delete('files');
    if (page.draft) {
      data.set('run_id', page.draft.run_id);
      data.set('version', page.draft.version);
    }
    if (!page.requestId) page.requestId = window.createWorkbenchRequestId();
    saveDraft(page);
    data.set('request_id', page.requestId);
    page.saving = true;
    fields.disabled = true;
    try {
      const response = await createPost(page, data);
      if (!response.ok) {
        const result = await response.json().catch(() => ({}));
        throw Error(typeof result.detail === 'string' ? result.detail : '创建任务失败，请重试。');
      }
      if (pages.get(page.project) !== page) return;
      try {
        localStorage.removeItem(page.key);
        page.textWarning.textContent = '';
      } catch { page.textWarning.textContent = '任务已创建，但浏览器未能清除本地草稿。'; }
      draftFiles(page, 'delete').catch(() => {});
      page.fileId = null;
      page.mp4Checks = null;
      page.fileWarning.textContent = '';
      form.reset();
      page.dirty = false;
      page.editing = false;
      accounts.replaceChildren();
      page.requestId = null;
      page.draft = null;
      sourceState(page);
      addAccount(page);
      preparationSummary(page);
      renderPreflight(page);
      if (!current(page)) return;
      showPanel(page);
      byId('publishQueue').querySelector('h2').focus();
      notify('已创建任务。请打开目标账号的官方后台发布，再回来填写作品链接。', 'info');
      await refresh(page);
    } catch (error) {
      if (current(page)) notify(error.message);
    } finally {
      page.saving = false;
      fields.disabled = !page.platforms.length;
    }
  }
  byId('publishCompose').onclick = () => {
    session.editing = true;
    showPanel(session);
    session.form.elements.title.focus();
  };
  byId('publishRefresh').onclick = () => refresh(session);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && session && current(session)) refresh(session);
  });
  byId('publishingNav').onclick = handle(() => openPublishing());
  window.openPublishing = openPublishing;
})();
