// Self-contained: used by both Chrome executeScript and public Playwright reads.
export function collectDetail(task, item, waitForComments = false) {
  const commentLimit = task.comment_limit ?? item.comment_limit ?? 20;
  const result = {...item, reader_comments: [], content_level: item.content_level || (item.body ? 'summary' : 'title_only'), depth_status:'detail_unavailable', detail_error:'详情页未提供可读取正文'};
  const patterns = {
    instagram:['www.instagram.com', /^\/(?:p|reel)\/([\w-]+)\/?$/],
    tiktok:['www.tiktok.com', /^\/@[\w.]+\/video\/(\d+)\/?$/],
    douyin:['www.douyin.com', /^\/(?:video|note)\/(\d+)\/?$/],
    xiaohongshu:['www.xiaohongshu.com', /^\/(?:explore|discovery\/item)\/([a-f\d]{24})\/?$/i],
    bilibili:['www.bilibili.com', /^\/video\/(BV[A-Za-z0-9]{10}|av\d+)\/?$/],
    x:['x.com', /^\/[\w]+\/status\/(\d+)(?:\/photo\/\d+)?\/?$/]
  };
  const rule = patterns[task.platform];
  result.comment_read_status = 'detail_unavailable';
  if (!rule) return result;
  const current = new URL(location.href);
  const match = rule[1].exec(current.pathname);
  if (current.protocol !== 'https:' || current.host !== rule[0] || !match || match[1] !== item.external_id) {
    return {...result, comment_read_status:'login_required', depth_status:'login_required', detail_error:'页面跳转或要求登录，未读取目标作品详情'};
  }
  const visible = n => !!n?.getClientRects().length && getComputedStyle(n).visibility !== 'hidden';
  const specs = {
    bilibili:['body', '.video-desc-container, .basic-desc-info, .desc-info-text', '.video-info-title'],
    xiaohongshu:['#noteContainer, .note-container', '#detail-desc, .note-text', '#detail-title'],
    douyin:['[data-e2e="detail-video-info"], [data-e2e="video-detail"], main', '[data-e2e="video-desc"], [data-e2e="detail-video-desc"]', '[data-e2e="detail-video-title"]'],
    tiktok:['[data-e2e="browse-video-desc"], [data-e2e="video-detail"], main', '[data-e2e="browse-video-desc"], [data-e2e="video-desc"]', '[data-e2e="browse-video-desc"]'],
    instagram:['main article, [role="dialog"] article', 'h1, [data-testid="post-caption"]', 'h1'],
    x:['article[data-testid="tweet"]', '[data-testid="twitterArticleRichTextView"], [data-testid="longformRichTextComponent"], [data-testid="tweetText"]', '[data-testid="twitter-article-title"]']
  };
  const [rootSelector, textSelector, titleSelector] = specs[task.platform];
  let roots = [...document.querySelectorAll(rootSelector)].filter(visible);
  if (task.platform === 'x') roots = roots.filter(root => [...root.querySelectorAll('a[href]')].some(a => {
    try { return new URL(a.href).pathname.match(/\/status\/(\d+)/)?.[1] === item.external_id; } catch { return false; }
  }));
  const root = roots[0];
  if (!root) return result;
  result.comment_read_status = 'read';
  const seenComments = new Set();
  function commentText(node, limit) {
    if (!node || !visible(node) || node.closest('[hidden], [aria-hidden="true"], [inert]') ||
        (node.checkVisibility && !node.checkVisibility({opacityProperty:true, visibilityProperty:true}))) return '';
    return Array.from((node.innerText || '').trim()).slice(0, limit).join('');
  }
  function addComment(bodyNode, readerNode) {
    const quote = commentText(bodyNode, 1000);
    if (!quote) return;
    const reader = commentText(readerNode, 100);
    const key = JSON.stringify([quote, reader]);
    if (!seenComments.has(key)) {
      seenComments.add(key);
      result.reader_comments.push({quote, reader});
    }
  }
  const commentSpecs = {
    xiaohongshu: ['.comments-container .comment-item', '.content .note-text', '.author .name'],
    bilibili: ['#comment .root-reply-container, #comment .sub-reply-item', '.reply-content', '.user-name, .sub-user-name'],
    instagram: ['[data-testid="comment"]', '[data-testid="comment-text"]', '[data-testid="comment-author"]'],
    douyin: ['[data-e2e="comment-list"] [data-e2e="comment-item"]', '[data-e2e="comment-item-text"], [data-e2e="comment-level-1"]', '[data-e2e="comment-user-name"]'],
    tiktok: [':is([data-e2e="comment-list"], [class*="DivCommentListContainer"]) :is([class*="DivCommentItemWrapper"], [data-e2e="comment-item"])', '[data-e2e="comment-level-1"]', '[data-e2e="comment-username-1"]']
  };
  const spec = commentSpecs[task.platform];
  if (commentLimit && spec) {
    const [rowSelector, quoteSelector, readerSelector] = spec;
    const scope = ['tiktok', 'douyin'].includes(task.platform) ? (root.closest('main') || root.parentElement) : root;
    for (const row of scope.querySelectorAll(rowSelector)) {
      const own = selector => [...row.querySelectorAll(selector)].find(node => node.closest(rowSelector) === row && visible(node));
      addComment(own(quoteSelector), own(readerSelector));
      if (result.reader_comments.length >= commentLimit) break;
    }
  }
  function readBiliThreads() {
    const comments = root.querySelector?.('bili-comments')?.shadowRoot;
    for (const thread of comments?.querySelectorAll('bili-comment-thread-renderer') || []) {
      const reply = thread.shadowRoot?.querySelector('bili-comment-renderer')?.shadowRoot;
      const richText = reply?.querySelector('bili-rich-text')?.shadowRoot;
      const user = reply?.querySelector('bili-comment-user-info')?.shadowRoot;
      addComment(richText?.querySelector('#contents'), user?.querySelector('#user-name'));
      if (result.reader_comments.length >= commentLimit) break;
    }
  }
  if (task.platform === 'bilibili' && result.reader_comments.length < commentLimit) readBiliThreads();
  if (commentLimit && task.platform === 'x' && result.reader_comments.length < commentLimit) {
    for (const article of document.querySelectorAll('article[data-testid="tweet"]')) {
      if (article === root || !visible(article)) continue;
      const isMain = [...article.querySelectorAll('a[href]')].some(a => {
        try { return new URL(a.href).pathname.match(/\/status\/(\d+)/)?.[1] === item.external_id && a.querySelector('time'); } catch { return false; }
      });
      if (isMain) continue;
      const bodyNode = [...article.querySelectorAll('[data-testid="tweetText"]')].find(visible);
      const userNode = [...article.querySelectorAll('[data-testid="User-Name"]')].find(visible);
      addComment(bodyNode, userNode);
      if (result.reader_comments.length >= commentLimit) break;
    }
  }
  function parseMetric(raw) {
    const cleaned = String(raw || '').trim().replace(/,/g, '').replace(/^(?:点赞|喜欢|收藏|评论|分享|转发|播放|浏览)\s*/, '');
    const m = cleaned.match(/(\d+(?:\.\d+)?)\s*([万亿wWkKmM])?\+?/);
    if (!m) return null;
    const units = {'万': 1e4, w: 1e4, W: 1e4, '亿': 1e8, k: 1e3, K: 1e3, m: 1e6, M: 1e6};
    const val = Math.round(Number(m[1]) * (m[2] ? units[m[2]] : 1));
    return Number.isSafeInteger(val) && val >= 0 ? val : null;
  }
  const detailMetrics = {
    xiaohongshu: {likes: '.engage-bar-style .like-wrapper .count, .like-wrapper .count', collects: '.engage-bar-style .collect-wrapper .count, .collect-wrapper .count', comments: '.engage-bar-style .chat-wrapper .count, .chat-wrapper .count, .total', shares: '.engage-bar-style .share-wrapper .count, .share-wrapper .count'},
    bilibili: {likes: '.video-like-info', collects: '.video-fav-info', shares: '.video-share-info', views: '.view-text', comments: '.total-reply'},
    douyin: {likes: '[data-e2e="video-player-digg"], [data-e2e="detail-video-digg"]', collects: '[data-e2e="video-player-collect"], [data-e2e="detail-video-collect"]', comments: '[data-e2e="video-player-comment"], [data-e2e="detail-video-comment"]', shares: '[data-e2e="video-player-share"]'},
    tiktok: {likes: '[data-e2e="like-count"], [data-e2e="browse-like-count"]', collects: '[data-e2e="undefined-count"], [data-e2e="bookmark-count"]', comments: '[data-e2e="comment-count"], [data-e2e="browse-comment-count"]', shares: '[data-e2e="share-count"]'},
    x: {likes: '[data-testid="like"]', collects: '[data-testid="bookmark"]', comments: '[data-testid="reply"]', shares: '[data-testid="retweet"]', views: 'a[href$="/analytics"]'},
    instagram: {likes: 'section a[href$="/liked_by/"], section span'}
  }[task.platform] || {};
  const mergedMetrics = {...(item.metrics || {})};
  const metricScope = ['xiaohongshu', 'douyin', 'tiktok'].includes(task.platform) ? (root.closest?.('main, body') || root) : root;
  for (const [k, sel] of Object.entries(detailMetrics)) {
    const node = [...(metricScope.querySelectorAll?.(sel) || [])].find(visible);
    if (!node) continue;
    const rawText = node.getAttribute?.('aria-label') || node.innerText || '';
    const val = parseMetric(rawText);
    if (val !== null) mergedMetrics[k] = val;
  }
  if (Object.keys(mergedMetrics).length) result.metrics = mergedMetrics;
  const mediaSelectors = {
    xiaohongshu: '.note-slider img, .swiper-slide img, .media-container img',
    instagram: 'img[alt]', x: '[data-testid="tweetPhoto"] img',
    douyin: '[data-e2e="detail-image"] img, .swiper-slide img',
    tiktok: '[data-e2e="photo-image"] img', bilibili: '.video-cover img'
  };
  const images = [...root.querySelectorAll(mediaSelectors[task.platform])].filter(img => visible(img) && !img.closest('.swiper-slide-duplicate, .slick-cloned'));
  const slideIndex = img => Number(img.closest('[data-swiper-slide-index]')?.getAttribute('data-swiper-slide-index') ?? 0);
  images.sort((a, b) => slideIndex(a) - slideIndex(b));
  result.image_urls = [...new Set(images.map(img => img.currentSrc || img.src).filter(value => {
    try { const url = new URL(value); return url.protocol === 'https:' && !url.username && !url.password; } catch { return false; }
  }))].slice(0, 24);
  // Carousel clones are deduplicated. No avatars, comments or recommendation images.
  const video = [...root.querySelectorAll('video')].length > 0 || task.platform === 'bilibili' || task.platform === 'tiktok' || /\/(?:video|reel)\//.test(current.pathname);
  result.media_kind = video ? 'video' : result.image_urls.length ? 'image' : task.platform === 'x' ? 'text' : 'unknown';
  const expectedImages = root.querySelectorAll('.swiper-pagination-bullet').length;
  result.images_incomplete = expectedImages > result.image_urls.length || images.length > 24;
  // Expand only an explicit content control inside the selected work.
  const expand = [...root.querySelectorAll('button, [role="button"], .toggle-btn, .desc-info__show-all')].filter(visible).find(n => /^(展开|展开全文|展开更多|Show more|more)$/i.test((n.innerText || '').trim()));
  if (expand) expand.click();
  const nodes = [ ...(root.matches(textSelector) ? [root] : []), ...root.querySelectorAll(textSelector)].filter(visible);
  // Text belongs to the selected work, never comments or recommended cards.
  const bodies = nodes.filter(n => !n.closest('[data-testid="reply"], .comments-container, #comment, .recommend-list')).map(n => (n.innerText || '').trim()).filter(Boolean);
  const body = (task.platform === 'x' ? bodies[0] : bodies.sort((a,b) => b.length-a.length)[0]) || '';
  const title = titleSelector ? [...root.querySelectorAll(titleSelector)].filter(visible).map(n => (n.innerText || '').trim()).find(Boolean) : '';
  if (body) {
    result.body = body.slice(0, 50000);
    if (title) result.title = title.slice(0, 500);
    result.content_level = 'detail_text';
    result.depth_status = 'detail_read';
    result.detail_source = 'browser_detail';
    result.detail_error = body.length > 50000 ? '正文超过保存上限，已截取前 50000 字' : '';
  }
  const players = [...root.querySelectorAll('video')].filter(player => visible(player) && !player.closest('aside, .recommend-list, .comments-container'));
  if (players.length === 1) {
    const tracks = Array.from(players[0].textTracks || []).filter(track => ['captions','subtitles'].includes(track.kind) && track.cues?.length);
    const track = tracks.find(candidate => candidate.mode === 'showing') || tracks[0];
    const segments = [];
    let length = 0;
    for (const cue of Array.from(track?.cues || [])) {
      if (!Number.isFinite(cue.startTime) || !Number.isFinite(cue.endTime) || cue.startTime < 0 || cue.endTime <= cue.startTime) continue;
      const text = (cue.getCueAsHTML?.().textContent || cue.text || '').trim().slice(0, Math.min(5000,50000 - length));
      if (!text) continue;
      segments.push({start:cue.startTime,end:cue.endTime,text});
      length += text.length + 1;
      if (length >= 50000 || segments.length === 2000) break;
    }
    if (segments.length) {
      result.transcript_segments = segments;
      result.transcript_text = segments.map(segment => segment.text).join('\n');
      result.language = (track.language || '').slice(0,40);
    }
  }
  if (commentLimit && task.platform === 'bilibili' && !result.reader_comments.length) {
    const section = root.querySelector?.('#commentapp, bili-comments');
    if (section && visible(section)) {
      section.scrollIntoView({block:'start', behavior:'instant'});
      if (waitForComments) return (async () => {
        for (let attempt = 0; attempt < 10 && !result.reader_comments.length; attempt++) {
          await new Promise(resolve => setTimeout(resolve, 200));
          if (location.href !== current.href || !root.isConnected) break;
          readBiliThreads();
        }
        return result;
      })();
    }
  }
  return result;
}
