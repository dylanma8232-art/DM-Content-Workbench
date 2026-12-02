import {matchesTask, matchProtectedViewer, upload} from './collection.mjs';
import {collectPage} from './collect-page.mjs';
import {collectDetail} from './collect-detail.mjs';

const pause = ms => new Promise(resolve => setTimeout(resolve,ms));

const detailHosts = {instagram:'www.instagram.com', tiktok:'www.tiktok.com', douyin:'www.douyin.com', xiaohongshu:'www.xiaohongshu.com', bilibili:'www.bilibili.com', x:'x.com'};
const loginMessage = '采集已暂停。请在当前平台官网完成登录，然后重新打开助手继续原任务。';
class LoginRequired extends Error {}

export function loginRedirect(platform,value) {
  try {
    const url = new URL(value);
    const domain = detailHosts[platform].replace(/^www\./,'');
    return url.protocol === 'https:' && !url.port && !url.username && !url.password &&
      (url.hostname === domain || url.hostname.endsWith('.' + domain)) &&
      /^(?:\/(?:accounts|i\/flow|account|passport\/web))?\/(?:login|signin|sign-in|passport)(?:\/|$)/i.test(url.pathname);
  } catch { return false; }
}

export function loginWall() {
  const visible = node => node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden';
  const panels = document.querySelectorAll('dialog, [role="dialog"], [aria-modal="true"], form, .login-container, .login-modal, [data-e2e="login-modal"], .captcha-container, [id*="captcha"]');
  return [...panels].some(panel => visible(panel) && (
    /登录|登錄|\blog\s*in\b|\bsign\s*in\b|安全验证|滑动验证|请完成验证|人机验证/i.test(panel.innerText) ||
    [...panel.querySelectorAll('input[type="password"]')].some(visible)
  )) || /(?:请先登录|登录后(?:即可|才能|可)(?:查看|继续)|(?:log|sign) in to (?:continue|view|see)|请完成安全验证)/i.test(document.body?.innerText?.trim().slice(0,180) || '');
}

export function detectViewerAccount(platform) {
  const parts = new Set();
  const add = val => {
    const clean = String(val || '').trim();
    if (clean && clean.length <= 120) parts.add(clean);
  };
  try {
    if (platform === 'x') {
      const switcher = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
      if (switcher?.innerText) switcher.innerText.split('\n').forEach(add);
      const profile = document.querySelector('a[data-testid="AppTabBar_Profile_Link"][href]');
      if (profile) {
        const seg = new URL(profile.href, location.origin).pathname.split('/').filter(Boolean)[0];
        if (seg && !/^(home|explore|notifications|messages|i|settings|search)$/i.test(seg)) add('@' + seg);
      }
    } else if (platform === 'xiaohongshu') {
      for (const a of document.querySelectorAll('.side-bar a[href*="/user/profile/"], .user-side-bar-component a[href*="/user/profile/"], header a[href*="/user/profile/"]')) {
        add(a.innerText);
        const m = a.href.match(/\/user\/profile\/([0-9a-fA-F]{24})/);
        if (m) add(m[1]);
      }
    } else if (platform === 'bilibili') {
      for (const a of document.querySelectorAll('a.header-entry-avatar[href*="space.bilibili.com/"], .bili-header a[href*="space.bilibili.com/"]')) {
        add(a.innerText);
        const m = a.href.match(/space\.bilibili\.com\/(\d+)/);
        if (m) add(m[1]);
      }
      const nick = document.querySelector('.bili-header .nickname-item, .header-avatar-wrap .nickname');
      if (nick?.innerText) add(nick.innerText);
    } else if (platform === 'douyin') {
      for (const a of document.querySelectorAll('header a[href*="/user/"], [data-e2e="douyin-navigation"] a[href*="/user/"]')) {
        add(a.innerText);
        const m = a.href.match(/\/user\/([A-Za-z0-9_-]{6,128})/);
        if (m && m[1] !== 'self') add(m[1]);
      }
    } else if (platform === 'instagram') {
      const reserved = new Set(['explore', 'reels', 'direct', 'accounts', 'p', 'reel', 'stories', 'search']);
      for (const a of document.querySelectorAll('nav a[href^="/"]')) {
        const seg = new URL(a.href, location.origin).pathname.split('/').filter(Boolean)[0];
        if (seg && !reserved.has(seg.toLowerCase()) && /^[A-Za-z0-9._]{1,30}$/.test(seg)) add(seg);
      }
    } else if (platform === 'tiktok') {
      for (const a of document.querySelectorAll('header a[href^="/@"], [data-e2e="profile-icon"] a[href^="/@"]')) {
        const m = new URL(a.href, location.origin).pathname.match(/^\/@([A-Za-z0-9._]{1,24})/);
        if (m) add(m[1]);
      }
    }
  } catch { /* ignore DOM access issues */ }
  return [...parts].slice(0, 6).join(' | ');
}

