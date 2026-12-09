"""Physical collector browser isolation, publishing-account guard, and local direct collection."""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlsplit

import psutil
from fastapi import HTTPException
from pydantic import BaseModel, Field

PLATFORM_ALIASES = {
    'xiaohongshu': 'xiaohongshu',
    '小红书': 'xiaohongshu',
    'douyin': 'douyin',
    '抖音': 'douyin',
    'bilibili': 'bilibili',
    '哔哩哔哩': 'bilibili',
    'b站': 'bilibili',
    'x': 'x',
    'twitter': 'x',
    'instagram': 'instagram',
    'ig': 'instagram',
    'tiktok': 'tiktok',
}
PLATFORM_NAMES = {
    'xiaohongshu': '小红书',
    'douyin': '抖音',
    'bilibili': '哔哩哔哩',
    'x': 'X',
    'instagram': 'Instagram',
    'tiktok': 'TikTok',
}
PLATFORM_HOMES = {
    'xiaohongshu': 'https://www.xiaohongshu.com/',
    'douyin': 'https://www.douyin.com/',
    'bilibili': 'https://www.bilibili.com/',
    'x': 'https://x.com/',
    'instagram': 'https://www.instagram.com/',
    'tiktok': 'https://www.tiktok.com/',
}


class GuardAccountForm(BaseModel):
    platform: Literal['instagram', 'tiktok', 'douyin', 'xiaohongshu', 'bilibili', 'x']
    account: str = Field(min_length=1, max_length=120)


class CollectorBrowserLaunchForm(BaseModel):
    origin: str = Field(default='http://127.0.0.1:8765', max_length=200)
    platform: Literal['instagram', 'tiktok', 'douyin', 'xiaohongshu', 'bilibili', 'x'] | None = None
    target_url: str | None = Field(default=None, max_length=2048)


def normalize_platform(value: str) -> str | None:
    key = (value or '').strip().lower()
    return PLATFORM_ALIASES.get(key) or PLATFORM_ALIASES.get((value or '').strip())


def _norm_token(value: str) -> str:
    return re.sub(r'\s+', ' ', (value or '').strip().lstrip('@')).lower()