export async function collectTab(tabId,job,progress,confirmed = false) {
  const needsConfirm = Boolean(job.task.collector_label || job.task.protected_accounts?.length);
  if (needsConfirm && confirmed !== true) throw Error('请先核对并确认当前平台登录账号并非发布主号。');
  const {platform,mode,query,limit,url} = job.task;
  let detectedViewer = '';
  if (job.task.protected_accounts?.length) {
    const [viewerFrame] = await chrome.scripting.executeScript({target:{tabId}, func:detectViewerAccount, args:[platform]});
    detectedViewer = typeof viewerFrame?.result === 'string' ? viewerFrame.result : '';
    const matchedMain = matchProtectedViewer(detectedViewer, job.task.protected_accounts);
    if (matchedMain) {
      throw Error(`已拦截：检测到当前页面登录账号「${matchedMain}」是你的受保护发布主号！请切换到「采集专用隔离浏览器」登录采集小号后再采集。`);
    }
  }
  const scope = {platform,mode,query,limit,url,comment_limit:job.task.comment_limit ?? 20};
  const items = new Map();
  const visited = new Set();
  let documentId, idle = 0;
  async function readTab() {
    const tab = await chrome.tabs.get(tabId);
    if (Date.now() >= job.expires || !tab.active) throw Error('任务已过期或标签页已切换。');
    if (loginRedirect(platform,tab.pendingUrl) || loginRedirect(platform,tab.url)) throw new LoginRequired(loginMessage);
    return tab;
  }
  async function checkWall(target) {
    const [frame] = await chrome.scripting.executeScript({target,func:loginWall,args:[{}]});
    if (frame?.result === true) throw new LoginRequired(loginMessage);
  }
  async function check() {
    const tab = await readTab();
    if (tab.pendingUrl || !matchesTask(scope,tab.url)) throw Error('页面已切换或搜索条件已改变，请返回原任务页面。');
    return tab.url;
  }
  while (items.size < limit && idle < 5) {
    const current = await check();
    const target = documentId ? {tabId,documentIds:[documentId]} : {tabId};
    const [frame] = await chrome.scripting.executeScript({target,func:collectPage,args:[scope,current,[...items.keys()],idle === 2]});
    if (!frame?.result || !frame.documentId) throw Error('页面读取中断，请确认登录状态并重试。');
    documentId = frame.documentId;
    await checkWall({tabId,documentIds:[documentId]});
    const before = items.size;
    for (const item of frame.result.items) items.set(item.external_id,item);
    progress(`已读取 ${items.size} / ${limit} 条作品，请保持弹窗打开。`);
    idle = items.size === before ? idle + 1 : 0;
    if (items.size === limit) break;
    const next = frame.result.next;
    if (idle >= 2 && next && matchesTask(scope,next) && !visited.has(next) && visited.size < limit && current !== next) {
      await check();
      visited.add(current);
      visited.add(next);
      await chrome.tabs.update(tabId,{url:next});
      let loaded = false;
      for (let i = 0; i < 40; i++) {
        await pause(250);
        const tab = await readTab();
        if (tab.status === 'complete' && matchesTask(scope,tab.url) && new URL(tab.url).pathname === new URL(next).pathname && new URL(tab.url).searchParams.get('page') === new URL(next).searchParams.get('page')) { loaded = true; break; }
      }
      if (!loaded) throw Error('下一页未能打开，请重新采集。');
      documentId = undefined;
      idle = 0;
    } else await pause(950);
  }
  await check();
  const records = [...items.values()].map(item => ({...item, content_level: item.body ? 'summary' : 'title_only', depth_status: 'detail_unavailable', detail_error: '详情尚未读取'}));
  let finalTarget = {tabId,documentIds:[documentId]};
  if (!job.deepPermission) records.forEach(item => { item.comment_read_status = 'no_permission'; });
  if (job.deepPermission && records.length) {
    const deadline = Date.now() + 90_000;
    for (let i = 0; i < records.length; i++) {
      if (Date.now() >= Math.min(deadline, job.expires)) {
        records[i].detail_error = '本轮详情读取时间已到，再次采集可重试';
        records[i].comment_read_status = 'time_limit';
        continue;
      }
      progress(`正在读取作品详情 ${i + 1} / ${records.length}，请保持弹窗打开。`);
      const item = records[i];
      try {
        await readTab();
        await chrome.tabs.update(tabId, {url: item.access_url || item.url});
        let loaded = false;
        for (let n = 0; n < 40; n++) {
          await pause(250);
          const current = await readTab();
          if (!current.pendingUrl && current.status === 'complete') { loaded = true; break; }
        }
        if (!loaded) throw Error('详情页加载超时');
        await pause(600);
        await checkWall({tabId});
        const [initial] = await chrome.scripting.executeScript({target:{tabId}, func:collectDetail, args:[scope,item]});
        if (!initial?.documentId || !initial.result) throw Error('详情页读取中断，请返回原任务重试。');
        await pause(350);
        const [frame] = await chrome.scripting.executeScript({target:{tabId,documentIds:[initial.documentId]}, func:collectDetail, args:[scope,item,true]});
        if (!frame?.documentId || !frame.result) throw Error('详情页读取中断，请返回原任务重试。');
        finalTarget = {tabId,documentIds:[frame.documentId]};
        await checkWall(finalTarget);
        records[i] = frame.result;
        if (frame.result.depth_status !== 'login_required' && !frame.result.transcript_segments?.length && initial.result.transcript_segments?.length) {
          records[i].transcript_segments = initial.result.transcript_segments;
          records[i].transcript_text = initial.result.transcript_text;
          records[i].language = initial.result.language;
        }
      } catch (error) {
        await readTab();
        if (error instanceof LoginRequired) throw error;
        records[i].detail_error = error.message || '详情读取中断，已保留列表内容';
        records[i].comment_read_status = 'time_limit';
      }
    }
  }
  await readTab();
  await checkWall(finalTarget);
  await readTab();
  const receipt = await upload(job,records,confirmed,detectedViewer);
  return items.size ? (receipt?.message || `已提交 ${items.size} 条作品。`) : '未读取到有可见文字的作品（0 条）。请检查登录状态、页面是否加载及搜索结果。';
}

export function showCollection(tab,job) {
  const el = id => document.getElementById(id);
  const {platform,mode,query,limit} = job.task;
  document.querySelector('h1').textContent = 'DM 采集助手';
  el('scope').textContent = `${platform} · ${mode === 'account' ? '账号' : '关键词搜索'} ${query} · 最多 ${limit} 件作品 · 每件最多 ${job.task.comment_limit ?? 20} 条评论`;
  el('collection').hidden = false;
  const status = text => { el('status').textContent = text; };
  const guardBanner = el('guard-warning');
  if (guardBanner) guardBanner.hidden = true;
  const confirmation = el('confirmed');
  confirmation.checked = false;
  const protectedList = job.task.protected_accounts || [];
  const needsConfirmation = Boolean(job.task.collector_label || protectedList.length);
  if (needsConfirmation) {
    el('collector').hidden = false;
    if (job.task.collector_label && protectedList.length) {
      el('collector-label').textContent = `我已核对当前为采集号「${job.task.collector_label}」，绝非发布主号（${protectedList.join('、')}）`;
    } else if (protectedList.length) {
      el('collector-label').textContent = `我已核对当前浏览器并非发布主号（${protectedList.join('、')}），确认用采集小号继续`;
    } else {
      el('collector-label').textContent = '我已核对当前平台登录账号为 ' + job.task.collector_label;
    }
  }
  let blockedByGuard = false;
  const resetConfirmation = () => { el('collect').disabled = blockedByGuard || (needsConfirmation && !confirmation.checked); };
  confirmation.onchange = resetConfirmation;
  resetConfirmation();
  if (protectedList.length && chrome.scripting?.executeScript) {
    chrome.scripting.executeScript({target:{tabId:tab.id}, func:detectViewerAccount, args:[platform]})
      .then(([frame]) => {
        const viewer = typeof frame?.result === 'string' ? frame.result : '';
        const matched = matchProtectedViewer(viewer, protectedList);
        if (matched) {
          blockedByGuard = true;
          el('collect').disabled = true;
          el('collector').hidden = true;
          if (guardBanner) {
            guardBanner.hidden = false;
            guardBanner.textContent = `已拦截：检测到当前登录账号「${matched}」是你的发布主号！请回工作台点击「启动采集专用隔离浏览器」，在独立沙盒中登录采集小号。`;
          } else {
            status(`已拦截：当前登录账号「${matched}」是受保护的发布主号，禁止用于采集！`);
          }
        }
      })
      .catch(() => { /* host permission may be requested on click */ });
  }
  el('return-task').onclick = async () => {
    try {
      if (Date.now() >= job.expires) throw Error('任务已过期，请从工作台重新打开。');
      await chrome.tabs.update(tab.id,{url:job.task.url});
      window.close();
    } catch (error) { status(error.message); }
  };
  if (!matchesTask(job.task,tab.url)) {
    el('collect').hidden = true;
    el('collector').hidden = true;
    el('return-task').hidden = false;
    return status(loginRedirect(platform,tab.url) ? loginMessage : '请返回原任务页面，再打开助手继续采集。');
  }
  status('先读取作品列表，再逐篇打开详情；可用的字幕或转写由工作台继续提取。请保持弹窗打开。');
  el('collect').onclick = async () => {
    el('collect').disabled = true;
    try {
      const origins = new Set([new URL(job.task.url).origin, 'https://' + detailHosts[platform]]);
      job.deepPermission = await chrome.permissions.request({origins:[...origins].map(origin => origin + '/*')});
      if (!job.deepPermission) throw Error('未获得详情页访问权限。本次未开始采集，请重新授权后继续。');
      confirmation.disabled = true;
      status(await collectTab(tab.id,job,status,confirmation.checked));
    }
    catch (error) {
      confirmation.disabled = false;
      confirmation.checked = false;
      resetConfirmation();
      el('return-task').hidden = false;
      status(error.message);
    }
  };
}