def initialize(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS collection_protected_accounts (
            project_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            account TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(project_id, platform, account)
        )"""
    )


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def list_protected_accounts(conn, project_id: int, platform: str | None = None) -> list[dict]:
    initialize(conn)
    entries: dict[tuple[str, str], dict] = {}

    def record(raw_platform: str, account: str, source: str, uid: str = '', removable: bool = False):
        plat = normalize_platform(raw_platform)
        acc = (account or '').strip()
        if not plat or not acc:
            return
        if platform and plat != platform:
            return
        key = (plat, _norm_token(acc))
        if not key[1]:
            return
        existing = entries.get(key)
        if existing:
            if uid and not existing['uid']:
                existing['uid'] = uid.strip()
            if removable:
                existing['removable'] = True
                existing['manual_account'] = acc
            return
        entries[key] = {
            'platform': plat,
            'account': acc,
            'uid': (uid or '').strip(),
            'source': source,
            'removable': removable,
            'manual_account': acc if removable else '',
        }

    if _table_exists(conn, 'platform_accounts'):
        cols = {row[1] for row in conn.execute('PRAGMA table_info(platform_accounts)')}
        sql = (
            'SELECT platform, account, platform_uid FROM platform_accounts WHERE project_id=?'
            if 'platform_uid' in cols
            else "SELECT platform, account, '' AS platform_uid FROM platform_accounts WHERE project_id=?"
        )
        for row in conn.execute(sql, (project_id,)):
            record(row['platform'], row['account'], '账号总览', row['platform_uid'] or '')

    if _table_exists(conn, 'account_daily'):
        for row in conn.execute(
            'SELECT DISTINCT platform, account FROM account_daily WHERE project_id=?', (project_id,)
        ):
            record(row['platform'], row['account'], '账号总览')

    if _table_exists(conn, 'publishing_targets') and _table_exists(conn, 'publishing_posts'):
        for row in conn.execute(
            """SELECT DISTINCT t.platform, t.account
               FROM publishing_targets t
               JOIN publishing_posts p ON p.id = t.post_id
               WHERE p.project_id=?""",
            (project_id,),
        ):
            record(row['platform'], row['account'], '发布台')

    for row in conn.execute(
        'SELECT platform, account FROM collection_protected_accounts WHERE project_id=? ORDER BY created, account',
        (project_id,),
    ):
        record(row['platform'], row['account'], '手动保护', removable=True)

    return list(entries.values())


def protected_tokens_for_platform(conn, project_id: int, platform: str) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for row in list_protected_accounts(conn, project_id, platform=platform):
        for candidate in (row['account'], row.get('uid', '')):
            clean = (candidate or '').strip().lstrip('@')
            norm = _norm_token(clean)
            if clean and norm and norm not in seen:
                seen.add(norm)
                tokens.append(clean)
    return tokens


def match_protected_viewer(viewer: str, protected_tokens: list[str]) -> str | None:
    raw = (viewer or '').strip()
    if not raw or not protected_tokens:
        return None
    parts = set()
    for segment in re.split(r'[\r\n|·/()（）\[\]]+', raw):
        norm = _norm_token(segment)
        if norm:
            parts.add(norm)
        for handle in re.findall(r'@([A-Za-z0-9._-]{1,40})', segment):
            parts.add(handle.lower())
    parts.add(_norm_token(raw))
    for tok in protected_tokens:
        target = _norm_token(tok)
        if target and target in parts:
            return tok
    return None


def find_chromium_browser() -> tuple[str, str] | None:
    if sys.platform == 'darwin':
        candidates = [
            ('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', 'Google Chrome'),
            ('/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge', 'Microsoft Edge'),
            ('/Applications/Brave Browser.app/Contents/MacOS/Brave Browser', 'Brave'),
            ('/Applications/Chromium.app/Contents/MacOS/Chromium', 'Chromium'),
        ]
        for path, label in candidates:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path, label
    elif sys.platform == 'win32':
        roots = [
            os.environ.get('PROGRAMFILES', ''),
            os.environ.get('PROGRAMFILES(X86)', ''),
            os.environ.get('LOCALAPPDATA', ''),
        ]
        relatives = [
            (r'Google\Chrome\Application\chrome.exe', 'Google Chrome'),
            (r'Microsoft\Edge\Application\msedge.exe', 'Microsoft Edge'),
        ]
        for root in roots:
            if not root:
                continue
            for rel, label in relatives:
                full = os.path.join(root, rel)
                if os.path.isfile(full):
                    return full, label
    for cmd, label in [
        ('google-chrome', 'Google Chrome'),
        ('google-chrome-stable', 'Google Chrome'),
        ('microsoft-edge', 'Microsoft Edge'),
        ('chromium', 'Chromium'),
        ('chromium-browser', 'Chromium'),
    ]:
        found = shutil.which(cmd)
        if found:
            return found, label
    return None


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(('127.0.0.1', 0))
        return int(s.getsockname()[1])


def _session_info(session_file: Path) -> dict | None:
    if not session_file.is_file():
        return None
    try:
        meta = json.loads(session_file.read_text(encoding='utf-8'))
        pid = int(meta.get('pid') or 0)
        if pid <= 0:
            return None
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return None
        started = meta.get('create_time')
        if started and abs(proc.create_time() - float(started)) > 2.0:
            return None
        return meta
    except Exception:
        return None


def collector_browser_status(data_dir: Path | None, root_dir: Path | None) -> dict:
    browser = find_chromium_browser()
    ext_ready = bool(root_dir and (Path(root_dir) / 'tools' / 'publish-extension' / 'manifest.json').is_file())
    profile_ready = False
    running = False
    if data_dir is not None:
        profile_dir = Path(data_dir) / 'collector-browser-profile'
        profile_ready = profile_dir.is_dir()
        running = _session_info(profile_dir / '.collector-session.json') is not None
    return {
        'supported': browser is not None and data_dir is not None,
        'browser_name': browser[1] if browser else '',
        'profile_initialized': profile_ready,
        'running': running,
        'extension_bundled': ext_ready,
    }


def validated_local_origin(origin: str) -> str:
    try:
        parts = urlsplit((origin or '').strip())
    except ValueError as exc:
        raise HTTPException(422, '本地工作台地址无效') from exc
    if parts.scheme not in ('http', 'https') or parts.hostname not in ('127.0.0.1', 'localhost'):
        raise HTTPException(422, '独立采集浏览器仅允许打开本机工作台地址（127.0.0.1 或 localhost）')
    port = f':{parts.port}' if parts.port else ''
    return f'{parts.scheme}://{parts.hostname}{port}'


def launch_collector_browser(
    data_dir: Path | None,
    root_dir: Path | None,
    origin: str = 'http://127.0.0.1:8765',
    platform: str | None = None,
    target_url: str | None = None,
) -> dict:
    if data_dir is None:
        raise HTTPException(503, '当前环境未配置本地数据目录，无法创建隔离浏览器沙盒')
    browser = find_chromium_browser()
    if not browser:
        raise HTTPException(422, '未检测到本机 Chrome 或 Edge 浏览器，请先安装 Chrome 或 Edge')
    exe_path, browser_name = browser
    safe_origin = validated_local_origin(origin)
    profile_dir = Path(data_dir) / 'collector-browser-profile'
    profile_dir.mkdir(parents=True, exist_ok=True)
    first_run = profile_dir / 'First Run'
    if not first_run.exists():
        first_run.write_text('', encoding='utf-8')

    existing = _session_info(profile_dir / '.collector-session.json')
    cdp_port = int(existing.get('cdp_port') or 0) if existing else _pick_free_port()
    if not cdp_port:
        cdp_port = _pick_free_port()

    args = [
        exe_path,
        f'--user-data-dir={profile_dir}',
        f'--remote-debugging-address=127.0.0.1',
        f'--remote-debugging-port={cdp_port}',
        '--no-first-run',
        '--no-default-browser-check',
        '--new-window',
    ]
    ext_bundled = False
    if root_dir is not None:
        ext_dir = Path(root_dir) / 'tools' / 'publish-extension'
        if (ext_dir / 'manifest.json').is_file():
            args.append(f'--load-extension={ext_dir}')
            ext_bundled = True

    urls = []
    if target_url and target_url.startswith('https://'):
        urls.append(target_url)
    elif platform and platform in PLATFORM_HOMES:
        urls.append(PLATFORM_HOMES[platform])
    else:
        urls.append(f'{safe_origin}/')
    args.extend(urls)

    popen_kwargs: dict = {
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.DEVNULL,
        'stderr': subprocess.DEVNULL,
    }
    if sys.platform == 'win32':
        popen_kwargs['creationflags'] = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    else:
        popen_kwargs['start_new_session'] = True

    proc = subprocess.Popen(args, **popen_kwargs)
    if not existing:
        try:
            ps_proc = psutil.Process(proc.pid)
            create_time = ps_proc.create_time()
        except Exception:
            create_time = 0.0
        (profile_dir / '.collector-session.json').write_text(
            json.dumps({'pid': proc.pid, 'create_time': create_time, 'browser': browser_name, 'cdp_port': cdp_port}, ensure_ascii=False),
            encoding='utf-8',
        )
    return {
        'launched': True,
        'browser_name': browser_name,
        'extension_bundled': ext_bundled,
        'running': True,
        'profile_initialized': True,
        'message': (
            f'已打开独立的 {browser_name} 采集隔离窗口。'
            '请在该独立窗口登录你的【采集小号】（与主浏览器的发布大号完全物理隔离），登录好后回工作台直接点「一键本机采集」即可自动抓取！'
        ),
    }


_VIEWER_AND_WALL_JS = """
([platform]) => {
  const visible = node => !!(node && node.getClientRects && node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden');
  const panels = document.querySelectorAll('dialog, [role="dialog"], [aria-modal="true"], form, .login-container, .login-modal, [data-e2e="login-modal"], .captcha-container, [id*="captcha"]');
  const hasLoginWall = [...panels].some(panel => visible(panel) && (
    /登录|登錄|\\blog\\s*in\\b|\\bsign\\s*in\\b|安全验证|滑动验证|请完成验证|人机验证|扫码登录/i.test(panel.innerText || '') ||
    [...panel.querySelectorAll('input[type="password"]')].some(visible)
  )) || /(?:请先登录|登录后(?:即可|才能|可)(?:查看|继续)|(?:log|sign) in to (?:continue|view|see)|请完成安全验证)/i.test((document.body?.innerText || '').trim().slice(0, 220));

  const parts = new Set();
  const add = val => {
    const clean = String(val || '').trim();
    if (clean && clean.length <= 120) parts.add(clean);
  };
  try {
    if (platform === 'x') {
      const switcher = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
      if (switcher?.innerText) switcher.innerText.split('\\n').forEach(add);
      const profile = document.querySelector('a[data-testid="AppTabBar_Profile_Link"][href]');
      if (profile) {
        const seg = new URL(profile.href, location.origin).pathname.split('/').filter(Boolean)[0];
        if (seg && !/^(home|explore|notifications|messages|i|settings|search)$/i.test(seg)) add('@' + seg);
      }
    } else if (platform === 'xiaohongshu') {
      for (const a of document.querySelectorAll('.side-bar a[href*="/user/profile/"], .user-side-bar-component a[href*="/user/profile/"], header a[href*="/user/profile/"]')) {
        add(a.innerText);
        const m = a.href.match(/\\/user\\/profile\\/([0-9a-fA-F]{24})/);
        if (m) add(m[1]);
      }
    } else if (platform === 'bilibili') {
      for (const a of document.querySelectorAll('a.header-entry-avatar[href*="space.bilibili.com/"], .bili-header a[href*="space.bilibili.com/"]')) {
        add(a.innerText);
        const m = a.href.match(/space\\.bilibili\\.com\\/(\\d+)/);
        if (m) add(m[1]);
      }
      const nick = document.querySelector('.bili-header .nickname-item, .header-avatar-wrap .nickname');
      if (nick?.innerText) add(nick.innerText);
    } else if (platform === 'douyin') {
      for (const a of document.querySelectorAll('header a[href*="/user/"], [data-e2e="douyin-navigation"] a[href*="/user/"]')) {
        add(a.innerText);
        const m = a.href.match(/\\/user\\/([A-Za-z0-9_-]{6,128})/);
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
        const m = new URL(a.href, location.origin).pathname.match(/^\\/@([A-Za-z0-9._]{1,24})/);
        if (m) add(m[1]);
      }
    }
  } catch {}
  return {loginWall: hasLoginWall, viewer: [...parts].slice(0, 6).join(' | ')};
}
"""


def _is_login_redirect(platform: str, current_url: str) -> bool:
    try:
        u = urlsplit(current_url)
    except ValueError:
        return False
    return bool(re.search(r'/(?:login|signin|sign-in|passport)(?:/|$)', u.path, re.I))


def direct_collect(
    *,
    data_dir: Path | None,
    root_dir: Path | None,
    platform: str,
    mode: str,
    query: str,
    url: str,
    limit: int,
    comment_limit: int,
    protected_tokens: list[str],
    allow_own: bool = False,
) -> dict:
    """Collect items directly on local machine via structured reader + isolated Playwright profile."""
    import collection_reader

    root = Path(root_dir) if root_dir else Path(__file__).resolve().parent
    page_script_path = root / 'tools' / 'publish-extension' / 'collect-page.mjs'
    detail_script_path = root / 'tools' / 'publish-extension' / 'collect-detail.mjs'
    if not page_script_path.is_file() or not detail_script_path.is_file():
        raise HTTPException(503, '采集脚本组件缺失，请检查项目文件完整性')

    page_js = 'args => { ' + page_script_path.read_text(encoding='utf-8').replace('export function collectPage', 'function collectPage', 1) + '; return collectPage(...args); }'
    detail_js = 'args => { ' + detail_script_path.read_text(encoding='utf-8').replace('export function collectDetail', 'function collectDetail', 1) + '; return collectDetail(...args); }'

    # Step 1: Fast structured reader for public endpoints (e.g., Bilibili topic search)
    initial_items: list[dict] = []
    try:
        initial_items = collection_reader.read(platform, mode, query, url, limit)
    except collection_reader.CollectionBlocked as exc:
        raise HTTPException(429, str(exc)) from exc
    except collection_reader.BrowserRequired:
        initial_items = []

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        if initial_items:
            return {'items': initial_items, 'viewer': ''}
        raise HTTPException(503, '本机未安装 Playwright 浏览器运行库，请使用浏览器助手扩展采集') from exc

    profile_dir = (Path(data_dir) / 'collector-browser-profile') if data_dir else None
    if profile_dir:
        profile_dir.mkdir(parents=True, exist_ok=True)
    session_meta = _session_info(profile_dir / '.collector-session.json') if profile_dir else None
    cdp_port = int(session_meta.get('cdp_port') or 0) if session_meta else 0

    scope = {
        'platform': platform,
        'mode': mode,
        'query': query,
        'limit': limit,
        'url': url,
        'comment_limit': comment_limit,
    }
    collected: dict[str, dict] = {row['external_id']: dict(row) for row in initial_items}
    detected_viewer = ''
    need_login = False

    with sync_playwright() as p:
        attached_browser = None
        persistent_ctx = None
        temp_page = None
        try:
            if cdp_port > 0:
                try:
                    attached_browser = p.chromium.connect_over_cdp(f'http://127.0.0.1:{cdp_port}', timeout=5000)
                    ctx = attached_browser.contexts[0] if attached_browser.contexts else attached_browser.new_context()
                    temp_page = ctx.new_page()
                except Exception:
                    attached_browser = None

            if temp_page is None:
                launch_kwargs = {'headless': True}
                if profile_dir:
                    try:
                        persistent_ctx = p.chromium.launch_persistent_context(str(profile_dir), channel='chrome', **launch_kwargs)
                    except Exception:
                        persistent_ctx = p.chromium.launch_persistent_context(str(profile_dir), **launch_kwargs)
                    temp_page = persistent_ctx.new_page()
                else:
                    attached_browser = p.chromium.launch(channel='chrome', headless=True)
                    temp_page = attached_browser.new_page()

            if not collected:
                temp_page.goto(url, wait_until='domcontentloaded', timeout=18000)
                temp_page.wait_for_timeout(1200)
                if _is_login_redirect(platform, temp_page.url):
                    need_login = True
                else:
                    state = temp_page.evaluate(_VIEWER_AND_WALL_JS, [platform])
                    detected_viewer = state.get('viewer') or ''
                    if not allow_own and detected_viewer:
                        matched = match_protected_viewer(detected_viewer, protected_tokens)
                        if matched:
                            raise HTTPException(
                                422,
                                f'已拦截：检测到独立采集浏览器当前登录的是受保护发布主号「{matched}」！请在该独立窗口退出主号、换登采集小号后再采集。',
                            )
                    if state.get('loginWall'):
                        need_login = True
                    else:
                        idle = 0
                        deadline = time.monotonic() + 26
                        for _ in range(7):
                            if time.monotonic() >= deadline or len(collected) >= limit:
                                break
                            cur = temp_page.url
                            if _is_login_redirect(platform, cur):
                                need_login = not bool(collected)
                                break
                            try:
                                res = temp_page.evaluate(page_js, [scope, cur, list(collected.keys()), idle == 2])
                            except Exception:
                                break
                            before = len(collected)
                            for item in (res or {}).get('items') or []:
                                collected[item['external_id']] = item
                            idle = idle + 1 if len(collected) == before else 0
                            if len(collected) >= limit or idle >= 3:
                                break
                            temp_page.wait_for_timeout(900)
                        if not collected:
                            recheck = temp_page.evaluate(_VIEWER_AND_WALL_JS, [platform])
                            if recheck.get('loginWall') or platform in ('xiaohongshu', 'douyin', 'instagram', 'x'):
                                need_login = True

            # Enrich top items with detail text + reader comments within bounded interactive time budget
            if collected and not need_login:
                detail_deadline = time.monotonic() + 25
                for key_id in list(collected.keys())[: min(len(collected), 10)]:
                    if time.monotonic() >= detail_deadline:
                        break
                    item = collected[key_id]
                    item.setdefault('content_level', 'summary' if item.get('body') else 'title_only')
                    item.setdefault('depth_status', 'detail_unavailable')
                    try:
                        temp_page.goto(item.get('access_url') or item['url'], wait_until='domcontentloaded', timeout=10000)
                        temp_page.wait_for_timeout(750)
                        if _is_login_redirect(platform, temp_page.url):
                            continue
                        wall = temp_page.evaluate(_VIEWER_AND_WALL_JS, [platform])
                        if wall.get('loginWall'):
                            continue
                        first = temp_page.evaluate(detail_js, [scope, item, False])
                        temp_page.wait_for_timeout(300)
                        second = temp_page.evaluate(detail_js, [scope, item, True])
                        enriched = second or first
                        if isinstance(enriched, dict) and enriched.get('external_id') == key_id:
                            collected[key_id] = enriched
                    except Exception:
                        continue
        finally:
            if temp_page is not None:
                try:
                    temp_page.close()
                except Exception:
                    pass
            if persistent_ctx is not None:
                try:
                    persistent_ctx.close()
                except Exception:
                    pass
            if attached_browser is not None and cdp_port == 0:
                try:
                    attached_browser.close()
                except Exception:
                    pass

    if need_login and not collected:
        plat_label = PLATFORM_NAMES.get(platform, platform)
        launched = False
        if data_dir is not None and find_chromium_browser():
            try:
                launch_collector_browser(data_dir, root_dir, target_url=url)
                launched = True
            except Exception:
                launched = False
        return {
            'login_required': True,
            'launched_collector_browser': launched,
            'items': [],
            'viewer': detected_viewer,
            'message': (
                f'{plat_label}要求登录账号才能读取该页面。'
                + ('已自动为你弹出「独立采集浏览器」（与你平时登录发布大号的浏览器完全隔离）！' if launched else '请先点击上方「启动独立采集浏览器」，')
                + '请在该独立窗口登录你的【采集小号】（只需登录一次会自动记住），登录完成后回到本页再点一次「一键本机采集」即可直接入库。'
            ),
        }

    return {'login_required': False, 'items': list(collected.values())[:limit], 'viewer': detected_viewer}
